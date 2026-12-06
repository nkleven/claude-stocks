"""Point-in-time market context handed to strategies.

A ``MarketContext`` holds only bars whose ``available_at`` is at or before the
decision time ``as_of``. Construction fails with ``LookAheadError`` if any frame
contains a later row, so a strategy can never see data that did not exist yet,
whether the context was built from the database (live/paper) or sliced from a
full history (backtests).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime

import numpy as np
import pandas as pd

from backend.core.calendar import TradingCalendar
from backend.core.config import DataQualityConfig
from backend.core.enums import Timeframe
from backend.core.errors import LookAheadError
from backend.data.quality import Freshness, bar_series_freshness

BAR_COLUMNS = ("open", "high", "low", "close", "volume", "available_at")

# Bars loaded beyond a strategy's minimum so recursive indicators (EMA, Wilder
# smoothing) have converged: (13/14)**250 < 1e-8, so values no longer depend on
# where the window starts. Live signals and backtests use the same window
# (``Strategy.lookback_bars``), so they see identical inputs.
WARMUP_BARS = 250


@dataclass(frozen=True)
class SizingLimits:
    """Read-only copy of the risk limits used for indicative sizes on signals."""

    risk_per_trade_pct: float
    max_position_pct: float


def _empty_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {c: pd.Series(dtype=float) for c in BAR_COLUMNS},
        index=pd.DatetimeIndex([], tz="UTC", name="ts"),
    )


class MarketContext:
    def __init__(
        self,
        *,
        as_of: datetime,
        timeframe: Timeframe,
        frames: Mapping[str, pd.DataFrame],
        symbols: Sequence[str],
        calendar: TradingCalendar,
        sizing: SizingLimits,
        quality: DataQualityConfig | None = None,
        benchmark: str | None = None,
    ):
        if as_of.tzinfo is None:
            raise ValueError("as_of must be timezone-aware")
        self.as_of = as_of
        self.timeframe = timeframe
        self.symbols = tuple(symbols)
        self.calendar = calendar
        self.sizing = sizing
        self.quality = quality or DataQualityConfig()
        self.benchmark = benchmark
        self._frames: dict[str, pd.DataFrame] = {}
        for symbol, frame in frames.items():
            self._frames[symbol] = self._check_frame(symbol, frame)

    def _check_frame(self, symbol: str, frame: pd.DataFrame) -> pd.DataFrame:
        if frame is None or len(frame) == 0:
            return _empty_frame()
        missing = [c for c in BAR_COLUMNS if c not in frame.columns]
        if missing:
            raise ValueError(f"{symbol}: bar frame lacks columns {missing}")
        if not frame.index.is_monotonic_increasing or not frame.index.is_unique:
            raise ValueError(f"{symbol}: bars must be sorted by timestamp without duplicates")
        available = pd.to_datetime(frame["available_at"], utc=True)
        late = available > pd.Timestamp(self.as_of)
        if late.any():
            first = frame.index[late.to_numpy().argmax()]
            raise LookAheadError(
                f"{symbol}: bar {first} is not available until "
                f"{available[late].iloc[0]}, after the decision time {self.as_of}"
            )
        return frame

    @classmethod
    def from_history(
        cls,
        frames: Mapping[str, pd.DataFrame],
        as_of: datetime,
        *,
        limit: int | None = None,
        **kwargs,
    ) -> MarketContext:
        """Build a context from full histories by keeping only rows available at
        ``as_of`` (the most recent ``limit`` of them, if given)."""
        cutoff = pd.Timestamp(as_of)
        sliced = {}
        for symbol, frame in frames.items():
            if len(frame) == 0:
                sliced[symbol] = frame
                continue
            mask = pd.to_datetime(frame["available_at"], utc=True) <= cutoff
            kept = frame.loc[mask.to_numpy()]
            sliced[symbol] = kept if limit is None else kept.iloc[-limit:]
        return cls(as_of=as_of, frames=sliced, **kwargs)

    def window(self, limit: int) -> MarketContext:
        """The same context restricted to the most recent ``limit`` bars per symbol."""
        if limit < 1:
            raise ValueError("limit must be positive")
        return MarketContext(
            as_of=self.as_of,
            timeframe=self.timeframe,
            frames={s: f.iloc[-limit:] for s, f in self._frames.items()},
            symbols=self.symbols,
            calendar=self.calendar,
            sizing=self.sizing,
            quality=self.quality,
            benchmark=self.benchmark,
        )

    # -- accessors -------------------------------------------------------------------

    def bars(self, symbol: str) -> pd.DataFrame:
        """A copy of the symbol's bars available at ``as_of`` (empty if none)."""
        frame = self._frames.get(symbol)
        return (frame if frame is not None else _empty_frame()).copy()

    def benchmark_close(self) -> pd.Series | None:
        if self.benchmark is None or self.benchmark not in self._frames:
            return None
        frame = self._frames[self.benchmark]
        return frame["close"].astype(float) if len(frame) else None

    def last_bar_ts(self, symbol: str) -> datetime | None:
        frame = self._frames.get(symbol)
        if frame is None or len(frame) == 0:
            return None
        return frame.index[-1].to_pydatetime()

    def expected_session(self) -> date:
        """The session whose daily bar should be the latest one at ``as_of``."""
        return self.calendar.last_completed_session(self.as_of)

    def freshness(self, symbol: str) -> Freshness:
        return bar_series_freshness(
            self.last_bar_ts(symbol), self.timeframe, self.as_of, self.calendar, self.quality
        )


