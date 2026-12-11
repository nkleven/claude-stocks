"""Strategies, signal generation and signal history over HTTP (SYNTHETIC bars)."""

from datetime import date

import pytest

from backend.database.repositories.system import AuditRepository
from tests.api.conftest import token
from tests.fixtures import frame_from_closes, start_for, store_frame

SYMBOLS = ["AAPL", "MSFT", "JPM", "XOM", "CVX", "KO"]


def alternating(n, up, down, start=100.0):
    out = [start]
    for i in range(1, n):
        out.append(out[-1] * (1 + (up if i % 2 else down)))
    return out


@pytest.fixture
def seeded(container, calendar, clock):
    start = start_for(calendar, date(2024, 7, 10), 300)
    paths = {
        "SPY": alternating(300, 0.004, -0.003),
        "AAPL": alternating(300, 0.012, -0.006),
        "MSFT": alternating(300, -0.012, 0.006),
        "JPM": alternating(300, 0.01, -0.01),
        "XOM": alternating(300, 0.007, -0.005),
        "CVX": alternating(300, 0.003, -0.004),
        "KO": alternating(300, 0.006, -0.006),
    }
    for symbol, closes in paths.items():
        frame = frame_from_closes(closes, calendar, start=start)
        store_frame(container.db, symbol, frame, clock.now())
    return container


def test_list_strategies(client):
    r = client.get("/api/v1/strategies", headers=token(client, "viewer"))
    assert r.status_code == 200
    body = {s["name"]: s for s in r.json()}
    assert len(body) == 9
    assert body["claude_trader"]["enabled"] is False  # opt-in, paper only
    assert {name for name, strategy in body.items() if strategy["enabled"]} == {
        "trend_following",
        "breakout",
        "relative_strength",
        "momentum",
        "volume",
    }
    assert body["momentum"]["params"]["lookback"] == 126
    assert len(body["momentum"]["params_hash"]) == 64


def test_generate_requires_trader(client, seeded):
    r = client.post("/api/v1/signals/generate", json={}, headers=token(client, "viewer"))
    assert r.status_code == 403


def test_generate_list_and_read(client, seeded):
    auth = token(client, "trader")
    r = client.post(
        "/api/v1/signals/generate",
        json={"date": "2024-07-10", "symbols": SYMBOLS},
        headers=auth,
    )
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["status"] == "finished", job
    assert job["result"]["signals"] == 30 and job["result"]["status"] == "succeeded"
    run_id = job["run_id"]
    assert job["result"]["run_id"] == run_id

    viewer = token(client, "viewer")
    # Jobs are polled at /api/v1/jobs/{id}; the Phase 1 ingestion path still works.
    for path in ("/api/v1/jobs", "/api/v1/ingestion/jobs"):
        polled = client.get(f"{path}/{job['job_id']}", headers=viewer)
        assert polled.status_code == 200 and polled.json()["run_id"] == run_id
    assert client.get("/api/v1/jobs/no-such-job", headers=viewer).status_code == 404
    assert client.get(f"/api/v1/jobs/{job['job_id']}").status_code == 401

    r = client.get(
        "/api/v1/signals", params={"symbol": "aapl", "actionable_only": True}, headers=viewer
    )
    assert r.status_code == 200
    signals = r.json()
    assert signals and all(s["symbol"] == "AAPL" and s["action"] != "hold" for s in signals)
    momentum = next(s for s in signals if s["strategy"] == "momentum")
    assert momentum["action"] == "buy" and momentum["stop"] < momentum["entry"]
    assert momentum["confidence_kind"] == "uncalibrated" and momentum["reason"]
    assert momentum["as_of"].startswith("2024-07-10T20:00:00")

    one = client.get(f"/api/v1/signals/{momentum['id']}", headers=viewer)
    assert one.status_code == 200 and one.json()["indicators"]["atr"] > 0
    assert client.get("/api/v1/signals/999999", headers=viewer).status_code == 404

    held = client.get("/api/v1/signals", params={"action": "hold"}, headers=viewer).json()
    assert held and all(s["entry"] is None for s in held)

    runs = client.get("/api/v1/signals/runs", headers=viewer).json()
    assert runs[0]["id"] == run_id and runs[0]["signals_inserted"] == 30
    run = client.get(f"/api/v1/signals/runs/{run_id}", headers=viewer).json()
    assert run["status"] == "succeeded" and len(run["strategies"]) == 5
    assert client.get("/api/v1/signals/runs/999", headers=viewer).status_code == 404

    with seeded.db.session() as s:
        requested = AuditRepository(s).list(action="signals.requested")
        assert requested and requested[0].actor == "trader"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"date": "2024-07-04"}, 400),  # holiday
        ({"date": "2024-07-11"}, 400),  # not closed yet
        ({"as_of": "2024-07-10T20:00:00"}, 422),  # no UTC offset
        ({"strategies": ["nope"]}, 400),
        ({"symbols": ["BAD SYMBOL!"]}, 422),
        ({"surprise": 1}, 422),
    ],
)
def test_generate_validation(client, seeded, body, code):
    r = client.post("/api/v1/signals/generate", json=body, headers=token(client, "trader"))
    assert r.status_code == code, r.text


def test_signal_filters_validate_inputs(client):
    viewer = token(client, "viewer")
    r = client.get("/api/v1/signals", params={"since": "2024-07-01T00:00:00"}, headers=viewer)
    assert r.status_code == 422
    assert (
        client.get("/api/v1/signals", params={"symbol": "x;y"}, headers=viewer).status_code == 422
    )
    assert (
        client.get("/api/v1/signals", params={"action": "maybe"}, headers=viewer).status_code == 422
    )
    assert client.get("/api/v1/indicators/x;y", headers=viewer).status_code == 422


def test_indicators_endpoint(client, seeded):
    viewer = token(client, "viewer")
    r = client.get("/api/v1/indicators/AAPL", headers=viewer)
    assert r.status_code == 200
    body = r.json()
    assert body["values"]["rsi_14"] is not None and body["benchmark"] == "SPY"
    r = client.get(
        "/api/v1/indicators/AAPL", params={"as_of": "2024-07-01T20:00:00Z"}, headers=viewer
    )
    assert r.json()["bar_ts"].startswith("2024-07-01")
    assert client.get("/api/v1/indicators/ZZZZ", headers=viewer).status_code == 404
    assert client.get("/api/v1/indicators/AAPL").status_code == 401
