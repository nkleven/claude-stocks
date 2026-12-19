"""ORM models.

Phase 1: market data, ingestion audit, users, audit log. Phase 2: strategy runs, signals.
Phase 3: backtests. Phase 4: risk controls, risk decisions, account snapshots.
Phase 5: model registry, comparisons, article sentiment, SEC filings, detected events.
Phase 6: orders (write-ahead journal), trades, reconciliations, worker runs, daily
reports, live-trading authorizations.

Every table that stores external information records *where* it came from
(``provider``) and *when it became available* (``available_at``) so that historical
reads can be made point-in-time and free of look-ahead.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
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


class MfaRecoveryCode(Base):
    __tablename__ = "mfa_recovery_codes"

    user_id: Mapped[int] = mapped_column(BigIntPK, ForeignKey("users.id"), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class Passkey(Base):
    """A WebAuthn credential (passkey). Only the public key is stored: it is not a
    secret, so it is kept in clear. ``rp_id`` is the host name it was made for."""

    __tablename__ = "passkeys"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigIntPK, ForeignKey("users.id"), index=True)
    credential_id: Mapped[str] = mapped_column(String(1400), unique=True)  # base64url
    public_key: Mapped[bytes] = mapped_column(LargeBinary)
    sign_count: Mapped[int] = mapped_column(BigInteger, default=0)
    transports: Mapped[str | None] = mapped_column(String(256))  # comma-separated
    rp_id: Mapped[str] = mapped_column(String(253))
    name: Mapped[str] = mapped_column(String(64))
    backed_up: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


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
    # TOTP MFA: the seed is stored encrypted by the credential vault, never in
    # clear; the last accepted time step blocks code reuse.
    mfa_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    mfa_secret_enc: Mapped[str | None] = mapped_column(Text)
    mfa_last_step: Mapped[int | None] = mapped_column(BigInteger)
    # Random WebAuthn user handle (base64url), made with the first passkey. Not the
    # username, so authenticators never learn it from the handle.
    webauthn_user_id: Mapped[str | None] = mapped_column(String(64))
    # Incremented to revoke every token issued before (logout everywhere, password
    # change, MFA reset).
    token_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Set on the bootstrap admin (documented default password) and cleared when the
    # user picks their own: until then the account can only change its password.
    must_change_password: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )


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
    paper_run_id: Mapped[int | None] = mapped_column(ForeignKey("paper_runs.id"), index=True)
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
    paper_run_id: Mapped[int | None] = mapped_column(ForeignKey("paper_runs.id"), index=True)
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


# -- Phase 5: models, text analysis, filings ----------------------------------------------

ML_MODEL_STATUSES = ("candidate", "approved", "production", "retired")


class MLModel(Base):
    """A trained model version in the registry.

    Status moves candidate -> approved -> production -> retired, each step by an
    administrator. The database itself refuses an approved or production model
    that did not pass validation or has no approver, and a second production
    model in the same family (``name``). The artifact is stored with its SHA-256
    and an HMAC signature; it is never deserialized unless the signature verifies.
    """

    __tablename__ = "ml_models"
    __table_args__ = (
        UniqueConstraint("name", "version"),
        CheckConstraint(
            "status IN ('candidate', 'approved', 'production', 'retired')", name="valid_status"
        ),
        CheckConstraint("kind IN ('classification', 'regression')", name="valid_kind"),
        CheckConstraint("horizon >= 1", name="positive_horizon"),
        CheckConstraint(
            "status NOT IN ('approved', 'production') "
            "OR (validation_passed AND approved_by IS NOT NULL AND approved_at IS NOT NULL)",
            name="approved_only_if_validated",
        ),
        CheckConstraint(
            "status <> 'production' OR (promoted_by IS NOT NULL AND promoted_at IS NOT NULL)",
            name="production_only_if_promoted",
        ),
        Index(
            "uq_ml_models_one_production",
            "name",
            unique=True,
            postgresql_where=text("status = 'production'"),
            sqlite_where=text("status = 'production'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), index=True)
    version: Mapped[int] = mapped_column(Integer)
    target: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(16))
    horizon: Mapped[int] = mapped_column(Integer)
    algorithm: Mapped[str] = mapped_column(String(32))
    feature_set: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), index=True)
    calibrated: Mapped[bool] = mapped_column(Boolean)
    calibration_method: Mapped[str | None] = mapped_column(String(16))
    spec: Mapped[dict[str, Any]] = mapped_column(JSONType)
    data: Mapped[dict[str, Any]] = mapped_column(JSONType)
    evaluation: Mapped[dict[str, Any]] = mapped_column(JSONType)
    validation: Mapped[dict[str, Any]] = mapped_column(JSONType)
    validation_passed: Mapped[bool] = mapped_column(Boolean)
    final_fit: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    explain: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    library_versions: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    artifact: Mapped[bytes] = mapped_column(LargeBinary)
    artifact_sha256: Mapped[str] = mapped_column(String(64))
    artifact_signature: Mapped[str] = mapped_column(String(64))
    signing_key_persistent: Mapped[bool] = mapped_column(Boolean)
    trained_as_of: Mapped[datetime] = mapped_column(UTCDateTime())
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    approved_by: Mapped[str | None] = mapped_column(String(64))
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    approval_reason: Mapped[str | None] = mapped_column(Text)
    promoted_by: Mapped[str | None] = mapped_column(String(64))
    promoted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    retired_by: Mapped[str | None] = mapped_column(String(64))
    retired_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    retired_reason: Mapped[str | None] = mapped_column(Text)
    # The production model this one replaced when promoted (rollback restores it).
    replaces_id: Mapped[int | None] = mapped_column(ForeignKey("ml_models.id", ondelete="SET NULL"))


class MLModelEvent(Base):
    """Every registry action on a model, with who did it and why."""

    __tablename__ = "ml_model_events"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    model_id: Mapped[int] = mapped_column(
        ForeignKey("ml_models.id", ondelete="CASCADE"), index=True
    )
    action: Mapped[str] = mapped_column(String(32))
    from_status: Mapped[str | None] = mapped_column(String(16))
    to_status: Mapped[str] = mapped_column(String(16))
    actor: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    ts: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)


class MLModelComparison(Base):
    """Champion/challenger comparison: both specifications evaluated on identical
    rows and walk-forward folds. A promotion needs a comparison against the
    current champion that the challenger won."""

    __tablename__ = "ml_model_comparisons"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), index=True)
    challenger_id: Mapped[int] = mapped_column(
        ForeignKey("ml_models.id", ondelete="CASCADE"), index=True
    )
    champion_id: Mapped[int | None] = mapped_column(
        ForeignKey("ml_models.id", ondelete="CASCADE"), index=True
    )
    primary_metric: Mapped[str] = mapped_column(String(16))
    challenger_loss: Mapped[float] = mapped_column(Float)
    champion_loss: Mapped[float | None] = mapped_column(Float)
    baseline_loss: Mapped[float] = mapped_column(Float)
    improvement: Mapped[float | None] = mapped_column(Float)
    challenger_better: Mapped[bool] = mapped_column(Boolean)
    rows: Mapped[int] = mapped_column(Integer)
    folds: Mapped[int] = mapped_column(Integer)
    data: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    details: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)


class ArticleSentiment(Base):
    """Local NLP score of a news article (one row per method and version)."""

    __tablename__ = "article_sentiments"
    __table_args__ = (
        UniqueConstraint("article_id", "method", "version"),
        CheckConstraint("score >= -1 AND score <= 1", name="score_range"),
        CheckConstraint("label IN ('positive', 'negative', 'neutral')", name="valid_label"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    article_id: Mapped[int] = mapped_column(
        ForeignKey("news_articles.id", ondelete="CASCADE"), index=True
    )
    method: Mapped[str] = mapped_column(String(32))
    version: Mapped[str] = mapped_column(String(16))
    score: Mapped[float] = mapped_column(Float)
    label: Mapped[str] = mapped_column(String(8))
    positive: Mapped[int] = mapped_column(Integer, default=0)
    negative: Mapped[int] = mapped_column(Integer, default=0)
    details: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    computed_at: Mapped[datetime] = mapped_column(UTCDateTime())


class SecFiling(Base):
    """A filing from SEC EDGAR. ``available_at`` is EDGAR's acceptance time read as
    US/Eastern (the conservative reading); filings are point-in-time by it."""

    __tablename__ = "sec_filings"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    instrument_id: Mapped[int] = mapped_column(
        ForeignKey("instruments.id", ondelete="CASCADE"), index=True
    )
    cik: Mapped[str] = mapped_column(String(10), index=True)
    accession_number: Mapped[str] = mapped_column(String(20), unique=True)
    form: Mapped[str] = mapped_column(String(16), index=True)
    filing_date: Mapped[date] = mapped_column(Date)
    report_date: Mapped[date | None] = mapped_column(Date)
    accepted_at: Mapped[datetime] = mapped_column(UTCDateTime())
    available_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    items: Mapped[list[str]] = mapped_column(JSONType, default=list)
    primary_document: Mapped[str | None] = mapped_column(String(256))
    document_url: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    sentiment: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    ingested_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class DetectedEvent(Base):
    """A corporate event found by the rule-based detectors in news, earnings
    records or SEC filings. ``available_at`` is when its source became available."""

    __tablename__ = "detected_events"
    __table_args__ = (
        UniqueConstraint("source", "source_ref", "symbol", "event_type", "detector_version"),
        CheckConstraint("direction IN (-1, 0, 1)", name="valid_direction"),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="confidence_range"),
        CheckConstraint("source IN ('news', 'earnings', 'sec_filing')", name="valid_source"),
        Index("ix_detected_events_symbol_available", "symbol", "available_at"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(16))
    event_type: Mapped[str] = mapped_column(String(32), index=True)
    direction: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(16))
    source_ref: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime())
    available_at: Mapped[datetime] = mapped_column(UTCDateTime())
    confidence: Mapped[float] = mapped_column(Float)
    detector_version: Mapped[str] = mapped_column(String(16))
    details: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


# -- Phase 6: orders, trades, reconciliation, worker, live gate ----------------------------

ORDER_STATUSES = (
    "pending_submit",
    "submitted",
    "partially_filled",
    "filled",
    "canceled",
    "expired",
    "rejected",
    "unknown",
    "not_submitted",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Order(Base):
    """One order, written *before* the broker is called (``pending_submit``) so a
    crash between the call and its acknowledgement leaves a record that
    reconciliation can settle. ``client_order_id`` is unique: the same order can
    never be journaled, and so never sent, twice. Bracket legs are rows with a
    ``parent_id``; their ids come from the broker."""

    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("client_order_id"),
        UniqueConstraint("broker", "broker_order_id"),
        CheckConstraint("mode IN ('paper', 'live')", name="valid_mode"),
        CheckConstraint("side IN ('buy', 'sell')", name="valid_side"),
        CheckConstraint("intent IN ('open', 'close')", name="valid_intent"),
        CheckConstraint("leg IN ('entry', 'stop_loss', 'take_profit', 'exit')", name="valid_leg"),
        CheckConstraint(_in("status", ORDER_STATUSES), name="valid_status"),
        CheckConstraint("qty > 0", name="positive_qty"),
        CheckConstraint("filled_qty >= 0 AND filled_qty <= qty", name="filled_within_qty"),
        CheckConstraint(
            "(parent_id IS NULL) = (leg IN ('entry', 'exit'))", name="legs_have_parents"
        ),
        Index("ix_orders_mode_status", "mode", "status"),
        Index("ix_orders_symbol_created", "symbol", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    mode: Mapped[str] = mapped_column(String(8))
    broker: Mapped[str] = mapped_column(String(16))
    paper_run_id: Mapped[int | None] = mapped_column(ForeignKey("paper_runs.id"), index=True)
    client_order_id: Mapped[str] = mapped_column(String(128))
    broker_order_id: Mapped[str | None] = mapped_column(String(64))
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), index=True)
    leg: Mapped[str] = mapped_column(String(16))
    decision_id: Mapped[int | None] = mapped_column(
        ForeignKey("risk_decisions.id", ondelete="SET NULL"), index=True
    )
    signal_id: Mapped[int | None] = mapped_column(
        ForeignKey("signals.id", ondelete="SET NULL"), index=True
    )
    signal_ref: Mapped[str | None] = mapped_column(String(200), index=True)
    watchlist_id: Mapped[int | None] = mapped_column(
        ForeignKey("session_watchlists.id"), index=True
    )
    scanner_candidate_id: Mapped[int | None] = mapped_column(
        ForeignKey("scanner_candidates.id"), index=True
    )
    # The trade an exit or a leg belongs to (no foreign key: trades reference their
    # entry order, and SQLite cannot add the second half of a cycle later).
    trade_id: Mapped[int | None] = mapped_column(BigIntPK, index=True)
    strategy: Mapped[str | None] = mapped_column(String(64))
    symbol: Mapped[str] = mapped_column(String(16))
    side: Mapped[str] = mapped_column(String(8))
    intent: Mapped[str] = mapped_column(String(8))
    qty: Mapped[int] = mapped_column(Integer)
    order_type: Mapped[str] = mapped_column(String(16))
    order_class: Mapped[str] = mapped_column(String(16))
    time_in_force: Mapped[str] = mapped_column(String(8))
    stop_price: Mapped[float | None] = mapped_column(Float)
    limit_price: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(16))
    broker_status: Mapped[str | None] = mapped_column(String(32))
    filled_qty: Mapped[int] = mapped_column(Integer, default=0)
    filled_avg_price: Mapped[float | None] = mapped_column(Float)
    error: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    submitted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())
    filled_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class Trade(Base):
    """A round trip: opened when an entry fills, closed when exits (a bracket leg
    or a separate exit order) have filled its whole quantity. ``exit_price`` is the
    average exit fill; it is NULL when the position was found closed without a
    fill this system saw (``exit_reason = 'reconciled'``), and such trades carry
    no P&L."""

    __tablename__ = "trades"
    __table_args__ = (
        CheckConstraint("mode IN ('paper', 'live')", name="valid_mode"),
        CheckConstraint("direction IN ('long', 'short')", name="valid_direction"),
        CheckConstraint("status IN ('open', 'closed')", name="valid_status"),
        CheckConstraint("qty > 0 AND exit_qty >= 0", name="valid_qty"),
        CheckConstraint(
            "status = 'open' OR (closed_at IS NOT NULL AND exit_reason IS NOT NULL)",
            name="closed_has_reason",
        ),
        Index("ix_trades_mode_status", "mode", "status"),
        Index("ix_trades_symbol_entry", "symbol", "entry_at"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    mode: Mapped[str] = mapped_column(String(8))
    paper_run_id: Mapped[int | None] = mapped_column(ForeignKey("paper_runs.id"), index=True)
    symbol: Mapped[str] = mapped_column(String(16))
    strategy: Mapped[str | None] = mapped_column(String(64), index=True)
    direction: Mapped[str] = mapped_column(String(8))
    status: Mapped[str] = mapped_column(String(8))
    entry_order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), unique=True)
    qty: Mapped[int] = mapped_column(Integer)
    entry_price: Mapped[float] = mapped_column(Float)
    entry_at: Mapped[datetime] = mapped_column(UTCDateTime())
    stop_price: Mapped[float | None] = mapped_column(Float)
    # The exit policy's trailing stop (raised only), checked on completed daily
    # closes; the broker-side protective stop stays at ``stop_price``.
    trailing_stop: Mapped[float | None] = mapped_column(Float)
    target_price: Mapped[float | None] = mapped_column(Float)
    exit_qty: Mapped[int] = mapped_column(Integer, default=0)
    exit_price: Mapped[float | None] = mapped_column(Float)
    exit_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    exit_reason: Mapped[str | None] = mapped_column(String(16))
    realized_pnl: Mapped[float | None] = mapped_column(Float)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), index=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class SessionWatchlist(Base):
    """Immutable paper-session selection; scanner inputs are from the prior session."""

    __tablename__ = "session_watchlists"
    __table_args__ = (
        UniqueConstraint("session_date"),
        CheckConstraint(
            "universe_mode IN ('static', 'scanner', 'both')", name="valid_universe_mode"
        ),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    session_date: Mapped[date] = mapped_column(Date)
    universe_mode: Mapped[str] = mapped_column(String(8))
    scanner_run_id: Mapped[int | None] = mapped_column(ForeignKey("scanner_runs.id"))
    entries: Mapped[list[dict[str, Any]]] = mapped_column(JSONType)
    config_sha256: Mapped[str] = mapped_column(String(64))
    details: Mapped[dict[str, Any]] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


class PaperSettingsVersion(Base):
    """Immutable human settings history; rollback appends a new version."""

    __tablename__ = "paper_settings_versions"
    __table_args__ = (CheckConstraint("id > 0", name="positive_version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    base_sha256: Mapped[str] = mapped_column(String(64))
    config_sha256: Mapped[str] = mapped_column(String(64))
    overlay: Mapped[dict[str, Any]] = mapped_column(JSONType)
    actor: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(Text)
    rollback_of: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


class SetupState(Base):
    """Non-secret first-run progress. A missing row is incomplete, never implicit consent."""

    __tablename__ = "setup_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("version > 0", name="positive_version"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    version: Mapped[int] = mapped_column(Integer)
    progress: Mapped[dict[str, bool]] = mapped_column(JSONType, default=dict)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_by: Mapped[str] = mapped_column(String(64))


class PlatformSecret(Base):
    """Single-account application credentials; ciphertext is never an API response."""

    __tablename__ = "platform_secrets"
    __table_args__ = (CheckConstraint("version > 0", name="positive_version"),)

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(Integer)
    ciphertext: Mapped[str | None] = mapped_column(Text)
    fingerprint: Mapped[str | None] = mapped_column(String(8))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_by: Mapped[str] = mapped_column(String(64))


class PaperRun(Base):
    """A retained account episode; closing one never deletes its evidence."""

    __tablename__ = "paper_runs"
    __table_args__ = (
        Index(
            "uq_paper_runs_active",
            "broker",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
            sqlite_where=text("ended_at IS NULL"),
        ),
        Index(
            "uq_paper_runs_legacy",
            "broker",
            unique=True,
            postgresql_where=text("is_legacy"),
            sqlite_where=text("is_legacy"),
        ),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    broker: Mapped[str] = mapped_column(String(16))
    account_fingerprint: Mapped[str | None] = mapped_column(String(64))
    label: Mapped[str] = mapped_column(String(80))
    is_legacy: Mapped[bool] = mapped_column(Boolean, default=False)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime())
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    actor: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(Text)


class PaperResetRequest(Base):
    """Durable reset request; an unfinished request blocks new entries."""

    __tablename__ = "paper_reset_requests"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'failed', 'completed')", name="valid_status"),
        CheckConstraint("stage IN ('closing', 'archived', 'completed')", name="valid_stage"),
        Index(
            "uq_paper_reset_requests_unfinished",
            "broker",
            unique=True,
            postgresql_where=text("status <> 'completed'"),
            sqlite_where=text("status <> 'completed'"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    broker: Mapped[str] = mapped_column(String(16))
    expected_run_id: Mapped[int] = mapped_column(BigIntPK)
    label: Mapped[str] = mapped_column(String(80))
    actor: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16))
    stage: Mapped[str] = mapped_column(String(16))
    new_run_id: Mapped[int | None] = mapped_column(ForeignKey("paper_runs.id"))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class PaperStrategyControl(Base):
    """Disable-only automatic strategy controls; human resume starts a new sample."""

    __tablename__ = "paper_strategy_controls"

    strategy: Mapped[str] = mapped_column(String(64), primary_key=True)
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str] = mapped_column(Text)
    updated_by: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())
    review_since: Mapped[datetime | None] = mapped_column(UTCDateTime())
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)


class Reconciliation(Base):
    """One comparison of the broker's account, positions and orders with the
    journal. Discrepancies are reported, never silently corrected."""

    __tablename__ = "reconciliations"
    __table_args__ = (
        CheckConstraint("mode IN ('paper', 'live')", name="valid_mode"),
        CheckConstraint("status IN ('ok', 'discrepancies', 'failed')", name="valid_status"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    mode: Mapped[str] = mapped_column(String(8))
    broker: Mapped[str] = mapped_column(String(16))
    paper_run_id: Mapped[int | None] = mapped_column(ForeignKey("paper_runs.id"), index=True)
    status: Mapped[str] = mapped_column(String(16), index=True)
    account: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    positions: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    orders_checked: Mapped[int] = mapped_column(Integer, default=0)
    orders_updated: Mapped[int] = mapped_column(Integer, default=0)
    discrepancies: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    snapshot_id: Mapped[int | None] = mapped_column(ForeignKey("account_snapshots.id"))
    halt_triggered: Mapped[str | None] = mapped_column(String(16))
    error: Mapped[str | None] = mapped_column(Text)
    triggered_by: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class AutopilotState(Base):
    """Paper-only singleton; risk halts overlay, never replace, the operator's intent."""

    __tablename__ = "autopilot_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("state IN ('running', 'paused', 'halted', 'stopped')", name="valid_state"),
        CheckConstraint(
            "desired_state IN ('running', 'paused', 'stopped')", name="valid_desired_state"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    state: Mapped[str] = mapped_column(String(16))
    desired_state: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(Text)
    desired_reason: Mapped[str] = mapped_column(Text)
    broker_paused: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    broker_reason: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_by: Mapped[str] = mapped_column(String(64))


class WorkerRun(Base):
    """One scheduled (or manually started) job: a trading cycle, daily ingestion
    or a daily report. ``slot`` is the decision time or session the job is for."""

    __tablename__ = "worker_runs"
    __table_args__ = (
        CheckConstraint("mode IN ('paper', 'live')", name="valid_mode"),
        CheckConstraint(
            "kind IN ('trading_cycle', 'ingestion', 'daily_report', 'market_analysis', "
            "'news', 'earnings', 'instruments', 'model_maintenance')",
            name="valid_kind",
        ),
        CheckConstraint(
            "status IN ('running', 'succeeded', 'partial', 'failed', 'skipped')",
            name="valid_status",
        ),
        Index("ix_worker_runs_kind_slot", "mode", "kind", "slot"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    mode: Mapped[str] = mapped_column(String(8))
    broker: Mapped[str | None] = mapped_column(String(16))
    paper_run_id: Mapped[int | None] = mapped_column(ForeignKey("paper_runs.id"), index=True)
    config_sha256: Mapped[str | None] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(32))
    slot: Mapped[datetime] = mapped_column(UTCDateTime())
    status: Mapped[str] = mapped_column(String(16))
    summary: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    triggered_by: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class DailyReport(Base):
    __tablename__ = "daily_reports"
    __table_args__ = (
        UniqueConstraint("mode", "session_date", "paper_run_id", "broker"),
        CheckConstraint("mode IN ('paper', 'live')", name="valid_mode"),
        CheckConstraint("paper_run_id >= 0", name="non_negative_run"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    mode: Mapped[str] = mapped_column(String(8))
    paper_run_id: Mapped[int] = mapped_column(BigIntPK, default=0, server_default="0")
    broker: Mapped[str] = mapped_column(String(16), default="", server_default="")
    session_date: Mapped[date] = mapped_column(Date)
    report: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class LiveAuthorization(Base):
    """An administrator's authorization of live trading under one exact trading
    config (by hash), granted only after the paper track-record minimums were met.
    It does not switch anything on: the operator must still start the system with
    ``TRADING_MODE=live`` and the live settings gate. A config change voids it."""

    __tablename__ = "live_authorizations"
    __table_args__ = (
        CheckConstraint(
            "(revoked_at IS NULL) = (revoked_by IS NULL)", name="revocation_is_complete"
        ),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    config_sha256: Mapped[str] = mapped_column(String(64), index=True)
    authorized_by: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(Text)
    track_record: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    revoked_by: Mapped[str | None] = mapped_column(String(64))
    revoke_reason: Mapped[str | None] = mapped_column(Text)


# -- Phase 7: notifications ------------------------------------------------------------------


class Notification(Base):
    """Every operational event (fill, stop, halt, failure, summary), whether or not
    it was sent. ``status``: sent | failed | suppressed (duplicate or rate limit) |
    skipped (disabled kind, below the minimum severity, or no channel)."""

    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint(
            "status IN ('sent', 'failed', 'suppressed', 'skipped')", name="valid_status"
        ),
        CheckConstraint("severity IN ('info', 'warning', 'critical')", name="valid_severity"),
        Index("ix_notifications_dedup", "dedup_key", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    severity: Mapped[str] = mapped_column(String(8))
    mode: Mapped[str] = mapped_column(String(8))
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    details: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    dedup_key: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16))
    channels: Mapped[list[str]] = mapped_column(JSONType, default=list)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


# -- Phase 8-9: market regime, opportunity scanner, prediction tracking ----------------

REGIME_VALUES = (
    "'strong_bullish', 'moderate_bullish', 'neutral', 'moderate_bearish', "
    "'strong_bearish', 'unknown'"
)


class MarketRegimeRecord(Base):
    """The market regime computed after each completed session (history kept)."""

    __tablename__ = "market_regimes"
    __table_args__ = (
        CheckConstraint(f"regime IN ({REGIME_VALUES})", name="valid_regime"),
        UniqueConstraint("session_date"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    session_date: Mapped[date] = mapped_column(Date, index=True)
    as_of: Mapped[datetime] = mapped_column(UTCDateTime())
    regime: Mapped[str] = mapped_column(String(24))
    score: Mapped[float | None] = mapped_column(Float)
    components: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    details: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    reasons: Mapped[list[str]] = mapped_column(JSONType, default=list)
    policy: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    synthetic_data: Mapped[bool] = mapped_column(Boolean, default=False)
    config_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


class ScannerRun(Base):
    __tablename__ = "scanner_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'succeeded', 'partial', 'failed')", name="valid_status"
        ),
        Index(
            "uq_scanner_running_session",
            "session_date",
            unique=True,
            postgresql_where=text("status = 'running'"),
            sqlite_where=text("status = 'running'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    as_of: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    session_date: Mapped[date] = mapped_column(Date, index=True)
    status: Mapped[str] = mapped_column(String(16))
    triggered_by: Mapped[str] = mapped_column(String(64))
    universe_size: Mapped[int] = mapped_column(Integer, default=0)
    eligible_count: Mapped[int] = mapped_column(Integer, default=0)
    candidate_count: Mapped[int] = mapped_column(Integer, default=0)
    exclusions: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    regime: Mapped[str | None] = mapped_column(String(24))
    synthetic_data: Mapped[bool] = mapped_column(Boolean, default=False)
    config_sha256: Mapped[str] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    claim_key: Mapped[str | None] = mapped_column(String(80), unique=True)
    audit: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)


class ScannerEvaluation(Base):
    """Every evaluated security, including rejections and inputs required for replay."""

    __tablename__ = "scanner_evaluations"
    __table_args__ = (
        UniqueConstraint("run_id", "symbol"),
        Index("ix_scanner_evaluations_symbol_run", "symbol", "run_id"),
    )
    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("scanner_runs.id", ondelete="CASCADE"), index=True
    )
    symbol: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(24), index=True)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONType)


class ScannerSettings(Base):
    """Versioned scanner-only settings. Independent risk limits are never editable here."""

    __tablename__ = "scanner_settings"
    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    config: Mapped[dict[str, Any]] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    actor: Mapped[str] = mapped_column(String(64))


class ScannerCandidate(Base):
    """One ranked opportunity. Every number is computed from stored data at the
    run's ``as_of``; quantities that could not be computed are NULL, never estimated."""

    __tablename__ = "scanner_candidates"
    __table_args__ = (
        UniqueConstraint("run_id", "rank"),
        UniqueConstraint("run_id", "symbol"),
        CheckConstraint("rank >= 1", name="positive_rank"),
        CheckConstraint("stop < entry AND entry < target", name="long_levels"),
        CheckConstraint(
            "probability_up IS NULL OR (probability_up >= 0 AND probability_up <= 1)",
            name="probability_range",
        ),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("scanner_runs.id", ondelete="CASCADE"), index=True
    )
    rank: Mapped[int] = mapped_column(Integer)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    name: Mapped[str | None] = mapped_column(String(256))
    price: Mapped[float] = mapped_column(Price)
    bar_ts: Mapped[datetime] = mapped_column(UTCDateTime())
    strategy: Mapped[str] = mapped_column(String(64))
    score: Mapped[float] = mapped_column(Float)
    horizon: Mapped[int | None] = mapped_column(Integer)
    expected_return: Mapped[float | None] = mapped_column(Float)
    probability_up: Mapped[float | None] = mapped_column(Float)  # calibrated only
    entry: Mapped[float] = mapped_column(Price)
    stop: Mapped[float] = mapped_column(Price)
    target: Mapped[float] = mapped_column(Price)
    risk_reward: Mapped[float] = mapped_column(Float)
    holding_sessions: Mapped[int] = mapped_column(Integer)
    relative_strength: Mapped[float | None] = mapped_column(Float)
    volume_ratio: Mapped[float | None] = mapped_column(Float)
    liquidity: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    earnings: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    indicators: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    forecast: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    flags: Mapped[list[str]] = mapped_column(JSONType, default=list)
    reason: Mapped[str] = mapped_column(Text)


class PredictionLog(Base):
    """Every production-model prediction used by the scanner, kept so it can be
    compared with what actually happened (continuous evaluation)."""

    __tablename__ = "prediction_logs"
    __table_args__ = (
        UniqueConstraint("model_id", "symbol", "bar_ts"),
        Index("ix_prediction_logs_pending", "evaluated_at", "label_due"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    model_id: Mapped[int] = mapped_column(ForeignKey("ml_models.id", ondelete="CASCADE"))
    model_name: Mapped[str] = mapped_column(String(64), index=True)
    target: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(16))
    horizon: Mapped[int] = mapped_column(Integer)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    bar_ts: Mapped[datetime] = mapped_column(UTCDateTime())  # the decision bar
    value: Mapped[float] = mapped_column(Float)
    calibrated: Mapped[bool] = mapped_column(Boolean, default=False)
    features: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    label_due: Mapped[date] = mapped_column(Date)  # session whose close completes the label
    actual: Mapped[float | None] = mapped_column(Float)
    evaluated_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


# -- Phase 14: organizations (tenants) ---------------------------------------------------
#
# Tenant-owned rows carry ``org_id``. On PostgreSQL they are protected by
# row-level security policies (migration 0011): a session sees only the rows of
# the organization in ``app.org_id`` unless it is a platform-administrator
# session (``app.platform_admin = on``). The services also filter by org_id
# explicitly (defense in depth); SQLite has no RLS and relies on that filter.


class Organization(Base):
    __tablename__ = "organizations"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'suspended')", name="valid_status"),
        CheckConstraint(
            "subscription_status IN ('none', 'trialing', 'active', 'past_due', 'canceled')",
            name="valid_subscription_status",
        ),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16), default="active")
    # Subscription placeholders for a future billing integration (no billing here).
    plan: Mapped[str] = mapped_column(String(32), default="none")
    subscription_status: Mapped[str] = mapped_column(String(16), default="none")
    billing_customer_ref: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (
        UniqueConstraint("org_id", "user_id"),
        CheckConstraint("role IN ('owner', 'admin', 'trader', 'viewer')", name="valid_role"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    org_id: Mapped[int] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


class BrokerConnection(Base):
    """An organization's own brokerage credentials, encrypted by the credential
    vault with a purpose bound to (org, broker, environment). Paper and live are
    separate rows; a live connection is unusable until live trading is
    authorized through the live gate. Plaintext never leaves the backend."""

    __tablename__ = "broker_connections"
    __table_args__ = (
        UniqueConstraint("org_id", "broker", "environment"),
        CheckConstraint("environment IN ('paper', 'live')", name="valid_environment"),
        CheckConstraint("status IN ('active', 'revoked')", name="valid_status"),
        CheckConstraint(
            "status <> 'revoked' OR (key_id_enc IS NULL AND secret_enc IS NULL)",
            name="revoked_has_no_secret",
        ),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    org_id: Mapped[int] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    broker: Mapped[str] = mapped_column(String(16))
    environment: Mapped[str] = mapped_column(String(8))
    key_id_enc: Mapped[str | None] = mapped_column(Text)
    secret_enc: Mapped[str | None] = mapped_column(Text)
    key_fingerprint: Mapped[str | None] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="active")
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class OrgRiskSettings(Base):
    """Per-organization risk overrides. Each may only *tighten* the platform limit
    of the same name (validated on write and again on read)."""

    __tablename__ = "org_risk_settings"

    org_id: Mapped[int] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    overrides: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    updated_by: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class UsageEvent(Base):
    """Metered usage per organization (scanner runs, backtests, forecasts ...),
    for future plans and quotas. Nothing here bills anyone."""

    __tablename__ = "usage_events"
    __table_args__ = (CheckConstraint("quantity >= 0", name="non_negative_quantity"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    org_id: Mapped[int] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(32))
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    actor: Mapped[str] = mapped_column(String(64))
    ts: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)


# -- claude_trader: audited Claude API decisions (paper only) ------------------------------


class ClaudeTraderCall(Base):
    """One attempt by the ``claude_trader`` strategy to get the next session's
    decisions from the Claude API, kept in full for audit: the exact context
    sent, the raw response, the parsed and validated decisions, the decisions
    dropped (with why), tokens, estimated cost and the model that answered.

    Rows that made no API call (disabled, live mode, no key, budget or call limit
    reached) are recorded too, with ``api_called = false`` and the reason, so the
    panel can explain why there were no decisions on a day."""

    __tablename__ = "claude_trader_calls"
    __table_args__ = (
        CheckConstraint("mode IN ('paper', 'live')", name="valid_mode"),
        CheckConstraint("cost_usd >= 0", name="non_negative_cost"),
        Index("ix_claude_trader_calls_for_session", "for_session", "status"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    as_of: Mapped[datetime] = mapped_column(UTCDateTime())
    session_date: Mapped[date] = mapped_column(Date)  # the session whose data was used
    for_session: Mapped[date] = mapped_column(Date)  # the session the decisions apply to
    mode: Mapped[str] = mapped_column(String(8))
    status: Mapped[str] = mapped_column(String(24))
    reason: Mapped[str | None] = mapped_column(Text)
    api_called: Mapped[bool] = mapped_column(Boolean, default=False)
    model_requested: Mapped[str] = mapped_column(String(64))
    model_used: Mapped[str | None] = mapped_column(String(64))
    effort: Mapped[str] = mapped_column(String(16))
    prompt_version: Mapped[str] = mapped_column(String(16))
    prompt_sha256: Mapped[str | None] = mapped_column(String(64))
    system_prompt: Mapped[str | None] = mapped_column(Text)
    context: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    raw_response: Mapped[str | None] = mapped_column(Text)
    parsed: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    decisions: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    dropped: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    stop_reason: Mapped[str | None] = mapped_column(String(32))
    request_id: Mapped[str | None] = mapped_column(String(128))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_creation_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    config_sha256: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(64))
