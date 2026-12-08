"""Scanner-to-execution provenance using synthetic candidates and simulated fills."""

from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from backend.core.cache import MemoryCache
from backend.core.enums import SignalAction
from backend.core.errors import RiskControlStateError
from backend.data.ingestion import IngestionService
from backend.data.providers.registry import ProviderRegistry
from backend.data.service import MarketDataService
from backend.database.models import (
    EarningsEvent,
    Instrument,
    Order,
    ScannerCandidate,
    ScannerEvaluation,
    ScannerRun,
    ScannerSettings,
    SessionWatchlist,
)
from backend.database.repositories.system import AuditRepository
from backend.database.session import MIGRATIONS_DIR
from backend.execution.recovery import PaperDataRecovery
from backend.execution.watchlist import PaperWatchlists
from tests.fixtures import frame_from_closes, store_frame
from tests.fixtures.trading import rows, sig

DAY = date(2024, 7, 10)


@pytest.fixture
def watchlists(world, db, calendar):
    env = world.make()
    trading = env.svc.trading
    config = trading.config.model_copy(
        update={"universe": trading.config.universe.model_copy(update={"symbols": ["AAA"]})}
    )
    trading = trading.model_copy(update={"config": config})
    events = []
    service = PaperWatchlists(
        db,
        trading,
        world.clock,
        calendar,
        "paper",
        events=SimpleNamespace(emit=lambda *args, **kw: events.append((args, kw))),
    )
    env.svc.watchlists = service
    return SimpleNamespace(service=service, env=env, events=events)


def mode(service, name, cap=20):
    cfg = service.trading.config
    service.trading = service.trading.model_copy(
        update={
            "config": cfg.model_copy(
                update={
                    "autopilot": cfg.autopilot.model_copy(
                        update={"universe_mode": name, "max_scanner_symbols": cap}
                    )
                }
            )
        }
    )


def seed_scan(db, calendar, service, candidates, *, day=None, finished=None, status="succeeded"):
    day = day or calendar.previous_session(DAY)
    as_of = calendar.session(day).close + timedelta(minutes=10)
    with db.session() as s:
        run = ScannerRun(
            session_date=day,
            as_of=as_of,
            status=status,
            triggered_by="test",
            config_sha256=service.trading.sha256,
            synthetic_data=True,
            created_at=as_of,
            finished_at=finished or as_of + timedelta(minutes=1),
        )
        s.add(run)
        s.flush()
        for rank, spec in enumerate(candidates, 1):
            symbol = spec["symbol"]
            inst = s.scalar(select(Instrument).where(Instrument.symbol == symbol))
            if inst is None:
                s.add(
                    Instrument(
                        symbol=symbol,
                        source="synthetic-watchlist",
                        created_at=as_of,
                        updated_at=as_of,
                    )
                )
            candidate = ScannerCandidate(
                run_id=run.id,
                rank=rank,
                symbol=symbol,
                strategy="trend_following",
                price=100,
                entry=100,
                stop=97,
                target=106,
                risk_reward=2,
                bar_ts=calendar.daily_bar_timestamp(spec.get("bar_day", day)),
                score=spec.get("score", 80),
                holding_sessions=10,
                reason="Synthetic scan",
                earnings=spec.get("earnings", {}),
            )
            s.add(candidate)
            s.add(
                ScannerEvaluation(
                    run_id=run.id,
                    symbol=symbol,
                    status="published" if spec.get("published", True) else "excluded",
                    snapshot={
                        "listing": {
                            "tradable": spec.get("tradable", True),
                            "halted": spec.get("halted", False),
                        },
                        "reasons": [],
                    },
                )
            )
        s.flush()
        return run.id


@pytest.mark.parametrize(
    ("selected", "symbols"), [("static", ["AAA"]), ("scanner", ["BBB"]), ("both", ["AAA", "BBB"])]
)
def test_universe_modes_select_only_the_prior_sessions_scan(
    watchlists, db, calendar, selected, symbols
):
    w = watchlists
    mode(w.service, selected)
    scan_id = seed_scan(db, calendar, w.service, [{"symbol": "BBB"}])
    snapshot = w.service.snapshot(DAY)
    assert [entry["symbol"] for entry in snapshot["entries"]] == symbols
    assert snapshot["scanner_run_id"] == (None if selected == "static" else scan_id)
    assert not snapshot["details"]["fallback"] and not w.events


