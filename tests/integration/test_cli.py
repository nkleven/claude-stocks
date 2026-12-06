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
