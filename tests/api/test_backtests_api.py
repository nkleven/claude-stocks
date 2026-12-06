"""Backtests over HTTP (SYNTHETIC bars): roles, validation, provenance on every figure."""

from datetime import date

import pytest

from backend.backtesting.report import SYNTHETIC_WARNING
from backend.database.repositories.system import AuditRepository
from tests.api.conftest import token
from tests.fixtures import random_walk_frame, start_for, store_frame

SYMBOLS = ["AAPL", "MSFT", "JPM", "XOM"]
PROVENANCE = {
    "backtest_id",
    "start_date",
    "end_date",
    "synthetic_data",
    "data",
    "costs",
    "assumptions",
}


@pytest.fixture
def seeded(container, calendar, clock):
    start = start_for(calendar, date(2024, 7, 10), 450)
    for i, symbol in enumerate(["SPY", *SYMBOLS]):
        frame = random_walk_frame(calendar, 450, seed=40 + i, start=start)
        frame["volume"] *= 40
        store_frame(container.db, symbol, frame, clock.now())
    return container


def _has_provenance(body):
    assert PROVENANCE <= set(body)
    assert body["data"]["first_session"] and body["data"]["last_session"]
    assert body["data"]["providers"] and len(body["data"]["fingerprint_sha256"]) == 64
    assert body["costs"]["half_spread_bps"] == 2.0
    assert body["synthetic_data"] is True and body["assumptions"][0] == SYNTHETIC_WARNING


def test_running_requires_trader_and_reading_requires_login(client, seeded):
    body = {"strategy": "breakout", "start": "2024-03-01", "end": "2024-07-10"}
    viewer = token(client, "viewer")
    for path in ("/api/v1/backtests", "/api/v1/backtests/walk-forward"):
        assert client.post(path, json=body, headers=viewer).status_code == 403
    assert client.post("/api/v1/backtests/compare", json={}, headers=viewer).status_code == 403
    assert client.get("/api/v1/backtests").status_code == 401
    assert client.get("/api/v1/backtests/1").status_code == 401


def test_backtest_run_and_read_back(client, seeded):
    trader = token(client, "trader")
    r = client.post(
        "/api/v1/backtests",
        json={
            "strategy": "breakout",
            "start": "2024-01-02",
            "end": "2024-07-10",
            "symbols": SYMBOLS,
        },
        headers=trader,
    )
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["status"] == "finished", job
    backtest_id = job["run_id"]
    (summary,) = job["result"]["backtests"]
    assert summary["id"] == backtest_id and summary["synthetic_data"] is True

    viewer = token(client, "viewer")
    detail = client.get(f"/api/v1/backtests/{backtest_id}", headers=viewer).json()
    _has_provenance(detail)
    assert detail["status"] == "succeeded" and detail["kind"] == "single"
    assert detail["start_date"] == "2024-01-02" and detail["end_date"] == "2024-07-10"
    assert detail["data"]["coverage"]["AAPL"]["bars"] > 0  # full data block on detail
    assert detail["metrics"]["trades"] == detail["trade_count"]
    assert detail["equity_points"] == detail["data"]["sessions"]
    assert set(detail["benchmarks"]) == {"SPY", "equal_weight_universe"}

    listed = client.get("/api/v1/backtests", params={"strategy": "breakout"}, headers=viewer).json()
    assert [b["backtest_id"] for b in listed] == [backtest_id]
    _has_provenance(listed[0])
    assert "coverage" not in listed[0]["data"] and listed[0]["data"]["symbols_with_data"] == 4

    trades = client.get(f"/api/v1/backtests/{backtest_id}/trades", headers=viewer).json()
    _has_provenance(trades)
    assert trades["total"] == detail["trade_count"] == len(trades["trades"])
    for t in trades["trades"]:
        assert t["side"] == "long" and t["exit_session"] >= t["entry_session"]

    equity = client.get(f"/api/v1/backtests/{backtest_id}/equity", headers=viewer).json()
    _has_provenance(equity)
    assert equity["sample"] == "full_period" and len(equity["points"]) == detail["equity_points"]
    assert equity["points"][-1]["equity"] == pytest.approx(detail["metrics"]["final_equity"])

    with seeded.db.session() as s:
        (requested,) = AuditRepository(s).list(action="backtest.requested")
        assert (
            requested.actor == "trader" and requested.details["request"]["strategy"] == "breakout"
        )
        (completed,) = AuditRepository(s).list(action="backtest.completed")
        assert completed.actor == "trader"


