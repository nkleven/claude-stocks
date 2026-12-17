"""Application container: builds and owns every long-lived component.

Used by the API, the CLI and the worker so they all wire components the same
way. Tests build a container with fakes injected (including the broker).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from backend import __version__
from backend.ai.monitoring import PredictionMonitor
from backend.ai.service import AIService
from backend.ai.text import TextAnalysisService
from backend.backtesting.service import BacktestService
from backend.core.cache import Cache, build_cache
from backend.core.calendar import TradingCalendar, get_calendar
from backend.core.clock import Clock, SystemClock
from backend.core.config import LoadedTradingConfig, Settings, load_trading_config
from backend.core.credential_settings import saved_paper_settings
from backend.core.credentials import CredentialSnapshot, PlatformCredentials
from backend.core.enums import TradingMode
from backend.core.errors import ConfigurationError
from backend.core.jobs import JobManager
from backend.core.logging import configure_logging, get_logger, register_secrets
from backend.core.vault import Vault
from backend.data.ingestion import IngestionService
from backend.data.providers.registry import ProviderRegistry, build_registry
from backend.data.providers.sec_edgar import SecEdgarClient
from backend.data.service import MarketDataService
from backend.data.universe import UniverseService
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database
from backend.execution.autopilot import AutopilotService
from backend.execution.brokers import build_broker
from backend.execution.live_gate import LiveGate
from backend.execution.performance import PaperStrategyPerformance
from backend.execution.records import TradingRecords
from backend.execution.reports import DailyReporter, PeriodReporter
from backend.execution.service import TradingService
from backend.execution.validation import PaperValidation
from backend.execution.watchlist import PaperWatchlists
from backend.notifications.channels import EmailChannel, WebhookChannel
from backend.notifications.service import NotificationService
from backend.regime.service import RegimeService
from backend.risk.service import RiskService
from backend.scanner.service import ScannerService
from backend.strategies.base import Strategy
from backend.strategies.claude_trader.service import ClaudeTraderService
from backend.strategies.claude_trader.strategy import ClaudeTraderStrategy
from backend.strategies.registry import build_strategies
from backend.strategies.service import SignalService
from backend.tenancy.service import OrganizationService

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
    live_gate: LiveGate
    reports: DailyReporter
    records: TradingRecords
    notifications: NotificationService
    regime: RegimeService
    scanner: ScannerService
    validation: PaperValidation
    monitor: PredictionMonitor
    vault: Vault
    orgs: OrganizationService
    broker: Any = None  # the broker adapter, or None with BROKER=none
    trader: TradingService | None = None
    deployment_settings: Settings | None = None
    credential_versions: tuple[tuple[str, int], ...] = ()
    claude_trader: ClaudeTraderService | None = None

    @property
    def autopilot(self) -> AutopilotService:
        if self.trader is not None:
            return self.trader.autopilot
        return AutopilotService(
            self.db,
            self.trading,
            self.clock,
            self.calendar,
            self.settings.trading_mode.value,
            enabled=False,
        )

    @property
    def period_reports(self) -> PeriodReporter:
        return PeriodReporter(self.reports)

    @property
    def strategy_performance(self) -> PaperStrategyPerformance:
        if self.trader is not None:
            return self.trader.performance
        return PaperStrategyPerformance(
            self.db, self.trading, self.clock, self.settings.trading_mode.value
        )

    @property
    def watchlists(self) -> PaperWatchlists:
        if self.trader is not None:
            return self.trader.watchlists
        return PaperWatchlists(
            self.db, self.trading, self.clock, self.calendar, self.settings.trading_mode.value
        )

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
        broker: Any = None,
        vault: Vault | None = None,
        ai: AIService | None = None,
        configure_logs: bool = True,
        credential_snapshot: CredentialSnapshot | None = None,
    ) -> AppContainer:
        if configure_logs:
            configure_logging(settings.log_level, settings.log_json)
        register_secrets(settings.secret_values())
        trading = trading or load_trading_config(settings.trading_config_path)
        clock = clock or SystemClock()
        calendar = get_calendar()
        db = db or Database(settings.database_url, echo=settings.database_echo)
        deployment_settings = settings
        vault = vault or Vault.from_settings(settings)
        if settings.trading_mode is TradingMode.PAPER:
            credential_snapshot = (
                credential_snapshot or PlatformCredentials(db, vault, clock, "paper").snapshot()
            )
            settings = saved_paper_settings(settings, credential_snapshot)
        else:
            credential_snapshot = CredentialSnapshot((), ())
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
        notifications = NotificationService(
            db,
            trading.config.notifications,
            clock,
            account_mode,
            [
                c
                for c in (
                    EmailChannel.from_settings(settings),
                    WebhookChannel.from_snapshot(credential_snapshot),
                )
                if c is not None
            ],
        )
        risk = RiskService(db, trading, clock, calendar, account_mode, events=notifications)
        # Paper-only Claude decisions: the service refuses outside paper mode, and the
        # strategy reads its stored decisions (it never calls the API itself).
        claude_trader = ClaudeTraderService(
            db,
            trading,
            clock,
            calendar,
            mode=account_mode,
            api_key=settings.anthropic_api_key,
            events=notifications,
        )
        for strategy in strategies:
            if isinstance(strategy, ClaudeTraderStrategy):
                strategy.bind(claude_trader)
        if ai is None:
            key, key_persistent = settings.effective_model_signing_key()
            if not key_persistent:
                log.warning(
                    "MODEL_SIGNING_KEY is not set: models trained by this process cannot be "
                    "loaded after it exits"
                )
            ai = AIService(
                db, trading, clock, calendar, key, key_persistent, mode=settings.trading_mode
            )
        text = TextAnalysisService(db, trading, clock, edgar)
        live_gate = LiveGate(db, settings, trading, clock, calendar, events=notifications)
        regime = RegimeService(db, trading, clock, calendar)
        scanner = ScannerService(
            db,
            trading,
            clock,
            calendar,
            strategies,
            ai=ai,
            regime=regime,
            market_data=market_data,
            universe_service=UniverseService(db, registry, ingestion, clock, calendar),
            events=notifications,
        )
        validation = PaperValidation(db, trading, clock)
        orgs = OrganizationService(db, trading, clock, vault)
        if not vault.persistent:
            log.warning(
                "CREDENTIAL_ENCRYPTION_KEYS is not set: secrets stored by this process "
                "(MFA seeds, broker credentials) cannot be read after it exits"
            )
        monitor = PredictionMonitor(db, trading, clock, calendar, events=notifications)
        if broker is None:
            broker = build_broker(settings, trading, clock, calendar, db, market_data)
        reports = DailyReporter(
            db,
            trading,
            clock,
            calendar,
            account_mode,
            broker=broker.name if broker else None,
        )
        records = TradingRecords(db, account_mode, broker=broker.name if broker else None)
        trader = (
            TradingService(
                db=db,
                trading=trading,
                clock=clock,
                calendar=calendar,
                cache=cache,
                risk=risk,
                signals=signals,
                market_data=market_data,
                broker=broker,
                live_gate=live_gate,
                events=notifications,
                regime=regime,
                connection_version=dict(credential_snapshot.versions).get("paper-broker", 0),
            )
            if broker is not None
            else None
        )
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
            live_gate,
            reports,
            records,
            notifications,
            regime,
            scanner,
            validation,
            monitor,
            vault,
            orgs,
            broker,
            trader,
            deployment_settings,
            credential_snapshot.versions,
            claude_trader,
        )

    def reconfigured(
        self, trading: LoadedTradingConfig, *, credentials: CredentialSnapshot | None = None
    ) -> AppContainer:
        if self.settings.trading_mode is not TradingMode.PAPER:
            raise ConfigurationError("Hot configuration changes are paper-only.")
        credentials = (
            credentials or PlatformCredentials(self.db, self.vault, self.clock, "paper").snapshot()
        )
        previous, current = dict(self.credential_versions), dict(credentials.versions)
        broker_changed = previous.get("paper-broker", 0) != current.get("paper-broker", 0)
        providers_changed = broker_changed or any(
            previous.get(name, 0) != current.get(name, 0)
            for name in previous.keys() | current.keys()
            if name.startswith("provider.")
        )
        rebuild_broker = broker_changed or (
            providers_changed and self.broker is not None and self.broker.name == "simulated"
        )
        if (
            rebuild_broker
            and not broker_changed
            and self.settings.simulated_broker_state_path is None
        ):
            raise ConfigurationError(
                "The simulator needs persistent account storage before changing data connections."
            )
        replacement = AppContainer.build(
            self.deployment_settings or self.settings,
            trading=trading,
            clock=self.clock,
            db=self.db,
            cache=self.cache,
            registry=None if providers_changed else self.registry,
            jobs=self.jobs,
            broker=None if rebuild_broker else self.broker,
            vault=self.vault,
            ai=self.ai.reconfigured(trading),
            configure_logs=False,
            credential_snapshot=credentials,
        )
        if self.trader is not None and replacement.trader is not None:
            replacement.trader.sleep = self.trader.sleep
        return replacement

    def record_startup(self, component: str) -> None:
        """Audit the start of a process with the exact rules (config hash) it runs under."""
        details = {
            "component": component,
            "version": __version__,
            "environment": self.settings.environment.value,
            "trading_mode": self.settings.trading_mode.value,
            "live_trading_enabled": self.settings.live_trading_enabled,
            "broker": self.settings.broker.value,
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
        if self.broker is not None:
            self.broker.close()
        self.registry.close()
        self.db.dispose()

    def __enter__(self) -> AppContainer:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