class PointInTimeHistory:
    """Complete bar histories from which point-in-time contexts are cut (backtests).

    The histories may extend past any decision time. ``context(as_of, ...)``
    returns a ``MarketContext`` holding only bars available at ``as_of`` (the
    most recent ``limit`` of them, the same window live signal generation
    loads), so the context's own look-ahead check still applies. Strategies
    only ever receive the context, never this object.
    """

    def __init__(
        self,
        frames: Mapping[str, pd.DataFrame],
        *,
        timeframe: Timeframe,
        calendar: TradingCalendar,
        sizing: SizingLimits,
        quality: DataQualityConfig | None = None,
        benchmark: str | None = None,
    ):
        self.timeframe = timeframe
        self.calendar = calendar
        self.sizing = sizing
        self.quality = quality or DataQualityConfig()
        self.benchmark = benchmark
        self.frames: dict[str, pd.DataFrame] = {}
        self._available: dict[str, np.ndarray] = {}
        for symbol, frame in frames.items():
            if frame is None or len(frame) == 0:
                self.frames[symbol] = _empty_frame()
                self._available[symbol] = np.array([], dtype="int64")
                continue
            missing = [c for c in BAR_COLUMNS if c not in frame.columns]
            if missing:
                raise ValueError(f"{symbol}: bar frame lacks columns {missing}")
            if not frame.index.is_monotonic_increasing or not frame.index.is_unique:
                raise ValueError(f"{symbol}: bars must be sorted by timestamp without duplicates")
            available = pd.DatetimeIndex(pd.to_datetime(frame["available_at"], utc=True))
            if not available.is_monotonic_increasing:
                raise ValueError(f"{symbol}: available_at must not decrease along the index")
            self.frames[symbol] = frame
            # Nanoseconds, whatever unit the frame stores (pandas allows us/ms too).
            self._available[symbol] = available.as_unit("ns").asi8

    def available_rows(self, symbol: str, as_of: datetime) -> int:
        """Number of leading rows of ``symbol`` available at ``as_of``."""
        stamps = self._available.get(symbol)
        if stamps is None or len(stamps) == 0:
            return 0
        cutoff = pd.Timestamp(as_of).as_unit("ns").value
        return int(np.searchsorted(stamps, cutoff, side="right"))

    def context(
        self, as_of: datetime, symbols: Sequence[str], limit: int | None = None
    ) -> MarketContext:
        frames = {}
        for symbol, frame in self.frames.items():
            end = self.available_rows(symbol, as_of)
            start = 0 if limit is None else max(0, end - limit)
            frames[symbol] = frame.iloc[start:end]
        return MarketContext(
            as_of=as_of,
            timeframe=self.timeframe,
            frames=frames,
            symbols=symbols,
            calendar=self.calendar,
            sizing=self.sizing,
            quality=self.quality,
            benchmark=self.benchmark,
        )
