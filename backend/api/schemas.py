"""API request/response models."""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.core.config import normalize_symbol
from backend.core.enums import Adjustment, OrderIntent, OrderSide, Role, Timeframe


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 - OAuth2 token type, not a secret
    expires_at: datetime
    role: Role
    mfa: bool = False
    # The account signed in with a one-time/default password: every endpoint but
    # /auth/password, /auth/me and /auth/logout-all answers 403 until it is changed.
    password_change_required: bool = False


class BrowserSession(BaseModel):
    username: str
    expires_at: datetime
    role: Role
    mfa: bool = False
    password_change_required: bool = False


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


class MfaSetupOut(BaseModel):
    """Shown once, to the user enrolling. The secret is stored only encrypted."""

    secret: str
    provisioning_uri: str
    # The provisioning URI as a QR code (an SVG data: URI) for authenticator apps to scan.
    qr_code: str


Ceremony = Annotated[str, Field(min_length=16, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")]
MAX_CREDENTIAL_JSON = 16_384


def _bounded_credential(value: dict[str, Any]) -> dict[str, Any]:
    if len(json.dumps(value)) > MAX_CREDENTIAL_JSON:
        raise ValueError("credential is too large")
    return value


class PasskeyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    created_at: datetime
    last_used_at: datetime | None
    backed_up: bool  # synced by a password manager or platform account


class PasskeyOptions(BaseModel):
    """WebAuthn options for the browser, and the id of this one-time ceremony."""

    ceremony: str
    options: dict[str, Any]


class PasskeyRegister(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ceremony: Ceremony
    name: str = Field(default="Passkey", min_length=1, max_length=64)
    credential: dict[str, Any]

    _credential = field_validator("credential")(_bounded_credential)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value or not value.isprintable():
            raise ValueError("name must be printable text")
        return value


class PasskeyAdded(BaseModel):
    passkey: PasskeyOut
    # Shown once, when the passkey is the account's first second factor.
    recovery_codes: list[str] | None = None


class PasskeyLogin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ceremony: Ceremony
    credential: dict[str, Any]

    _credential = field_validator("credential")(_bounded_credential)


class PasskeyRemove(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=1, max_length=256)


class MfaCode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=6, max_length=8, pattern=r"^[0-9 ]+$")


class MfaDisable(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=1, max_length=256)
    code: str = Field(min_length=6, max_length=64)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    username: str
    email: str | None
    role: Role
    is_active: bool
    created_at: datetime
    last_login_at: datetime | None
    mfa_enabled: bool = False
    must_change_password: bool = False
    failed_login_count: int = 0


class MfaEnabledOut(UserOut):
    recovery_codes: list[str]


class RecoveryCodesOut(BaseModel):
    recovery_codes: list[str]


class UserCreate(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_.\-]+$")
    password: str = Field(min_length=12, max_length=256)
    role: Role = Role.VIEWER
    email: str | None = Field(default=None, max_length=256)
    reason: str = Field(default="Administrator invited this user.", min_length=3, max_length=500)
    must_change_password: bool = False

    @field_validator("reason")
    @classmethod
    def nonblank_reason(cls, value: str) -> str:
        if len(value.strip()) < 3:
            raise ValueError("Give a reason of at least 3 characters.")
        return value.strip()


class UserReasonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=3, max_length=500)


class UserRoleChange(UserReasonRequest):
    role: Role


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
    lookback_bars: int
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


# -- Phase 3: backtests --------------------------------------------------------------


class _BacktestSymbols(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbols: list[str] | None = Field(default=None, description="Default: the universe.")

    @field_validator("symbols")
    @classmethod
    def _symbols(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        if not values or len(values) > 500:
            raise ValueError("symbols must contain 1-500 tickers")
        return [normalize_symbol(v) for v in values]


class BacktestRequest(_BacktestSymbols):
    """A single backtest over stored daily bars. Parameter overrides are research
    inputs stored with the result; they never change the trading config."""

    strategy: str
    start: date = Field(description="First session (decisions start at its close).")
    end: date = Field(description="Last session; must be completed.")
    params: dict[str, Any] | None = Field(
        default=None, description="Overrides on top of the configured strategy parameters."
    )
    initial_capital: float | None = Field(default=None, gt=0, le=1e10)


class WalkForwardRequest(BacktestRequest):
    param_grid: dict[str, list[Any]] | None = Field(
        default=None,
        description="Values to try per parameter; combinations are selected on each "
        "training window and evaluated on the following test window.",
    )
    train_sessions: int | None = Field(default=None, ge=60, le=5000)
    test_sessions: int | None = Field(default=None, ge=20, le=2000)


class CompareRequest(_BacktestSymbols):
    start: date
    end: date
    strategies: list[str] | None = Field(default=None, description="Default: all enabled.")
    initial_capital: float | None = Field(default=None, gt=0, le=1e10)


DATA_SUMMARY_KEYS = (
    "timeframe",
    "adjustment",
    "first_session",
    "last_session",
    "sessions",
    "warmup_from",
    "bars",
    "symbols_requested",
    "symbols_without_data",
    "benchmark",
    "providers",
    "synthetic_data",
    "fingerprint_sha256",
    "out_of_sample_start",
    "out_of_sample_end",
)


class _BacktestProvenance(BaseModel):
    """Every response that carries a backtest figure carries these with it."""

    backtest_id: int
    kind: str
    status: str
    strategy: str
    strategy_version: str
    params: dict[str, Any]
    params_hash: str
    start_date: date
    end_date: date
    initial_capital: float
    synthetic_data: bool | None = Field(
        description="True when any bar used came from a synthetic provider: the figures "
        "are then not market results. None until the run has loaded its data."
    )
    data: dict[str, Any] = Field(description="Data range and provenance of the bars used.")
    costs: dict[str, Any] = Field(description="Cost model used (estimates, not measured).")
    assumptions: list[str]

    @classmethod
    def _provenance(cls, r: Any, *, full_data: bool) -> dict[str, Any]:
        data = dict(r.data or {})
        if not full_data:
            data = {k: data[k] for k in DATA_SUMMARY_KEYS if k in data}
            data["symbols_with_data"] = len((r.data or {}).get("symbols_with_data", []))
        return {
            "backtest_id": r.id,
            "kind": r.kind,
            "status": r.status,
            "strategy": r.strategy,
            "strategy_version": r.strategy_version,
            "params": r.params,
            "params_hash": r.params_hash,
            "start_date": r.start_date,
            "end_date": r.end_date,
            "initial_capital": r.initial_capital,
            "synthetic_data": data.get("synthetic_data"),
            "data": data,
            "costs": r.costs,
            "assumptions": r.assumptions,
        }


class BacktestSummaryOut(_BacktestProvenance):
    group_id: str | None
    symbols: int
    metrics: dict[str, Any] | None
    verdict: str | None
    verdict_reasons: list[str]
    trials: int | None
    warnings: list[str]
    error: str | None
    triggered_by: str
    started_at: datetime
    finished_at: datetime | None

    @classmethod
    def from_record(cls, r: Any) -> BacktestSummaryOut:
        return cls(
            **cls._provenance(r, full_data=False),
            group_id=r.group_id,
            symbols=len(r.symbols),
            metrics=r.metrics,
            verdict=r.verdict,
            verdict_reasons=r.verdict_reasons,
            trials=r.trials,
            warnings=r.warnings,
            error=r.error,
            triggered_by=r.triggered_by,
            started_at=r.started_at,
            finished_at=r.finished_at,
        )


class BacktestOut(BacktestSummaryOut):
    symbol_list: list[str]
    benchmark: str | None
    param_grid: dict[str, Any] | None
    settings: dict[str, Any]
    benchmarks: dict[str, Any] | None
    windows: list[dict[str, Any]] | None
    signal_stats: dict[str, Any]
    order_stats: dict[str, Any]
    config_sha256: str
    trade_count: int
    equity_points: int

    @classmethod
    def from_record(cls, r: Any, trade_count: int = 0) -> BacktestOut:
        summary = BacktestSummaryOut.from_record(r).model_dump()
        summary["data"] = cls._provenance(r, full_data=True)["data"]
        return cls(
            **summary,
            symbol_list=r.symbols,
            benchmark=r.benchmark,
            param_grid=r.param_grid,
            settings=r.settings,
            benchmarks=r.benchmarks,
            windows=r.windows,
            signal_stats=r.signal_stats,
            order_stats=r.order_stats,
            config_sha256=r.config_sha256,
            trade_count=trade_count,
            equity_points=len(r.equity_curve or []),
        )


class BacktestTradeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    window: int | None
    symbol: str
    side: str
    qty: int
    entry_decision_at: datetime
    entry_session: date
    entry_price: float
    stop_price: float
    target_price: float
    exit_session: date
    exit_price: float
    exit_reason: str
    gross_pnl: float
    commission: float
    slippage_cost: float
    net_pnl: float
    return_pct: float
    bars_held: int
    confidence: float
    entry_reason: str


class BacktestTradesOut(_BacktestProvenance):
    total: int
    trades: list[BacktestTradeOut]

    @classmethod
    def from_record(cls, r: Any, trades: list[Any], total: int) -> BacktestTradesOut:
        return cls(
            **cls._provenance(r, full_data=False),
            total=total,
            trades=[BacktestTradeOut.model_validate(t) for t in trades],
        )


class EquityPointOut(BaseModel):
    session: date
    equity: float
    cash: float
    gross_exposure: float
    positions: int


class BacktestEquityOut(_BacktestProvenance):
    sample: str = Field(description="full_period, or out_of_sample for walk-forward.")
    points: list[EquityPointOut]

    @classmethod
    def from_record(cls, r: Any) -> BacktestEquityOut:
        return cls(
            **cls._provenance(r, full_data=False),
            sample="out_of_sample" if r.kind == "walk_forward" else "full_period",
            points=[
                EquityPointOut(
                    session=p[0], equity=p[1], cash=p[2], gross_exposure=p[3], positions=p[4]
                )
                for p in (r.equity_curve or [])
            ],
        )


# -- risk controls (Phase 4) -------------------------------------------------------------


class KillSwitchOnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=500)


class ConfirmedReasonRequest(BaseModel):
    """Turning the kill switch off and resetting a halt re-enable trading: both need a
    reason and an explicit confirmation."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=500)
    confirm: Literal[True] = Field(
        description="must be true: acknowledges that this allows trading again"
    )


class HoldingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(max_length=16)
    qty: int = Field(description="shares; negative for a short position")
    avg_price: float = Field(gt=0)
    market_price: float | None = Field(default=None, gt=0)


class PendingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(max_length=16)
    side: OrderSide
    intent: OrderIntent
    qty: int = Field(gt=0)
    price: float = Field(gt=0)
    idempotency_key: str = Field(min_length=1, max_length=128)


class PortfolioIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    equity: float
    cash: float
    buying_power: float | None = Field(default=None, ge=0)
    start_of_day_equity: float | None = None
    peak_equity: float | None = None
    holdings: list[HoldingIn] = Field(default_factory=list, max_length=200)
    pending: list[PendingIn] = Field(default_factory=list, max_length=200)
    orders_today: int = Field(default=0, ge=0)
    used_keys: list[str] = Field(default_factory=list, max_length=1000)


class ProposalIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(max_length=16)
    side: OrderSide
    intent: OrderIntent
    stop: float | None = Field(default=None, gt=0)
    target: float | None = Field(default=None, gt=0)
    requested_qty: int | None = Field(default=None, gt=0)
    reference_price: float | None = Field(default=None, gt=0)
    strategy: str | None = Field(default=None, max_length=64)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class RiskEvaluateRequest(BaseModel):
    """A dry run: the order is evaluated and stored, never placed."""

    model_config = ConfigDict(extra="forbid")

    proposal: ProposalIn
    portfolio: PortfolioIn


class RiskCheckOut(BaseModel):
    name: str
    passed: bool
    message: str
    observed: dict[str, Any]
    limit: dict[str, Any]
    max_qty: int | None


class RiskDecisionSummaryOut(BaseModel):
    id: int
    mode: str
    idempotency_key: str
    symbol: str
    side: OrderSide
    intent: OrderIntent
    strategy: str | None
    signal_id: int | None
    reference_price: float
    stop: float | None
    target: float | None
    requested_qty: int | None
    market_price: float | None
    approved: bool
    approved_qty: int
    binding_limit: str | None
    failed: list[str]
    halt: str | None
    config_sha256: str
    decided_at: datetime
    evaluated_at: datetime
    actor: str


class RiskDecisionOut(RiskDecisionSummaryOut):
    checks: list[RiskCheckOut]
    portfolio: dict[str, Any]
    market: dict[str, Any]
    controls: dict[str, Any]


class RiskAccountOut(BaseModel):
    ts: datetime
    session_date: date
    source: str
    equity: float
    cash: float
    buying_power: float
    gross_exposure: float
    positions: int
    daily_reference_equity: float | None
    peak_equity: float | None
    daily_loss_pct: float | None
    drawdown_pct: float | None


class RiskStatusOut(BaseModel):
    kill_switch: bool
    kill_switch_reason: str | None
    kill_switch_by: str | None
    kill_switch_at: datetime | None
    halted: bool
    halt_reason: str | None
    halted_at: datetime | None
    halt_details: dict[str, Any]
    peak_equity: float | None
    daily_reference_session: date | None
    daily_reference_equity: float | None
    last_reset_at: datetime | None
    last_reset_by: str | None
    last_reset_reason: str | None
    trading_allowed: bool
    exits_allowed: bool
    account_mode: str
    account: RiskAccountOut | None
    limits: dict[str, Any]
    config_sha256: str
    changed: bool | None = None


# -- Phase 5: models, sentiment, events, filings ------------------------------------------


class TrainModelRequest(BaseModel):
    """Train a model and store it as a candidate. Nothing is used until an
    administrator approves and promotes it."""

    model_config = ConfigDict(extra="forbid")

    target: Literal["direction", "volatility", "trend", "momentum"]
    algorithm: Literal["baseline", "logistic", "ridge", "gbm"]
    start: date
    end: date
    horizon: int | None = Field(default=None, ge=1, le=126)
    symbols: list[str] | None = Field(default=None, description="Defaults to the universe.")
    params: dict[str, Any] | None = None
    calibration: Literal["auto", "isotonic", "platt", "none"] | None = None
    feature_set: Literal["tech-v1", "tech-sent-v1"] | None = None

    @field_validator("symbols")
    @classmethod
    def _symbols(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        if not values or len(values) > 5000:
            raise ValueError("symbols must contain 1-5000 tickers")
        return [normalize_symbol(v) for v in values]


class ModelSummaryOut(BaseModel):
    id: int
    name: str
    version: int
    target: str
    kind: str
    horizon: int
    algorithm: str
    feature_set: str
    status: Literal["candidate", "approved", "production", "retired"]
    calibrated: bool
    calibration_method: str | None
    output: str
    validation_passed: bool
    primary_metric: str | None
    skill: float | None
    synthetic_data: bool
    trained_as_of: datetime
    created_by: str
    created_at: datetime
    approved_by: str | None
    promoted_by: str | None
    promoted_at: datetime | None
    replaces_id: int | None = None
    retired_at: datetime | None


class ModelEventOut(BaseModel):
    action: str
    from_status: str | None
    to_status: str
    actor: str
    reason: str | None
    details: dict[str, Any]
    ts: datetime


class ComparisonOut(BaseModel):
    id: int
    name: str
    challenger_id: int
    champion_id: int | None
    primary_metric: str
    challenger_loss: float
    champion_loss: float | None
    baseline_loss: float
    improvement: float | None
    challenger_better: bool
    rows: int
    folds: int
    data: dict[str, Any]
    details: dict[str, Any]
    created_by: str
    created_at: datetime


class ModelOut(ModelSummaryOut):
    spec: dict[str, Any]
    data: dict[str, Any]
    evaluation: dict[str, Any]
    validation: dict[str, Any]
    final_fit: dict[str, Any]
    explain: dict[str, Any]
    library_versions: dict[str, Any]
    artifact_sha256: str
    approved_at: datetime | None
    approval_reason: str | None
    retired_by: str | None
    retired_reason: str | None
    replaces_id: int | None
    warnings: list[str]
    events: list[ModelEventOut]
    comparisons: list[ComparisonOut] = Field(default_factory=list)


class PredictionOut(BaseModel):
    symbol: str
    as_of: datetime
    bar_ts: datetime
    model: dict[str, Any]
    target: str
    horizon: int
    meaning: str
    output: str
    calibrated: bool | None
    probability: float | None = None
    score: float | None = None
    value: float | None = None
    interval_80: list[float] | None = None
    stale: bool
    features: dict[str, Any]
    explanation: dict[str, Any]
    warnings: list[str]
    disclaimer: str


class SentimentOut(BaseModel):
    symbol: str
    as_of: datetime
    lookback_hours: int
    half_life_hours: float
    news: dict[str, Any]
    articles: list[dict[str, Any]]
    filings: list[dict[str, Any]]
    events: list[dict[str, Any]]
    note: str


class EventOut(BaseModel):
    id: int
    symbol: str
    event_type: str
    direction: int
    source: str
    source_ref: str
    title: str
    occurred_at: datetime
    available_at: datetime
    confidence: float
    detector_version: str
    details: dict[str, Any]


class FilingOut(BaseModel):
    id: int
    symbol: str
    cik: str
    accession_number: str
    form: str
    items: list[str]
    filing_date: date
    report_date: date | None
    accepted_at: datetime
    available_at: datetime
    primary_document: str | None
    document_url: str | None
    description: str | None
    sentiment: dict[str, Any] | None


class ModelDecisionRequest(BaseModel):
    """Approving, promoting, retiring and rolling back a model change what strategies
    may use: each needs a reason and an explicit confirmation."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=500)
    confirm: Literal[True] = Field(
        description="must be true: acknowledges that this changes which model is used"
    )


class PaperModelRollbackRequest(ModelDecisionRequest):
    expected_model_id: int = Field(gt=0)


class DetectEventsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    since: datetime | None = Field(default=None, description="Only sources available after this")


class FilingsIngestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbols: list[str] | None = Field(default=None, description="Defaults to the universe.")
    forms: list[str] | None = Field(default=None, max_length=50)

    @field_validator("symbols")
    @classmethod
    def _symbols(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        if not values or len(values) > 500:
            raise ValueError("symbols must contain 1-500 tickers")
        return [normalize_symbol(v) for v in values]

    @field_validator("forms")
    @classmethod
    def _forms(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        for v in values:
            if not 1 <= len(v) <= 16 or not all(c.isalnum() or c in " -/" for c in v):
                raise ValueError(f"invalid form type {v!r}")
        return values


# -- Phase 6: orders, trades, reconciliation, worker, live gate ------------------------------


class OrderOut(BaseModel):
    id: int
    mode: str
    broker: str
    paper_run_id: int | None = None
    client_order_id: str
    broker_order_id: str | None
    parent_id: int | None
    leg: str
    decision_id: int | None
    signal_id: int | None
    signal_ref: str | None
    watchlist_id: int | None
    scanner_candidate_id: int | None
    trade_id: int | None
    strategy: str | None
    symbol: str
    side: str
    intent: str
    qty: int
    order_type: str
    order_class: str
    time_in_force: str
    stop_price: float | None
    limit_price: float | None
    status: str
    broker_status: str | None
    filled_qty: int
    filled_avg_price: float | None
    error: str | None
    details: dict[str, Any]
    created_at: datetime
    submitted_at: datetime | None
    updated_at: datetime


class OrderDetailOut(OrderOut):
    legs: list[OrderOut]


class TradeOut(BaseModel):
    id: int
    mode: str
    paper_run_id: int | None = None
    symbol: str
    strategy: str | None
    direction: str
    status: str
    entry_order_id: int
    qty: int
    entry_price: float
    entry_at: datetime
    stop_price: float | None
    target_price: float | None
    exit_qty: int
    exit_price: float | None
    exit_at: datetime | None
    exit_reason: str | None
    realized_pnl: float | None
    closed_at: datetime | None
    updated_at: datetime


class TradeDetailOut(TradeOut):
    orders: list[OrderOut]


class ReconciliationSummaryOut(BaseModel):
    id: int
    mode: str
    broker: str
    paper_run_id: int | None = None
    status: str
    equity: float | None
    positions_count: int
    orders_checked: int
    orders_updated: int
    discrepancy_count: int
    halt_triggered: str | None
    error: str | None
    triggered_by: str
    started_at: datetime
    finished_at: datetime | None


class ReconciliationOut(ReconciliationSummaryOut):
    account: dict[str, Any]
    positions: list[dict[str, Any]]
    discrepancies: list[dict[str, Any]]
    snapshot_id: int | None


class ReconcileResultOut(BaseModel):
    reconciliation_id: int
    status: str
    equity: float | None
    positions: int
    orders_checked: int
    orders_updated: int
    trades_opened: int
    trades_closed: int
    discrepancies: list[dict[str, Any]]
    halt_triggered: str | None
    error: str | None


class WorkerRunOut(BaseModel):
    id: int
    mode: str
    config_sha256: str | None = None
    broker: str | None = None
    paper_run_id: int | None = None
    kind: str
    slot: datetime
    status: str
    summary: dict[str, Any]
    error: str | None
    triggered_by: str
    started_at: datetime
    finished_at: datetime | None


class CycleRequest(BaseModel):
    """Run one trading cycle now (the worker does this on its schedule). In paper
    mode orders go to the paper account; in live mode only with every live gate
    passed. Needs an explicit confirmation."""

    model_config = ConfigDict(extra="forbid")

    confirm: Literal[True] = Field(
        description="must be true: acknowledges that this cycle may place orders"
    )


class CycleOut(BaseModel):
    run_id: int
    mode: str
    as_of: datetime
    status: str
    skipped_reason: str | None
    signals_run_id: int | None
    signals: int
    actionable: int
    submitted: int
    rejected: int
    skipped: int
    failed: int
    proposals: list[dict[str, Any]]
    reconciliations: list[int]
    errors: list[str]
    regime: dict[str, Any] | None = None


class BrokerAccountOut(BaseModel):
    broker: str
    paper: bool
    account: dict[str, Any]
    positions: list[dict[str, Any]]
    clock: dict[str, Any]


class TradingStatusOut(BaseModel):
    mode: str
    broker: str
    broker_configured: bool
    broker_paper: bool | None
    open_orders: int
    unsettled_orders: int
    open_trades: int
    latest_reconciliation: ReconciliationSummaryOut | None
    latest_cycle: WorkerRunOut | None
    live_orders_allowed: bool
    trading_allowed: bool
    note: str


class LiveRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=500)


class LiveAuthorizeRequest(BaseModel):
    """Record an administrator's authorization for live trading under the trading
    config in force. It switches nothing on: the operator must also start the
    system with the live settings."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=500)
    confirm: Literal[True] = Field(
        description="must be true: acknowledges that live orders use real money"
    )


class LiveAuthorizationOut(BaseModel):
    id: int
    config_sha256: str
    authorized_by: str
    reason: str
    track_record: dict[str, Any]
    created_at: datetime
    revoked_at: datetime | None
    revoked_by: str | None
    revoke_reason: str | None


class LiveStatusOut(BaseModel):
    settings_gate: dict[str, Any]
    authorization: LiveAuthorizationOut | None
    void_authorizations: list[LiveAuthorizationOut]
    config_sha256: str
    track_record: dict[str, Any]
    live_orders_allowed: bool
    blocking: list[str]


class LiveRevokedOut(BaseModel):
    revoked: list[LiveAuthorizationOut]


# -- Phase 7: notifications ----------------------------------------------------------------


class NotificationOut(BaseModel):
    id: int
    kind: str
    severity: str
    mode: str
    title: str
    body: str
    details: dict[str, Any]
    dedup_key: str | None
    status: str
    channels: list[str]
    reason: str | None
    created_at: datetime
    sent_at: datetime | None


class NotificationStatusOut(BaseModel):
    enabled: bool
    channels: list[str]
    email_configured: bool
    min_severity: str
    disabled_kinds: list[str]
    dedup_minutes: int
    max_per_hour: int
    circuit: str
    channel_circuits: dict[str, str] = Field(default_factory=dict)
    routes: dict[str, list[str]] = Field(default_factory=dict)
