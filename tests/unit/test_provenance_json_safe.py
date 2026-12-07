"""json_document produces values every JSON column accepts; json_safe keeps
datetimes for callers that use them."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime

import numpy as np
import pandas as pd

from backend.core.enums import TradingMode
from backend.core.provenance import json_document, json_safe


def test_json_document_converts_everything_json_rejects():
    value = {
        "ts": datetime(2026, 12, 4, 21, 0, tzinfo=UTC),
        "day": date(2026, 12, 4),
        "pd": pd.Timestamp("2026-12-04T21:00:00Z"),
        "mode": TradingMode.PAPER,
        "nan": math.nan,
        "np": np.float64(1.5),
        "arr": np.array([1, 2]),
        "nested": [{"inf": np.inf}],
    }
    out = json_document(value)
    json.dumps(out, allow_nan=False)
    assert out["ts"] == "2026-12-04T21:00:00+00:00"
    assert out["day"] == "2026-12-04"
    assert out["pd"].startswith("2026-12-04T21:00:00")
    assert out["mode"] == "paper"
    assert out["nan"] is None and out["nested"] == [{"inf": None}]
    assert out["np"] == 1.5 and out["arr"] == [1, 2]


def test_json_safe_keeps_datetimes():
    ts = datetime(2026, 12, 4, 21, 0, tzinfo=UTC)
    assert json_safe({"ts": ts, "x": math.nan}) == {"ts": ts, "x": None}
