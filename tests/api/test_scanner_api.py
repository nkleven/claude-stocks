"""Scanner endpoints. SYNTHETIC bars only."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from backend.database.models import ScannerCandidate, ScannerEvaluation, ScannerRun
from tests.api.conftest import token

ROOT = "/api/v1/scanner"


def test_scanner_api_roles_and_empty_run(client, container):
    viewer, trader = token(client, "viewer"), token(client, "trader")
    assert client.get("/api/v1/scanner/latest", headers=viewer).status_code == 404
    assert client.post("/api/v1/scanner/run", headers=viewer).status_code == 403
    assert (
        client.post("/api/v1/scanner/run?as_of=2024-07-10T12:00:00", headers=trader).status_code
        == 422
    )
    run = client.post("/api/v1/scanner/run", headers=trader).json()
    assert run["status"] == "failed" and run["candidates"] == []
    assert run["triggered_by"] == "trader"
    assert client.get("/api/v1/scanner/latest", headers=viewer).status_code == 404
    assert client.get(f"/api/v1/scanner/runs/{run['id']}", headers=viewer).status_code == 200
    assert client.get("/api/v1/scanner/runs/999999", headers=viewer).status_code == 404
    assert len(client.get("/api/v1/scanner/runs", headers=viewer).json()) == 1
    assert client.get("/api/v1/scanner/symbols/AAPL", headers=viewer).json() == []


@pytest.fixture
def scans(container):
    """Persist SYNTHETIC candidate snapshots without running a strategy."""
    ids = []
    with container.db.session() as s:
        for day, state in [(8, "succeeded"), (9, "partial"), (10, "failed")]:
            run = ScannerRun(
                as_of=container.clock.now(),
                session_date=date(2024, 7, day),
                status=state,
                triggered_by="test",
                config_sha256=container.trading.sha256,
                created_at=container.clock.now(),
                finished_at=container.clock.now(),
                candidate_count=2 if state != "failed" else 0,
                synthetic_data=True,
            )
            s.add(run)
            s.flush()
            ids.append(run.id)
            if state == "failed":
                continue
            for rank, (symbol, score, strategy) in enumerate(
                [("AAA", 70 + day, "momentum"), ("BBB", 90, "breakout")], 1
            ):
                s.add(
                    ScannerCandidate(
                        run_id=run.id,
                        rank=rank,
                        symbol=symbol,
                        price=100,
                        bar_ts=container.clock.now(),
                        strategy=strategy,
                        score=score,
                        entry=100,
                        stop=95,
                        target=110,
                        risk_reward=2,
                        holding_sessions=5,
                        reason="SYNTHETIC test snapshot",
                    )
                )
                s.add(
                    ScannerEvaluation(
                        run_id=run.id,
                        symbol=symbol,
                        status="eligible" if rank == 1 else "excluded",
                        snapshot={
                            "status": "eligible" if rank == 1 else "excluded",
                            "reasons": [] if rank == 1 else ["test exclusion"],
                        },
                    )
                )
    return ids


def test_scanner_history_filters_and_legacy_routes(client, scans):
    viewer = token(client, "viewer")
    latest = client.get(f"{ROOT}/latest", headers=viewer).json()
    assert latest["id"] == scans[1]  # Failed attempts never replace a usable snapshot.
    history = client.get(
        f"{ROOT}/history?start=2024-07-08&end=2024-07-09&limit=1&offset=1",
        headers=viewer,
    ).json()
    assert [r["id"] for r in history["items"]] == [scans[0]]
    assert history["limit"] == 1 and history["offset"] == 1
    filtered = client.get(f"{ROOT}/history?status=failed", headers=viewer).json()
    assert [r["id"] for r in filtered["items"]] == [scans[2]]
    legacy = client.get(f"{ROOT}/runs?status=partial", headers=viewer).json()
    assert [r["id"] for r in legacy] == [scans[1]]
    assert client.get(f"{ROOT}/status", headers=viewer).json()["execution_enabled"] is False
    assert client.get(f"{ROOT}/market-regime", headers=viewer).status_code == 200


def test_candidates_filter_sort_and_exact_run_details(client, scans):
    viewer = token(client, "viewer")
    result = client.get(f"{ROOT}/candidates?sort_by=score&order=desc&limit=1", headers=viewer)
    assert result.status_code == 200, result.text
    page = result.json()
    assert page["run_id"] == scans[1] and page["total"] == 2
    assert [c["symbol"] for c in page["items"]] == ["BBB"]
    filtered = client.get(
        f"{ROOT}/candidates?run_id={scans[0]}&strategy=momentum&min_score=78",
        headers=viewer,
    ).json()
    assert [c["symbol"] for c in filtered["items"]] == ["AAA"]
    assert filtered["items"][0]["score"] == 78
    detail = client.get(f"{ROOT}/candidates/aaa?run_id={scans[0]}", headers=viewer).json()
    assert detail["run_id"] == scans[0] and detail["score"] == 78
    assert [item["run_id"] for item in detail["history"]] == [scans[0]]
    assert client.get(f"{ROOT}/candidates/AAA?run_id={scans[2]}", headers=viewer).status_code == 404
    assert client.get(f"{ROOT}/candidates/ZZZ", headers=viewer).status_code == 404
    assert client.get(f"{ROOT}/candidates?run_id=999999", headers=viewer).status_code == 404
    legacy = client.get(f"{ROOT}/symbols/aaa", headers=viewer).json()
    assert len(legacy) == 2 and legacy[0]["symbol"] == "AAA"
    bounded = client.get(f"{ROOT}/symbols/aaa?run_id={scans[0]}", headers=viewer).json()
    assert [item["run_id"] for item in bounded] == [scans[0]]


def test_evaluations_pagination_filter_and_missing_run(client, scans):
    viewer = token(client, "viewer")
    page = client.get(f"{ROOT}/runs/{scans[0]}/evaluations?limit=1&offset=1", headers=viewer).json()
    assert page["total"] == 2 and page["items"][0]["symbol"] == "BBB"
    filtered = client.get(
        f"{ROOT}/runs/{scans[0]}/evaluations?status=excluded", headers=viewer
    ).json()
    assert filtered["total"] == 1 and filtered["items"][0]["status"] == "excluded"
    assert client.get(f"{ROOT}/runs/999999/evaluations", headers=viewer).status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "/history?start=2024-07-10&end=2024-07-01",
        "/history?status=unknown",
        "/history?offset=-1",
        "/history?limit=501",
        "/runs/0",
        "/runs/1/evaluations?status=unknown",
        "/candidates?sort_by=unknown",
        "/candidates?order=unknown",
        "/candidates?min_score=101",
        "/candidates?run_id=0",
        "/candidates/INVALID%24",
        "/symbols/INVALID%24",
        "/market-regime?as_of=2024-07-10T12:00:00",
    ],
)
def test_invalid_read_queries_return_validation_errors(client, path):
    assert client.get(f"{ROOT}{path}", headers=token(client, "viewer")).status_code == 422


def test_scanner_config_is_admin_only_and_never_changes_risk(client, container):
    viewer, trader, admin = (token(client, role) for role in ("viewer", "trader", "admin"))
    before = container.trading.config.model_dump(mode="json")
    settings = client.get(f"{ROOT}/config", headers=viewer).json()
    changed = {**settings, "min_score": 67, "top_n": 12}
    for role in (viewer, trader):
        assert client.put(f"{ROOT}/config", headers=role, json=changed).status_code == 403
    for invalid in (
        {**changed, "risk": {"risk_per_trade_pct": 1}},
        {**changed, "top_n": 21},
        {**changed, "weights": {"trend": 100}},
        {**changed, "min_price": 100, "max_price": 5},
    ):
        assert client.put(f"{ROOT}/config", headers=admin, json=invalid).status_code == 422
        assert client.get(f"{ROOT}/config", headers=viewer).json() == settings
    result = client.put(f"{ROOT}/config", headers=admin, json=changed)
    assert result.status_code == 200, result.text
    assert result.json() == changed
    assert client.get(f"{ROOT}/config", headers=viewer).json() == changed
    assert container.trading.config.model_dump(mode="json") == before


def test_run_idempotence_rerun_background_and_future_validation(client, container):
    trader = token(client, "trader")
    first = client.post(f"{ROOT}/run", headers=trader).json()
    assert client.post(f"{ROOT}/run", headers=trader).json()["id"] == first["id"]
    repeated = client.post(f"{ROOT}/run?rerun=true", headers=trader).json()
    assert repeated["id"] != first["id"]
    job = client.post(f"{ROOT}/run?background=true", headers=trader)
    assert job.status_code == 202
    assert job.json()["run_id"] == first["id"]
    assert job.json()["result"]["status"] == "failed"
    future = (container.clock.now() + timedelta(days=1)).isoformat()
    result = client.post(f"{ROOT}/run", params={"as_of": future}, headers=trader)
    assert result.status_code == 422
    assert result.json()["detail"]["code"] == "invalid_timestamp"


def test_performance_preserves_honest_unavailable_result(client):
    result = client.get(f"{ROOT}/performance", headers=token(client, "viewer"))
    assert result.status_code == 200, result.text
    accuracy = result.json()["model_accuracy"]
    assert accuracy["status"] == "unavailable_no_resolved_predictions"
    assert accuracy["observations"] == 0 and accuracy["brier_score"] is None
    assert result.json()["strategy_performance"]["status"].startswith("unavailable")


def test_recovery_requires_admin_and_maps_recovery_conflicts(client, container, scans):
    with container.db.session() as s:
        pending = ScannerRun(
            as_of=container.clock.now(),
            session_date=date(2024, 7, 10),
            status="running",
            triggered_by="test",
            config_sha256=container.trading.sha256,
            created_at=container.clock.now(),
        )
        s.add(pending)
        s.flush()
        run_id = pending.id
    for role in ("viewer", "trader"):
        denied = client.post(f"{ROOT}/runs/{run_id}/recover", headers=token(client, role))
        assert denied.status_code == 403
    admin = token(client, "admin")
    assert client.post(f"{ROOT}/runs/999999/recover", headers=admin).status_code == 404
    for existing in (scans[0], run_id):
        refused = client.post(f"{ROOT}/runs/{existing}/recover", headers=admin)
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "recovery_refused"
    abandoned_after = container.scanner.get_config().abandoned_after_hours
    with container.db.session() as s:
        pending = s.get(ScannerRun, run_id)
        assert pending.status == "running"
        pending.created_at -= timedelta(hours=abandoned_after + 1)
    recovered = client.post(f"{ROOT}/runs/{run_id}/recover", headers=admin)
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["id"] == run_id and recovered.json()["status"] == "failed"
    persisted = client.get(f"{ROOT}/runs/{run_id}", headers=admin).json()
    assert persisted["finished_at"] is not None
    assert "abandoned" in persisted["error"]


@pytest.mark.parametrize(
    "path",
    ["/status", "/history", "/config", "/market-regime", "/performance", "/candidates"],
)
def test_scanner_reads_require_authentication(client, path):
    assert client.get(f"{ROOT}{path}").status_code == 401
