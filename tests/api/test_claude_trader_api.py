"""The Claude trader panel endpoint and the Claude key in Connections (no real API calls)."""

from __future__ import annotations

from datetime import date, timedelta

from backend.core.credentials import PlatformCredentials
from backend.database.models import ClaudeTraderCall
from tests.api.conftest import token
from tests.api.test_setup_api import PATH, REASON, setup_app  # noqa: F401 - fixture

ROOT = "/api/v1/ai/claude-trader"


def add_call(container, **kw):
    now = container.clock.now()
    with container.db.session() as s:
        row = ClaudeTraderCall(
            created_at=kw.pop("created_at", now),
            as_of=now,
            session_date=date(2024, 7, 10),
            for_session=date(2024, 7, 11),
            mode="paper",
            status=kw.pop("status", "ok"),
            reason=kw.pop("reason", "SYNTHETIC calm tape"),
            api_called=True,
            model_requested="claude-opus-5-5",
            model_used="claude-opus-5-5",
            effort="high",
            prompt_version="1",
            config_sha256="t" * 64,
            actor="test",
            input_tokens=10_000,
            output_tokens=2_000,
            **kw,
        )
        s.add(row)
        s.flush()
        return row.id


def test_panel_requires_sign_in_and_reports_an_idle_default(client):
    assert client.get(ROOT).status_code == 401
    body = client.get(ROOT, headers=token(client, "viewer")).json()
    assert body["enabled"] is False and body["paper_only"] is True and body["mode"] == "paper"
    assert body["key_configured"] is False and body["latest"] is None
    assert body["cost"] == {
        "month_to_date_usd": 0.0,
        "monthly_budget_usd": 25.0,
        "remaining_usd": 25.0,
        "budget_exhausted": False,
        "estimate_note": "Estimated from token usage at list prices; not an invoice.",
    }
    assert body["results"]["trades"] == 0 and body["results"]["win_rate"] is None
    assert "No promise of profit" in body["disclaimer"]


def test_panel_shows_latest_decisions_cost_and_call_detail(client, container):
    decisions = [
        {
            "symbol": "AAPL",
            "action": "BUY",
            "entry": 100.0,
            "stop": 96.0,
            "target": 112.0,
            "confidence": 0.6,
            "horizon_sessions": 5,
            "reason": "pullback held",
            "key_risks": ["earnings"],
        }
    ]
    dropped = [{"symbol": "NVDA", "action": "BUY", "why": "stop distance 5.00 ATR"}]
    add_call(
        container,
        status="timeout",
        created_at=container.clock.now() - timedelta(days=1),
        cost_usd=0.0,
    )
    call_id = add_call(container, decisions=decisions, dropped=dropped, cost_usd=0.31)
    viewer = token(client, "viewer")
    body = client.get(ROOT, headers=viewer).json()
    assert body["latest"]["id"] == call_id and body["latest"]["decisions"] == decisions
    assert body["latest"]["dropped_decisions"] == dropped
    assert [c["status"] for c in body["recent_calls"]] == ["ok", "timeout"]
    assert body["cost"]["month_to_date_usd"] == 0.31
    detail = client.get(f"{ROOT}/calls/{call_id}", headers=viewer).json()
    assert detail["tokens"] == {
        "input": 10_000,
        "output": 2_000,
        "cache_read": 0,
        "cache_creation": 0,
    }
    assert client.get(f"{ROOT}/calls/999999", headers=viewer).status_code == 404


def test_claude_key_is_saved_encrypted_by_admins_only_and_hot_loaded(setup_app):  # noqa: F811
    client, app, admin = setup_app
    viewer = token(client, "viewer")
    body = {"expected_version": 0, "reason": REASON, "api_key": "sk-ant-test-key-123456"}
    assert client.post(f"{PATH}/llm/anthropic", headers=viewer, json=body).status_code == 403
    assert (
        client.post(
            f"{PATH}/llm/anthropic", headers=admin, json={**body, "api_key": " "}
        ).status_code
        == 422
    )
    saved = client.post(f"{PATH}/llm/anthropic", headers=admin, json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"version": 1, "configured": True, "validated_online": False}
    c = app.state.paper_runtime.current
    store = PlatformCredentials(c.db, c.vault, c.clock, "paper")
    assert store.read("llm.anthropic").values == {"api_key": "sk-ant-test-key-123456"}
    refreshed = app.state.paper_runtime.refresh()
    assert refreshed.claude_trader is not None and refreshed.claude_trader.key_configured
    status = client.get(PATH, headers=admin).json()
    assert status["credential_versions"]["llm.anthropic"] == 1
    assert "sk-ant-test-key-123456" not in str(status)
