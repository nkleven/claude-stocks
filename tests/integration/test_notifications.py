"""Notification routing (dedup, rate limit, severity, failures) and the events
each part of the system reports (simulated broker, SYNTHETIC bars)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from backend.brokerages.base import OrderRequest
from backend.core.cache import MemoryCache
from backend.core.clock import FixedClock
from backend.core.config import NotificationsConfig
from backend.core.enums import IngestionStatus, OrderIntent, OrderSide
from backend.core.errors import BrokerUnavailableError
from backend.core.events import EventKind, Severity
from backend.core.leader import LeaderLock
from backend.core.logging import register_secrets
from backend.execution.reports import DailyReporter
from backend.execution.worker import TradingWorker
from backend.notifications.channels import NotificationError
from backend.notifications.service import NotificationService
from tests.fixtures.trading import sig

T0 = datetime(2024, 7, 10, 15, 0, tzinfo=UTC)


class FakeChannel:
    name = "email"

    def __init__(self):
        self.sent = []
        self.fail = False

    def send(self, message):
        if self.fail:
            raise NotificationError("smtp down")
        self.sent.append(message)


def service(db, clock=None, channels=None, **cfg):
    ch = FakeChannel() if channels is None else channels
    svc = NotificationService(
        db,
        NotificationsConfig(**cfg),
        clock or FixedClock(T0),
        "paper",
        [ch] if channels is None else channels,
    )
    return svc, ch


# -- routing ------------------------------------------------------------------------------


def test_sent_skipped_and_stored(db):
    svc, ch = service(db, min_severity="warning", disabled_kinds=["opportunity"])
    out = svc.emit(EventKind.STOP_LOSS_HIT, "Stop-loss hit: AAA", "Sold 10 AAA.")
    assert out["status"] == "sent" and out["channels"] == ["email"] and out["severity"] == "warning"
    assert ch.sent[0].subject == "[ATS paper] WARNING: Stop-loss hit: AAA"
    assert svc.emit(EventKind.OPPORTUNITY, "x", "y", severity="critical")["status"] == "skipped"
    low = svc.emit(EventKind.ORDER_EXECUTED, "Bought", "...")
    assert low["status"] == "skipped" and "minimum severity" in low["reason"]
    assert svc.emit(EventKind.TEST, "t", "t")["status"] == "sent"  # tests ignore the filters
    assert len(ch.sent) == 2
    assert [n["kind"] for n in svc.list()] == [
        "test",
        "order_executed",
        "opportunity",
        "stop_loss_hit",
    ]
    assert svc.list(status="skipped", limit=1)[0]["kind"] == "order_executed"
    off, _ = service(db, enabled=False)
    assert off.emit(EventKind.RISK_BREACH, "x", "y")["status"] == "skipped"
    none, _ = service(db, channels=[])
    out = none.emit(EventKind.RISK_BREACH, "x", "y")
    assert out["status"] == "skipped" and "no delivery channel" in out["reason"]
    assert none.status()["channels"] == ["log"] and not none.status()["email_configured"]


def test_duplicates_are_suppressed_within_the_window(db):
    clock = FixedClock(T0)
    svc, ch = service(db, clock=clock, dedup_minutes=60)
    assert svc.emit(EventKind.BROKER_FAILURE, "down", "x", dedup_key="b")["status"] == "sent"
    clock.advance(timedelta(minutes=30))
    dup = svc.emit(EventKind.BROKER_FAILURE, "down", "x", dedup_key="b")
    assert dup["status"] == "suppressed" and "duplicate of notification" in dup["reason"]
    assert svc.emit(EventKind.BROKER_FAILURE, "other", "x", dedup_key="c")["status"] == "sent"
    clock.advance(timedelta(minutes=31))
    assert svc.emit(EventKind.BROKER_FAILURE, "down", "x", dedup_key="b")["status"] == "sent"
    assert len(ch.sent) == 3


def test_session_event_dedup_persists_beyond_normal_window_and_failed_sends_can_retry(db):
    clock = FixedClock(T0)
    svc, channel = service(db, clock=clock, dedup_minutes=60)
    event = dict(dedup_key="scanner-completed:2024-07-09:succeeded", dedup_forever=True)
    channel.fail = True
    assert svc.emit(EventKind.SCANNER_COMPLETED, "Done", "Review", **event)["status"] == "failed"
    channel.fail = False
    assert svc.emit(EventKind.SCANNER_COMPLETED, "Done", "Review", **event)["status"] == "sent"
    clock.advance(timedelta(days=2))
    duplicate = svc.emit(EventKind.SCANNER_COMPLETED, "Done", "Review", **event)
    assert duplicate["status"] == "suppressed" and len(channel.sent) == 1


def test_rate_limit_spares_critical_messages(db):
    svc, ch = service(db, max_per_hour=2)
    for i in range(3):
        out = svc.emit(EventKind.ORDER_EXECUTED, f"fill {i}", "x")
    assert out["status"] == "suppressed" and "rate limit" in out["reason"]
    assert svc.emit(EventKind.RISK_BREACH, "halt", "x")["status"] == "sent"
    assert len(ch.sent) == 3


def test_failures_are_recorded_and_open_the_circuit(db):
    svc, ch = service(db)
    ch.fail = True
    for _ in range(3):
        out = svc.emit(EventKind.RISK_BREACH, "halt", "x")
        assert out["status"] == "failed" and "smtp down" in out["reason"]
    out = svc.emit(EventKind.RISK_BREACH, "halt", "x")
    assert out["status"] == "failed" and "circuit open" in out["reason"]
    assert svc.status()["circuit"] == "open"


def test_secrets_are_redacted_and_emit_never_raises(db):
    register_secrets(["SMTPSECRET-123456"])
    svc, ch = service(db)
    out = svc.emit(EventKind.JOB_FAILURE, "failed", "auth error with SMTPSECRET-123456")
    assert "SMTPSECRET" not in out["body"] and "SMTPSECRET" not in ch.sent[0].body

    class Broken:
        name = "email"

        def send(self, message):
            raise RuntimeError("bug")

    broken, _ = service(db, channels=[Broken()])
    assert broken.emit(EventKind.RISK_BREACH, "x", "y") is None  # logged, not raised
    assert svc.emit("no-such-kind", "x", "y") is None


def test_per_event_routes_channel_circuits_and_partial_delivery_are_independent(db):
    email, webhook = FakeChannel(), FakeChannel()
    webhook.name = "webhook"
    svc, _ = service(
        db,
        channels=[email, webhook],
        routes={"daily_summary": ["email"], "job_failure": ["webhook"], "opportunity": []},
    )
    assert svc.emit(EventKind.DAILY_SUMMARY, "Digest", "Read the report.")["channels"] == ["email"]
    assert not webhook.sent
    assert svc.emit(EventKind.OPPORTUNITY, "No route", "Stored only.")["status"] == "skipped"
    webhook.fail = True
    for _ in range(3):
        assert svc.emit(EventKind.JOB_FAILURE, "Failure", "Check health.")["status"] == "failed"
    assert svc.status()["channel_circuits"] == {"email": "closed", "webhook": "open"}
    assert svc.emit(EventKind.DAILY_SUMMARY, "Digest", "Mail still works.")["channels"] == ["email"]
    test = svc.emit(EventKind.TEST, "Test all", "Ignores event routes.")
    assert test["status"] == "sent" and test["channels"] == ["email"]
    assert "webhook" in test["reason"] and "circuit open" in test["reason"]


def test_nested_details_are_redacted_before_generic_delivery_and_storage(db):
    secret = "nested-webhook-secret-12345"
    register_secrets([secret])
    svc, channel = service(db)
    out = svc.emit(EventKind.TEST, "Redaction", "Read.", details={"nested": [secret]})
    assert secret not in str(out["details"]) and secret not in str(channel.sent[0].details)


# -- what the system reports --------------------------------------------------------------


@pytest.fixture
def notified(world, db):
    svc, ch = service(db, clock=world.clock, dedup_minutes=60, max_per_hour=1000)
    env = world.make(events=svc)
    return env, svc, ch


def kinds(svc):
    return [n["kind"] for n in reversed(svc.list(limit=500))]


def test_cycle_fill_stop_and_summary(world, db, calendar, market, loaded, notified):
    env, svc, _ = notified
    world.signals.signals = [sig(calendar, market, "AAA")]
    env.svc.run_cycle()
    assert kinds(svc) == ["autopilot", "order_executed", "opportunity"]
    assert "no stale scan" in svc.list(kind="autopilot")[0]["body"]
    opp = svc.list(kind="opportunity")[0]
    assert "AAA buy (s1): submitted" in opp["body"] and opp["status"] == "sent"
    assert svc.list(kind="order_executed")[0]["title"].startswith("Bought ")

    world.prices["AAA"] = market["AAA"] * 0.95
    world.clock.advance(timedelta(minutes=5))
    env.svc.reconcile("test")
    stop = svc.list(kind="stop_loss_hit")[0]
    assert stop["severity"] == "warning" and "realized P&L -" in stop["title"]
    env.svc.reconcile("test")  # nothing new: no repeat
    assert kinds(svc).count("stop_loss_hit") == 1

    reporter = DailyReporter(db, loaded, world.clock, calendar, "paper")
    w = TradingWorker(
        db=db,
        trading_config=loaded,
        clock=world.clock,
        calendar=calendar,
        trading=env.svc,
        ingestion=FailingIngestion(),
        reporter=reporter,
        leader=LeaderLock(MemoryCache(), ttl_seconds=60),
        events=svc,
    )
    world.clock.set(datetime(2024, 7, 10, 21, 35, tzinfo=UTC))
    jobs = w.tick()
    assert {j["job"]: j["status"] for j in jobs if j["job"] != "reconciliation"} == {
        "ingestion": "failed",
        "daily_report": "succeeded",
    }
    assert svc.list(kind="provider_failure")[0]["title"] == "Worker job failed: ingestion"
    summary = svc.list(kind="daily_summary")[0]
    assert "1 closed (0 winners, 1 losers)" in summary["body"]
    assert "investment advice" in summary["body"]  # the report's disclaimer


class FailingIngestion:
    def ingest_bars(self, symbols, **kw):
        raise BrokerUnavailableError("provider", "connection refused")


def test_controls_halts_and_live_gate(world, db, calendar, market, notified):
    env, svc, _ = notified
    env.risk.activate_kill_switch("ops", "broker incident")
    shut = svc.list(kind="emergency_shutdown")[0]
    assert shut["severity"] == "critical" and "broker incident" in shut["body"]
    env.risk.deactivate_kill_switch("admin", "resolved")
    assert svc.list(kind="emergency_shutdown")[0]["severity"] == "warning"

    close = calendar.session(date(2024, 7, 9)).close
    env.risk.record_account_snapshot(
        equity=100_000, cash=100_000, buying_power=100_000, source="test", ts=close
    )
    env.risk.record_account_snapshot(
        equity=97_000, cash=97_000, buying_power=97_000, source="test", ts=world.clock.now()
    )
    breach = svc.list(kind="risk_breach")[0]
    assert breach["severity"] == "critical" and "daily loss limit" in breach["title"]

    with pytest.raises(Exception):  # noqa: B017 - the minimums are not met
        env.gate.authorize("admin", "try")
    assert svc.list(kind="live_gate") == []


def test_broker_failures_and_discrepancies(world, db, calendar, market, notified):
    env, svc, _ = notified
    world.broker.submit_order(
        OrderRequest("manual-1", "AAA", OrderSide.BUY, OrderIntent.OPEN, 10, None, None)
    )
    env.svc.reconcile("test")
    rec = svc.list(kind="reconciliation")[0]
    assert rec["severity"] == "critical" and "unprotected_position AAA" in rec["body"]
    world.clock.advance(timedelta(minutes=5))
    env.svc.reconcile("test")  # the same discrepancy: suppressed for the window
    assert [n["status"] for n in svc.list(kind="reconciliation")] == ["suppressed", "sent"]

    def down():
        raise BrokerUnavailableError("simulated", "connection refused")

    world.broker.get_account = down
    env.svc.reconcile("test")
    env.svc.reconcile("test")
    failures = svc.list(kind="broker_failure")
    assert [n["status"] for n in failures] == ["suppressed", "sent"]
    assert failures[-1]["severity"] == Severity.CRITICAL.value
    assert "connection refused" in failures[-1]["body"]
    transitions = svc.list(kind="autopilot")
    assert len(transitions) == 1
    assert transitions[0]["title"] == "Paper entries paused: broker unavailable"


def test_ingestion_partial_is_a_provider_warning(world, db, calendar, loaded, notified):
    env, svc, _ = notified

    class Partial:
        def ingest_bars(self, symbols, **kw):
            from types import SimpleNamespace

            return SimpleNamespace(status=IngestionStatus.PARTIAL, summary=lambda: {"failed": 1})

    w = TradingWorker(
        db=db,
        trading_config=loaded,
        clock=world.clock,
        calendar=calendar,
        trading=env.svc,
        ingestion=Partial(),
        reporter=DailyReporter(db, loaded, world.clock, calendar, "paper"),
        leader=LeaderLock(MemoryCache(), ttl_seconds=60),
        events=svc,
    )
    world.clock.set(datetime(2024, 7, 10, 21, 5, tzinfo=UTC))
    w.tick()
    out = svc.list(kind="provider_failure")[0]
    assert out["title"] == "Daily data ingestion was incomplete"
