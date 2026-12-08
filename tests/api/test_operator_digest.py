from datetime import timedelta

from sqlalchemy import func, select

from backend.database.models import AuditEvent, SessionWatchlist
from backend.database.repositories.paper_runs import rollover
from backend.execution.reports import PeriodReporter, period_summary_text, summary_text
from tests.api.test_operator_overview import dashboard as dashboard


def test_real_approved_trade_is_explained_without_network_or_freezing_next_watchlist(
    dashboard, monkeypatch
):
    _, c, clock, _prices = dashboard
    c.trader.run_cycle(triggered_by="system")
    c.trader.reconcile(triggered_by="system")

    def forbidden(*args, **kwargs):
        raise AssertionError("A digest reads stored evidence, not the broker or provider.")

    for method in ("get_account", "get_positions", "list_orders", "submit_order"):
        monkeypatch.setattr(c.broker, method, forbidden)
    with c.db.session() as s:
        before = s.scalar(select(func.count()).select_from(AuditEvent))
        watchlists = s.scalar(select(func.count()).select_from(SessionWatchlist))
    day = c.calendar.local_date(clock.now())
    report = c.reports.build(day)
    digest = report["operator_digest"]
    text = summary_text(report)
    assert "Opened AAA" in text and "Risk decision #" in text and "approved" in text
    assert "No scanner candidate linked" in text
    assert digest["decisions"][0]["risk_decisions"][0]["approved"]
    assert digest["open_risk"]["amount"] is not None
    assert digest["comparison"]["spy_return_pct"] is None
    assert not digest["watchlist"]["frozen"]
    assert "Provisional" in text and "no stale scan" in text
    with c.db.session() as s:
        assert s.scalar(select(func.count()).select_from(AuditEvent)) == before
        assert s.scalar(select(func.count()).select_from(SessionWatchlist)) == watchlists
    period = PeriodReporter(c.reports).build("weekly", day)
    assert "Opened AAA" in period_summary_text(period)


def test_exit_reason_archived_scope_and_empty_new_run_do_not_mix(dashboard):
    _, c, clock, prices = dashboard
    c.trader.run_cycle(triggered_by="system")
    prices["AAA"] *= 0.8
    c.broker.process()
    c.trader.reconcile(triggered_by="system")
    day = c.calendar.local_date(clock.now())
    old = c.reports.build(day)
    old_id = old["paper_run"]["id"]
    assert "Closed AAA" in summary_text(old)
    assert old["operator_digest"]["decisions"][0]["trade"]["exit_reason"] == "stop_loss"
    clock.advance(timedelta(minutes=1))
    with c.db.session() as s:
        rollover(
            s,
            broker="simulated",
            expected_run_id=old_id,
            label="Separate digest test",
            actor="admin",
            reason="Keep archive reports separate.",
            now=clock.now(),
        )
    current = c.reports.build(day)
    assert not current["operator_digest"]["decisions"]
    assert "Opened AAA" not in summary_text(current)
    archived = c.reports.build(day, run_id=old_id)["operator_digest"]
    assert archived["open_risk"] is None and archived["watchlist"] is None
    assert "Closed AAA" in "\n".join(archived["lines"])