@pytest.mark.parametrize(
    "changes",
    [
        {"score": 59},
        {"tradable": False},
        {"tradable": None},
        {"halted": True},
        {"published": False},
        {"earnings": {"sessions_until": 1}},
        {"bar_day": date(2024, 7, 8)},
    ],
)
def test_scanner_candidates_require_current_quality_tradability_and_no_earnings(
    watchlists, db, calendar, changes
):
    w = watchlists
    mode(w.service, "scanner")
    seed_scan(db, calendar, w.service, [{"symbol": "BBB", **changes}])
    snapshot = w.service.snapshot(DAY)
    assert snapshot["entries"] == []
    assert snapshot["details"]["exclusions"]["BBB"]
    assert not snapshot["details"]["fallback"]


def test_cap_rank_order_and_static_overlap_preserve_candidate_provenance(watchlists, db, calendar):
    w = watchlists
    mode(w.service, "both", cap=2)
    scan_id = seed_scan(
        db,
        calendar,
        w.service,
        [
            {"symbol": "AAA", "score": 95},
            {"symbol": "BBB", "score": 90},
            {"symbol": "CCC", "score": 85},
        ],
    )
    snapshot = w.service.snapshot(DAY)
    assert [(e["symbol"], e["source"]) for e in snapshot["entries"]] == [
        ("AAA", "both"),
        ("BBB", "scanner"),
    ]
    assert all(
        e["scanner_run_id"] == scan_id and e["scanner_candidate_id"] for e in snapshot["entries"]
    )
    assert snapshot["details"]["scanner_symbols"] == 2


@pytest.mark.parametrize("bad_scan", ["older_session", "failed", "after_open"])
def test_missing_prior_completed_scan_falls_back_once_and_never_uses_stale_scan(
    watchlists, db, calendar, bad_scan
):
    w = watchlists
    mode(w.service, "scanner")
    options = {
        "older_session": {"day": date(2024, 7, 8)},
        "failed": {"status": "failed"},
        "after_open": {"finished": calendar.session(DAY).open + timedelta(minutes=1)},
    }[bad_scan]
    seed_scan(db, calendar, w.service, [{"symbol": "BBB"}], **options)
    first = w.service.snapshot(DAY)
    assert first["scanner_run_id"] is None and first["details"]["fallback"]
    assert [e["symbol"] for e in first["entries"]] == ["AAA"]
    seed_scan(db, calendar, w.service, [{"symbol": "BBB"}])
    assert w.service.snapshot(DAY) == first
    assert len(w.events) == 1
    with db.session() as s:
        assert len(AuditRepository(s).list(action="autopilot.watchlist_snapshotted")) == 1


def test_current_scanner_settings_are_frozen_with_the_watchlist(watchlists, db, calendar):
    w = watchlists
    mode(w.service, "scanner")
    seed_scan(db, calendar, w.service, [{"symbol": "BBB", "score": 80}])
    with db.session() as s:
        cfg = w.service.trading.config.scanner.model_copy(update={"min_score": 90})
        s.add(
            ScannerSettings(
                config=cfg.model_dump(mode="json"), actor="trader", created_at=w.service.clock.now()
            )
        )
    snapshot = w.service.snapshot(DAY)
    assert snapshot["entries"] == [] and snapshot["details"]["min_score"] == 90
    assert snapshot["details"]["scanner_settings_id"] is not None


def test_newly_received_earnings_exclude_an_otherwise_eligible_candidate(watchlists, db, calendar):
    service = watchlists.service
    mode(service, "scanner")
    seed_scan(db, calendar, service, [{"symbol": "BBB"}])
    with db.session() as s:
        instrument = s.scalar(select(Instrument).where(Instrument.symbol == "BBB"))
        s.add(
            EarningsEvent(
                instrument_id=instrument.id,
                provider="synthetic-watchlist",
                report_date=calendar.next_session(DAY),
                ingested_at=service.clock.now(),
                updated_at=service.clock.now(),
            )
        )
    snapshot = service.snapshot(DAY)
    assert snapshot["entries"] == []
    assert "earnings" in snapshot["details"]["exclusions"]["BBB"].lower()


