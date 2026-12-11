"""CLI end-to-end: migrations, config check, CSV ingestion, coverage, gaps (synthetic CSV)."""

import json

import pytest
from typer.testing import CliRunner

from backend.cli import app
from backend.core import config as config_module

runner = CliRunner()


@pytest.fixture
def env(tmp_path, monkeypatch):
    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    # Synthetic test rows (not market data). 2024-07-04 is a holiday and must be rejected.
    (csv_dir / "AAPL_1Day_all.csv").write_text(
        "date,open,high,low,close,volume\n"
        "2024-07-01,10,11,9,10.5,1000\n2024-07-02,10.5,11,10,10.8,1200\n"
        "2024-07-03,10.8,11.2,10.6,11.0,900\n2024-07-04,11,11,11,11,1\n"
        "2024-07-05,11,11.5,10.9,11.4,1500\n"
    )
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'cli.db'}")
    monkeypatch.setenv("REDIS_URL", "")
    monkeypatch.setenv("CSV_DATA_DIR", str(csv_dir))
    monkeypatch.setenv("LOG_JSON", "false")
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    config_module.get_settings.cache_clear()
    yield
    config_module.get_settings.cache_clear()


def test_cli_flow(env):
    r = runner.invoke(app, ["init-db"])
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["config-check"])
    assert r.exit_code == 0, r.output
    check = json.loads(r.stdout)
    assert check["trading_mode"] == "paper" and check["providers_configured"] == ["csv"]

    r = runner.invoke(
        app,
        [
            "ingest",
            "bars",
            "--symbols",
            "AAPL",
            "--provider",
            "csv",
            "--start",
            "2024-07-01",
            "--end",
            "2024-07-06",
        ],
    )
    assert r.exit_code == 0, r.output
    out = json.loads(r.stdout)
    assert out["status"] == "partial" and out["rows_inserted"] == 4 and out["rows_rejected"] == 1
    assert out["issues"][0]["code"] == "non_session_date"

    r = runner.invoke(
        app,
        [
            "ingest",
            "bars",
            "--symbols",
            "AAPL",
            "--provider",
            "csv",
            "--start",
            "2024-07-01",
            "--end",
            "2024-07-06",
            "--mode",
            "full",
        ],
    )
    assert json.loads(r.stdout)["rows_inserted"] == 0  # idempotent

    r = runner.invoke(app, ["coverage"])
    assert "AAPL" in r.output and "4 bars" in r.output
    r = runner.invoke(app, ["gaps", "AAPL", "2024-07-01", "2024-07-05"])
    assert json.loads(r.stdout)["missing"] == []


def test_cli_live_mode_refused(env, monkeypatch):
    monkeypatch.setenv("TRADING_MODE", "live")
    config_module.get_settings.cache_clear()
    r = runner.invoke(app, ["config-check"])
    assert r.exit_code != 0


def test_cli_calendar():
    r = runner.invoke(app, ["calendar", "2024-07-01", "2024-07-05"])
    assert r.exit_code == 0
    assert "2024-07-03  13:30-17:00 UTC (early close)" in r.output
    assert "2024-07-04" not in r.output


