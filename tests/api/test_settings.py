import pytest
from sqlalchemy import select

from backend.core.config import LIVE_TRADING_CONFIRMATION_PHRASE, load_settings
from backend.core.errors import ConfigurationError
from backend.database.models import PaperSettingsVersion
from backend.database.repositories.system import AuditRepository
from tests.api.conftest import JWT, token


def test_roles_cannot_write_settings_without_admin(client):
    for role in ("viewer", "trader"):
        headers = token(client, role)
        assert client.get("/api/v1/settings", headers=headers).status_code == 200
        assert (
            client.post(
                "/api/v1/settings",
                headers=headers,
                json={"expected_version": 0, "patch": {}, "reason": "Not authorized"},
            ).status_code
            == 403
        )
    assert client.get("/api/v1/settings").status_code == 401


def test_api_applies_settings_without_restart_and_preserves_resources_and_keys(client, container):
    headers = token(client, "admin")
    encrypted = container.vault.encrypt("test-value", "hot-settings-test")
    preview = client.post(
        "/api/v1/settings/preview",
        headers=headers,
        json={"expected_version": 0, "patch": {"risk": {"max_open_positions": 3}}},
    )
    assert preview.status_code == 200
    assert preview.json()["changes"] == [
        {"path": "risk.max_open_positions", "before": 5, "after": 3}
    ]
    response = client.post(
        "/api/v1/settings",
        headers=headers,
        json={
            "expected_version": 0,
            "patch": {"risk": {"max_open_positions": 3}},
            "reason": "A more conservative paper account",
        },
    )
    assert response.status_code == 200
    current = client.get("/api/v1/system/config", headers=headers)
    assert current.json()["config"]["risk"]["max_open_positions"] == 3
    fresh = client.app.state.container
    assert fresh is not container
    assert fresh.broker is container.broker and fresh.cache is container.cache
    assert fresh.db is container.db and fresh.jobs is container.jobs
    assert fresh.vault.decrypt(encrypted, "hot-settings-test") == "test-value"
    assert fresh.ai._key == container.ai._key
    assert fresh.ai.key_persistent == container.ai.key_persistent
    rendered = client.app.state.metrics.render(fresh).decode()
    assert f'config_sha256="{fresh.trading.sha256[:12]}"' in rendered
    with container.db.session() as s:
        applied = AuditRepository(s).list(action="settings.applied")
        assert len(applied) == 1 and applied[0].actor == "system"
        assert applied[0].details["config_sha256"] == current.json()["sha256"]
    stale = client.post(
        "/api/v1/settings",
        headers=headers,
        json={"expected_version": 0, "patch": {}, "reason": "An old browser tab"},
    )
    assert stale.status_code == 409
    assert (
        client.post(
            "/api/v1/settings/rollback/0",
            headers=headers,
            json={"expected_version": 1, "reason": "Restore reviewed repository defaults"},
        ).status_code
        == 200
    )
    state = client.get("/api/v1/settings", headers=headers).json()
    assert state["version"] == 2 and state["config"]["risk"]["max_open_positions"] == 5


def test_risk_profiles_and_unsafe_input_have_honest_api_results(client):
    headers = token(client, "admin")
    profiles = client.get("/api/v1/settings/profiles", headers=headers).json()
    assert {p["name"] for p in profiles} == {"conservative", "balanced", "active"}
    result = client.post(
        "/api/v1/settings/profiles/active",
        headers=headers,
        json={"expected_version": 0, "reason": "Select the bounded Active profile"},
    )
    assert result.status_code == 200
    state = client.get("/api/v1/settings", headers=headers).json()
    assert state["config"]["risk"]["max_open_positions"] == 8
    assert state["config"]["risk"]["max_gross_exposure_pct"] == 0.6
    invalid = client.post(
        "/api/v1/settings",
        headers=headers,
        json={
            "expected_version": 1,
            "patch": {"risk": {"require_stop_loss": False}},
            "reason": "Invalid paper controls",
        },
    )
    assert invalid.status_code == 422
    versions = client.get("/api/v1/settings/versions", headers=headers).json()
    assert len(versions) == 1


