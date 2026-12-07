"""Organization endpoints: secrets are write-only, other tenants answer 404."""

from __future__ import annotations

from tests.api.conftest import token

KEY, SECRET = "PAPERKEYZZZZ9999", "super-secret-value-123"


def test_org_api_isolation_and_write_only_secrets(client):
    admin, trader, viewer = (token(client, u) for u in ("admin", "trader", "viewer"))
    r = client.post(
        "/api/v1/orgs", headers=trader, json={"slug": "team-one", "name": "T", "owner": "trader"}
    )
    assert r.status_code == 403
    org = client.post(
        "/api/v1/orgs", headers=admin, json={"slug": "team-one", "name": "T", "owner": "trader"}
    ).json()
    oid = org["id"]
    r = client.put(
        f"/api/v1/orgs/{oid}/broker-connections",
        headers=trader,
        json={"environment": "paper", "key_id": KEY, "secret": SECRET},
    )
    assert r.status_code == 200
    for body in (r.text, client.get(f"/api/v1/orgs/{oid}/broker-connections", headers=trader).text):
        assert KEY not in body and SECRET not in body
    # Not a member: the organization does not exist for this user.
    assert client.get(f"/api/v1/orgs/{oid}", headers=viewer).status_code == 404
    assert client.get(f"/api/v1/orgs/{oid}/broker-connections", headers=viewer).status_code == 404
    assert client.get("/api/v1/orgs", headers=viewer).json() == []
    # Loosening a limit is refused.
    r = client.put(
        f"/api/v1/orgs/{oid}/risk", headers=trader, json={"overrides": {"max_open_positions": 50}}
    )
    assert r.status_code == 422
    r = client.put(
        f"/api/v1/orgs/{oid}/risk", headers=trader, json={"overrides": {"max_open_positions": 2}}
    )
    assert r.status_code == 200 and r.json()["effective"]["max_open_positions"] == 2
