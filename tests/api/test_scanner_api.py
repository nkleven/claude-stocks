"""Scanner endpoints. SYNTHETIC bars only."""

from __future__ import annotations

from tests.api.conftest import token


def test_scanner_api_roles_and_empty_run(client, container):
    viewer, trader = token(client, "viewer"), token(client, "trader")
    assert client.get("/api/v1/scanner/latest", headers=viewer).status_code == 404
    assert client.post("/api/v1/scanner/run", headers=viewer).status_code == 403
    assert (
        client.post("/api/v1/scanner/run?as_of=2024-07-10T12:00:00", headers=trader).status_code
        == 422
    )
    run = client.post("/api/v1/scanner/run", headers=trader).json()
    assert run["status"] == "succeeded" and run["candidates"] == []
    assert run["triggered_by"] == "trader"
    latest = client.get("/api/v1/scanner/latest", headers=viewer).json()
    assert latest["id"] == run["id"]
    assert client.get(f"/api/v1/scanner/runs/{run['id']}", headers=viewer).status_code == 200
    assert client.get("/api/v1/scanner/runs/999999", headers=viewer).status_code == 404
    assert len(client.get("/api/v1/scanner/runs", headers=viewer).json()) == 1
    assert client.get("/api/v1/scanner/symbols/AAPL", headers=viewer).json() == []
