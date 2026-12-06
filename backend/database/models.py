"""ORM models.

Phase 1: market data, ingestion audit, users, audit log. Phase 2: strategy runs, signals.
Phase 3: backtests. Phase 4: risk controls, risk decisions, account snapshots.

Every table that stores external information records *where* it came from
(``provider``) and *when it became available* (``available_at``) so that historical
reads can be made point-in-time and free of look-ahead.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.database.base import Base, BigIntPK, JSONType, Price, UTCDateTime


class Instrument(Base):
    __tablename__ = "instruments"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    name: Mapped[str | None] = mapped_column(String(256))
    exchange: Mapped[str | None] = mapped_column(String(32))
    asset_class: Mapped[str] = mapped_column(String(32), default="us_equity")
    instrument_type: Mapped[str | None] = mapped_column(String(32))  # CS, ETF, ADRC ...
    sector: Mapped[str | None] = mapped_column(String(128))
    industry: Mapped[str | None] = mapped_column(String(128))
    currency: Mapped[str] = mapped_column(String(8), default="USD")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    listed_date: Mapped[date | None] = mapped_column(Date)
    delisted_date: Mapped[date | None] = mapped_column(Date)  # kept: avoids survivorship bias
    source: Mapped[str] = mapped_column(String(32), default="auto")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class UniverseMembership(Base):
    """Point-in-time universe membership: a symbol belongs to a universe for a date range."""

    __tablename__ = "universe_memberships"
    __table_args__ = (
        UniqueConstraint("universe", "instrument_id", "start_date"),
        CheckConstraint("end_date IS NULL OR end_date >= start_date", name="valid_range"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    universe: Mapped[str] = mapped_column(String(64), index=True)
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id", ondelete="CASCADE"))
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    source: Mapped[str] = mapped_column(String(32))

    instrument: Mapped[Instrument] = relationship()


class PriceBar(Base):
    __tablename__ = "price_bars"
    __table_args__ = (
        CheckConstraint("high >= low", name="high_gte_low"),
        CheckConstraint("open > 0 AND high > 0 AND low > 0 AND close > 0", name="positive_prices"),
        CheckConstraint("volume >= 0", name="non_negative_volume"),
        Index("ix_price_bars_available_at", "instrument_id", "timeframe", "available_at"),
    )

    instrument_id: Mapped[int] = mapped_column(
        ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    timeframe: Mapped[str] = mapped_column(String(8), primary_key=True)
    adjustment: Mapped[str] = mapped_column(String(8), primary_key=True)
    ts: Mapped[datetime] = mapped_column(UTCDateTime(), primary_key=True)
    open: Mapped[float] = mapped_column(Price)
    high: Mapped[float] = mapped_column(Price)
    low: Mapped[float] = mapped_column(Price)
    close: Mapped[float] = mapped_column(Price)
    volume: Mapped[float] = mapped_column(Float)
    vwap: Mapped[float | None] = mapped_column(Price)
    trade_count: Mapped[int | None] = mapped_column(Integer)
    provider: Mapped[str] = mapped_column(String(32))
    feed_type: Mapped[str] = mapped_column(String(16))
    available_at: Mapped[datetime] = mapped_column(UTCDateTime())
    ingested_at: Mapped[datetime] = mapped_column(UTCDateTime())


class NewsArticle(Base):
    __tablename__ = "news_articles"
    __table_args__ = (UniqueConstraint("provider", "provider_id"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32))
    provider_id: Mapped[str] = mapped_column(String(256))
    headline: Mapped[str] = mapped_column(Text)
    summary: Mapped[str | None] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(String(128))
    author: Mapped[str | None] = mapped_column(String(256))
    symbols: Mapped[list[str]] = mapped_column(JSONType, default=list)
    published_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    available_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    provider_sentiment: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    ingested_at: Mapped[datetime] = mapped_column(UTCDateTime())

    symbol_links: Mapped[list[NewsArticleSymbol]] = relationship(
        back_populates="article", cascade="all, delete-orphan"
    )


class NewsArticleSymbol(Base):
    __tablename__ = "news_article_symbols"

    article_id: Mapped[int] = mapped_column(
        ForeignKey("news_articles.id", ondelete="CASCADE"), primary_key=True
    )
    symbol: Mapped[str] = mapped_column(String(16), primary_key=True, index=True)

    article: Mapped[NewsArticle] = relationship(back_populates="symbol_links")


class EarningsEvent(Base):
    __tablename__ = "earnings_events"
    __table_args__ = (UniqueConstraint("instrument_id", "provider", "report_date"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    instrument_id: Mapped[int] = mapped_column(
        ForeignKey("instruments.id", ondelete="CASCADE"), index=True
    )
    provider: Mapped[str] = mapped_column(String(32))
    report_date: Mapped[date] = mapped_column(Date, index=True)
    time_of_day: Mapped[str] = mapped_column(String(8), default="unknown")
    fiscal_year: Mapped[int | None] = mapped_column(Integer)
    fiscal_quarter: Mapped[int | None] = mapped_column(Integer)
    fiscal_period_end: Mapped[date | None] = mapped_column(Date)
    eps_estimate: Mapped[float | None] = mapped_column(Float)
    eps_actual: Mapped[float | None] = mapped_column(Float)
    revenue_estimate: Mapped[float | None] = mapped_column(Float)
    revenue_actual: Mapped[float | None] = mapped_column(Float)
    ingested_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class FinancialStatement(Base):
    __tablename__ = "financial_statements"
    __table_args__ = (
        UniqueConstraint(
            "instrument_id", "provider", "statement_type", "period_end", "fiscal_period"
        ),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    instrument_id: Mapped[int] = mapped_column(
        ForeignKey("instruments.id", ondelete="CASCADE"), index=True
    )
    provider: Mapped[str] = mapped_column(String(32))
    statement_type: Mapped[str] = mapped_column(String(32))
    fiscal_period: Mapped[str] = mapped_column(String(8))  # Q1..Q4, FY, TTM
    fiscal_year: Mapped[int | None] = mapped_column(Integer)
    period_start: Mapped[date | None] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    filed_date: Mapped[date | None] = mapped_column(Date)
    available_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    available_at_estimated: Mapped[bool] = mapped_column(Boolean)
    currency: Mapped[str | None] = mapped_column(String(8))
    line_items: Mapped[dict[str, Any]] = mapped_column(JSONType)
    ingested_at: Mapped[datetime] = mapped_column(UTCDateTime())


class EconomicObservation(Base):
    __tablename__ = "economic_observations"
    __table_args__ = (UniqueConstraint("series_id", "observation_date", "provider"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    series_id: Mapped[str] = mapped_column(String(64), index=True)
    observation_date: Mapped[date] = mapped_column(Date)
    value: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str | None] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(32))
    available_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    available_at_estimated: Mapped[bool] = mapped_column(Boolean)
    ingested_at: Mapped[datetime] = mapped_column(UTCDateTime())


class IngestionRun(Base):
    __tablename__ = "ingestion_runs"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    dataset: Mapped[str] = mapped_column(String(32), index=True)
    provider: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), index=True)
    parameters: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    rows_received: Mapped[int] = mapped_column(Integer, default=0)
    rows_inserted: Mapped[int] = mapped_column(Integer, default=0)
    rows_rejected: Mapped[int] = mapped_column(Integer, default=0)
    rows_warned: Mapped[int] = mapped_column(Integer, default=0)
    issues: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    error: Mapped[str | None] = mapped_column(Text)
    triggered_by: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    email: Mapped[str | None] = mapped_column(String(256))
    password_hash: Mapped[str] = mapped_column(String(256))
    role: Mapped[str] = mapped_column(String(16))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    failed_login_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    last_login_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class AuditEvent(Base):
    """Append-only audit trail. Rows are never updated or deleted by the application."""

    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_events_action_ts", "action", "ts"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))
    entity_type: Mapped[str | None] = mapped_column(String(64))
    entity_id: Mapped[str | None] = mapped_column(String(128))
    details: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)


class StrategyRun(Base):
    """One signal-generation run: the decision time, the exact strategy versions and
    parameters used, the trading-config hash, and what came out of it."""

    __tablename__ = "strategy_runs"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    as_of: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    timeframe: Mapped[str] = mapped_column(String(8))
    adjustment: Mapped[str] = mapped_column(String(8))
    status: Mapped[str] = mapped_column(String(16), index=True)
    strategies: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    symbols: Mapped[list[str]] = mapped_column(JSONType, default=list)
    benchmark: Mapped[str | None] = mapped_column(String(16))
    config_sha256: Mapped[str] = mapped_column(String(64))
    signals_total: Mapped[int] = mapped_column(Integer, default=0)
    signals_inserted: Mapped[int] = mapped_column(Integer, default=0)
    actionable: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    error: Mapped[str | None] = mapped_column(Text)
    triggered_by: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class SignalRecord(Base):
    """A strategy's proposal for one instrument at one decision time.

    The CHECK constraints repeat the rules enforced in code (stop on the correct
    side of entry, no prices on HOLD, no bar from after the decision time) so that
    no write path can store an invalid signal.
    """

    __tablename__ = "signals"
    __table_args__ = (
        UniqueConstraint(
            "instrument_id",
            "strategy",
            "params_hash",
            "timeframe",
            "as_of",
            name="uq_signals_identity",
        ),
        CheckConstraint("action IN ('buy', 'sell', 'hold')", name="valid_action"),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="confidence_range"),
        CheckConstraint("bar_ts <= as_of", name="no_future_bar"),
        CheckConstraint(
            "action = 'hold' OR (entry_price IS NOT NULL AND stop_price IS NOT NULL "
            "AND target_price IS NOT NULL)",
            name="levels_required",
        ),
        CheckConstraint(
            "action <> 'hold' OR (entry_price IS NULL AND stop_price IS NULL "
            "AND target_price IS NULL)",
            name="hold_has_no_levels",
        ),
        CheckConstraint(
            "action <> 'buy' OR (stop_price < entry_price AND entry_price < target_price)",
            name="buy_levels",
        ),
        CheckConstraint(
            "action <> 'sell' OR (target_price < entry_price AND entry_price < stop_price)",
            name="sell_levels",
        ),
        Index("ix_signals_instrument_as_of", "instrument_id", "as_of"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("strategy_runs.id"), index=True)
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"))
    strategy: Mapped[str] = mapped_column(String(64), index=True)
    strategy_version: Mapped[str] = mapped_column(String(16))
    params_hash: Mapped[str] = mapped_column(String(64))
    timeframe: Mapped[str] = mapped_column(String(8))
    as_of: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    bar_ts: Mapped[datetime] = mapped_column(UTCDateTime())
    action: Mapped[str] = mapped_column(String(8), index=True)
    confidence: Mapped[float] = mapped_column(Float)
    confidence_kind: Mapped[str] = mapped_column(String(16))
    entry_price: Mapped[float | None] = mapped_column(Price)
    stop_price: Mapped[float | None] = mapped_column(Price)
    target_price: Mapped[float | None] = mapped_column(Price)
    risk_reward: Mapped[float | None] = mapped_column(Float)
    suggested_position_pct: Mapped[float | None] = mapped_column(Float)
    indicators: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    reason: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())

    instrument: Mapped[Instrument] = relationship()


class Backtest(Base):
    """One backtest or walk-forward evaluation, with everything needed to read its
    figures honestly: the data range and provenance, costs, assumptions and the
    exact strategy parameters. Results are only ever computed from stored bars."""

    __tablename__ = "backtests"
    __table_args__ = (
        CheckConstraint("kind IN ('single', 'walk_forward')", name="valid_kind"),
        CheckConstraint("status IN ('running', 'succeeded', 'failed')", name="valid_status"),
        CheckConstraint(
            "verdict IS NULL OR verdict IN ('rejected', 'not_rejected')", name="valid_verdict"
        ),
        CheckConstraint("end_date >= start_date", name="date_order"),
        CheckConstraint("initial_capital > 0", name="positive_capital"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    group_id: Mapped[str | None] = mapped_column(String(32), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), index=True)
    strategy: Mapped[str] = mapped_column(String(64), index=True)
    strategy_version: Mapped[str] = mapped_column(String(16))
    params: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    params_hash: Mapped[str] = mapped_column(String(64))
    param_grid: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    symbols: Mapped[list[str]] = mapped_column(JSONType, default=list)
    benchmark: Mapped[str | None] = mapped_column(String(16))
    timeframe: Mapped[str] = mapped_column(String(8))
    adjustment: Mapped[str] = mapped_column(String(8))
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    initial_capital: Mapped[float] = mapped_column(Float)
    costs: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    settings: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    assumptions: Mapped[list[str]] = mapped_column(JSONType, default=list)
    data: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    metrics: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    benchmarks: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    windows: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONType)
    verdict: Mapped[str | None] = mapped_column(String(16))
    verdict_reasons: Mapped[list[str]] = mapped_column(JSONType, default=list)
    trials: Mapped[int | None] = mapped_column(Integer)
    equity_curve: Mapped[list[list[Any]] | None] = mapped_column(JSONType)
    signal_stats: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    order_stats: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    warnings: Mapped[list[str]] = mapped_column(JSONType, default=list)
    # Risk halts and resets during the simulation (Phase 4).
    risk_events: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONType, default=list, server_default="[]"
    )
    config_sha256: Mapped[str] = mapped_column(String(64))
    triggered_by: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    error: Mapped[str | None] = mapped_column(Text)


class BacktestTrade(Base):
    """A simulated round trip (out-of-sample trades only, for walk-forward runs)."""

    __tablename__ = "backtest_trades"
    __table_args__ = (
        CheckConstraint("qty > 0", name="positive_qty"),
        CheckConstraint("entry_price > 0 AND exit_price > 0", name="positive_prices"),
        CheckConstraint("exit_session >= entry_session", name="exit_after_entry"),
        CheckConstraint("stop_price < target_price", name="long_levels"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    backtest_id: Mapped[int] = mapped_column(
        ForeignKey("backtests.id", ondelete="CASCADE"), index=True
    )
    window: Mapped[int | None] = mapped_column(Integer)
    symbol: Mapped[str] = mapped_column(String(16))
    side: Mapped[str] = mapped_column(String(8), default="long")
    qty: Mapped[int] = mapped_column(Integer)
    entry_decision_at: Mapped[datetime] = mapped_column(UTCDateTime())
    entry_session: Mapped[date] = mapped_column(Date)
    entry_price: Mapped[float] = mapped_column(Float)
    stop_price: Mapped[float] = mapped_column(Float)
    target_price: Mapped[float] = mapped_column(Float)
    exit_session: Mapped[date] = mapped_column(Date)
    exit_price: Mapped[float] = mapped_column(Float)
    exit_reason: Mapped[str] = mapped_column(String(32))
    gross_pnl: Mapped[float] = mapped_column(Float)
    commission: Mapped[float] = mapped_column(Float)
    slippage_cost: Mapped[float] = mapped_column(Float)
    net_pnl: Mapped[float] = mapped_column(Float)
    return_pct: Mapped[float] = mapped_column(Float)
    bars_held: Mapped[int] = mapped_column(Integer)
    confidence: Mapped[float] = mapped_column(Float)
    entry_reason: Mapped[str] = mapped_column(Text)


class RiskState(Base):
    """The persistent trading controls: one row (id = 1).

    The kill switch is set and cleared only by people. A halt is set automatically
    when an account snapshot reaches the daily-loss or drawdown limit and is
    cleared only by an administrator. ``peak_equity`` is the drawdown high-water
    mark; ``daily_reference_*`` is the daily-loss reference an administrator's
    reset sets for the session it happens in.
    """

    __tablename__ = "risk_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint(
            "halt_reason IS NULL OR halt_reason IN ('daily_loss', 'drawdown')",
            name="valid_halt_reason",
        ),
        CheckConstraint(
            "(halted AND halt_reason IS NOT NULL AND halted_at IS NOT NULL) "
            "OR (NOT halted AND halt_reason IS NULL)",
            name="halt_has_reason",
        ),
        CheckConstraint(
            "NOT kill_switch OR (kill_switch_reason IS NOT NULL AND kill_switch_at IS NOT NULL)",
            name="kill_switch_has_reason",
        ),
        CheckConstraint("peak_equity IS NULL OR peak_equity > 0", name="positive_peak"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    kill_switch: Mapped[bool] = mapped_column(Boolean, default=False)
    kill_switch_reason: Mapped[str | None] = mapped_column(Text)
    kill_switch_by: Mapped[str | None] = mapped_column(String(64))
    kill_switch_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    halted: Mapped[bool] = mapped_column(Boolean, default=False)
    halt_reason: Mapped[str | None] = mapped_column(String(16))
    halted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    halt_details: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    peak_equity: Mapped[float | None] = mapped_column(Float)
    daily_reference_session: Mapped[date | None] = mapped_column(Date)
    daily_reference_equity: Mapped[float | None] = mapped_column(Float)
    last_reset_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_reset_by: Mapped[str | None] = mapped_column(String(64))
    last_reset_reason: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class AccountSnapshot(Base):
    """Account equity at a point in time (Phase 6: from the broker after each
    reconciliation). Every snapshot is checked against the loss limits; the
    references it was measured against are stored with it."""

    __tablename__ = "account_snapshots"
    __table_args__ = (
        CheckConstraint("mode IN ('paper', 'live')", name="valid_mode"),
        CheckConstraint("buying_power >= 0", name="non_negative_buying_power"),
        CheckConstraint("gross_exposure >= 0", name="non_negative_exposure"),
        CheckConstraint("positions >= 0", name="non_negative_positions"),
        CheckConstraint(
            "halt_triggered IS NULL OR halt_triggered IN ('daily_loss', 'drawdown')",
            name="valid_halt_triggered",
        ),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    session_date: Mapped[date] = mapped_column(Date, index=True)
    mode: Mapped[str] = mapped_column(String(8))
    source: Mapped[str] = mapped_column(String(32))
    equity: Mapped[float] = mapped_column(Float)
    cash: Mapped[float] = mapped_column(Float)
    buying_power: Mapped[float] = mapped_column(Float)
    gross_exposure: Mapped[float] = mapped_column(Float, default=0.0)
    positions: Mapped[int] = mapped_column(Integer, default=0)
    daily_reference_equity: Mapped[float | None] = mapped_column(Float)
    peak_equity: Mapped[float | None] = mapped_column(Float)
    halt_triggered: Mapped[str | None] = mapped_column(String(16))
    recorded_by: Mapped[str] = mapped_column(String(64))
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime())


class RiskDecisionRecord(Base):
    """One risk-engine evaluation with every check's result and the inputs it saw.

    ``mode`` is ``dry_run`` for evaluations a person requests (no order follows),
    and ``paper`` / ``live`` for decisions on real order proposals (Phase 6). An
    idempotency key is decided at most once per mode.
    """

    __tablename__ = "risk_decisions"
    __table_args__ = (
        UniqueConstraint("mode", "idempotency_key"),
        CheckConstraint("mode IN ('dry_run', 'paper', 'live')", name="valid_mode"),
        CheckConstraint("side IN ('buy', 'sell')", name="valid_side"),
        CheckConstraint("intent IN ('open', 'close')", name="valid_intent"),
        CheckConstraint(
            "(approved AND approved_qty > 0) OR (NOT approved AND approved_qty = 0)",
            name="qty_matches_approval",
        ),
        CheckConstraint("requested_qty IS NULL OR requested_qty > 0", name="positive_request"),
        CheckConstraint("halt IS NULL OR halt IN ('daily_loss', 'drawdown')", name="valid_halt"),
        Index("ix_risk_decisions_symbol_evaluated", "symbol", "evaluated_at"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    mode: Mapped[str] = mapped_column(String(8), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    symbol: Mapped[str] = mapped_column(String(16))
    side: Mapped[str] = mapped_column(String(8))
    intent: Mapped[str] = mapped_column(String(8))
    strategy: Mapped[str | None] = mapped_column(String(64))
    signal_id: Mapped[int | None] = mapped_column(
        ForeignKey("signals.id", ondelete="SET NULL"), index=True
    )
    reference_price: Mapped[float] = mapped_column(Float)
    stop: Mapped[float | None] = mapped_column(Float)
    target: Mapped[float | None] = mapped_column(Float)
    requested_qty: Mapped[int | None] = mapped_column(Integer)
    market_price: Mapped[float | None] = mapped_column(Float)
    approved: Mapped[bool] = mapped_column(Boolean)
    approved_qty: Mapped[int] = mapped_column(Integer)
    binding_limit: Mapped[str | None] = mapped_column(String(32))
    failed: Mapped[list[str]] = mapped_column(JSONType, default=list)
    checks: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    halt: Mapped[str | None] = mapped_column(String(16))
    portfolio: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    market: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    controls: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    config_sha256: Mapped[str] = mapped_column(String(64))
    decided_at: Mapped[datetime] = mapped_column(UTCDateTime())
    evaluated_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    actor: Mapped[str] = mapped_column(String(64))
