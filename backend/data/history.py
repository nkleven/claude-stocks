"""Point-in-time loading of stored daily bars for many symbols at once.

Only bars with ``available_at <= as_of`` are returned, so callers (regime,
scanner) can never see a bar that did not exist at their decision time. In
particular, an incomplete daily candle is never stored as a daily bar, and a
daily bar becomes available only after its session's close.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.config import TradingConfig
from backend.core.enums import Timeframe
from backend.core.provenance import is_synthetic
from backend.database.models import Instrument, PriceBar


@dataclass
class DailyHistory:
    frames: dict[str, pd.DataFrame] = field(default_factory=dict)
    providers: dict[str, int] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    feed_types: dict[str, int] = field(default_factory=dict)

    @property
    def synthetic(self) -> bool:
        return is_synthetic(self.providers)

    def closes(self, symbol: str) -> pd.Series:
        frame = self.frames.get(symbol)
        if frame is None or len(frame) == 0:
            return pd.Series(dtype=float)
        return frame["close"].astype(float)


def load_daily(
    s: Session,
    config: TradingConfig,
    symbols: Iterable[str],
    as_of: datetime,
    limit: int,
) -> DailyHistory:
    """The most recent ``limit`` daily bars of each symbol available at ``as_of``."""
    out = DailyHistory()
    requested = list(dict.fromkeys(symbols))
    columns = ["open", "high", "low", "close", "volume", "vwap", "trade_count", "available_at"]
    # Bounded batches avoid N+1 queries and do not load unlimited history per symbol.
    for offset in range(0, len(requested), 250):
        batch = requested[offset : offset + 250]
        ranked = (
            select(
                Instrument.symbol,
                PriceBar.ts,
                PriceBar.provider,
                PriceBar.feed_type,
                *[getattr(PriceBar, col) for col in columns],
                func.row_number()
                .over(partition_by=PriceBar.instrument_id, order_by=PriceBar.ts.desc())
                .label("position"),
            )
            .join(Instrument, Instrument.id == PriceBar.instrument_id)
            .where(
                Instrument.symbol.in_(batch),
                PriceBar.timeframe == Timeframe.DAY_1.value,
                PriceBar.adjustment == config.data.bar_adjustment.value,
                PriceBar.available_at <= as_of,
            )
            .subquery()
        )
        groups: dict[str, list] = {}
        for row in s.execute(
            select(ranked).where(ranked.c.position <= limit).order_by(ranked.c.symbol, ranked.c.ts)
        ).mappings():
            groups.setdefault(row["symbol"], []).append(row)
            for key, counts in (("provider", out.providers), ("feed_type", out.feed_types)):
                counts[row[key]] = counts.get(row[key], 0) + 1
        for symbol, rows in groups.items():
            frame = pd.DataFrame(
                {col: [row[col] for row in rows] for col in columns},
                index=pd.DatetimeIndex([row["ts"] for row in rows], name="ts"),
            )
            for col in ("open", "high", "low", "close", "volume"):
                frame[col] = frame[col].astype(float)
            out.frames[symbol] = frame
    out.missing = [symbol for symbol in requested if symbol not in out.frames]
    return out
