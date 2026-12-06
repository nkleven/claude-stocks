"""API request/response models."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.core.config import normalize_symbol
from backend.core.enums import Adjustment, Role, Timeframe


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 - OAuth2 token type, not a secret
    expires_at: datetime
    role: Role


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    username: str
    email: str | None
    role: Role
    is_active: bool
    created_at: datetime
    last_login_at: datetime | None


class UserCreate(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_.\-]+$")
    password: str = Field(min_length=12, max_length=256)
    role: Role = Role.VIEWER
    email: str | None = Field(default=None, max_length=256)


class SessionOut(BaseModel):
    date: date
    open: datetime
    close: datetime
    early_close: bool


class MarketClockOut(BaseModel):
    timestamp: datetime
    is_open: bool
    session_date: date | None
    next_open: datetime
    next_close: datetime


class CalendarOut(BaseModel):
    sessions: list[SessionOut]
    holidays: dict[date, str]


class InstrumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    symbol: str
    name: str | None
    exchange: str | None
    asset_class: str
    instrument_type: str | None
    sector: str | None
    industry: str | None
    is_active: bool
    listed_date: date | None
    delisted_date: date | None
    source: str


class BarOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    vwap: float | None
    trade_count: int | None
    provider: str
    feed_type: str
    available_at: datetime


class BarsResponse(BaseModel):
    symbol: str
    timeframe: Timeframe
    adjustment: Adjustment
    as_of: datetime | None
    count: int
    bars: list[BarOut]


class IssueOut(BaseModel):
    code: str
    severity: str
    message: str


class QuoteResponse(BaseModel):
    symbol: str
    provider: str
    feed_type: str
    ts: datetime
    received_at: datetime
    age_seconds: float
    bid: float | None
    ask: float | None
    bid_size: float | None
    ask_size: float | None
    last: float | None
    mid: float | None
    spread_pct: float | None
    is_stale: bool
    usable: bool
    from_cache: bool
    issues: list[IssueOut]


class FreshnessOut(BaseModel):
    symbol: str
    timeframe: Timeframe
    is_stale: bool
    reason: str
    latest: datetime | None
    lag: float | None


class _SymbolsMixin(BaseModel):
    symbols: list[str] | None = Field(
        default=None,
        description="Defaults to the configured universe (incl. benchmark, indexes, sectors).",
    )
    provider: str | None = None

    @field_validator("symbols")
    @classmethod
    def _symbols(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        if not values or len(values) > 500:
            raise ValueError("symbols must contain 1-500 tickers")
        return [normalize_symbol(v) for v in values]


class BarIngestRequest(_SymbolsMixin):
    timeframe: Timeframe | None = None
    adjustment: Adjustment | None = None
    start: datetime | None = None
    end: datetime | None = None
    mode: Literal["incremental", "full", "refresh"] = "incremental"


class NewsIngestRequest(_SymbolsMixin):
    start: datetime
    end: datetime | None = None


class EarningsIngestRequest(_SymbolsMixin):
    start: date
    end: date


class FinancialsIngestRequest(_SymbolsMixin):
    pass


class EconomicIngestRequest(BaseModel):
    series: list[str] | None = None
    provider: str | None = None


class JobOut(BaseModel):
    job_id: str
    kind: str | None = None
    status: str
    submitted_by: str | None = None
    submitted_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    run_id: int | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    params: dict[str, Any] | None = None


class IngestionRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    dataset: str
    provider: str
    status: str
    parameters: dict[str, Any]
    rows_received: int
    rows_inserted: int
    rows_rejected: int
    rows_warned: int
    issues: list[dict[str, Any]]
    error: str | None
    triggered_by: str
    started_at: datetime
    finished_at: datetime | None


class AuditEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    ts: datetime
    actor: str
    action: str
    entity_type: str | None
    entity_id: str | None
    details: dict[str, Any]


class NewsOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    provider: str
    provider_id: str
    headline: str
    summary: str | None
    url: str | None
    source: str | None
    symbols: list[str]
    published_at: datetime
    available_at: datetime
    provider_sentiment: dict[str, Any] | None


class EarningsOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    provider: str
    report_date: date
    time_of_day: str
    fiscal_year: int | None
    fiscal_quarter: int | None
    fiscal_period_end: date | None
    eps_estimate: float | None
    eps_actual: float | None
    revenue_estimate: float | None
    revenue_actual: float | None


class EconomicOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    observation_date: date
    value: float | None
    unit: str | None
    provider: str
    available_at: datetime
    available_at_estimated: bool


# -- Phase 2: strategies and signals ------------------------------------------------


class StrategyOut(BaseModel):
    name: str
    version: str
    description: str
    enabled: bool
    params: dict[str, Any]
    params_hash: str
    required_bars: int
    timeframes: list[str]


class SignalGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    session_date: date | None = Field(
        default=None, alias="date", description="Session date: decide at that session's close."
    )
    as_of: datetime | None = Field(
        default=None, description="Exact decision time with UTC offset (default: now)."
    )
    symbols: list[str] | None = Field(default=None, description="Default: the universe.")
    strategies: list[str] | None = Field(default=None, description="Default: all enabled.")

    @field_validator("symbols")
    @classmethod
    def _symbols(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        if not values or len(values) > 500:
            raise ValueError("symbols must contain 1-500 tickers")
        return [normalize_symbol(v) for v in values]


class SignalOut(BaseModel):
    id: int
    run_id: int
    symbol: str
    strategy: str
    strategy_version: str
    params_hash: str
    timeframe: str
    as_of: datetime
    bar_ts: datetime
    action: str
    confidence: float
    confidence_kind: str
    entry: float | None
    stop: float | None
    target: float | None
    risk_reward: float | None
    suggested_position_pct: float | None = Field(
        description="Indicative position value as a fraction of equity at the configured "
        "risk per trade. Final sizing is the risk engine's decision."
    )
    indicators: dict[str, float | None]
    reason: str
    created_at: datetime

    @classmethod
    def from_record(cls, r: Any) -> SignalOut:
        return cls(
            id=r.id,
            run_id=r.run_id,
            symbol=r.instrument.symbol,
            strategy=r.strategy,
            strategy_version=r.strategy_version,
            params_hash=r.params_hash,
            timeframe=r.timeframe,
            as_of=r.as_of,
            bar_ts=r.bar_ts,
            action=r.action,
            confidence=r.confidence,
            confidence_kind=r.confidence_kind,
            entry=r.entry_price,
            stop=r.stop_price,
            target=r.target_price,
            risk_reward=r.risk_reward,
            suggested_position_pct=r.suggested_position_pct,
            indicators=r.indicators,
            reason=r.reason,
            created_at=r.created_at,
        )


class StrategyRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    as_of: datetime
    timeframe: str
    adjustment: str
    status: str
    strategies: list[dict[str, Any]]
    symbols: list[str]
    benchmark: str | None
    config_sha256: str
    signals_total: int
    signals_inserted: int
    actionable: int
    errors: list[dict[str, Any]]
    error: str | None
    triggered_by: str
    started_at: datetime
    finished_at: datetime | None


class IndicatorSnapshotOut(BaseModel):
    symbol: str
    as_of: datetime
    bar_ts: datetime
    bars_used: int
    timeframe: str
    adjustment: str
    benchmark: str | None
    values: dict[str, float | None]
