"""Models, sentiment, events and filings over HTTP.

SYNTHETIC bars (AR(1) with an injected effect) and invented news and filings.
Validation is configured to accept synthetic data here; production must not.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.container import AppContainer
from backend.core.config import load_settings
from backend.core.enums import Role, TradingMode
from backend.core.jobs import JobManager
from backend.core.security import hash_password
from backend.data.models import NewsItem
from backend.data.providers.registry import ProviderRegistry
from backend.database.repositories.market import NewsRepository
from backend.database.repositories.system import AuditRepository, UserRepository
from tests.api.conftest import JWT, PASSWORDS, token
from tests.fixtures import ar1_frame, start_for, store_frame
from tests.integration.test_ai_service import SYMBOLS, config
from tests.integration.test_ai_text import SUBMISSIONS

LAST = date(2024, 7, 10)
CONFIRM = {"reason": "validation reviewed", "confirm": True}


@pytest.mark.parametrize("mode", ["paper", "live"])
def test_new_paper_model_controls_refuse_live_and_enforce_roles(db, clock, cache, provider, mode):
    container = build(db, clock, cache, provider)
    if mode == "live":
        # Test the router defense without authorizing live settings or constructing a live broker.
        container = replace(
            container,
            settings=container.settings.model_copy(
                update={"trading_mode": TradingMode.LIVE},
            ),
        )
        container.ai.mode = TradingMode.LIVE
    with TestClient(create_app(container)) as client:
        admin, viewer = token(client, "admin"), token(client, "viewer")
        for action in ("approve", "promote", "compare", "rollback"):
            path = (
                "/api/v1/ai/paper/families/missing/rollback"
                if action == "rollback"
                else f"/api/v1/ai/paper/models/123/{action}"
            )
            body = (
                {**CONFIRM, "expected_model_id": 123}
                if action == "rollback"
                else None
                if action == "compare"
                else CONFIRM
            )
            assert client.post(path, headers=viewer, json=body).status_code == 403
            result = client.post(path, headers=admin, json=body)
            assert result.status_code in ((403,) if mode == "live" else (404, 409)), result.text


def build(db, clock, cache, provider, trading=None, **settings) -> AppContainer:
    c = AppContainer.build(
        load_settings(
            _env_file=None,
            database_url=db.url,
            redis_url=None,
            jwt_secret=JWT,
            environment="test",
            model_signing_key="m" * 32,
            **settings,
        ),
        trading=trading or config(),
        clock=clock,
        db=db,
        cache=cache,
        registry=ProviderRegistry({"fake": provider}, {}),
        jobs=JobManager(cache, clock, inline=True),
        configure_logs=False,
    )
    with db.session() as s:
        for role in Role:
            UserRepository(s).create(
                role.value, hash_password(PASSWORDS[role.value]), role, clock.now()
            )
    return c


@pytest.fixture
def sessions(db, calendar, clock):
    start = start_for(calendar, LAST, 420)
    for i, symbol in enumerate(SYMBOLS):
        frame = ar1_frame(calendar, 420, phi=-0.3, seed=200 + i, start=start)
        store_frame(db, symbol, frame, clock.now())
    return calendar.sessions(start, LAST)


@pytest.fixture
def ai_client(db, clock, cache, provider):
    with TestClient(create_app(build(db, clock, cache, provider))) as c:
        yield c


def _train(client, headers, sessions, algorithm="logistic"):
    body = {
        "target": "direction",
        "algorithm": algorithm,
        "horizon": 1,
        "start": sessions[0].isoformat(),
        "end": sessions[-2].isoformat(),
        "symbols": SYMBOLS,
    }
    r = client.post("/api/v1/ai/models/train", json=body, headers=headers)
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["status"] == "finished", job
    return job


def test_roles(ai_client):
    viewer = token(ai_client, "viewer")
    trader = token(ai_client, "trader")
    assert ai_client.get("/api/v1/ai/models").status_code == 401
    assert ai_client.get("/api/v1/ai/models", headers=viewer).json() == []
    body = {
        "target": "direction",
        "algorithm": "logistic",
        "start": "2023-01-03",
        "end": "2024-07-09",
    }
    assert ai_client.post("/api/v1/ai/models/train", json=body, headers=viewer).status_code == 403
    for action in ("approve", "promote", "retire"):
        r = ai_client.post(f"/api/v1/ai/models/1/{action}", json=CONFIRM, headers=trader)
        assert r.status_code == 403
    r = ai_client.post("/api/v1/ai/families/direction-1d/rollback", json=CONFIRM, headers=trader)
    assert r.status_code == 403
    assert ai_client.post("/api/v1/ai/models/1/compare", headers=viewer).status_code == 403
    assert ai_client.post("/api/v1/ai/sentiment/score", headers=viewer).status_code == 403
    assert ai_client.post("/api/v1/ai/events/detect", json={}, headers=viewer).status_code == 403
    assert ai_client.post("/api/v1/ingestion/filings", json={}, headers=viewer).status_code == 403


def test_train_validation_errors(ai_client, sessions):
    trader = token(ai_client, "trader")
    body = {"target": "profit", "algorithm": "logistic", "start": "2023-01-03", "end": "2024-07-09"}
    assert ai_client.post("/api/v1/ai/models/train", json=body, headers=trader).status_code == 422
    body = {
        "target": "direction",
        "algorithm": "logistic",
        "start": "2024-05-01",
        "end": "2024-07-09",
    }
    r = ai_client.post("/api/v1/ai/models/train", json=body, headers=trader)
    assert r.status_code == 400 and "walk-forward validation needs" in r.json()["detail"]
    body |= {"start": "2023-01-03", "end": "2024-07-11"}
    r = ai_client.post("/api/v1/ai/models/train", json=body, headers=trader)
    assert r.status_code == 400 and "after the last completed session" in r.json()["detail"]
    body |= {"end": "2024-07-09", "params": {"nope": 1}}
    r = ai_client.post("/api/v1/ai/models/train", json=body, headers=trader)
    assert r.status_code == 400 and "invalid parameters" in r.json()["detail"]


def test_model_workflow_over_http(ai_client, sessions, db):
    trader = token(ai_client, "trader")
    admin = token(ai_client, "admin")
    viewer = token(ai_client, "viewer")

    job = _train(ai_client, trader, sessions)
    model_id = job["run_id"]
    assert job["result"]["model_id"] == model_id and job["result"]["status"] == "candidate"
    assert job["result"]["validation_passed"] is True

    listed = ai_client.get("/api/v1/ai/models?status=candidate", headers=viewer).json()
    assert [m["id"] for m in listed] == [model_id]
    assert ai_client.get("/api/v1/ai/models?status=production", headers=viewer).json() == []
    assert ai_client.get("/api/v1/ai/models?status=bogus", headers=viewer).status_code == 422
    detail = ai_client.get(f"/api/v1/ai/models/{model_id}", headers=viewer).json()
    assert detail["status"] == "candidate" and detail["synthetic_data"] is True
    assert detail["evaluation"]["pooled"]["skill"] > 0 and detail["calibrated"] is True
    assert detail["validation"]["passed"] is True and detail["events"][0]["action"] == "trained"
    assert ai_client.get("/api/v1/ai/models/999", headers=viewer).status_code == 404

    # A candidate's prediction is available for research, labelled as not approved.
    pred = ai_client.get(f"/api/v1/ai/predict/AR0?model_id={model_id}", headers=viewer).json()
    assert 0 < pred["probability"] < 1 and pred["calibrated"] is True
    assert any("not approved" in w for w in pred["warnings"])
    r = ai_client.get("/api/v1/ai/predict/AR0?name=direction-1d", headers=viewer)
    assert r.status_code == 404 and "no production model" in r.json()["detail"]
    r = ai_client.get(
        f"/api/v1/ai/predict/AR0?model_id={model_id}&as_of=2024-07-01T00:00:00", headers=viewer
    )
    assert r.status_code == 422

    # Admin decisions need confirm: true and a reason.
    url = f"/api/v1/ai/models/{model_id}"
    r = ai_client.post(f"{url}/approve", json={"reason": "ok ok"}, headers=admin)
    assert r.status_code == 422
    r = ai_client.post(f"{url}/approve", json={"reason": "x", "confirm": True}, headers=admin)
    assert r.status_code == 422
    r = ai_client.post(f"{url}/promote", json=CONFIRM, headers=admin)
    assert r.status_code == 409 and "only approved models" in r.json()["detail"]
    r = ai_client.post(f"{url}/approve", json=CONFIRM, headers=admin)
    assert r.status_code == 200 and r.json()["status"] == "approved"
    assert r.json()["approved_by"] == "admin"
    r = ai_client.post(f"{url}/approve", json=CONFIRM, headers=admin)
    assert r.status_code == 409
    r = ai_client.post(f"{url}/promote", json=CONFIRM, headers=admin)
    assert r.status_code == 409 and "no comparison" in r.json()["detail"]

    job = ai_client.post(f"{url}/compare", headers=trader).json()
    assert job["status"] == "finished" and job["result"]["challenger_better"] is True
    assert job["result"]["champion_id"] is None
    assert ai_client.post("/api/v1/ai/models/999/compare", headers=trader).status_code == 404

    r = ai_client.post(f"{url}/promote", json=CONFIRM, headers=admin)
    assert r.status_code == 200 and r.json()["status"] == "production"
    prod = ai_client.get("/api/v1/ai/models/production", headers=viewer).json()
    assert [m["id"] for m in prod] == [model_id]
    pred = ai_client.get("/api/v1/ai/predict/AR1?name=direction-1d", headers=viewer).json()
    assert pred["model"]["id"] == model_id and pred["output"] == "calibrated probability"
    assert pred["disclaimer"] and pred["explanation"]

    r = ai_client.post("/api/v1/ai/families/direction-1d/rollback", json=CONFIRM, headers=admin)
    assert r.status_code == 409 and "replaced no earlier" in r.json()["detail"]
    r = ai_client.post(f"{url}/retire", json=CONFIRM, headers=admin)
    assert r.status_code == 200 and r.json()["status"] == "retired"
    assert ai_client.get("/api/v1/ai/models/production", headers=viewer).json() == []

    with db.session() as s:
        actions = {e.action for e in AuditRepository(s).list()}
    assert {
        "ai.training_requested",
        "ai.model_trained",
        "ai.model_approved",
        "ai.models_compared",
        "ai.model_promoted",
        "ai.model_retired",
    } <= actions


def test_default_config_refuses_to_approve_synthetic_models(db, clock, cache, provider, sessions):
    # The shipped default: validation refuses models trained on synthetic data.
    c = build(db, clock, cache, provider, trading=config(validation={"min_oos_samples": 300}))
    with TestClient(create_app(c)) as client:
        job = _train(client, token(client, "trader"), sessions)
        assert job["result"]["validation_passed"] is False
        r = client.post(
            f"/api/v1/ai/models/{job['run_id']}/approve",
            json=CONFIRM,
            headers=token(client, "admin"),
        )
        assert r.status_code == 409 and "failed validation" in r.json()["detail"]


def test_sentiment_and_events(ai_client, clock, db):
    trader = token(ai_client, "trader")
    viewer = token(ai_client, "viewer")
    with db.session() as s:
        NewsRepository(s).upsert(
            [
                NewsItem(
                    "fake",
                    "n1",
                    "Acme beats estimates and raises guidance",
                    clock.now().replace(hour=14),
                    ("ACME",),
                ),
                NewsItem(
                    "fake",
                    "n2",
                    "Acme shares downgraded at broker",
                    clock.now().replace(hour=15),
                    ("ACME",),
                ),
            ],
            clock.now(),
        )
    r = ai_client.post("/api/v1/ai/sentiment/score", headers=trader)
    assert r.status_code == 200 and r.json()["scored"] == 2
    body = ai_client.get("/api/v1/ai/sentiment/ACME", headers=viewer).json()
    assert body["symbol"] == "ACME" and body["news"]["count"] == 2
    assert len(body["articles"]) == 2 and "word list" in body["note"]
    early = ai_client.get(
        "/api/v1/ai/sentiment/ACME?as_of=2024-07-10T14:30:00Z", headers=viewer
    ).json()
    assert early["news"]["count"] == 1  # the 15:00 article was not available yet
    r = ai_client.get("/api/v1/ai/sentiment/ACME?as_of=2024-07-10T14:30:00", headers=viewer)
    assert r.status_code == 422

    out = ai_client.post("/api/v1/ai/events/detect", json={}, headers=trader).json()
    assert out["inserted"] >= 1 and out["by_source"] == {"news": out["found"]}
    events = ai_client.get("/api/v1/ai/events?symbol=ACME", headers=viewer).json()
    assert {"earnings_beat", "guidance_raised", "analyst_downgrade"} <= {
        e["event_type"] for e in events
    }
    assert ai_client.get("/api/v1/ai/events?source=tweet", headers=viewer).status_code == 422
    again = ai_client.post("/api/v1/ai/events/detect", json={}, headers=trader).json()
    assert again["inserted"] == 0


def test_filings_need_a_user_agent(ai_client):
    trader = token(ai_client, "trader")
    r = ai_client.post("/api/v1/ingestion/filings", json={"symbols": ["ACME"]}, headers=trader)
    assert r.status_code == 503 and "SEC_EDGAR_USER_AGENT" in r.json()["detail"]
    r = ai_client.post("/api/v1/ai/filings/score", headers=trader)
    assert r.status_code == 503 and "SEC_EDGAR_USER_AGENT" in r.json()["detail"]
    r = ai_client.post("/api/v1/ingestion/filings", json={"forms": ["8-K;"]}, headers=trader)
    assert r.status_code == 422


@respx.mock
def test_filings_over_http(db, clock, cache, provider):
    respx.get("https://www.sec.gov/files/company_tickers.json").mock(
        return_value=httpx.Response(200, json={"0": {"cik_str": 123, "ticker": "ACME"}})
    )
    respx.get("https://data.sec.gov/submissions/CIK0000000123.json").mock(
        return_value=httpx.Response(200, json=SUBMISSIONS)
    )
    respx.get("https://www.sec.gov/Archives/edgar/data/123/000000012324000002/ex8k.htm").mock(
        return_value=httpx.Response(200, text="<p>Record revenue growth; strong demand.</p>")
    )
    c = build(db, clock, cache, provider, sec_edgar_user_agent="Test Operator ops@example.com")
    with TestClient(create_app(c)) as client:
        trader = token(client, "trader")
        viewer = token(client, "viewer")
        job = client.post(
            "/api/v1/ingestion/filings", json={"symbols": ["ACME"]}, headers=trader
        ).json()
        assert job["status"] == "finished" and job["result"]["rows_inserted"] == 2, job
        job = client.post("/api/v1/ai/filings/score", headers=trader).json()
        assert job["status"] == "finished" and job["result"]["scored"] == 1, job
        filings = client.get("/api/v1/ai/filings?symbol=ACME", headers=viewer).json()
        assert [f["form"] for f in filings] == ["8-K", "10-Q"]
        assert filings[0]["sentiment"]["label"] == "positive"
        assert filings[0]["document_url"].startswith("https://www.sec.gov/Archives/")
        out = client.post("/api/v1/ai/events/detect", json={}, headers=trader).json()
        assert out["by_source"].get("sec_filing", 0) >= 1
