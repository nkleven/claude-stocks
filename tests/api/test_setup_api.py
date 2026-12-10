"""First-run API: actual paper readiness, vault-only secrets and atomic human consent."""

from dataclasses import replace

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.api.app import create_app
from backend.container import AppContainer
from backend.core.config import load_settings
from backend.core.credentials import PlatformCredentials
from backend.core.enums import Capability, TradingMode
from backend.core.errors import RiskControlStateError
from backend.core.provenance import document_fingerprint
from backend.database.models import Order, SetupState, User
from backend.database.repositories.system import AuditRepository
from tests.api.conftest import PASSWORDS, token
from tests.unit.test_brokers import order_json

PATH = "/api/v1/setup"
REASON = "Review and confirm this first-run paper configuration."


@pytest.fixture
def setup_app(container, db, tmp_path):
    settings = load_settings(
        _env_file=None,
        **{
            **container.settings.model_dump(),
            "credential_encryption_keys": Fernet.generate_key().decode(),
            "simulated_broker_state_path": tmp_path / "paper.json",
            "csv_data_dir": tmp_path,
        },
    )
    config = container.trading.config.model_copy(
        update={
            "data": container.trading.config.data.model_copy(
                update={"routing": {Capability.BARS: "csv"}}
            )
        }
    )
    loaded = container.trading.model_copy(
        update={"config": config, "sha256": document_fingerprint(config.model_dump(mode="json"))}
    )
    with db.session() as s:
        s.delete(s.get(SetupState, 1))
    c = AppContainer.build(
        settings,
        trading=loaded,
        clock=container.clock,
        db=db,
        cache=container.cache,
        configure_logs=False,
    )
    app = create_app(c)
    with TestClient(app) as client:
        yield client, app, token(client, "admin")
        current = app.state.paper_runtime.current
        if current.broker is not None:
            current.broker.close()
        if current.registry is not c.registry:
            current.registry.close()
    c.jobs.shutdown()
    c.registry.close()


