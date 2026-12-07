"""The staging/production templates and the ECS task definitions: every setting is
real, live trading is off, and secrets come only from the secret manager."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.core.config import Settings

ROOT = Path(__file__).resolve().parents[2]
ENV_FILES = sorted((ROOT / "config" / "environments").glob("*.env.example"))
TASKDEFS = sorted((ROOT / "deploy" / "aws" / "ecs").glob("*.taskdef.json"))
SECRET_FIELDS = {
    name for name, field in Settings.model_fields.items() if "SecretStr" in str(field.annotation)
} | {"database_url", "redis_url"}


def _pairs(path: Path) -> dict[str, str]:
    pairs = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            pairs[key] = value
    return pairs


def test_templates_exist():
    assert {p.name for p in ENV_FILES} == {"production.env.example", "staging.env.example"}
    assert {p.name for p in TASKDEFS} == {
        "api.taskdef.json",
        "worker.taskdef.json",
        "migrate.taskdef.json",
        "frontend.taskdef.json",
    }


@pytest.mark.parametrize("path", ENV_FILES, ids=lambda p: p.name)
def test_environment_templates_are_valid_paper_only_and_hold_no_secrets(path):
    pairs = _pairs(path)
    for key in pairs:
        assert key.lower() in Settings.model_fields, f"{key} is not a setting"
        assert key.lower() not in SECRET_FIELDS, f"{key} is a secret; use the secret manager"
    assert pairs["ENVIRONMENT"] == path.name.split(".")[0]
    assert pairs["TRADING_MODE"] == "paper"
    assert pairs["LIVE_TRADING_ENABLED"] == "false"
    assert pairs["REQUIRE_ADMIN_MFA"] == "true"


@pytest.mark.parametrize("path", TASKDEFS, ids=lambda p: p.name)
def test_task_definitions_keep_live_off_and_secrets_in_the_secret_manager(path):
    task = json.loads(path.read_text())
    assert task["requiresCompatibilities"] == ["FARGATE"]
    (container,) = task["containerDefinitions"]
    assert container["readonlyRootFilesystem"] is True
    assert container["linuxParameters"]["capabilities"]["drop"] == ["ALL"]
    assert container["user"] in {"app", "node"}
    env = {e["name"]: e["value"] for e in container["environment"]}
    for name in env:
        assert name.lower() not in SECRET_FIELDS, f"{name} must come from secrets"
    assert env.get("LIVE_TRADING_ENABLED", "false") == "false"
    assert env.get("TRADING_MODE", "paper") == "paper"
    assert "LIVE_TRADING_CONFIRMATION" not in env
    for secret in container["secrets"]:
        assert secret["valueFrom"].startswith("arn:aws:secretsmanager:")
        assert "live" not in secret["name"].lower(), "live keys are never part of a deploy"
    if path.name != "frontend.taskdef.json":
        names = {s["name"] for s in container["secrets"]}
        assert "DATABASE_URL" in names
        owner = any(s["valueFrom"].endswith("owner_database_url") for s in container["secrets"])
        # Only the migration task connects as the schema owner.
        assert owner == (path.name == "migrate.taskdef.json")
