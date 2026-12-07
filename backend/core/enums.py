"""Enumerations shared across the system. Values are stable strings stored in the DB."""

from __future__ import annotations

from datetime import timedelta
from enum import StrEnum


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class TradingMode(StrEnum):
    """Operating mode. PAPER is the default; LIVE is gated (see core.config)."""

    BACKTEST = "backtest"
    PAPER = "paper"
    LIVE = "live"


class Timeframe(StrEnum):
    MIN_1 = "1Min"
    MIN_5 = "5Min"
    MIN_15 = "15Min"
    HOUR_1 = "1Hour"
    DAY_1 = "1Day"

    @property
    def duration(self) -> timedelta:
        return _TIMEFRAME_DURATIONS[self]

    @property
    def is_intraday(self) -> bool:
        return self is not Timeframe.DAY_1


_TIMEFRAME_DURATIONS = {
    Timeframe.MIN_1: timedelta(minutes=1),
    Timeframe.MIN_5: timedelta(minutes=5),
    Timeframe.MIN_15: timedelta(minutes=15),
    Timeframe.HOUR_1: timedelta(hours=1),
    Timeframe.DAY_1: timedelta(days=1),
}


class DataFeedType(StrEnum):
    """Latency class of a data point.

    HISTORICAL: a completed period fetched after the fact.
    DELAYED:    current-session data published with a known delay (e.g. 15 minutes).
    REALTIME:   current-session data with no deliberate delay.
    """

    HISTORICAL = "historical"
    DELAYED = "delayed"
    REALTIME = "realtime"


class Adjustment(StrEnum):
    """Corporate-action adjustment applied to stored prices."""

    RAW = "raw"
    SPLIT = "split"
    ALL = "all"  # split + dividend


class Capability(StrEnum):
    BARS = "bars"
    QUOTES = "quotes"
    NEWS = "news"
    EARNINGS = "earnings"
    FINANCIALS = "financials"
    ECONOMIC = "economic"
    INSTRUMENTS = "instruments"


class Role(StrEnum):
    VIEWER = "viewer"
    TRADER = "trader"
    ADMIN = "admin"

    @property
    def level(self) -> int:
        return {"viewer": 0, "trader": 1, "admin": 2}[self.value]

    def allows(self, required: Role) -> bool:
        return self.level >= required.level


class IngestionStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"  # some symbols/rows failed
    FAILED = "failed"


class Dataset(StrEnum):
    BARS = "bars"
    NEWS = "news"
    EARNINGS = "earnings"
    FINANCIALS = "financials"
    ECONOMIC = "economic"
    INSTRUMENTS = "instruments"
    FILINGS = "filings"


class StatementType(StrEnum):
    INCOME = "income_statement"
    BALANCE = "balance_sheet"
    CASH_FLOW = "cash_flow"


class EarningsTime(StrEnum):
    BEFORE_OPEN = "bmo"
    AFTER_CLOSE = "amc"
    DURING_MARKET = "dmh"
    UNKNOWN = "unknown"


class IssueSeverity(StrEnum):
    ERROR = "error"  # row rejected
    WARNING = "warning"  # row kept, issue recorded


class SignalAction(StrEnum):
    """What a strategy proposes. SELL is bearish: exit a long, or (only where the
    risk config allows shorting) open a short. HOLD means no action, with a reason."""

    BUY = "buy"
    SELL = "sell"
    HOLD = "hold"


class ConfidenceKind(StrEnum):
    """Whether a confidence value is a calibrated probability (Phase 5 models with a
    calibration step) or only a heuristic strength score."""

    UNCALIBRATED = "uncalibrated"
    CALIBRATED = "calibrated"


class RunStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"


class OrderSide(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderIntent(StrEnum):
    OPEN = "open"  # opens a new position: adds risk
    CLOSE = "close"  # reduce-only: closes (part of) an existing position


class OrderStatus(StrEnum):
    """Our view of an order. ``pending_submit`` is written before the broker is
    called; ``unknown`` means the call failed in a way that leaves open whether the
    broker received it; ``not_submitted`` means reconciliation found that it did not."""

    PENDING_SUBMIT = "pending_submit"
    SUBMITTED = "submitted"  # open at the broker (new, accepted, held, ...)
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    EXPIRED = "expired"
    REJECTED = "rejected"
    UNKNOWN = "unknown"
    NOT_SUBMITTED = "not_submitted"

    @property
    def is_final(self) -> bool:
        return self in FINAL_ORDER_STATUSES

    @property
    def is_open(self) -> bool:
        """Could still fill (or might exist at the broker)."""
        return not self.is_final


FINAL_ORDER_STATUSES = frozenset(
    {
        OrderStatus.FILLED,
        OrderStatus.CANCELED,
        OrderStatus.EXPIRED,
        OrderStatus.REJECTED,
        OrderStatus.NOT_SUBMITTED,
    }
)


class OrderLeg(StrEnum):
    ENTRY = "entry"  # opens a position (bracket parent)
    STOP_LOSS = "stop_loss"  # protective stop (bracket child)
    TAKE_PROFIT = "take_profit"  # profit target (bracket child)
    EXIT = "exit"  # a separate order that closes a position


class BrokerName(StrEnum):
    NONE = "none"
    SIMULATED = "simulated"
    ALPACA = "alpaca"
