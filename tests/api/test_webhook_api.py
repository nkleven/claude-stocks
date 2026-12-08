from sqlalchemy import select

from backend.core.credentials import PlatformCredentials
from backend.database.models import AuditEvent, PlatformSecret
from tests.api.conftest import token
from tests.api.test_setup_api import setup_app as setup_app

PATH = "/api/v1/notifications/webhook"


def test_versioned_webhook_is_vault_only_hot_loaded_audited_and_admin_only(setup_app):
    client, app, admin = setup_app
    c = app.state.paper_runtime.current
    payload = {
        "expected_version": 0,
        "reason": "Connect the synthetic test webhook.",
        "format": "generic",
        "url": "https://hooks.example.invalid/secret-test-endpoint",
        "authorization": "Bearer synthetic-webhook-auth",
    }
    viewer = token(client, "viewer")
    assert client.post(PATH, json=payload, headers=viewer).status_code == 403
    response = client.post(PATH, json=payload, headers=admin)
    assert response.status_code == 200, response.text
    body = client.get(PATH, headers=viewer).json()
    assert body == {"version": 1, "configured": True, "format": "generic"}
    assert "secret-test-endpoint" not in str(body) and "synthetic-webhook-auth" not in str(body)
    saved = PlatformCredentials(c.db, c.vault, c.clock, "paper").read("notifications.webhook")
    assert saved.values["authorization"] == payload["authorization"]
    with c.db.session() as s:
        row = s.get(PlatformSecret, "notifications.webhook")
        assert (
            payload["url"] not in row.ciphertext and payload["authorization"] not in row.ciphertext
        )
        audit = s.scalar(select(AuditEvent).where(AuditEvent.action == "credentials.saved"))
        assert audit.actor == "admin" and "secret-test-endpoint" not in str(audit.details)
    assert client.post(PATH, json=payload, headers=admin).status_code == 409
    cleared = client.post(
        PATH,
        json={
            "expected_version": 1,
            "reason": "Remove the test destination.",
            "clear": True,
        },
        headers=admin,
    )
    assert cleared.status_code == 200
    assert not client.get(PATH, headers=admin).json()["configured"]
