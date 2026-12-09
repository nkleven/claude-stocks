"""Data provenance shared by every result computed from stored data (backtests,
model training): a fingerprint of the exact bars used, a synthetic-data flag and
JSON-safe conversion of results.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from datetime import date, datetime
from enum import Enum
from typing import Any

import numpy as np
import pandas as pd

SYNTHETIC_PROVIDER_PREFIXES = ("synthetic",)


def account_fingerprint(broker: str, account_id: str) -> str:
    """Bind paper-run evidence without storing a raw brokerage account identifier."""
    return hashlib.sha256(f"{broker}:{account_id}".encode()).hexdigest()


def is_synthetic(providers: Mapping[str, int]) -> bool:
    return any(p.lower().startswith(SYNTHETIC_PROVIDER_PREFIXES) for p in providers)


def data_fingerprint(frames: Mapping[str, pd.DataFrame]) -> str:
    """SHA-256 over every bar used (symbol, timestamp, OHLCV, availability)."""
    h = hashlib.sha256()
    for symbol in sorted(frames):
        frame = frames[symbol]
        h.update(symbol.encode() + b"\0")
        if len(frame) == 0:
            continue
        h.update(pd.DatetimeIndex(frame.index).as_unit("ns").asi8.tobytes())
        for column in ("open", "high", "low", "close", "volume"):
            h.update(frame[column].to_numpy(dtype=np.float64).tobytes())
        available = pd.DatetimeIndex(pd.to_datetime(frame["available_at"], utc=True))
        h.update(available.as_unit("ns").asi8.tobytes())
    return h.hexdigest()


def json_safe(value: Any) -> Any:
    """Recursively replace NaN/inf with None and numpy scalars with Python ones."""
    if isinstance(value, Mapping):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [json_safe(v) for v in value]
    if isinstance(value, np.ndarray):
        return [json_safe(v) for v in value.tolist()]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def json_document(value: Any) -> Any:
    """Like :func:`json_safe`, and also turns datetimes and dates into ISO strings
    and enums into their values: for storing in a JSON column, which rejects them.
    ``json_safe`` keeps datetimes because API responses and callers use them."""
    value = json_safe(value)
    if isinstance(value, Mapping):
        return {k: json_document(v) for k, v in value.items()}
    if isinstance(value, list):
        return [json_document(v) for v in value]
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


def document_fingerprint(value: Any) -> str:
    """Canonical hash of a JSON-compatible configuration or evidence snapshot."""
    encoded = json.dumps(
        json_document(value), sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(encoded.encode()).hexdigest()
