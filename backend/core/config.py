"""Configuration.

Two layers, both validated at load time:

* ``Settings`` — deployment settings and secrets, read from environment variables
  (or a git-ignored ``.env`` file). Secrets are ``SecretStr`` and never logged.
* ``TradingConfig`` — trading rules from ``config/trading.yaml``: universe, provider
  routing, data-quality thresholds, risk limits, schedule, paper-trading graduation.
  Unknown keys are rejected so a typo cannot silently fall back to a default.

Live trading gate (settings part): ``TRADING_MODE=live`` is refused unless
``LIVE_TRADING_ENABLED=true``, ``LIVE_TRADING_CONFIRMATION`` equals
``LIVE_TRADING_CONFIRMATION_PHRASE`` exactly, ``BROKER=alpaca`` and separate live
API keys are set. The rest of the gate (an administrator's authorization, bound to
the trading-config hash and granted only after the paper track-record minimums)
is checked from the database by ``backend.execution.live_gate`` before any live
order. Nothing in the system changes ``TRADING_MODE``.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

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
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from backend.core.enums import (
    Adjustment,
    BrokerName,
    Capability,
    Environment,
    Timeframe,
    TradingMode,
)
from backend.core.errors import ConfigurationError, LiveTradingNotAuthorizedError

LIVE_TRADING_CONFIRMATION_PHRASE = "I UNDERSTAND LIVE TRADING USES REAL MONEY"
SYMBOL_PATTERN = re.compile(r"^[A-Z][A-Z0-9]{0,5}([.\-][A-Z0-9]{1,2})?$")
PROVIDER_NAMES = ("alpaca", "polygon", "finnhub", "alpha_vantage", "csv")
ProviderName = Literal["alpaca", "polygon", "finnhub", "alpha_vantage", "csv"]

ALPACA_PAPER_TRADING_URL = "https://paper-api.alpaca.markets"
ALPACA_LIVE_TRADING_URL = "https://api.alpaca.markets"
ALPACA_LIVE_HOST = "api.alpaca.markets"
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
_EMAIL = re.compile(r"[^@\s,<>]+@[^@\s,<>]+\.[^@\s,<>]+")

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
    # Least-privilege login role for the API and worker (see `trading grant-app-role`).
    app_database_role: str = "trading_app"
    app_database_password: SecretStr | None = None
    redis_url: str | None = "redis://localhost:6379/0"
    trading_config_path: Path = DEFAULT_TRADING_CONFIG

    # Worker liveness endpoint (GET /health) for platforms that probe over HTTP,
    # e.g. Azure Container Apps. Off unless a port is set. The worker is reported
    # unhealthy when its schedule loop makes no progress for the stall limit.
    worker_health_port: int | None = Field(default=None, ge=1, le=65535)
    worker_health_max_stall_seconds: int = Field(default=3600, ge=60, le=86_400)
    heartbeat_url: SecretStr | None = None

    @field_validator("heartbeat_url")
    @classmethod
    def _heartbeat_https(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            parts = urlsplit(value.get_secret_value())
            if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
                raise ValueError("HEARTBEAT_URL must be HTTPS without embedded credentials")
        return value

    # Auth
    jwt_secret: SecretStr | None = None
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    access_token_minutes: int = Field(default=60, ge=5, le=24 * 60)
    cors_origins: list[str] = Field(default_factory=list)
    # Login throttling (in addition to the account lock after 10 failed logins):
    # attempts per client IP, and failed attempts per username, per window.
    login_attempts_per_ip: int = Field(default=20, ge=1, le=10_000)
    login_failures_per_user: int = Field(default=5, ge=1, le=1000)
    login_window_seconds: int = Field(default=900, ge=10, le=86_400)
    api_requests_per_ip: int = Field(default=600, ge=1, le=100_000)
    api_requests_per_user: int = Field(default=300, ge=1, le=100_000)
    api_rate_window_seconds: int = Field(default=60, ge=1, le=3600)

    # Monitoring. /metrics is served only when METRICS_TOKEN is set, and only to
    # requests that send it as a bearer token. SENTRY_DSN turns on error reporting.
    metrics_token: SecretStr | None = None
    sentry_dsn: SecretStr | None = None
    sentry_traces_sample_rate: float = Field(default=0.0, ge=0.0, le=1.0)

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

    # Broker. Paper and live accounts are different hosts with different keys;
    # paper trading never uses the live keys or host, and nothing switches from one
    # to the other. Paper keys default to the market-data keys above when unset.
    broker: BrokerName = BrokerName.NONE
    alpaca_paper_api_key_id: SecretStr | None = None
    alpaca_paper_api_secret_key: SecretStr | None = None
    alpaca_paper_trading_url: str = ALPACA_PAPER_TRADING_URL
    alpaca_live_api_key_id: SecretStr | None = None
    alpaca_live_api_secret_key: SecretStr | None = None
    alpaca_live_trading_url: str = ALPACA_LIVE_TRADING_URL
    # The simulated broker (tests and demonstrations; never live). Without a state
    # file its account is lost when the process exits.
    simulated_broker_state_path: Path | None = None
    simulated_broker_starting_cash: float = Field(default=100_000.0, gt=0, le=1e9)

    polygon_api_key: SecretStr | None = None
    polygon_base_url: str = "https://api.polygon.io"

    finnhub_api_key: SecretStr | None = None
    finnhub_base_url: str = "https://finnhub.io/api/v1"

    alpha_vantage_api_key: SecretStr | None = None
    alpha_vantage_base_url: str = "https://www.alphavantage.co"

    # Claude API key for the paper-only claude_trader strategy. A key saved in
    # Connections (vault entry ``llm.anthropic``) takes precedence over this
    # ANTHROPIC_API_KEY environment variable.
    anthropic_api_key: SecretStr | None = None

    csv_data_dir: Path | None = None

    # SEC EDGAR asks every client to identify itself with a User-Agent naming the
    # operator and a contact address ("Example Corp ops@example.com"). EDGAR needs
    # no API key; ingestion is refused until this is set.
    sec_edgar_user_agent: str | None = None
    sec_edgar_base_url: str = "https://www.sec.gov"
    sec_edgar_data_url: str = "https://data.sec.gov"

    # Signs stored model artifacts (HMAC-SHA256). A model whose signature does not
    # verify is never deserialized. Required in production; in development an
    # ephemeral key is used, so models trained then cannot be loaded after a restart.
    model_signing_key: SecretStr | None = None

    # Encrypts stored secrets (MFA seeds, per-organization broker credentials) with
    # Fernet (AES-128-CBC + HMAC-SHA256). Comma-separated urlsafe-base64 32-byte
    # keys; the first encrypts, all decrypt (rotation). Required in production;
    # in development an ephemeral key is used (stored secrets do not survive a
    # restart). Generate: python -c "from cryptography.fernet import Fernet;
    # print(Fernet.generate_key().decode())"
    credential_encryption_keys: SecretStr | None = None
    # Administrator actions (halt reset, kill-switch release, model promotion,
    # live authorization, user administration) need a session that passed MFA.
    require_admin_mfa: bool = False

    http_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    http_max_retries: int = Field(default=4, ge=0, le=10)

    # E-mail notifications (Phase 7). Disabled unless SMTP_HOST, SMTP_FROM and
    # NOTIFY_EMAIL_TO are set. Recipients and credentials live here, never in
    # the trading config or the source.
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"
    smtp_username: SecretStr | None = None
    smtp_password: SecretStr | None = None
    smtp_from: str | None = None
    smtp_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    # Comma-separated in the environment: NOTIFY_EMAIL_TO=ops@example.com,me@example.com
    notify_email_to: Annotated[list[str], NoDecode] = Field(default_factory=list, max_length=20)

    @field_validator(
        "jwt_secret",
        "live_trading_confirmation",
        "alpaca_api_key_id",
        "alpaca_api_secret_key",
        "alpaca_paper_api_key_id",
        "alpaca_paper_api_secret_key",
        "alpaca_live_api_key_id",
        "alpaca_live_api_secret_key",
        "simulated_broker_state_path",
        "polygon_api_key",
        "finnhub_api_key",
        "alpha_vantage_api_key",
        "anthropic_api_key",
        "csv_data_dir",
        "redis_url",
        "sec_edgar_user_agent",
        "model_signing_key",
        "credential_encryption_keys",
        "smtp_host",
        "smtp_username",
        "smtp_password",
        "smtp_from",
        "metrics_token",
        "sentry_dsn",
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
            if self.broker is not BrokerName.ALPACA:
                raise ValueError(
                    "TRADING_MODE=live requires BROKER=alpaca (the simulated broker is never live)"
                )
            live = self.broker_credentials(live=True)
            if live is None:
                raise ValueError(
                    "TRADING_MODE=live requires ALPACA_LIVE_API_KEY_ID and "
                    "ALPACA_LIVE_API_SECRET_KEY (separate from the paper keys)"
                )
            paper = self.alpaca_paper_api_key_id
            if paper is not None and live[0] == paper.get_secret_value():
                raise ValueError(
                    "TRADING_MODE=live requires live API keys that differ from the paper keys"
                )
        return self

    @field_validator("notify_email_to", mode="before")
    @classmethod
    def _split_recipients(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @model_validator(mode="after")
    def _check_email(self) -> Self:
        for address in [*self.notify_email_to, *([self.smtp_from] if self.smtp_from else [])]:
            if not _EMAIL.fullmatch(address):
                raise ValueError(f"not an e-mail address: {address!r}")
        if self.smtp_host:
            if not self.smtp_from or not self.notify_email_to:
                raise ValueError("SMTP_HOST is set: SMTP_FROM and NOTIFY_EMAIL_TO are required")
            if self.smtp_security == "none" and self.smtp_host.lower() not in _LOCAL_HOSTS:
                raise ValueError(
                    "SMTP_SECURITY=none is allowed only for a local relay (localhost); "
                    "use starttls or ssl"
                )
            if (self.smtp_username is None) != (self.smtp_password is None):
                raise ValueError("set both SMTP_USERNAME and SMTP_PASSWORD, or neither")
        return self

    def email_configured(self) -> bool:
        return bool(self.smtp_host and self.smtp_from and self.notify_email_to)

    @model_validator(mode="after")
    def _check_broker(self) -> Self:
        for name in ("alpaca_paper_trading_url", "alpaca_live_trading_url"):
            parts = urlsplit(getattr(self, name))
            host = (parts.hostname or "").lower()
            if parts.scheme != "https" and not (parts.scheme == "http" and host in _LOCAL_HOSTS):
                raise ValueError(f"{name.upper()} must be an https URL")
            if not host:
                raise ValueError(f"{name.upper()} has no host")
        paper_host = (urlsplit(self.alpaca_paper_trading_url).hostname or "").lower()
        live_host = (urlsplit(self.alpaca_live_trading_url).hostname or "").lower()
        if paper_host in (ALPACA_LIVE_HOST, live_host):
            raise ValueError(
                "ALPACA_PAPER_TRADING_URL points at the live trading host; paper trading "
                "must never reach the live account"
            )
        if (
            self.broker is BrokerName.ALPACA
            and self.trading_mode is TradingMode.PAPER
            and self.broker_credentials(live=False) is None
        ):
            raise ValueError(
                "BROKER=alpaca needs paper keys: ALPACA_PAPER_API_KEY_ID and "
                "ALPACA_PAPER_API_SECRET_KEY (or the market-data keys ALPACA_API_KEY_ID "
                "and ALPACA_API_SECRET_KEY of the paper account)"
            )
        return self

    @model_validator(mode="after")
    def _check_production(self) -> Self:
        if self.environment is Environment.STAGING and self.trading_mode is not TradingMode.PAPER:
            raise ValueError("staging is paper-only: TRADING_MODE must be paper")
        if self.environment in (Environment.STAGING, Environment.PRODUCTION):
            name = self.environment.value
            if self.jwt_secret is None or len(self.jwt_secret.get_secret_value()) < 32:
                raise ValueError(f"JWT_SECRET of at least 32 characters is required in {name}")
            key = self.model_signing_key
            if key is None or len(key.get_secret_value()) < 32:
                raise ValueError(
                    f"MODEL_SIGNING_KEY of at least 32 characters is required in {name}"
                )
            if self.credential_encryption_keys is None:
                raise ValueError(f"CREDENTIAL_ENCRYPTION_KEYS is required in {name}")
            if not self.require_admin_mfa:
                raise ValueError(f"REQUIRE_ADMIN_MFA must be true in {name}")
        return self

    @field_validator("sec_edgar_user_agent")
    @classmethod
    def _edgar_user_agent(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not re.fullmatch(r"[\x20-\x7e]{5,200}", value) or not re.search(
            r"[^@\s]+@[^@\s]+\.[^@\s]+", value
        ):
            raise ValueError(
                "SEC_EDGAR_USER_AGENT must be printable ASCII naming the operator and a "
                "contact e-mail address, e.g. 'Example Corp ops@example.com'"
            )
        return value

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

    def broker_credentials(self, *, live: bool) -> tuple[str, str] | None:
        """(key id, secret) for the paper or the live account. Live keys never fall
        back to anything; paper keys fall back to the market-data keys."""
        if live:
            pair = (self.alpaca_live_api_key_id, self.alpaca_live_api_secret_key)
        else:
            pair = (self.alpaca_paper_api_key_id, self.alpaca_paper_api_secret_key)
            if pair[0] is None and pair[1] is None:
                pair = (self.alpaca_api_key_id, self.alpaca_api_secret_key)
        if pair[0] is None or pair[1] is None:
            return None
        return pair[0].get_secret_value(), pair[1].get_secret_value()

    def effective_jwt_secret(self) -> str:
        if self.jwt_secret is not None:
            return self.jwt_secret.get_secret_value()
        return _ephemeral_jwt_secret()

    def effective_model_signing_key(self) -> tuple[bytes, bool]:
        """The model-artifact signing key and whether it is persistent (configured)."""
        if self.model_signing_key is not None:
            return self.model_signing_key.get_secret_value().encode(), True
        return _ephemeral_model_key(), False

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


@lru_cache(maxsize=1)
def _ephemeral_model_key() -> bytes:
    # Development only: artifacts signed with it cannot be loaded after a restart.
    return secrets.token_bytes(32)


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
    # Sum over open positions and pending entries of (entry - stop) x shares,
    # as a fraction of equity: the loss if every stop filled at its price.
    max_portfolio_risk_pct: float = Field(default=0.02, gt=0, le=0.10)
    # Market value in one sector (unknown sectors count together as one).
    max_sector_exposure_pct: float = Field(default=0.40, gt=0, le=1.0)
    # On a daily-loss/drawdown halt or kill switch: cancel resting entry orders.
    cancel_pending_entries_on_halt: bool = True
    # What happens to open positions on a critical breach. hold_with_stops keeps
    # every position with its protective stop at the broker; flatten_when_safe
    # closes positions only when market data is fresh and the market is open.
    emergency_position_policy: Literal["hold_with_stops", "flatten_when_safe"] = "hold_with_stops"

    @model_validator(mode="after")
    def _consistency(self) -> Self:
        if self.max_portfolio_risk_pct < self.max_risk_per_trade_pct:
            raise ValueError("max_portfolio_risk_pct cannot be below max_risk_per_trade_pct")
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


class PaperValidationConfig(_Strict):
    """The formal paper-trading validation program (docs/PAPER_TRADING_VALIDATION.md).

    Evaluated only on round trips in the broker's paper account (not the
    in-process simulated broker, not backtests). Below the minimum observations
    the verdict is ``insufficient_data`` and testing is extended."""

    min_calendar_days: int = Field(default=90, ge=30)
    target_closed_trades: int = Field(default=100, ge=30)
    # Fewer closed trades than this: no verdict on expectancy at all.
    min_closed_trades_for_verdict: int = Field(default=30, ge=10)
    # Mean P&L per trade after modeled costs must exceed this (dollars).
    min_expectancy_after_costs: float = 0.0
    max_drawdown_pct: float = Field(default=0.08, gt=0, le=0.5)
    min_reconciliation_success_rate: float = Field(default=0.98, gt=0, le=1)
    max_job_failure_rate: float = Field(default=0.05, ge=0, le=1)


class PaperTradingConfig(_Strict):
    """Minimum paper track record before an administrator may authorize live
    trading. Trading days are sessions with a reconciled paper account snapshot;
    closed trades are paper round trips with a known exit price."""

    min_trading_days: int = Field(default=60, ge=20)
    min_closed_trades: int = Field(default=50, ge=30)
    validation: PaperValidationConfig = Field(default_factory=PaperValidationConfig)


class ExecutionConfig(_Strict):
    """How approved orders are placed and checked (paper and live)."""

    # Brackets are good-till-canceled so the protective stop outlives the session.
    entry_time_in_force: Literal["day", "gtc"] = "gtc"
    # Price each decision from a live quote when a quote provider is configured
    # (falls back to the latest stored daily close, recorded as such).
    use_quotes: bool = True
    # An order whose submission had no definite answer and that the broker still
    # does not know after this long is recorded as not submitted.
    unknown_order_grace_seconds: int = Field(default=120, ge=30, le=3600)
    reconcile_interval_minutes: int = Field(default=5, ge=1, le=60)
    # Exits cancel the position's protective legs first and wait this long for the
    # broker to confirm before sending the closing order.
    cancel_confirm_timeout_seconds: float = Field(default=10.0, ge=1, le=120)
    # Accounts under $25,000 may make at most 3 day trades in 5 sessions (FINRA
    # pattern-day-trader rule). With the guard on, no new position is opened while
    # the broker reports 3 or more, because its stop could fill the same day.
    pdt_guard: bool = True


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
    # Phase 9: apply the `exits:` policy (trailing, time, trend, regime, earnings).
    apply_exit_policy: bool = True
    # Apply the `regime:` policy per session. when_available: only when the
    # primary index has stored bars for the period (otherwise a warning says the
    # regime was not applied); always: missing index data means no entries.
    apply_regime_policy: Literal["always", "when_available", "never"] = "when_available"


class StrategyEntry(_Strict):
    """One strategy's switch and parameters. Parameters are validated against the
    strategy's own schema when strategies are built (process start), so a typo or
    an out-of-range value stops the process instead of being ignored."""

    enabled: bool = True
    params: dict[str, Any] = Field(default_factory=dict)


class AIWalkForwardConfig(_Strict):
    """Walk-forward folds for model validation. Training rows whose label window
    reaches into a test block are purged; ``embargo_sessions`` more are dropped
    before each test block (and before the calibration holdout)."""

    n_splits: int = Field(default=5, ge=2, le=20)
    min_train_sessions: int = Field(default=252, ge=60, le=5000)
    test_sessions: int = Field(default=63, ge=10, le=1260)
    embargo_sessions: int = Field(default=5, ge=0, le=60)


class AICalibrationConfig(_Strict):
    """Probability calibration, always fitted on held-out data (the most recent
    ``holdout_fraction`` of each training window, purged). ``auto`` uses isotonic
    regression with at least ``isotonic_min_samples`` holdout rows, else Platt
    scaling. ``none`` leaves scores uncalibrated; they are labelled as such."""

    method: Literal["auto", "isotonic", "platt", "none"] = "auto"
    holdout_fraction: float = Field(default=0.2, ge=0.05, le=0.5)
    isotonic_min_samples: int = Field(default=1000, ge=100, le=1_000_000)
    reliability_bins: int = Field(default=10, ge=5, le=50)


class AIValidationConfig(_Strict):
    """A model must pass every check before it can be approved.

    ``min_skill`` is the pooled out-of-sample improvement over the baseline
    (1 - loss / baseline loss) that must be exceeded; ``min_fold_win_rate`` the
    share of folds in which the model must beat the baseline. A daily direction
    model with an out-of-sample AUC above ``max_plausible_auc`` is treated as
    suspected leakage, not as skill. Models trained on synthetic data are never
    eligible unless ``allow_synthetic_data`` (tests and demos only).
    """

    min_oos_samples: int = Field(default=500, ge=50, le=10_000_000)
    min_skill: float = Field(default=0.0, ge=0, le=0.5)
    min_fold_win_rate: float = Field(default=0.6, ge=0.5, le=1)
    max_plausible_auc: float = Field(default=0.75, gt=0.5, le=1)
    max_calibration_error: float = Field(default=0.05, gt=0, le=0.5)
    allow_synthetic_data: bool = False


class AISentimentConfig(_Strict):
    lookback_hours: int = Field(default=72, ge=1, le=24 * 30)
    half_life_hours: float = Field(default=24.0, gt=0, le=24 * 30)


class SecEdgarConfig(_Strict):
    forms: list[str] = Field(
        default_factory=lambda: ["8-K", "10-Q", "10-K", "6-K", "20-F", "S-4", "SC 13D"],
        min_length=1,
        max_length=50,
    )
    # SEC's fair-access limit is 10 requests per second per client.
    requests_per_second: float = Field(default=5.0, gt=0, le=10)
    # Filing documents fetched and scored for sentiment (text, size-capped).
    document_forms: list[str] = Field(default_factory=lambda: ["8-K"], max_length=50)
    max_document_bytes: int = Field(default=2_000_000, ge=10_000, le=20_000_000)


class HorizonSuiteConfig(_Strict):
    """The 2/5/10-session forecast suite: one model family per (target, horizon).

    A forecast for a horizon is reported only from models in production; a
    missing model is reported as missing, never filled in."""

    horizons: list[int] = Field(default_factory=lambda: [2, 5, 10], min_length=1, max_length=5)
    targets: list[Literal["direction", "forward_return", "volatility", "adverse_move"]] = Field(
        default_factory=lambda: ["direction", "forward_return", "volatility", "adverse_move"],
        min_length=1,
    )
    algorithm: Literal["xgboost", "gbm"] = "xgboost"

    @field_validator("horizons")
    @classmethod
    def _suite_horizons(cls, values: list[int]) -> list[int]:
        if sorted(set(values)) != values:
            raise ValueError("horizons must be distinct and increasing")
        if any(not 2 <= h <= 20 for h in values):
            raise ValueError("suite horizons must be between 2 and 20 sessions")
        return values


class ModelMonitoringConfig(_Strict):
    """Live evaluation of production models against realized outcomes (Section 11).

    Drift findings are reported and notified; nothing here retires, promotes or
    retrains a model, or changes any limit. Model changes need an administrator."""

    min_observations: int = Field(default=50, ge=10)
    window: int = Field(default=250, ge=20)  # most recent resolved predictions
    psi_warn: float = Field(default=0.10, gt=0)
    psi_alert: float = Field(default=0.25, gt=0)
    psi_bins: int = Field(default=10, ge=4, le=50)


class AIConfig(_Strict):
    """Prediction models and text analysis. Model outputs are inputs to strategies
    (features and filters) only; every order still passes the risk engine, and no
    model is used until explicitly promoted. Optional paper promotion has stricter
    evidence gates and is off by default."""

    feature_set: Literal["tech-v1", "tech-sent-v1"] = "tech-v1"
    default_horizons: dict[
        Literal["direction", "volatility", "trend", "momentum", "forward_return", "adverse_move"],
        int,
    ] = Field(
        default_factory=lambda: {
            "direction": 5,
            "volatility": 10,
            "trend": 10,
            "momentum": 20,
            "forward_return": 5,
            "adverse_move": 5,
        }
    )
    horizon_suite: HorizonSuiteConfig = Field(default_factory=lambda: HorizonSuiteConfig())
    weekly_maintenance_enabled: bool = False
    maintenance_lookback_sessions: int = Field(default=756, ge=252, le=1260)
    auto_promote_in_paper: bool = False
    paper_promotion_margin: float = Field(default=0.02, ge=0.01, le=0.5)
    max_training_symbols: int = Field(default=500, ge=1, le=5000)
    seed: int = Field(default=7, ge=0, le=2**31 - 1)
    walk_forward: AIWalkForwardConfig = Field(default_factory=AIWalkForwardConfig)
    calibration: AICalibrationConfig = Field(default_factory=AICalibrationConfig)
    validation: AIValidationConfig = Field(default_factory=AIValidationConfig)
    monitoring: ModelMonitoringConfig = Field(default_factory=ModelMonitoringConfig)
    # A challenger replaces the champion only if its pooled out-of-sample loss on
    # identical folds is lower by more than this fraction of the champion's.
    min_challenger_improvement: float = Field(default=0.0, ge=0, le=0.5)
    sentiment: AISentimentConfig = Field(default_factory=AISentimentConfig)
    sec_edgar: SecEdgarConfig = Field(default_factory=SecEdgarConfig)

    @field_validator("default_horizons")
    @classmethod
    def _horizons(cls, values: dict[str, int]) -> dict[str, int]:
        for target, h in values.items():
            low = 2 if target == "volatility" else 1
            if not low <= h <= 126:
                raise ValueError(f"horizon for {target} must be between {low} and 126 sessions")
        return values


class RegimeRule(_Strict):
    allow_new_entries: bool = True
    exposure_multiplier: float = Field(default=1.0, ge=0, le=1.0)  # only ever reduces
    exit_positions: bool = False


def _default_regime_rules() -> dict[str, RegimeRule]:
    return {
        "strong_bullish": RegimeRule(),
        "moderate_bullish": RegimeRule(),
        "neutral": RegimeRule(exposure_multiplier=0.75),
        "moderate_bearish": RegimeRule(exposure_multiplier=0.5),
        "strong_bearish": RegimeRule(
            allow_new_entries=False, exposure_multiplier=0.0, exit_positions=True
        ),
        "unknown": RegimeRule(allow_new_entries=False, exposure_multiplier=0.0),
    }


REGIME_NAMES = (
    "strong_bullish",
    "moderate_bullish",
    "neutral",
    "moderate_bearish",
    "strong_bearish",
    "unknown",
)


class RegimePolicyConfig(_Strict):
    """Human-set policy per market regime. It can only reduce exposure or block
    entries; it never raises a risk limit."""

    enabled: bool = True
    primary_index: str = "SPY"
    weights: dict[Literal["trend", "momentum", "breadth", "volatility", "sectors"], float] = Field(
        default_factory=lambda: {
            "trend": 0.30,
            "momentum": 0.20,
            "breadth": 0.20,
            "volatility": 0.20,
            "sectors": 0.10,
        }
    )
    rules: dict[str, RegimeRule] = Field(default_factory=_default_regime_rules)

    @field_validator("rules")
    @classmethod
    def _all_regimes(cls, values: dict[str, RegimeRule]) -> dict[str, RegimeRule]:
        unknown = set(values) - set(REGIME_NAMES)
        missing = set(REGIME_NAMES) - set(values)
        if unknown or missing:
            raise ValueError(
                f"regime rules must name exactly {', '.join(REGIME_NAMES)} "
                f"(missing: {sorted(missing)}, unknown: {sorted(unknown)})"
            )
        if values["unknown"].allow_new_entries:
            raise ValueError("new entries cannot be allowed when the regime is unknown")
        return values

    @field_validator("weights")
    @classmethod
    def _weights(cls, values: dict[str, float]) -> dict[str, float]:
        if any(not 0 <= w <= 1 for w in values.values()) or sum(values.values()) <= 0:
            raise ValueError("regime weights must be in [0, 1] and not all zero")
        return values


class ScannerConfig(_Strict):
    """Eligibility screen and opportunity ranking (Phase 9). Screening only:
    every order still passes the risk engine."""

    top_n: int = Field(default=20, ge=1, le=20)
    universe_source: Literal["stored", "provider"] = "stored"
    refresh_market_data: bool = False
    unknown_tradability: Literal["exclude", "allow_flagged"] = "exclude"
    reference_equity: float = Field(default=20_000, ge=1_000, le=10_000_000)
    min_score: float = Field(default=60, ge=0, le=100)
    min_reward_risk: float = Field(default=2, ge=1, le=10)
    slippage_pct: float = Field(default=0.001, ge=0, le=0.05)
    earnings_warning_sessions: int = Field(default=5, ge=0, le=20)
    significant_rank_change: int = Field(default=5, ge=1, le=20)
    abandoned_after_hours: int = Field(default=24, ge=6, le=168)
    weights: dict[str, float] = Field(
        default_factory=lambda: {
            "relative_strength": 20,
            "trend": 15,
            "momentum": 15,
            "volume": 15,
            "setup": 15,
            "risk_reward": 10,
            "regime": 5,
            "liquidity": 5,
        }
    )
    min_price: float = Field(default=5.0, ge=1.0)
    max_price: float | None = Field(default=None, gt=0)
    min_avg_dollar_volume: float = Field(default=10_000_000, ge=0)
    liquidity_lookback_sessions: int = Field(default=20, ge=5, le=252)
    min_history_sessions: int = Field(default=252, ge=50, le=2520)
    max_missing_session_pct: float = Field(default=0.02, ge=0, le=0.5)
    max_spread_pct: float = Field(default=0.005, gt=0, le=0.05)
    # Without a live quote the spread is unknown: exclude, or allow and flag.
    unknown_spread: Literal["exclude", "allow_flagged"] = "allow_flagged"
    min_market_cap: float | None = Field(default=300_000_000, ge=0)
    unknown_market_cap: Literal["exclude", "allow_flagged"] = "allow_flagged"
    min_annual_volatility: float = Field(default=0.10, ge=0, le=5)
    max_annual_volatility: float = Field(default=1.20, gt=0, le=10)
    # Bar-to-bar moves larger than this without a recorded corporate action are
    # treated as unadjusted data and the symbol is excluded.
    max_unexplained_gap_pct: float = Field(default=0.45, gt=0, le=5)
    exclude_earnings_within_sessions: int = Field(default=2, ge=0, le=20)
    allowed_exchanges: list[str] = Field(
        default_factory=lambda: [
            "NYSE",
            "NASDAQ",
            "AMEX",
            "ARCA",
            "BATS",
            "NYSEARCA",
            "XNYS",
            "XNAS",
            "XASE",
            "ARCX",
        ]
    )
    # Instrument types: CS (common stock). ETFs and ADRs are not eligible by default.
    allowed_instrument_types: list[str] = Field(default_factory=lambda: ["CS"])
    # Instruments with unknown type/exchange (e.g. CSV imports): exclude or allow and flag.
    unknown_listing: Literal["exclude", "allow_flagged"] = "exclude"
    max_universe: int = Field(default=20000, ge=1, le=20000)

    @field_validator("weights")
    @classmethod
    def _scoring_weights(cls, value: dict[str, float]) -> dict[str, float]:
        keys = {
            "relative_strength",
            "trend",
            "momentum",
            "volume",
            "setup",
            "risk_reward",
            "regime",
            "liquidity",
        }
        if set(value) != keys or any(not 0 <= v <= 100 for v in value.values()):
            raise ValueError("weights must contain the eight scanner categories with finite points")
        if abs(sum(value.values()) - 100) > 1e-8:
            raise ValueError("scanner weights must sum to 100")
        return value

    @model_validator(mode="after")
    def _ranges(self) -> Self:
        if self.max_price is not None and self.max_price <= self.min_price:
            raise ValueError("max_price must exceed min_price")
        if self.max_annual_volatility <= self.min_annual_volatility:
            raise ValueError("max_annual_volatility must exceed min_annual_volatility")
        return self


class ExitPolicyConfig(_Strict):
    """Position exits shared by backtests and the trading loop (Phase 9)."""

    # Trailing stop: highest close since entry minus this many ATRs; 0 disables.
    trailing_stop_atr: float = Field(default=3.0, ge=0, le=10)
    # The trail starts only once the position has gained this many R (initial risk).
    trailing_activation_r: float = Field(default=1.0, ge=0, le=10)
    min_holding_sessions: int = Field(default=2, ge=1, le=10)
    max_holding_sessions: int = Field(default=10, ge=2, le=60)
    # At the maximum holding period, keep holding if the trend is intact (close
    # above the trend average and above the entry), up to the hard cap.
    extend_if_trend_intact: bool = True
    hard_max_holding_sessions: int = Field(default=20, ge=2, le=120)
    # Exit when a completed close is below this simple moving average; 0 disables.
    trend_invalidation_sma: int = Field(default=20, ge=0, le=200)
    regime_exit: bool = True
    # Before a scheduled earnings release: exit, or hold (stop stays at the broker).
    earnings_policy: Literal["exit_before", "hold"] = "exit_before"
    earnings_buffer_sessions: int = Field(default=1, ge=0, le=10)
    # Evaluate this policy for open positions in the trading loop (completed daily
    # candles; exits are risk-checked CLOSE orders). Backtests use
    # ``backtest.apply_exit_policy``.
    apply_in_trading_loop: bool = True

    @model_validator(mode="after")
    def _holding(self) -> Self:
        if not self.min_holding_sessions <= self.max_holding_sessions:
            raise ValueError("min_holding_sessions cannot exceed max_holding_sessions")
        if self.hard_max_holding_sessions < self.max_holding_sessions:
            raise ValueError("hard_max_holding_sessions cannot be below max_holding_sessions")
        return self


NotificationKindName = Literal[
    "opportunity",
    "order_executed",
    "stop_loss_hit",
    "target_hit",
    "daily_summary",
    "risk_breach",
    "emergency_shutdown",
    "broker_failure",
    "autopilot",
    "provider_failure",
    "reconciliation",
    "job_failure",
    "live_gate",
    "order_rejected",
    "partial_fill",
    "market_data_failure",
    "model_drift",
    "scanner_completed",
    "scanner_rank_change",
    "scanner_failure",
    "scanner_risk_failure",
]


class NotificationsConfig(_Strict):
    """Which events are sent, and how often. Where they go (SMTP server,
    recipients) is a deployment setting, never in this file. Every event is
    also logged and stored, whatever is sent."""

    enabled: bool = True
    # Events below this severity are stored but not sent.
    min_severity: Literal["info", "warning", "critical"] = "info"
    # Kinds not sent at all (stored as skipped).
    disabled_kinds: list[NotificationKindName] = Field(default_factory=list)
    # The same event (same de-duplication key) is sent at most once per window.
    dedup_minutes: int = Field(default=60, ge=0, le=24 * 60)
    # At most this many non-critical messages per hour; critical ones always go.
    max_per_hour: int = Field(default=30, ge=1, le=1000)
    # Missing event routes retain delivery to every configured channel.
    routes: dict[NotificationKindName, list[Literal["email", "webhook"]]] = Field(
        default_factory=dict, max_length=64
    )


class AutopilotConfig(_Strict):
    universe_mode: Literal["static", "scanner", "both"] = "both"
    max_scanner_symbols: int = Field(default=20, ge=1, le=100)
    auto_clear_daily_loss_halt: bool = True
    gap_backfill_attempts: int = Field(default=2, ge=0, le=3)
    gap_lookback_sessions: int = Field(default=60, ge=1, le=252)
    auto_disable_strategy: bool = False
    strategy_min_closed_trades: int = Field(default=20, ge=20, le=10000)
    strategy_max_drawdown_pct: float = Field(default=0.08, gt=0, le=0.08)


class PaperSettingsCeilings(_Strict):
    # Optional reviewed UI ceiling, distinct from the Balanced position default.
    max_open_positions: int | None = Field(default=None, ge=1)


class TradingConfig(_Strict):
    universe: UniverseConfig
    data: DataConfig = Field(default_factory=DataConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    paper_trading: PaperTradingConfig = Field(default_factory=PaperTradingConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    strategies: dict[str, StrategyEntry] = Field(default_factory=dict)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)
    ai: AIConfig = Field(default_factory=AIConfig)
    regime: RegimePolicyConfig = Field(default_factory=RegimePolicyConfig)
    scanner: ScannerConfig = Field(default_factory=ScannerConfig)
    exits: ExitPolicyConfig = Field(default_factory=ExitPolicyConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    autopilot: AutopilotConfig = Field(default_factory=AutopilotConfig)
    paper_settings_ceilings: PaperSettingsCeilings = Field(default_factory=PaperSettingsCeilings)

    @model_validator(mode="after")
    def _paper_settings_ceiling(self) -> Self:
        positions = self.paper_settings_ceilings.max_open_positions
        if positions is not None:
            RiskConfig.model_validate({**self.risk.model_dump(), "max_open_positions": positions})
            if positions < self.risk.max_open_positions:
                raise ValueError("risk.max_open_positions exceeds the installation ceiling.")
        return self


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
