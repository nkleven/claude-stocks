"""The home-server (NUC) overlay and deploy script: nothing is published beyond
localhost, Caddy is opt-in, and the script keeps its safety checks."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
OVERLAY = ROOT / "docker" / "docker-compose.nuc.yml"
SCRIPT = ROOT / "scripts" / "deploy-nuc.sh"


def test_overlay_publishes_the_dashboard_on_localhost_only():
    services = yaml.safe_load(OVERLAY.read_text())["services"]
    for name, service in services.items():
        for port in service.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), f"{name} publishes {port} beyond localhost"
    assert services["frontend"]["ports"] == ["127.0.0.1:3000:3000"]


def test_overlay_makes_public_tls_opt_in():
    services = yaml.safe_load(OVERLAY.read_text())["services"]
    assert services["caddy"]["profiles"] == ["public-tls"]
    # Only access is changed; hardening, roles and the trading mode come from the prod overlay.
    assert set(services) == {"frontend", "caddy"}


def test_deploy_script_is_executable_strict_bash():
    assert os.access(SCRIPT, os.X_OK)
    text = SCRIPT.read_text()
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "set -euo pipefail" in text
    bash = shutil.which("bash")
    assert bash is not None
    subprocess.run([bash, "-n", str(SCRIPT)], check=True)  # noqa: S603 - fixed script from this repository


def test_deploy_script_keeps_its_safety_checks():
    text = SCRIPT.read_text()
    # Market-hours guard, pre-deploy backup, build before touching the running stack.
    assert "TZ=America/New_York" in text and "--allow-market-hours" in text
    assert "backup.sh /backups" in text
    assert text.index("build --pull") < text.index("up -d --remove-orphans")
    assert text.index("backup.sh /backups") < text.index("build --pull")
    # It never touches trading mode, live authorization or the kill switch.
    for forbidden in ("TRADING_MODE=", "LIVE_TRADING_ENABLED=", "live authorize", "kill-switch"):
        assert forbidden not in text


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
def test_deploy_script_passes_shellcheck():
    shellcheck = shutil.which("shellcheck")
    assert shellcheck is not None
    subprocess.run([shellcheck, str(SCRIPT)], check=True)  # noqa: S603 - fixed script from this repository
