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
from sqlalchemy.orm import Session

from backend.core.config import TradingConfig
from backend.core.enums import Timeframe
from backend.core.provenance import is_synthetic
from backend.database.repositories.market import BarRepository, InstrumentRepository


@dataclass
class DailyHistory:
    frames: dict[str, pd.DataFrame] = field(default_factory=dict)
    providers: dict[str, int] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)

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
    instruments, bars = InstrumentRepository(s), BarRepository(s)
    adj = config.data.bar_adjustment
    for symbol in dict.fromkeys(symbols):
        inst = instruments.get(symbol)
        if inst is None:
            out.missing.append(symbol)
            continue
        frame = bars.get_frame(inst.id, Timeframe.DAY_1, adj, as_of=as_of, limit=limit)
        if len(frame) == 0:
            out.missing.append(symbol)
            continue
        for col in ("open", "high", "low", "close", "volume"):
            frame[col] = frame[col].astype(float)
        out.frames[symbol] = frame
        for provider, n in bars.provider_counts(
            inst.id, Timeframe.DAY_1, adj, start=frame.index[0].to_pydatetime(), as_of=as_of
        ).items():
            out.providers[provider] = out.providers.get(provider, 0) + n
    return out
