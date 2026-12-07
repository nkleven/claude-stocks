"""Regime and forecast endpoints. SYNTHETIC bars only."""

from __future__ import annotations

from tests.api.conftest import token
from tests.fixtures import frame_from_closes, start_for, store_frame
from tests.fixtures.trading import LAST_SESSION, NOW


def test_regime_api(client, container, calendar):
    db = container.db
    viewer, trader = token(client, "viewer"), token(client, "trader")
    assert client.get("/api/v1/regime", headers=viewer).status_code == 404
    cur = client.get("/api/v1/regime/current", headers=viewer).json()
    assert cur["regime"] == "unknown" and cur["policy"]["allow_new_entries"] is False
    assert client.post("/api/v1/regime/record", headers=viewer).status_code == 403
    assert client.post("/api/v1/regime/record", headers=trader).status_code == 200
    assert client.get("/api/v1/regime", headers=viewer).json()["regime"] == "unknown"
    assert len(client.get("/api/v1/regime/history", headers=viewer).json()) == 1
    # No production models: the forecast reports every quantity as missing.
    store_frame(
        db,
        "AAA",
        frame_from_closes([100.0] * 260, calendar, start=start_for(calendar, LAST_SESSION, 260)),
        NOW,
    )
    fc = client.get("/api/v1/ai/forecast/AAA", headers=viewer).json()
    assert fc["available"] is False and fc["best_horizon"] is None
    assert [h["horizon"] for h in fc["horizons"]] == [2, 5, 10]
    assert all(h["probability_up"] is None and not h["complete"] for h in fc["horizons"])