def test_scanner_orders_and_protective_legs_keep_risk_and_watchlist_provenance(
    watchlists, world, db, calendar, market
):
    w = watchlists
    mode(w.service, "scanner")
    scan_id = seed_scan(db, calendar, w.service, [{"symbol": "BBB"}])
    world.signals.signals = [sig(calendar, market, "AAA"), sig(calendar, market, "BBB")]
    result = w.env.svc.run_cycle()
    assert result.count("submitted") == 1 and result.count("skipped") == 1
    assert "frozen watchlist" in next(p for p in result.proposals if p["symbol"] == "AAA")["reason"]
    orders = rows(db, Order)
    assert len(orders) == 3 and all(order.symbol == "BBB" for order in orders)
    assert all(order.watchlist_id == result.watchlist["id"] for order in orders)
    assert all(order.scanner_candidate_id is not None for order in orders)
    entry = next(order for order in orders if order.leg == "entry")
    assert entry.details["approval"]["decision_id"] == entry.decision_id
    assert entry.details["watchlist"]["scanner_run_id"] == scan_id
    assert entry.details["watchlist"]["scanner_score"] == 80
    assert w.env.svc.run_cycle().count("submitted") == 0


def test_empty_scanner_watchlist_still_manages_exits_for_existing_positions(
    watchlists, world, db, calendar, market
):
    w = watchlists
    world.signals.signals = [sig(calendar, market, "AAA")]
    assert w.env.svc.run_cycle().count("submitted") == 1
    mode(w.service, "scanner")
    seed_scan(db, calendar, w.service, [], day=DAY)
    next_day = calendar.next_session(DAY)
    world.clock.set(calendar.session(next_day).open + timedelta(minutes=30))
    store_frame(
        db, "AAA", frame_from_closes([market["AAA"]], calendar, start=DAY), world.clock.now()
    )
    world.signals.signals = [
        replace(
            sig(calendar, market, "AAA", action=SignalAction.SELL),
            bar_ts=calendar.daily_bar_timestamp(DAY),
        )
    ]
    result = w.env.svc.run_cycle()
    assert result.watchlist["entries"] == [] and not result.watchlist["details"]["fallback"]
    assert result.count("submitted") == 1 and world.broker.get_positions() == []


def test_recovery_includes_selected_symbols_outside_the_static_universe(watchlists, db, calendar):
    w = watchlists
    seed_scan(db, calendar, w.service, [{"symbol": "CCC"}])
    w.service.snapshot(DAY)
    cfg, clock = w.service.trading.config, w.service.clock
    registry, cache = ProviderRegistry({}, {}), MemoryCache()
    recovery = PaperDataRecovery(
        db,
        cfg,
        clock,
        calendar,
        IngestionService(db, registry, cfg, clock, calendar, cache),
        MarketDataService(db, registry, cfg, clock, calendar, cache),
        "paper",
    )
    assert "CCC" in recovery.symbols()


def test_live_watchlists_are_read_only(watchlists, db):
    service = watchlists.service
    service.mode = "live"
    assert service.get(DAY) is None
    with pytest.raises(RiskControlStateError, match="paper-only"):
        service.snapshot(DAY)
    with db.session() as s:
        assert not list(s.scalars(select(SessionWatchlist)))


def test_watchlist_migration_round_trip_preserves_existing_orders(
    watchlists, world, db, calendar, market
):
    world.signals.signals = [sig(calendar, market, "AAA")]
    assert watchlists.env.svc.run_cycle().count("submitted") == 1
    before = len(rows(db, Order))
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", db.url.replace("%", "%%"))
    command.downgrade(cfg, "0016")
    command.upgrade(cfg, "head")
    command.check(cfg)
    assert len(rows(db, Order)) == before
    assert all(row.watchlist_id is None for row in rows(db, Order))