def test_rollback_preview_replaces_the_overlay_without_writing_a_version(client):
    headers = token(client, "admin")
    for version, patch in enumerate(
        (
            {"risk": {"max_open_positions": 3}},
            {"risk": {"max_open_positions": 2, "max_daily_loss_pct": 0.01}},
        )
    ):
        assert (
            client.post(
                "/api/v1/settings",
                headers=headers,
                json={
                    "expected_version": version,
                    "patch": patch,
                    "reason": "Review tighter risk",
                },
            ).status_code
            == 200
        )
    preview = client.post(
        "/api/v1/settings/rollback/1/preview",
        headers=headers,
        json={"expected_version": 2},
    )
    assert preview.status_code == 200
    assert preview.json()["config"]["risk"]["max_open_positions"] == 3
    assert preview.json()["config"]["risk"]["max_daily_loss_pct"] == 0.015
    assert len(client.get("/api/v1/settings/versions", headers=headers).json()) == 2
    assert (
        client.get("/api/v1/settings", headers=headers).json()["config"]["risk"][
            "max_open_positions"
        ]
        == 2
    )


def test_paper_overlay_and_hot_rebuild_cannot_apply_in_valid_live_mode(client, container):
    headers = token(client, "admin")
    assert (
        client.post(
            "/api/v1/settings",
            headers=headers,
            json={
                "expected_version": 0,
                "patch": {"risk": {"max_open_positions": 3}},
                "reason": "A paper-only overlay",
            },
        ).status_code
        == 200
    )
    container.settings = load_settings(
        _env_file=None,
        environment="test",
        database_url=container.db.url,
        redis_url=None,
        jwt_secret=JWT,
        broker="alpaca",
        trading_mode="live",
        live_trading_enabled=True,
        live_trading_confirmation=LIVE_TRADING_CONFIRMATION_PHRASE,
        alpaca_live_api_key_id="synthetic-live-test-id",
        alpaca_live_api_secret_key="synthetic-live-test-secret",
    )
    state = client.get("/api/v1/settings", headers=headers).json()
    assert not state["writable"] and state["config"]["risk"]["max_open_positions"] == 5
    for path in ("/api/v1/settings", "/api/v1/settings/rollback/0"):
        response = client.post(
            path,
            headers=headers,
            json={
                "expected_version": 1,
                "reason": "Live must refuse paper automation",
                **({"patch": {}} if path.endswith("settings") else {}),
            },
        )
        assert response.status_code == 403
    with pytest.raises(ConfigurationError, match="paper-only"):
        container.reconfigured(container.trading)
    with container.db.session() as s:
        assert len(list(s.scalars(select(PaperSettingsVersion)))) == 1
        assert AuditRepository(s).list(action="settings.applied") == []


def test_settings_that_stop_validating_keep_emergency_and_recovery_routes_working(
    client, container
):
    """A redeploy that tightens the installation config below a saved overlay (or any
    other refresh failure) must not turn every request into a 500."""
    admin = token(client, "admin")
    saved = client.post(
        "/api/v1/settings",
        headers=admin,
        json={
            "expected_version": 0,
            "patch": {"risk": {"max_risk_per_trade_pct": 0.004}},
            "reason": "Less risk per trade",
        },
    )
    assert saved.status_code == 200, saved.text
    runtime = client.app.state.paper_runtime
    base = runtime.base
    risk = base.config.risk.model_copy(update={"max_risk_per_trade_pct": 0.003})
    runtime.base = base.model_copy(update={"config": base.config.model_copy(update={"risk": risk})})
    trader = token(client, "trader")
    activated = client.post(
        "/api/v1/risk/kill-switch/activate",
        headers=trader,
        json={"reason": "Stop entries while the settings are repaired"},
    )
    assert activated.status_code == 200, activated.text
    assert activated.json()["kill_switch"] is True
    state = client.get("/api/v1/settings", headers=admin)
    assert state.status_code == 200
    body = state.json()
    assert "installation ceiling" in body["overlay_error"]
    assert "installation ceiling" in body["apply_error"]
    assert client.get("/api/v1/setup", headers=admin).status_code == 200
    rollback = client.post(
        "/api/v1/settings/rollback/0",
        headers=admin,
        json={"expected_version": 1, "reason": "Return to the installation defaults"},
    )
    assert rollback.status_code == 200, rollback.text
    assert client.get("/api/v1/settings", headers=admin).json()["apply_error"] is None
    with container.db.session() as s:
        failures = AuditRepository(s).list(action="settings.apply_failed")
        assert len(failures) == 1  # recorded once, not on every request


def test_a_process_start_does_not_audit_an_unchanged_settings_apply(client):
    headers = token(client, "admin")
    client.post(
        "/api/v1/settings",
        headers=headers,
        json={"expected_version": 0, "patch": {}, "reason": "An empty reviewed version"},
    )
    client.app.state.paper_runtime.version = None  # as in a freshly started process
    client.get("/api/v1/settings", headers=headers)
    with client.app.state.container.db.session() as s:
        applied = AuditRepository(s).list(action="settings.applied")
    assert applied == []
