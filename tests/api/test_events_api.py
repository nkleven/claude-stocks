"""Bounded streams authenticate continuously and expose only change invalidations."""

import json

import pytest
from sqlalchemy import select

from backend.api.routers import events
from backend.database.models import User, WorkerRun
from backend.execution.event_cursor import event_revision
from tests.api.conftest import token

PATH = "/api/v1/events/stream"


def test_stream_requires_auth_and_releases_slots_after_bounded_delivery(client, monkeypatch):
    monkeypatch.setattr(events, "STREAM_SECONDS", 0.2)
    monkeypatch.setattr(events, "POLL_SECONDS", 0.01)
    assert client.get(PATH).status_code == 401
    headers = token(client, "viewer")
    response = client.get(PATH, headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    assert response.headers["cache-control"] == "no-store, no-transform"
    assert "event: refresh" in response.text and ": heartbeat" in response.text
    frames = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]
    assert frames and all(set(frame) == {"revision"} for frame in frames)
    assert all(len(frame["revision"]) == 64 for frame in frames)
    assert client.app.state.event_slots._leases == {}


def test_stream_rechecks_revoked_sessions_after_headers_were_sent(client, container, monkeypatch):
    monkeypatch.setattr(events, "STREAM_SECONDS", 0.2)
    monkeypatch.setattr(events, "POLL_SECONDS", 0.01)
    headers = token(client, "viewer")
    original = events.event_revision
    calls = 0

    def revoked(*args):
        nonlocal calls
        calls += 1
        revision = original(*args)
        with container.db.session() as s:
            user = s.scalar(select(User).where(User.username == "viewer"))
            user.token_version += 1
        return revision

    monkeypatch.setattr(events, "event_revision", revoked)
    response = client.get(PATH, headers=headers)
    assert calls == 1
    assert "event: auth_required" in response.text
    assert client.app.state.event_slots._leases == {}


def test_stream_capacity_is_explicit_and_expired_reservations_do_not_leak(monkeypatch):
    slots = events.StreamSlots()
    leases = [slots.acquire("viewer") for _ in range(3)]
    with pytest.raises(events.HTTPException) as error:
        slots.acquire("viewer")
    assert error.value.status_code == 429 and error.value.headers["Retry-After"] == "15"
    slots.release(leases[0])
    slots.acquire("viewer")
    slots._leases = {key: (user, 0) for key, (user, _) in slots._leases.items()}
    slots.acquire("viewer")
    assert len(slots._leases) == 1


def test_cursor_observes_in_place_job_completion_without_mode_or_account_payloads(db, clock):
    before = event_revision(db, "paper")
    with db.session() as s:
        row = WorkerRun(
            mode="paper",
            broker="simulated",
            kind="ingestion",
            slot=clock.now(),
            status="running",
            summary={},
            triggered_by="system",
            started_at=clock.now(),
        )
        s.add(row)
        s.flush()
        row_id = row.id
    running = event_revision(db, "paper")
    assert before != running
    with db.session() as s:
        row = s.get(WorkerRun, row_id)
        row.status, row.finished_at = "succeeded", clock.now()
    assert event_revision(db, "paper") != running
    assert event_revision(db, "live") != event_revision(db, "paper")
