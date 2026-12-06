"""Local CSV files supplied by the user (e.g. exports from a data vendor).

File naming: ``<SYMBOL>_<TIMEFRAME>_<ADJUSTMENT>.csv``, e.g. ``AAPL_1Day_all.csv``.
Daily files need a ``date`` column (YYYY-MM-DD); intraday files need a ``timestamp``
column in ISO 8601 *with* a UTC offset (bar start). Both need ``open, high, low,
close, volume``; ``vwap`` and ``trade_count`` are optional. Rows are validated like any
other provider's data.
"""

from __future__ import annotations

import math
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import normalize_symbol
from backend.core.enums import Adjustment, Capability, Timeframe
from backend.core.errors import ProviderNotFoundError, ProviderRequestError
from backend.data.models import Bar
from backend.data.providers.base import MarketDataProvider, parse_rfc3339

REQUIRED = ("open", "high", "low", "close", "volume")


def _num(value: object) -> float:
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float("nan")
    return f


class CSVProvider(MarketDataProvider):
    name = "csv"
    capabilities = frozenset({Capability.BARS})

    def __init__(
        self, *, directory: Path, clock: Clock, calendar: TradingCalendar, latency: str = "delayed"
    ):
        super().__init__(clock=clock, calendar=calendar, latency=latency, http=None)
        self.directory = directory.resolve()

    def path_for(self, symbol: str, timeframe: Timeframe, adjustment: Adjustment) -> Path:
        symbol = normalize_symbol(symbol)  # rejects anything path-like
        path = (self.directory / f"{symbol}_{timeframe.value}_{adjustment.value}.csv").resolve()
        if path.parent != self.directory:
            raise ProviderRequestError(self.name, "path escapes the CSV directory")
        return path

    def get_bars(
        self,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        adjustment: Adjustment,
    ) -> list[Bar]:
        path = self.path_for(symbol, timeframe, adjustment)
        if not path.is_file():
            raise ProviderNotFoundError(self.name, f"no file {path.name}")
        frame = pd.read_csv(path, dtype=str)
        frame.columns = [c.strip().lower() for c in frame.columns]
        time_col = "date" if timeframe is Timeframe.DAY_1 else "timestamp"
        missing = [c for c in (time_col, *REQUIRED) if c not in frame.columns]
        if missing:
            raise ProviderRequestError(self.name, f"{path.name} missing columns {missing}")
        bars: list[Bar] = []
        for row in frame.to_dict("records"):
            raw_time = str(row[time_col]).strip()
            try:
                if timeframe is Timeframe.DAY_1:
                    ts = self.calendar.daily_bar_timestamp(date.fromisoformat(raw_time[:10]))
                else:
                    ts = parse_rfc3339(raw_time)
            except ValueError as exc:
                raise ProviderRequestError(
                    self.name, f"{path.name}: bad {time_col} {raw_time!r} ({exc})"
                ) from None
            if not (start <= ts <= end):
                continue
            vwap = _num(row.get("vwap")) if row.get("vwap") not in (None, "") else None
            count = (
                _num(row.get("trade_count")) if row.get("trade_count") not in (None, "") else None
            )
            bars.append(
                Bar(
                    symbol=symbol,
                    timeframe=timeframe,
                    ts=ts,
                    open=_num(row["open"]),
                    high=_num(row["high"]),
                    low=_num(row["low"]),
                    close=_num(row["close"]),
                    volume=_num(row["volume"]),
                    vwap=vwap if vwap is not None and math.isfinite(vwap) else None,
                    trade_count=int(count) if count is not None and math.isfinite(count) else None,
                    provider=self.name,
                    adjustment=adjustment,
                )
            )
        return bars