def state(client, headers):
    response = client.get(PATH, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def acknowledge(client, headers, section, *, skipped=False):
    response = client.post(
        f"{PATH}/steps/{section}",
        headers=headers,
        json={
            "expected_version": state(client, headers)["version"],
            "reason": REASON,
            "skipped": skipped,
        },
    )
    assert response.status_code == 200, response.text


def connect(client, headers):
    before = state(client, headers)
    response = client.post(
        f"{PATH}/connection",
        headers=headers,
        json={
            "broker": "simulated",
            "expected_credential_version": before["credential_versions"].get("paper-broker", 0),
            "expected_setup_version": before["version"],
            "expected_runs": before["active_runs"],
            "confirmation": "CONNECT PAPER ACCOUNT",
            "reason": REASON,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def review(client, headers):
    before = state(client, headers)
    return {
        "expected_version": before["version"],
        "expected_credentials": before["credential_versions"],
        "expected_config_sha256": before["config_sha256"],
        "expected_paper_run_id": before["paper_run_id"],
        "reason": REASON,
    }


def ready(client, headers):
    acknowledge(client, headers, "mfa", skipped=True)
    connect(client, headers)
    for section in ("providers", "notifications", "risk", "strategies"):
        acknowledge(client, headers, section, skipped=section in ("providers", "notifications"))
    return review(client, headers)


def test_setup_can_resume_after_password_change_without_unlocking_other_pending_routes(
    setup_app, db
):
    client, _, admin = setup_app
    with db.session() as s:
        user = s.scalar(select(User).where(User.username == "admin"))
        user.must_change_password = True
    assert state(client, admin)["password_change_required"]
    assert client.get("/api/v1/settings", headers=admin).status_code == 403
    response = client.post(
        f"{PATH}/steps/mfa",
        headers=admin,
        json={"expected_version": 0, "reason": REASON, "skipped": True},
    )
    assert response.status_code == 403
    changed = client.post(
        "/api/v1/auth/password",
        headers=admin,
        json={"current_password": PASSWORDS["admin"], "new_password": "New-Admin-Passw0rd-42!"},
    )
    assert changed.status_code == 200, changed.text
    current = {"Authorization": f"Bearer {changed.json()['access_token']}"}
    assert not state(client, current)["password_change_required"]
    acknowledge(client, current, "mfa", skipped=True)
    assert state(client, current)["progress"] == {"mfa": True}
    assert state(client, current)["completed_at"] is None


def test_real_setup_start_is_atomic_audited_and_places_no_orders(setup_app, db):
    client, app, admin = setup_app
    payload = ready(client, admin)
    assert not app.state.paper_runtime.current.autopilot.status()["entries_allowed"]
    response = client.post(f"{PATH}/start", headers=admin, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "running"
    assert state(client, admin)["completed_at"] is not None
    with db.session() as s:
        assert list(s.scalars(select(Order))) == []
        audit = AuditRepository(s)
        completed = audit.list(action="setup.completed")
        assert len(completed) == 1 and completed[0].actor == "admin"
        assert completed[0].details["paper_run_id"] == payload["expected_paper_run_id"]
        assert set(completed[0].details["skipped_steps"]) == {"mfa", "providers", "notifications"}
        assert audit.list(action="autopilot.resumed")[0].actor == "admin"
    assert client.post(f"{PATH}/start", headers=admin, json=payload).status_code == 409


@pytest.mark.parametrize("changed", [{"trading_blocked": True}, {"status": "SUSPENDED"}])
def test_start_refuses_an_account_that_became_unavailable_after_connection(
    setup_app, db, monkeypatch, changed
):
    client, app, admin = setup_app
    payload = ready(client, admin)
    broker = app.state.paper_runtime.current.broker
    account = broker.get_account()
    monkeypatch.setattr(broker, "get_account", lambda: replace(account, **changed))
    response = client.post(f"{PATH}/start", headers=admin, json=payload)
    assert response.status_code == 409, response.text
    assert "active" in response.json()["detail"].lower()
    with db.session() as s:
        assert s.get(SetupState, 1).completed_at is None
        assert AuditRepository(s).list(action="setup.completed") == []
        assert AuditRepository(s).list(action="autopilot.resumed") == []


@pytest.mark.parametrize("role", ["viewer", "trader"])
def test_setup_changes_require_admin_but_progress_is_readable(setup_app, role):
    client, _, _ = setup_app
    headers = token(client, role)
    assert state(client, headers)["version"] == 0
    response = client.post(
        f"{PATH}/steps/mfa",
        headers=headers,
        json={"expected_version": 0, "reason": REASON, "skipped": True},
    )
    assert response.status_code == 403
    assert state(client, headers)["version"] == 0


@pytest.mark.parametrize("failure", ["mfa", "unfinished", "kill", "credentials", "settings"])
def test_start_rechecks_real_state_and_rolls_back_completion(setup_app, db, failure):
    client, app, admin = setup_app
    payload = ready(client, admin)
    c = app.state.paper_runtime.current
    if failure in ("mfa", "unfinished"):
        with db.session() as s:
            setup = s.get(SetupState, 1)
            setup.progress = {
                key: (False if key == "mfa" else value)
                for key, value in setup.progress.items()
                if failure != "unfinished" or key != "strategies"
            }
    elif failure == "kill":
        c.risk.activate_kill_switch("admin", "Test that setup cannot bypass the kill switch.")
    elif failure == "credentials":
        payload["expected_credentials"] = {"paper-broker": 999}
    else:
        payload["expected_config_sha256"] = "0" * 64
    response = client.post(f"{PATH}/start", headers=admin, json=payload)
    assert response.status_code == 409, response.text
    with db.session() as s:
        assert s.get(SetupState, 1).completed_at is None
        assert AuditRepository(s).list(action="setup.completed") == []
        assert AuditRepository(s).list(action="autopilot.resumed") == []


def test_failure_after_resume_rolls_back_both_setup_consent_and_requested_state(
    setup_app, db, monkeypatch
):
    client, app, admin = setup_app
    payload = ready(client, admin)
    autopilot = app.state.paper_runtime.current.autopilot
    change = autopilot.change

    def interrupted(*args, **kwargs):
        change(*args, **kwargs)
        raise RiskControlStateError("Activation was interrupted before commit. Try again.")

    monkeypatch.setattr(autopilot, "change", interrupted)
    response = client.post(f"{PATH}/start", headers=admin, json=payload)
    assert response.status_code == 409, response.text
    with db.session() as s:
        assert s.get(SetupState, 1).completed_at is None
        assert AuditRepository(s).list(action="setup.completed") == []
        assert AuditRepository(s).list(action="autopilot.resumed") == []
    assert not autopilot.status()["entries_allowed"]


def test_required_admin_mfa_cannot_be_skipped_through_setup(setup_app):
    client, app, admin = setup_app
    c = app.state.paper_runtime.current
    c.settings = c.settings.model_copy(update={"require_admin_mfa": True})
    assert state(client, admin)["mfa_required"]
    response = client.post(
        f"{PATH}/steps/mfa",
        headers=admin,
        json={"expected_version": 0, "reason": REASON, "skipped": True},
    )
    assert response.status_code == 403
    assert client.post("/api/v1/auth/mfa/setup", headers=admin).status_code == 200
    assert not state(client, admin)["mfa_enabled"]


@pytest.mark.parametrize(
    "endpoint", ["connection", "steps/risk", "providers/polygon", "email", "start"]
)
def test_every_setup_mutation_refuses_live_before_broker_access(setup_app, monkeypatch, endpoint):
    client, app, admin = setup_app
    start = ready(client, admin)
    c = app.state.paper_runtime.current
    c.settings = c.settings.model_copy(update={"trading_mode": TradingMode.LIVE})

    def forbidden_read():
        raise AssertionError("A live-mode setup mutation must not reach a broker.")

    monkeypatch.setattr(c.broker, "get_account", forbidden_read)
    assert not state(client, admin)["writable"]
    payloads = {
        "connection": {
            "broker": "simulated",
            "expected_credential_version": 1,
            "expected_setup_version": start["expected_version"],
            "expected_runs": {"simulated": start["expected_paper_run_id"]},
            "confirmation": "CONNECT PAPER ACCOUNT",
        },
        "steps/risk": {"expected_version": start["expected_version"]},
        "providers/polygon": {"expected_version": 0, "api_key": "test-provider-key-123456"},
        "email": {
            "expected_version": 0,
            "host": "localhost",
            "port": 1025,
            "security": "none",
            "from_address": "paper@example.test",
            "to": ["operator@example.test"],
        },
        "start": start,
    }
    response = client.post(
        f"{PATH}/{endpoint}", headers=admin, json={**payloads[endpoint], "reason": REASON}
    )
    assert response.status_code in (403, 409), response.text
    assert state(client, admin)["completed_at"] is None


@pytest.mark.parametrize(
    ("name", "url", "payload", "body", "capability"),
    [
        (
            "alpaca",
            "https://data.alpaca.markets/v2/stocks/AAPL/bars",
            {"key_id": "test-key-id", "secret_key": "test-secret"},
            {"symbol": "AAPL", "bars": []},
            "bars",
        ),
        (
            "finnhub",
            "https://finnhub.io/api/v1/calendar/earnings",
            {"api_key": "test-key"},
            {"earningsCalendar": []},
            "earnings",
        ),
        (
            "polygon",
            "https://api.polygon.io/v3/reference/tickers/AAPL",
            {"api_key": "test-key"},
            {"status": "OK", "results": {"ticker": "AAPL"}},
            "instruments",
        ),
        (
            "alpha_vantage",
            "https://www.alphavantage.co/query",
            {"api_key": "test-key"},
            {"data": [{"date": "2025-01-01", "value": "1"}]},
            "economic",
        ),
    ],
)
def test_provider_keys_are_tested_before_saving(setup_app, name, url, payload, body, capability):
    client, app, admin = setup_app
    with respx.mock(assert_all_called=True) as router:
        route = router.get(url).mock(return_value=httpx.Response(200, json=body))
        response = client.post(
            f"{PATH}/providers/{name}",
            headers=admin,
            json={**payload, "expected_version": 0, "reason": REASON},
        )
    assert response.status_code == 200, response.text
    assert response.json()["validated_online"]
    request = route.calls.last.request
    if name == "alpaca":
        assert request.headers["APCA-API-KEY-ID"] == payload["key_id"]
        assert request.headers["APCA-API-SECRET-KEY"] == payload["secret_key"]
    elif name == "finnhub":
        assert request.headers["X-Finnhub-Token"] == payload["api_key"]
    elif name == "polygon":
        assert request.headers["Authorization"] == f"Bearer {payload['api_key']}"
    else:
        assert request.url.params["apikey"] == payload["api_key"]
    c = app.state.paper_runtime.current
    store = PlatformCredentials(c.db, c.vault, c.clock, "paper")
    assert store.read(f"provider.{name}").values["verified_capability"] == capability
    current = state(client, admin)
    if name != "alpaca":  # this fixture routes bars to CSV
        assert current["verified_data_routing"][capability] == name
    assert all(value not in str(current) for value in payload.values())


@pytest.mark.parametrize(
    "result",
    [
        httpx.Response(403),
        httpx.Response(200, json={"status": "ERROR", "error": "invalid API key"}),
        httpx.Response(200, json={}),
        httpx.ConnectError("network unavailable"),
    ],
)
def test_failed_provider_test_does_not_replace_saved_key(setup_app, result):
    client, app, admin = setup_app
    c = app.state.paper_runtime.current
    store = PlatformCredentials(c.db, c.vault, c.clock, "paper")
    store.save(
        "provider.polygon",
        {"api_key": "previous-key"},
        expected_version=0,
        actor="admin",
        reason=REASON,
    )
    assert "instruments" not in state(client, admin)["verified_data_routing"]
    with respx.mock(assert_all_called=True) as router:
        route = router.get("https://api.polygon.io/v3/reference/tickers/AAPL")
        route.mock(
            side_effect=result if isinstance(result, Exception) else None,
            return_value=None if isinstance(result, Exception) else result,
        )
        response = client.post(
            f"{PATH}/providers/polygon",
            headers=admin,
            json={"expected_version": 1, "reason": REASON, "api_key": "rejected-key"},
        )
    assert response.status_code == 502
    assert "rejected-key" not in response.text
    assert store.read("provider.polygon").values == {"api_key": "previous-key"}
    assert dict(store.versions())["provider.polygon"] == 1
    assert "instruments" not in state(client, admin)["verified_data_routing"]


@pytest.mark.parametrize(
    ("name", "url", "payload", "body"),
    [
        (
            "alpaca",
            "https://data.alpaca.markets/v2/stocks/AAPL/bars",
            {"key_id": "id", "secret_key": "secret"},
            {"message": "unauthorized"},
        ),
        (
            "finnhub",
            "https://finnhub.io/api/v1/calendar/earnings",
            {"api_key": "key"},
            {"error": "invalid token"},
        ),
        (
            "alpha_vantage",
            "https://www.alphavantage.co/query",
            {"api_key": "key"},
            {"Information": "Invalid API key"},
        ),
    ],
)
def test_provider_http_success_with_error_body_is_not_saved(setup_app, name, url, payload, body):
    client, _app, admin = setup_app
    with respx.mock(assert_all_called=True) as router:
        router.get(url).mock(return_value=httpx.Response(200, json=body))
        response = client.post(
            f"{PATH}/providers/{name}",
            headers=admin,
            json={**payload, "expected_version": 0, "reason": REASON},
        )
    assert response.status_code == 502
    assert f"provider.{name}" not in state(client, admin)["credential_versions"]


def test_provider_validation_does_not_echo_short_keys_in_upstream_errors(setup_app):
    client, _app, admin = setup_app
    with respx.mock:
        respx.get("https://api.polygon.io/v3/reference/tickers/AAPL").mock(
            return_value=httpx.Response(400, text="bad key: xyz")
        )
        response = client.post(
            f"{PATH}/providers/polygon",
            headers=admin,
            json={"expected_version": 0, "reason": REASON, "api_key": "xyz"},
        )
    assert response.status_code == 502
    assert "xyz" not in response.text


def test_verified_status_requires_active_version_route_and_validation_context(setup_app):
    client, app, admin = setup_app
    with respx.mock:
        respx.get("https://api.polygon.io/v3/reference/tickers/AAPL").mock(
            return_value=httpx.Response(200, json={"status": "OK", "results": {"ticker": "AAPL"}})
        )
        response = client.post(
            f"{PATH}/providers/polygon",
            headers=admin,
            json={"expected_version": 0, "reason": REASON, "api_key": "verified-key"},
        )
    assert response.status_code == 200
    assert state(client, admin)["verified_data_routing"]["instruments"] == "polygon"
    c = app.state.paper_runtime.current
    store = PlatformCredentials(c.db, c.vault, c.clock, "paper")
    values = store.read("provider.polygon").values
    store.save(
        "provider.polygon",
        {**values, "verification_context": "old-context"},
        expected_version=1,
        actor="admin",
        reason=REASON,
    )
    assert "instruments" not in state(client, admin)["verified_data_routing"]


def test_saved_provider_keys_are_not_returned_and_clear_is_an_explicit_tombstone(setup_app):
    client, app, admin = setup_app
    payload = {"expected_version": 0, "reason": REASON, "api_key": "test-provider-key-123456"}
    with respx.mock:
        respx.get("https://api.polygon.io/v3/reference/tickers/AAPL").mock(
            return_value=httpx.Response(200, json={"status": "OK", "results": {"ticker": "AAPL"}})
        )
        response = client.post(f"{PATH}/providers/polygon", headers=admin, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["validated_online"]
    assert payload["api_key"] not in str(state(client, admin))
    response = client.post(
        f"{PATH}/providers/polygon",
        headers=admin,
        json={"expected_version": 1, "reason": REASON, "clear": True},
    )
    assert response.status_code == 200, response.text
    assert not response.json()["configured"]
    c = app.state.paper_runtime.current
    store = PlatformCredentials(c.db, c.vault, c.clock, "paper")
    assert dict(store.versions())["provider.polygon"] == 2
    assert store.read("provider.polygon") is None


def test_email_is_validated_before_vault_write_and_supports_anonymous_local_relay(setup_app):
    client, app, admin = setup_app
    payload = {
        "expected_version": 0,
        "reason": REASON,
        "host": "mail.example.test",
        "port": 587,
        "security": "none",
        "from_address": "paper@example.test",
        "to": ["operator@example.test"],
    }
    bad = client.post(f"{PATH}/email", headers=admin, json=payload)
    assert bad.status_code == 422
    assert state(client, admin)["credential_versions"] == {}
    payload.update(host="localhost", port=1025)
    response = client.post(f"{PATH}/email", headers=admin, json=payload)
    assert response.status_code == 200, response.text
    assert not response.json()["test_sent"]
    assert state(client, admin)["notifications"]["email_configured"]
    c = app.state.paper_runtime.current
    assert c.settings.smtp_username is None and c.settings.smtp_password is None


# -- approved flattening of a not-flat paper account ------------------------------------

PAPER = "https://paper-api.alpaca.markets"
ALPACA_KEYS = {"key_id": "PKTESTKEY123", "secret_key": "SECRETVALUE9876543210"}
FLATTEN = "FLATTEN PAPER ACCOUNT"


def book_position(symbol):
    return {
        "symbol": symbol,
        "qty": "1",
        "avg_entry_price": "100",
        "current_price": "100",
        "market_value": "100",
    }


def paper_account(router, *, positions=("AAPL", "MSFT"), orders=1, is_open=True):
    """A stateful fake Alpaca paper account: the DELETE calls empty it, like the broker."""
    book = {
        "positions": [book_position(symbol) for symbol in positions],
        "orders": [order_json(client_id=f"ext-{i}", id=f"ext-{i}") for i in range(orders)],
        "deleted": [],
    }

    def account(_request):
        return httpx.Response(
            200,
            json={
                "id": "test-paper-account",
                "status": "ACTIVE",
                "currency": "USD",
                "equity": "100000",
                "cash": "99000",
                "buying_power": "100000",
                "long_market_value": str(100.0 * len(book["positions"])),
            },
        )

    def clear(key):
        def handler(_request):
            book["deleted"].append(key)
            book[key] = []
            return httpx.Response(207, json=[])

        return handler

    router.get(f"{PAPER}/v2/account").mock(side_effect=account)
    router.get(f"{PAPER}/v2/positions").mock(
        side_effect=lambda _r: httpx.Response(200, json=book["positions"])
    )
    router.get(f"{PAPER}/v2/orders").mock(
        side_effect=lambda _r: httpx.Response(200, json=book["orders"])
    )
    router.get(f"{PAPER}/v2/clock").mock(
        return_value=httpx.Response(
            200,
            json={
                "timestamp": "2024-07-10T15:00:00Z",
                "is_open": is_open,
                "next_open": "2024-07-11T13:30:00Z",
                "next_close": "2024-07-10T20:00:00Z",
            },
        )
    )
    router.delete(f"{PAPER}/v2/orders").mock(side_effect=clear("orders"))
    router.delete(f"{PAPER}/v2/positions").mock(side_effect=clear("positions"))
    return book


def connect_alpaca(client, headers):
    before = state(client, headers)
    return client.post(
        f"{PATH}/connection",
        headers=headers,
        json={
            "broker": "alpaca",
            **ALPACA_KEYS,
            "expected_credential_version": before["credential_versions"].get("paper-broker", 0),
            "expected_setup_version": before["version"],
            "expected_runs": before["active_runs"],
            "confirmation": "CONNECT PAPER ACCOUNT",
            "reason": REASON,
        },
    )


def flatten(client, headers, digest, confirmation=FLATTEN):
    return client.post(
        f"{PATH}/connection/flatten",
        headers=headers,
        json={
            **ALPACA_KEYS,
            "state_digest": digest,
            "confirmation": confirmation,
            "reason": REASON,
        },
    )


def test_a_not_flat_account_is_reported_for_review_and_nothing_is_closed(setup_app):
    client, _, admin = setup_app
    with respx.mock(assert_all_called=False) as router:
        book = paper_account(router)
        response = connect_alpaca(client, admin)
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "paper_account_not_flat"
    assert detail["account"]["position_count"] == 2 and detail["account"]["open_orders"] == 1
    assert [p["symbol"] for p in detail["account"]["positions"]] == ["AAPL", "MSFT"]
    assert len(detail["account"]["state_digest"]) == 64
    assert book["deleted"] == []


def test_flatten_needs_the_typed_approval_and_exactly_the_reviewed_state(setup_app):
    client, _, admin = setup_app
    with respx.mock(assert_all_called=False) as router:
        book = paper_account(router)
        digest = connect_alpaca(client, admin).json()["detail"]["account"]["state_digest"]
        assert flatten(client, admin, digest, confirmation="yes").status_code == 422
        assert flatten(client, admin, "0" * 64).status_code == 409
        book["positions"].pop()  # the account changed after it was reviewed
        assert flatten(client, admin, digest).status_code == 409
    assert book["deleted"] == []


def test_flatten_is_refused_while_the_market_is_closed_without_cancelling_anything(setup_app):
    client, _, admin = setup_app
    with respx.mock(assert_all_called=False) as router:
        book = paper_account(router, is_open=False)
        digest = connect_alpaca(client, admin).json()["detail"]["account"]["state_digest"]
        response = flatten(client, admin, digest)
    assert response.status_code == 409 and "market is open" in response.json()["detail"]
    assert book["deleted"] == []


def test_approved_flatten_cancels_then_closes_audits_and_lets_the_connection_proceed(setup_app, db):
    client, _, admin = setup_app
    with respx.mock(assert_all_called=False) as router:
        book = paper_account(router)
        digest = connect_alpaca(client, admin).json()["detail"]["account"]["state_digest"]
        response = flatten(client, admin, digest)
        assert response.status_code == 200, response.text
        assert response.json() == {"flat": True, "positions_closed": 2, "orders_cancelled": 1}
        assert book["deleted"] == ["orders", "positions"]
        assert connect_alpaca(client, admin).status_code == 200
        # the connected account is now the active run: it is no longer offered for flattening
        book["positions"].append(book_position("AAPL"))
        digest = connect_alpaca(client, admin).json()["detail"]["account"]["state_digest"]
        refused = flatten(client, admin, digest)
    assert refused.status_code == 409 and "currently active" in refused.json()["detail"]
    assert book["deleted"] == ["orders", "positions"]
    with db.session() as s:
        audit = AuditRepository(s)
        assert len(audit.list(action="paper_account.flatten_requested")) == 1
        assert len(audit.list(action="paper_account.flattened")) == 1


def test_only_an_administrator_can_flatten(setup_app):
    client, _, _ = setup_app
    with respx.mock(assert_all_called=False) as router:
        book = paper_account(router)
        assert flatten(client, token(client, "trader"), "0" * 64).status_code == 403
    assert book["deleted"] == []