def test_cli_strategies_and_signals(env):
    assert runner.invoke(app, ["init-db"]).exit_code == 0
    r = runner.invoke(
        app,
        ["ingest", "bars", "--symbols", "AAPL", "--provider", "csv", "--start", "2024-07-01"],
    )
    assert r.exit_code == 0, r.output

    check = json.loads(runner.invoke(app, ["config-check"]).stdout)
    assert len(check["strategies_enabled"]) == 5

    r = runner.invoke(app, ["strategies"])
    assert r.exit_code == 0 and len(json.loads(r.stdout)) == 9

    r = runner.invoke(app, ["signals", "generate", "--date", "2024-07-05", "--symbols", "AAPL"])
    assert r.exit_code == 0, r.output
    out = json.loads(r.stdout)
    # Four synthetic bars are far too few for any strategy: every signal is a HOLD.
    assert out["signals"] == 5 and out["by_action"] == {"hold": 5} and out["actionable"] == []
    assert out["as_of"].startswith("2024-07-05T20:00:00")

    rows = json.loads(runner.invoke(app, ["signals", "list", "--symbol", "AAPL"]).stdout)
    assert len(rows) == 5 and all(row["action"] == "hold" for row in rows)
    assert any("insufficient history" in row["reason"] for row in rows)
    runs = json.loads(runner.invoke(app, ["signals", "runs"]).stdout)
    assert runs[0]["signals"] == 5 and runs[0]["triggered_by"] == "cli"

    r = runner.invoke(app, ["indicators", "AAPL", "--as-of", "2024-07-05T20:00:00Z"])
    assert r.exit_code == 0, r.output
    snap = json.loads(r.stdout)
    assert snap["values"]["close"] == 11.4 and snap["values"]["sma_200"] is None

    assert runner.invoke(app, ["signals", "generate", "--date", "2024-07-04"]).exit_code == 2
    assert runner.invoke(app, ["signals", "generate", "--as-of", "2024-07-05"]).exit_code == 2
    r = runner.invoke(app, ["signals", "generate", "--strategies", "nope", "--date", "2024-07-05"])
    assert r.exit_code == 2


def test_cli_rejects_invalid_strategy_config(env, tmp_path, monkeypatch):
    from pathlib import Path

    from backend.core.config import DEFAULT_TRADING_CONFIG

    bad = tmp_path / "trading.yaml"
    text = Path(DEFAULT_TRADING_CONFIG).read_text().replace("lookback: 126", "lookback: 5")
    bad.write_text(text)
    monkeypatch.setenv("TRADING_CONFIG_PATH", str(bad))
    config_module.get_settings.cache_clear()
    r = runner.invoke(app, ["config-check"])
    assert r.exit_code == 2
    assert "invalid parameters for strategy momentum" in r.output


def test_cli_backtests(env, tmp_path):
    """Backtest commands print figures only together with range, costs and assumptions."""
    from datetime import UTC, date, datetime

    from backend.backtesting.report import SYNTHETIC_WARNING
    from backend.core.calendar import TradingCalendar
    from backend.database.session import Database
    from tests.fixtures import random_walk_frame, start_for, store_frame

    assert runner.invoke(app, ["init-db"]).exit_code == 0
    calendar = TradingCalendar()
    db = Database(f"sqlite:///{tmp_path / 'cli.db'}")
    start = start_for(calendar, date(2024, 7, 10), 400)
    for i, symbol in enumerate(["SPY", "AAPL", "MSFT", "JPM"]):
        frame = random_walk_frame(calendar, 400, seed=70 + i, start=start)
        frame["volume"] *= 40
        store_frame(db, symbol, frame, datetime(2024, 7, 11, tzinfo=UTC))
    db.engine.dispose()

    common = ["--start", "2024-02-01", "--end", "2024-07-10", "--symbols", "AAPL,MSFT,JPM"]
    r = runner.invoke(app, ["backtest", "run", "breakout", *common, "--param", "channel=30"])
    assert r.exit_code == 0, r.output
    out = json.loads(r.stdout)
    assert out["status"] == "succeeded" and out["params"]["channel"] == 30
    assert out["start_date"] == "2024-02-01" and out["end_date"] == "2024-07-10"
    assert out["data"]["providers"] == {"synthetic-test": out["data"]["bars"]}
    assert out["costs"]["slippage_bps"] == 3.0 and out["assumptions"][0] == SYNTHETIC_WARNING
    assert out["metrics"]["trades"] == out["trade_count"]
    assert SYNTHETIC_WARNING in r.stderr
    backtest_id = out["backtest_id"]

    r = runner.invoke(app, ["backtest", "show", str(backtest_id), "--trades", "3", "--equity"])
    assert r.exit_code == 0, r.output
    shown = json.loads(r.stdout)
    assert shown["metrics"] == out["metrics"] and len(shown["trades"]) <= 3
    assert len(shown["equity_curve"]) == out["data"]["sessions"]
    assert shown["assumptions"] == out["assumptions"]

    r = runner.invoke(
        app,
        [
            "backtest",
            "walk-forward",
            "breakout",
            "--start",
            "2024-01-02",
            "--end",
            "2024-07-10",
            "--symbols",
            "AAPL,MSFT,JPM",
            "--grid",
            "channel=10,20",
            "--train",
            "60",
            "--test",
            "20",
        ],
    )
    assert r.exit_code == 0, r.output
    wf = json.loads(r.stdout)
    assert wf["kind"] == "walk_forward" and wf["trials"] == 6 and len(wf["windows"]) == 3
    assert wf["verdict"] in ("rejected", "not_rejected") and wf["assumptions"]

    r = runner.invoke(app, ["backtest", "compare", *common, "--strategies", "breakout,volume"])
    assert r.exit_code == 0, r.output
    compared = json.loads(r.stdout)
    assert [b["strategy"] for b in compared] == ["breakout", "volume"]
    assert all(b["costs"] and b["assumptions"] and b["data"]["first_session"] for b in compared)

    listed = json.loads(runner.invoke(app, ["backtest", "list"]).stdout)
    assert len(listed) == 4 and all("metrics" not in row for row in listed)
    assert listed[0]["synthetic_data"] is True

    # Validation errors are usage errors; nothing runs.
    bad = [
        ["backtest", "run", "nope", *common],
        ["backtest", "run", "breakout", *common, "--param", "channel"],
        ["backtest", "run", "breakout", "--start", "2024-02-01", "--end", "2030-01-02"],
        ["backtest", "run", "breakout", "--start", "02/01/2024", "--end", "2024-07-10"],
    ]
    for args in bad:
        assert runner.invoke(app, args).exit_code == 2, args
    assert runner.invoke(app, ["backtest", "show", "999"]).exit_code == 1
    r = runner.invoke(app, ["backtest", "run", "breakout", *common[:4], "--symbols", "ZZZZ"])
    assert r.exit_code == 1 and "no stored bars" in r.stderr
    assert len(json.loads(runner.invoke(app, ["backtest", "list"]).stdout)) == 5


