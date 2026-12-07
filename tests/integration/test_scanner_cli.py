"""Scanner operator commands preserve explicit timestamps and rerun intent."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

from typer.testing import CliRunner

from backend import cli


def test_scanner_cli_run_as_of_rerun_and_status(monkeypatch):
    calls = []

    class Scanner:
        def run(self, as_of, triggered_by, *, rerun):
            calls.append((as_of, triggered_by, rerun))
            return {"id": 8, "status": "partial", "candidate_count": 0}

        def status(self):
            return {"analysis_only": True, "execution_enabled": False}

    @contextmanager
    def container():
        yield SimpleNamespace(scanner=Scanner())

    monkeypatch.setattr(cli, "_container", container)
    runner = CliRunner()
    result = runner.invoke(
        cli.app,
        ["scanner", "run", "--as-of", "2024-07-10T20:00:00Z", "--rerun"],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["status"] == "partial"
    assert calls == [(datetime(2024, 7, 10, 20, tzinfo=UTC), "cli", True)]
    result = runner.invoke(cli.app, ["scanner", "status"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {"analysis_only": True, "execution_enabled": False}
    invalid = runner.invoke(cli.app, ["scanner", "run", "--as-of", "2024-07-10T20:00:00"])
    assert invalid.exit_code == 2 and len(calls) == 1