@pytest.mark.parametrize(
    ("body", "code", "message"),
    [
        ({"strategy": "nope"}, 400, "unknown strategy"),
        ({"end": "2024-07-11"}, 400, "after the last completed session"),
        ({"params": {"lookback": 1}}, 400, "invalid parameters"),
        ({"initial_capital": -5}, 422, None),
        ({"symbols": []}, 422, None),
        ({"surprise": True}, 422, None),
    ],
)
def test_backtest_validation(client, seeded, body, code, message):
    payload = {"strategy": "momentum", "start": "2024-03-01", "end": "2024-07-10", **body}
    r = client.post("/api/v1/backtests", json=payload, headers=token(client, "trader"))
    assert r.status_code == code, r.text
    if message:
        assert message in r.json()["detail"]
    with seeded.db.session() as s:  # rejected requests are not queued or audited
        assert not AuditRepository(s).list(action="backtest.requested")


def test_walk_forward_over_http(client, seeded):
    trader = token(client, "trader")
    r = client.post(
        "/api/v1/backtests/walk-forward",
        json={
            "strategy": "breakout",
            "start": "2024-01-02",
            "end": "2024-07-10",
            "symbols": SYMBOLS,
            "param_grid": {"channel": [10, 20]},
            "train_sessions": 60,
            "test_sessions": 20,
        },
        headers=trader,
    )
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["status"] == "finished", job
    viewer = token(client, "viewer")
    detail = client.get(f"/api/v1/backtests/{job['run_id']}", headers=viewer).json()
    _has_provenance(detail)
    assert detail["kind"] == "walk_forward" and detail["verdict"] in ("rejected", "not_rejected")
    assert detail["trials"] == 6 and len(detail["windows"]) == 3
    assert detail["metrics"]["sample"] == "out_of_sample"
    equity = client.get(f"/api/v1/backtests/{job['run_id']}/equity", headers=viewer).json()
    assert equity["sample"] == "out_of_sample" and len(equity["points"]) == 60

    r = client.post(
        "/api/v1/backtests/walk-forward",
        json={
            "strategy": "breakout",
            "start": "2024-01-02",
            "end": "2024-07-10",
            "train_sessions": 5,
        },
        headers=trader,
    )
    assert r.status_code == 422


def test_compare_over_http(client, seeded):
    r = client.post(
        "/api/v1/backtests/compare",
        json={
            "start": "2024-04-01",
            "end": "2024-07-10",
            "strategies": ["breakout", "volume"],
            "symbols": SYMBOLS,
        },
        headers=token(client, "trader"),
    )
    assert r.status_code == 202, r.text
    job = r.json()
    group = job["result"]["group_id"]
    rows = client.get(
        "/api/v1/backtests", params={"group_id": group}, headers=token(client, "viewer")
    ).json()
    assert sorted(b["strategy"] for b in rows) == ["breakout", "volume"]
    for row in rows:
        _has_provenance(row)


def test_failed_job_is_reported(client, seeded):
    r = client.post(
        "/api/v1/backtests",
        json={
            "strategy": "momentum",
            "start": "2024-03-01",
            "end": "2024-07-10",
            "symbols": ["ZZZZ"],
        },
        headers=token(client, "trader"),
    )
    assert r.status_code == 202
    job = r.json()
    assert job["status"] == "failed" and "no stored bars" in job["error"]
    viewer = token(client, "viewer")
    (row,) = client.get("/api/v1/backtests", params={"status": "failed"}, headers=viewer).json()
    assert (
        row["metrics"] is None
        and row["synthetic_data"] is None
        and "no stored bars" in row["error"]
    )


def test_unknown_backtest(client, seeded):
    viewer = token(client, "viewer")
    for suffix in ("", "/trades", "/equity"):
        assert client.get(f"/api/v1/backtests/999{suffix}", headers=viewer).status_code == 404