def test_cli_risk_controls(env, tmp_path):
    """Kill switch and halt reset need the typed confirmation; dry runs are stored."""
    from datetime import datetime, timedelta

    from backend.core.calendar import TradingCalendar
    from backend.core.clock import FixedClock
    from backend.core.config import DEFAULT_TRADING_CONFIG, load_trading_config
    from backend.database.session import Database
    from backend.risk.service import RiskService

    assert runner.invoke(app, ["init-db"]).exit_code == 0
    r = runner.invoke(app, ["risk", "status"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout)["kill_switch"] is False

    r = runner.invoke(app, ["risk", "kill-switch", "on", "--reason", "drill"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout)["kill_switch"] is True and "kill switch ON" in r.stderr

    off = ["risk", "kill-switch", "off", "--reason", "drill over"]
    r = runner.invoke(app, off, input="yes\n")
    assert r.exit_code == 1 and "not confirmed" in r.stderr
    assert json.loads(runner.invoke(app, ["risk", "status"]).stdout)["kill_switch"] is True
    r = runner.invoke(app, off, input="RESUME TRADING\n")
    assert r.exit_code == 0, r.output
    assert json.loads(runner.invoke(app, ["risk", "status"]).stdout)["kill_switch"] is False
    r = runner.invoke(app, off, input="RESUME TRADING\n")
    assert r.exit_code == 1 and "not active" in r.stderr

    reset = ["risk", "reset-halt", "--reason", "reviewed"]
    r = runner.invoke(app, reset, input="RESUME TRADING\n")
    assert r.exit_code == 1 and "not halted" in r.stderr

    calendar = TradingCalendar()
    db = Database(f"sqlite:///{tmp_path / 'cli.db'}")
    close = calendar.session(datetime(2024, 7, 9).date()).close
    risk = RiskService(
        db,
        load_trading_config(DEFAULT_TRADING_CONFIG),
        FixedClock(close + timedelta(days=1)),
        calendar,
    )
    risk.record_account_snapshot(equity=100_000, cash=0, buying_power=0, source="test", ts=close)
    halted = risk.record_account_snapshot(
        equity=90_000, cash=0, buying_power=0, source="test", ts=close + timedelta(hours=20)
    )
    db.engine.dispose()
    assert halted.halt_triggered == "drawdown"
    r = runner.invoke(app, reset, input="no\n")
    assert r.exit_code == 1
    r = runner.invoke(app, reset, input="RESUME TRADING\n")
    assert r.exit_code == 0, r.output
    assert json.loads(runner.invoke(app, ["risk", "status"]).stdout)["halted"] is False

    evaluate = ["risk", "evaluate", "MSFT", "--equity", "100000", "--cash", "100000"]
    r = runner.invoke(app, [*evaluate, "--stop", "95", "--price", "100", "--key", "cli-1"])
    assert r.exit_code == 0, r.output
    out = json.loads(r.stdout)
    assert out["approved"] is False and "data_freshness" in out["failed"]  # no MSFT bars
    assert f"dry run #{out['id']}: REJECTED" in r.stderr
    r = runner.invoke(app, [*evaluate, "--stop", "95", "--price", "100", "--key", "cli-1"])
    assert r.exit_code == 1 and "already evaluated" in r.stderr
    r = runner.invoke(app, [*evaluate, "--holding", "AAPL-10-5"])
    assert r.exit_code == 2 and "SYMBOL:QTY:AVG_PRICE" in r.output
    r = runner.invoke(app, [*evaluate, "--side", "hold"])
    assert r.exit_code == 2

    listed = json.loads(runner.invoke(app, ["risk", "decisions", "--rejected"]).stdout)
    assert [d["id"] for d in listed] == [out["id"]]
    shown = json.loads(runner.invoke(app, ["risk", "decision", str(out["id"])]).stdout)
    assert shown["checks"] and shown["actor"] == "cli"
    assert runner.invoke(app, ["risk", "decision", "999"]).exit_code == 1


def prompted(result) -> dict:
    """JSON output of a command that prompted: CliRunner echoes the typed input to stdout
    (in a terminal that is the terminal's echo; the prompt itself goes to stderr)."""
    return json.loads(result.stdout.split("\n", 1)[1])


def test_cli_ai(env, tmp_path, monkeypatch):
    """Model workflow from the CLI on SYNTHETIC bars; admin actions need a typed phrase."""
    from datetime import UTC, date, datetime

    import yaml

    from backend.core.calendar import TradingCalendar
    from backend.database.session import Database
    from tests.fixtures import ar1_frame, start_for, store_frame
    from tests.integration.test_ai_service import SYMBOLS, config

    cfg = tmp_path / "trading.yaml"
    cfg.write_text(yaml.safe_dump(config().config.model_dump(mode="json")))
    monkeypatch.setenv("TRADING_CONFIG_PATH", str(cfg))
    monkeypatch.setenv("MODEL_SIGNING_KEY", "s" * 40)
    assert runner.invoke(app, ["init-db"]).exit_code == 0
    calendar = TradingCalendar()
    db = Database(f"sqlite:///{tmp_path / 'cli.db'}")
    start = start_for(calendar, date(2024, 7, 10), 420)
    for i, symbol in enumerate(SYMBOLS):
        frame = ar1_frame(calendar, 420, phi=-0.3, seed=200 + i, start=start)
        store_frame(db, symbol, frame, datetime(2024, 7, 11, tzinfo=UTC))
    db.engine.dispose()

    train = ["ai", "train", "direction", "logistic", "--horizon", "1"]
    train += ["--start", start.isoformat(), "--end", "2024-07-09", "--symbols", ",".join(SYMBOLS)]
    r = runner.invoke(app, train)
    assert r.exit_code == 0, r.output
    out = json.loads(r.stdout)
    assert out["status"] == "candidate" and out["validation_passed"] is True
    assert "SYNTHETIC" in r.stderr
    model_id = out["model_id"]

    r = runner.invoke(app, ["ai", "train", "profit", "logistic", "--start", "x", "--end", "y"])
    assert r.exit_code != 0

    # A baseline is never a candidate: refused before any confirmation is asked for.
    r = runner.invoke(app, ["ai", "train", "direction", "baseline", *train[4:]])
    assert r.exit_code == 0, r.output
    baseline_id = json.loads(r.stdout)["model_id"]
    r = runner.invoke(app, ["ai", "approve", str(baseline_id), "--reason", "no"])
    assert r.exit_code == 1 and "failed validation (candidate_model" in r.stderr
    assert "Type" not in r.stderr

    r = runner.invoke(app, ["ai", "model", str(model_id)])
    assert json.loads(r.stdout)["evaluation"]["pooled"]["skill"] > 0
    assert runner.invoke(app, ["ai", "model", "999"]).exit_code == 1

    approve = ["ai", "approve", str(model_id), "--reason", "validation reviewed"]
    r = runner.invoke(app, approve, input="yes\n")
    assert r.exit_code == 1 and "not confirmed" in r.stderr
    r = runner.invoke(app, ["ai", "models", "--status", "approved"])
    assert json.loads(r.stdout) == []
    r = runner.invoke(app, ["ai", "models", "--status", "candidate"])
    assert [m["id"] for m in json.loads(r.stdout)] == [baseline_id, model_id]
    r = runner.invoke(app, approve, input=f"APPROVE {model_id}\n")
    assert r.exit_code == 0, r.output
    assert prompted(r)["status"] == "approved"

    promote = ["ai", "promote", str(model_id), "--reason", "first model"]
    r = runner.invoke(app, promote, input=f"PROMOTE {model_id}\n")
    assert r.exit_code == 1 and "no comparison" in r.stderr
    r = runner.invoke(app, ["ai", "compare", str(model_id)])
    assert r.exit_code == 0 and json.loads(r.stdout)["challenger_better"] is True
    r = runner.invoke(app, promote, input=f"PROMOTE {model_id}\n")
    assert r.exit_code == 0 and prompted(r)["status"] == "production"

    r = runner.invoke(
        app, ["ai", "predict", "AR0", "--name", "direction-1d", "--as-of", "2024-07-10"]
    )
    assert r.exit_code == 0, r.output
    pred = json.loads(r.stdout)
    assert 0 < pred["probability"] < 1 and pred["model"]["id"] == model_id
    r = runner.invoke(app, ["ai", "predict", "AR0", "--name", "volatility-10d"])
    assert r.exit_code == 1 and "no production model" in r.stderr

    rollback = ["ai", "rollback", "direction-1d", "--reason", "test"]
    r = runner.invoke(app, rollback, input="ROLLBACK direction-1d\n")
    assert r.exit_code == 1 and "replaced no earlier" in r.stderr
    retire = ["ai", "retire", str(model_id), "--reason", "done"]
    r = runner.invoke(app, retire, input=f"RETIRE {model_id}\n")
    assert r.exit_code == 0 and prompted(r)["status"] == "retired"

    # Text analysis commands run on an empty news table; filings need a User-Agent.
    r = runner.invoke(app, ["ai", "sentiment", "score"])
    assert r.exit_code == 0 and json.loads(r.stdout)["scored"] == 0
    r = runner.invoke(app, ["ai", "sentiment", "show", "AR0", "--as-of", "2024-07-10"])
    assert r.exit_code == 0 and json.loads(r.stdout)["news"]["count"] == 0
    r = runner.invoke(app, ["ai", "events", "detect"])
    assert r.exit_code == 0 and json.loads(r.stdout)["inserted"] == 0
    r = runner.invoke(app, ["ai", "events", "list", "--source", "tweets"])
    assert r.exit_code == 1
    r = runner.invoke(app, ["ai", "filings", "list"])
    assert r.exit_code == 0 and json.loads(r.stdout) == []
    r = runner.invoke(app, ["ingest", "filings", "--symbols", "AR0"])
    assert r.exit_code != 0 and "SEC_EDGAR_USER_AGENT" in str(r.exception)


def test_cli_trading(env, tmp_path, monkeypatch):
    """Paper trading commands against the simulated broker on a weekend (the market
    is closed, so a cycle reconciles and places nothing); the live gate refuses."""
    from datetime import UTC, datetime

    from backend.core.clock import SystemClock

    saturday = datetime(2024, 7, 13, 15, 0, tzinfo=UTC)
    monkeypatch.setattr(SystemClock, "now", lambda self: saturday)
    assert runner.invoke(app, ["init-db"]).exit_code == 0

    # No broker configured: the trading commands say so.
    r = runner.invoke(app, ["trade", "reconcile"])
    assert r.exit_code == 2 and "BROKER=none" in r.stderr
    waiting = runner.invoke(app, ["worker", "run", "--once"])
    assert waiting.exit_code == 0, waiting.output
    assert json.loads(waiting.stdout)[0]["status"] == "waiting_for_setup"

    monkeypatch.setenv("BROKER", "simulated")
    monkeypatch.setenv("SIMULATED_BROKER_STATE_PATH", str(tmp_path / "sim.json"))
    config_module.get_settings.cache_clear()
    assert json.loads(runner.invoke(app, ["config-check"]).stdout)["broker"] == "simulated"

    r = runner.invoke(app, ["trade", "account"])
    assert r.exit_code == 0, r.output
    account = json.loads(r.stdout)
    assert account["paper"] is True and account["account"]["equity"] == 100_000
    assert account["account"]["account_id"].startswith("****")

    r = runner.invoke(app, ["trade", "cycle"], input="n\n")
    assert r.exit_code == 1
    r = runner.invoke(app, ["trade", "cycle", "--yes"])
    assert r.exit_code == 0, r.output
    cycle = json.loads(r.stdout)
    assert cycle["submitted"] == 0 and "market" in cycle["skipped_reason"]

    r = runner.invoke(app, ["trade", "reconcile"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout)["status"] == "ok"
    recs = json.loads(runner.invoke(app, ["trade", "reconciliations"]).stdout)
    assert len(recs) >= 2
    one = runner.invoke(app, ["trade", "reconciliations", str(recs[0]["id"])])
    assert json.loads(one.stdout)["account"]["equity"] == 100_000
    assert runner.invoke(app, ["trade", "reconciliations", "999"]).exit_code == 1

    status = json.loads(runner.invoke(app, ["trade", "status"]).stdout)
    assert status["broker"] == "simulated" and status["open_orders"] == 0
    assert json.loads(runner.invoke(app, ["trade", "orders"]).stdout) == []
    assert json.loads(runner.invoke(app, ["trade", "trades"]).stdout) == []
    runs = json.loads(runner.invoke(app, ["trade", "runs"]).stdout)
    assert [r["kind"] for r in runs] == ["trading_cycle"]

    # The worker's first pass reconciles; nothing else is due on a Saturday.
    r = runner.invoke(app, ["worker", "run", "--once"])
    assert r.exit_code == 0, r.output
    assert [j["job"] for j in json.loads(r.stdout)] == ["reconciliation"]

    r = runner.invoke(app, ["trade", "report"])
    assert r.exit_code == 1 and "--generate" in r.stderr
    r = runner.invoke(app, ["trade", "report", "--generate"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout)["session_date"] == "2024-07-13"
    r = runner.invoke(app, ["trade", "report", "--date", "2024-07-20", "--generate"])
    assert r.exit_code == 1 and "future" in r.stderr
    r = runner.invoke(app, ["trade", "period-report", "--period", "monthly"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout)["start_date"] == "2024-07-01"
    r = runner.invoke(app, ["trade", "period-report", "--text", "--date", "2024-07-10"])
    assert r.exit_code == 0 and "Week 2024-07-08 to 2024-07-14" in r.stdout
    r = runner.invoke(app, ["trade", "period-report", "--period", "yearly"])
    assert r.exit_code == 2

    live = json.loads(runner.invoke(app, ["live", "status"]).stdout)
    assert live["live_orders_allowed"] is False and live["track_record"]["trading_days"] == 0
    r = runner.invoke(app, ["live", "authorize", "--reason", "try"], input="x\n")
    assert r.exit_code == 1 and "does not meet the minimums" in r.stderr
    r = runner.invoke(app, ["live", "revoke", "--reason", "none active"])
    assert r.exit_code == 1 and "no active" in r.stderr
