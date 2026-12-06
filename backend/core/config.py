"""Configuration.

Two layers, both validated at load time:

* ``Settings`` — deployment settings and secrets, read from environment variables
  (or a git-ignored ``.env`` file). Secrets are ``SecretStr`` and never logged.
* ``TradingConfig`` — trading rules from ``config/trading.yaml``: universe, provider
  routing, data-quality thresholds, risk limits, schedule, paper-trading graduation.
  Unknown keys are rejected so a typo cannot silently fall back to a default.

Live trading gate: ``TRADING_MODE=live`` is refused unless ``LIVE_TRADING_ENABLED=true``
and ``LIVE_TRADING_CONFIRMATION`` equals ``LIVE_TRADING_CONFIRMATION_PHRASE`` exactly.
Phase 6 adds admin authorization and a paper track-record check on top of this.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from backend.core.enums import Adjustment, Capability, Environment, Timeframe, TradingMode
from backend.core.errors import ConfigurationError, LiveTradingNotAuthorizedError

LIVE_TRADING_CONFIRMATION_PHRASE = "I UNDERSTAND LIVE TRADING USES REAL MONEY"
SYMBOL_PATTERN = re.compile(r"^[A-Z][A-Z0-9]{0,5}([.\-][A-Z0-9]{1,2})?$")
PROVIDER_NAMES = ("alpaca", "polygon", "finnhub", "alpha_vantage", "csv")
ProviderName = Literal["alpaca", "polygon", "finnhub", "alpha_vantage", "csv"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TRADING_CONFIG = PROJECT_ROOT / "config" / "trading.yaml"


def normalize_symbol(symbol: str) -> str:
    """Upper-case and validate a ticker. Raises ValueError for anything suspicious."""
    s = symbol.strip().upper()
    if not SYMBOL_PATTERN.match(s):
        raise ValueError(f"invalid ticker symbol: {symbol!r}")
    return s


# --------------------------------------------------------------------------------------
# Environment settings
# --------------------------------------------------------------------------------------


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    app_name: str = "ai-trading-system"
    environment: Environment = Environment.DEVELOPMENT
    log_level: str = "INFO"
    log_json: bool = True

    database_url: str = "postgresql+psycopg://trading:trading@localhost:5432/trading"
    database_echo: bool = False
    redis_url: str | None = "redis://localhost:6379/0"
    trading_config_path: Path = DEFAULT_TRADING_CONFIG

    # Auth
    jwt_secret: SecretStr | None = None
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    access_token_minutes: int = Field(default=60, ge=5, le=24 * 60)
    cors_origins: list[str] = Field(default_factory=list)

    # Trading mode and the live gate
    trading_mode: TradingMode = TradingMode.PAPER
    live_trading_enabled: bool = False
    live_trading_confirmation: SecretStr | None = None

    # Market data providers. Keys are optional; a provider is enabled only when its
    # credentials are present.
    alpaca_api_key_id: SecretStr | None = None
    alpaca_api_secret_key: SecretStr | None = None
    alpaca_data_url: str = "https://data.alpaca.markets"
    alpaca_data_feed: Literal["iex", "sip", "delayed_sip"] = "iex"

    polygon_api_key: SecretStr | None = None
    polygon_base_url: str = "https://api.polygon.io"

    finnhub_api_key: SecretStr | None = None
    finnhub_base_url: str = "https://finnhub.io/api/v1"

    alpha_vantage_api_key: SecretStr | None = None
    alpha_vantage_base_url: str = "https://www.alphavantage.co"

    csv_data_dir: Path | None = None

    http_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    http_max_retries: int = Field(default=4, ge=0, le=10)

    @field_validator(
        "jwt_secret",
        "live_trading_confirmation",
        "alpaca_api_key_id",
        "alpaca_api_secret_key",
        "polygon_api_key",
        "finnhub_api_key",
        "alpha_vantage_api_key",
        "csv_data_dir",
        "redis_url",
        mode="before",
    )
    @classmethod
    def _blank_is_none(cls, value: Any) -> Any:
        # `KEY=` in a .env file means "not set", not "set to the empty string".
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _check_live_gate(self) -> Self:
        if self.trading_mode is TradingMode.LIVE:
            confirmation = (
                self.live_trading_confirmation.get_secret_value()
                if self.live_trading_confirmation
                else None
            )
            if not self.live_trading_enabled:
                raise ValueError(
                    "TRADING_MODE=live requires LIVE_TRADING_ENABLED=true; live trading is "
                    "disabled by default"
                )
            if confirmation != LIVE_TRADING_CONFIRMATION_PHRASE:
                raise ValueError(
                    "TRADING_MODE=live requires LIVE_TRADING_CONFIRMATION to equal the exact "
                    "confirmation phrase documented in docs/SETUP.md"
                )
        return self

    @model_validator(mode="after")
    def _check_production(self) -> Self:
        if self.environment is Environment.PRODUCTION:
            if self.jwt_secret is None or len(self.jwt_secret.get_secret_value()) < 32:
                raise ValueError("JWT_SECRET of at least 32 characters is required in production")
        return self

    # -- helpers ---------------------------------------------------------------------

    def secret_values(self) -> list[str]:
        """All configured secret values, for log redaction. Never expose these."""
        values: list[str] = []
        for name in type(self).model_fields:
            value = getattr(self, name)
            if isinstance(value, SecretStr):
                raw = value.get_secret_value()
                if raw and len(raw) >= 4:
                    values.append(raw)
        password = _password_in_url(self.database_url)
        if password:
            values.append(password)
        if self.redis_url:
            password = _password_in_url(self.redis_url)
            if password:
                values.append(password)
        return values

    def effective_jwt_secret(self) -> str:
        if self.jwt_secret is not None:
            return self.jwt_secret.get_secret_value()
        return _ephemeral_jwt_secret()

    def configured_providers(self) -> list[str]:
        providers: list[str] = []
        if self.alpaca_api_key_id and self.alpaca_api_secret_key:
            providers.append("alpaca")
        if self.polygon_api_key:
            providers.append("polygon")
        if self.finnhub_api_key:
            providers.append("finnhub")
        if self.alpha_vantage_api_key:
            providers.append("alpha_vantage")
        if self.csv_data_dir:
            providers.append("csv")
        return providers


def _password_in_url(url: str) -> str | None:
    match = re.match(r"^[a-zA-Z0-9+]+://[^:/@]+:([^@]+)@", url)
    return match.group(1) if match else None


@lru_cache(maxsize=1)
def _ephemeral_jwt_secret() -> str:
    # Development only: tokens become invalid on restart. Production requires JWT_SECRET.
    return secrets.token_urlsafe(48)


# --------------------------------------------------------------------------------------
# Trading configuration (config/trading.yaml)
# --------------------------------------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class UniverseConfig(_Strict):
    name: str = Field(min_length=1, max_length=64)
    symbols: list[str] = Field(min_length=1, max_length=2000)
    benchmark: str = "SPY"
    market_indexes: list[str] = Field(default_factory=lambda: ["SPY", "QQQ", "IWM", "DIA"])
    sector_etfs: dict[str, str] = Field(default_factory=dict)

    @field_validator("symbols", "market_indexes")
    @classmethod
    def _symbols(cls, values: list[str]) -> list[str]:
        normalized = [normalize_symbol(v) for v in values]
        if len(set(normalized)) != len(normalized):
            raise ValueError("duplicate symbols")
        return normalized

    @field_validator("benchmark")
    @classmethod
    def _benchmark(cls, value: str) -> str:
        return normalize_symbol(value)

    @field_validator("sector_etfs")
    @classmethod
    def _sector_etfs(cls, values: dict[str, str]) -> dict[str, str]:
        return {normalize_symbol(k): v for k, v in values.items()}

    def all_symbols(self) -> list[str]:
        """Universe + benchmark + index and sector proxies, de-duplicated, order kept."""
        seen: dict[str, None] = {}
        for s in [*self.symbols, self.benchmark, *self.market_indexes, *self.sector_etfs]:
            seen.setdefault(s, None)
        return list(seen)


class DataQualityConfig(_Strict):
    max_quote_age_seconds: int = Field(default=60, ge=1, le=3600)
    max_intraday_bar_age_minutes: int = Field(default=15, ge=1, le=240)
    max_daily_bar_age_sessions: int = Field(default=0, ge=0, le=5)
    large_move_warning_pct: float = Field(default=0.25, gt=0, le=5)
    wide_spread_warning_pct: float = Field(default=0.02, gt=0, le=1)
    allow_extended_hours: bool = False


class DataConfig(_Strict):
    default_timeframe: Timeframe = Timeframe.DAY_1
    bar_adjustment: Adjustment = Adjustment.ALL
    history_start: str = "2015-01-01"
    routing: dict[Capability, ProviderName] = Field(default_factory=dict)
    provider_latency: dict[ProviderName, Literal["realtime", "delayed"]] = Field(
        default_factory=dict
    )
    rate_limits_per_minute: dict[ProviderName, int] = Field(default_factory=dict)
    economic_series: list[str] = Field(default_factory=list)
    quality: DataQualityConfig = Field(default_factory=DataQualityConfig)

    @field_validator("rate_limits_per_minute")
    @classmethod
    def _rates(cls, values: dict[str, int]) -> dict[str, int]:
        for name, rate in values.items():
            if not 1 <= rate <= 10_000:
                raise ValueError(f"rate limit for {name} must be between 1 and 10000")
        return values


class RiskConfig(_Strict):
    """Hard risk limits. Enforced by the risk engine independently of any model.

    Bounds below are deliberately conservative ceilings: the config may tighten
    limits freely but cannot loosen them past these values without a code change.
    """

    max_risk_per_trade_pct: float = Field(default=0.005, gt=0, le=0.02)
    max_position_pct: float = Field(default=0.10, gt=0, le=0.50)
    max_gross_exposure_pct: float = Field(default=0.80, gt=0, le=1.0)
    max_daily_loss_pct: float = Field(default=0.02, gt=0, le=0.10)
    max_drawdown_pct: float = Field(default=0.10, gt=0, le=0.50)
    max_correlated_exposure_pct: float = Field(default=0.25, gt=0, le=1.0)
    correlation_threshold: float = Field(default=0.70, gt=0, lt=1)
    correlation_lookback_days: int = Field(default=60, ge=20, le=504)
    max_open_positions: int = Field(default=10, ge=1, le=100)
    max_orders_per_day: int = Field(default=20, ge=1, le=500)
    min_avg_dollar_volume: float = Field(default=20_000_000, ge=0)
    # Largest order as a fraction of the average daily share volume.
    max_participation_of_adv: float = Field(default=0.01, gt=0, le=0.25)
    # Sessions used for average daily volume and dollar volume.
    liquidity_lookback_days: int = Field(default=20, ge=5, le=252)
    # Buying power set aside per share for spread, slippage and fees.
    buying_power_buffer_pct: float = Field(default=0.005, ge=0, le=0.10)
    # How long an approval may wait before submission (Phase 6 gateway).
    approval_ttl_seconds: int = Field(default=60, ge=5, le=900)
    require_stop_loss: bool = True
    allow_short: bool = False

    @model_validator(mode="after")
    def _consistency(self) -> Self:
        if self.max_risk_per_trade_pct > self.max_daily_loss_pct:
            raise ValueError("max_risk_per_trade_pct cannot exceed max_daily_loss_pct")
        if self.max_position_pct > self.max_gross_exposure_pct:
            raise ValueError("max_position_pct cannot exceed max_gross_exposure_pct")
        if self.max_daily_loss_pct > self.max_drawdown_pct:
            raise ValueError("max_daily_loss_pct cannot exceed max_drawdown_pct")
        return self


_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class ScheduleConfig(_Strict):
    timezone: Literal["America/New_York"] = "America/New_York"
    trading_window_start: str = "09:45"
    trading_window_end: str = "15:45"
    signal_interval_minutes: int = Field(default=15, ge=1, le=390)
    daily_ingestion_time: str = "17:00"
    daily_report_time: str = "17:30"

    @field_validator(
        "trading_window_start", "trading_window_end", "daily_ingestion_time", "daily_report_time"
    )
    @classmethod
    def _hhmm(cls, value: str) -> str:
        if not _HHMM.match(value):
            raise ValueError(f"time must be HH:MM, got {value!r}")
        return value

    @model_validator(mode="after")
    def _window(self) -> Self:
        if not ("09:30" <= self.trading_window_start < self.trading_window_end <= "16:00"):
            raise ValueError("trading window must lie within regular hours 09:30-16:00 ET")
        return self


class PaperTradingConfig(_Strict):
    """Minimum paper track record before live trading may even be considered."""

    min_trading_days: int = Field(default=60, ge=20)
    min_closed_trades: int = Field(default=50, ge=30)


class CostConfig(_Strict):
    """Simulated trading costs. Defaults are conservative estimates for liquid US
    large caps, not measured values; calibrate them against paper fills.

    Market orders pay half the bid-ask spread, fixed slippage and a square-root
    market-impact term: ``impact_coefficient_bps * sqrt(shares / average daily
    volume)``. Commission per order is ``max(commission_min_per_order,
    commission_per_share * shares + commission_pct * notional)``.
    """

    commission_per_share: float = Field(default=0.005, ge=0, le=0.1)
    commission_min_per_order: float = Field(default=1.0, ge=0, le=100)
    commission_pct: float = Field(default=0.0, ge=0, le=0.01)
    half_spread_bps: float = Field(default=2.0, ge=0, le=200)
    slippage_bps: float = Field(default=3.0, ge=0, le=200)
    impact_coefficient_bps: float = Field(default=10.0, ge=0, le=1000)


class WalkForwardRejection(_Strict):
    """A strategy is rejected when any of these out-of-sample tests fails."""

    min_oos_trades: int = Field(default=30, ge=1, le=10_000)
    min_oos_sharpe: float = Field(default=0.0, ge=-5, le=5)
    # Reject when OOS Sharpe < mean in-sample Sharpe x (1 - max_sharpe_degradation).
    max_sharpe_degradation: float = Field(default=0.5, ge=0, le=1)
    max_oos_drawdown_pct: float = Field(default=0.20, gt=0, le=1)


class WalkForwardConfig(_Strict):
    train_sessions: int = Field(default=504, ge=60, le=5000)  # ~2 years
    test_sessions: int = Field(default=126, ge=20, le=2520)  # ~6 months
    selection_metric: Literal["sharpe", "sortino", "total_return"] = "sharpe"
    min_train_trades: int = Field(default=10, ge=0, le=10_000)
    # Hard cap on parameter combinations per walk-forward run, to limit data snooping.
    max_param_combinations: int = Field(default=24, ge=1, le=200)
    rejection: WalkForwardRejection = Field(default_factory=WalkForwardRejection)


class BacktestConfig(_Strict):
    """Backtest settings. Every order limit comes from ``risk`` through the risk
    engine; nothing here can loosen them."""

    initial_capital: float = Field(default=100_000.0, gt=0, le=1e10)
    costs: CostConfig = Field(default_factory=CostConfig)
    risk_free_rate: float = Field(default=0.0, ge=0, le=0.2)
    # A backtest has no administrator. These say when a risk halt is assumed to
    # be reset: at the next session (re-based to the equity then) or never.
    daily_loss_halt_reset: Literal["next_session", "never"] = "next_session"
    drawdown_halt_reset: Literal["never", "next_session"] = "never"
    # Processes used to generate signals across dates (1 = in-process).
    signal_workers: int = Field(default=1, ge=1, le=32)
    walk_forward: WalkForwardConfig = Field(default_factory=WalkForwardConfig)


class StrategyEntry(_Strict):
    """One strategy's switch and parameters. Parameters are validated against the
    strategy's own schema when strategies are built (process start), so a typo or
    an out-of-range value stops the process instead of being ignored."""

    enabled: bool = True
    params: dict[str, Any] = Field(default_factory=dict)


class TradingConfig(_Strict):
    universe: UniverseConfig
    data: DataConfig = Field(default_factory=DataConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    paper_trading: PaperTradingConfig = Field(default_factory=PaperTradingConfig)
    strategies: dict[str, StrategyEntry] = Field(default_factory=dict)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)


class LoadedTradingConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    config: TradingConfig
    path: str
    sha256: str


def load_trading_config(path: Path | str) -> LoadedTradingConfig:
    p = Path(path)
    if not p.is_file():
        raise ConfigurationError(f"trading config not found: {p}")
    raw_bytes = p.read_bytes()
    try:
        raw: Any = yaml.safe_load(raw_bytes) or {}
    except yaml.YAMLError as exc:
        raise ConfigurationError(f"trading config is not valid YAML: {exc}") from exc
    try:
        config = TradingConfig.model_validate(raw)
    except ValidationError as exc:
        details = format_validation_errors(exc)
        raise ConfigurationError(f"invalid trading config {p}:\n{details}") from None
    return LoadedTradingConfig(
        config=config, path=str(p), sha256=hashlib.sha256(raw_bytes).hexdigest()
    )


def load_settings(**overrides: Any) -> Settings:
    """Build Settings, converting validation errors into ConfigurationError.

    Error text is built without input values so secrets can never appear in it.
    """
    try:
        return Settings(**overrides)
    except ValidationError as exc:
        message = format_validation_errors(exc)
        if "TRADING_MODE=live" in message:
            raise LiveTradingNotAuthorizedError(message) from None
        raise ConfigurationError(f"invalid settings:\n{message}") from None


def format_validation_errors(exc: ValidationError) -> str:
    lines = []
    for err in exc.errors(include_input=False, include_url=False, include_context=False):
        loc = ".".join(str(part) for part in err["loc"]) or "(root)"
        msg = err["msg"].removeprefix("Value error, ")
        lines.append(f"  - {loc}: {msg}")
    return "\n".join(lines)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()


@lru_cache(maxsize=1)
def get_trading_config() -> LoadedTradingConfig:
    return load_trading_config(get_settings().trading_config_path)
