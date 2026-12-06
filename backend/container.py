"""Application container: builds and owns every long-lived component.

Used by the API, the CLI and (Phase 6) the worker so they all wire components the
same way. Tests build a container with fakes injected.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from backend import __version__
from backend.ai.service import AIService
from backend.ai.text import TextAnalysisService
from backend.backtesting.service import BacktestService
from backend.core.cache import Cache, build_cache
from backend.core.calendar import TradingCalendar, get_calendar
from backend.core.clock import Clock, SystemClock
from backend.core.config import LoadedTradingConfig, Settings, load_trading_config
from backend.core.enums import TradingMode
from backend.core.jobs import JobManager
from backend.core.logging import configure_logging, get_logger, register_secrets
from backend.data.ingestion import IngestionService
from backend.data.providers.registry import ProviderRegistry, build_registry
from backend.data.providers.sec_edgar import SecEdgarClient
from backend.data.service import MarketDataService
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database
from backend.risk.service import RiskService
from backend.strategies.base import Strategy
from backend.strategies.registry import build_strategies
from backend.strategies.service import SignalService

log = get_logger(__name__)


def edgar_factory(
    settings: Settings, trading: LoadedTradingConfig
) -> Callable[[], SecEdgarClient] | None:
    """Builds SEC EDGAR clients, or None while SEC_EDGAR_USER_AGENT is unset."""
    if not settings.sec_edgar_user_agent:
        return None
    cfg = trading.config.ai.sec_edgar

    def build() -> SecEdgarClient:
        return SecEdgarClient(
            settings.sec_edgar_user_agent,
            base_url=settings.sec_edgar_base_url,
            data_url=settings.sec_edgar_data_url,
            requests_per_second=cfg.requests_per_second,
            timeout=settings.http_timeout_seconds,
            max_retries=settings.http_max_retries,
        )

    return build


@dataclass
class AppContainer:
    settings: Settings
    trading: LoadedTradingConfig
    clock: Clock
    calendar: TradingCalendar
    db: Database
    cache: Cache
    registry: ProviderRegistry
    ingestion: IngestionService
    market_data: MarketDataService
    jobs: JobManager
    strategies: list[Strategy]
    signals: SignalService
    backtests: BacktestService
    risk: RiskService
    ai: AIService
    text: TextAnalysisService

    @classmethod
    def build(
        cls,
        settings: Settings,
        *,
        trading: LoadedTradingConfig | None = None,
        clock: Clock | None = None,
        db: Database | None = None,
        cache: Cache | None = None,
        registry: ProviderRegistry | None = None,
        jobs: JobManager | None = None,
        configure_logs: bool = True,
    ) -> AppContainer:
        if configure_logs:
            configure_logging(settings.log_level, settings.log_json)
        register_secrets(settings.secret_values())
        trading = trading or load_trading_config(settings.trading_config_path)
        clock = clock or SystemClock()
        calendar = get_calendar()
        db = db or Database(settings.database_url, echo=settings.database_echo)
        cache = cache or build_cache(settings.redis_url)
        registry = registry or build_registry(settings, trading.config, clock, calendar)
        edgar = edgar_factory(settings, trading)
        ingestion = IngestionService(
            db, registry, trading.config, clock, calendar, cache, edgar=edgar
        )
        market_data = MarketDataService(db, registry, trading.config, clock, calendar, cache)
        jobs = jobs or JobManager(cache, clock)
        # Invalid strategy names or parameters stop the process here (ConfigurationError).
        strategies = build_strategies(trading.config.strategies)
        signals = SignalService(db, trading, strategies, clock, calendar, cache)
        backtests = BacktestService(db, trading, clock, calendar)
        account_mode = "live" if settings.trading_mode is TradingMode.LIVE else "paper"
        risk = RiskService(db, trading, clock, calendar, account_mode)
        key, key_persistent = settings.effective_model_signing_key()
        if not key_persistent:
            log.warning(
                "MODEL_SIGNING_KEY is not set: models trained by this process cannot be "
                "loaded after it exits"
            )
        ai = AIService(db, trading, clock, calendar, key, key_persistent)
        text = TextAnalysisService(db, trading, clock, edgar)
        return cls(
            settings,
            trading,
            clock,
            calendar,
            db,
            cache,
            registry,
            ingestion,
            market_data,
            jobs,
            strategies,
            signals,
            backtests,
            risk,
            ai,
            text,
        )

    def record_startup(self, component: str) -> None:
        """Audit the start of a process with the exact rules (config hash) it runs under."""
        details = {
            "component": component,
            "version": __version__,
            "environment": self.settings.environment.value,
            "trading_mode": self.settings.trading_mode.value,
            "live_trading_enabled": self.settings.live_trading_enabled,
            "trading_config_path": self.trading.path,
            "trading_config_sha256": self.trading.sha256,
            "providers": sorted(self.registry.providers),
            "strategies": {s.name: f"{s.version}:{s.params_hash[:12]}" for s in self.strategies},
        }
        try:
            with self.db.session() as s:
                AuditRepository(s).record(
                    "system", "system.started", self.clock.now(), details=details
                )
        except Exception:
            log.exception("could not write startup audit event (database unavailable?)")
        log.info("started", extra=details)

    def close(self) -> None:
        self.jobs.shutdown()
        self.registry.close()
        self.db.dispose()

    def __enter__(self) -> AppContainer:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
