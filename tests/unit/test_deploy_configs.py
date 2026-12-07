"""The staging/production templates and the Azure Container Apps templates: every
setting is real, live trading is off, and secrets come only from Key Vault."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import pytest
import yaml
from pydantic import TypeAdapter

from backend.core.config import Settings

ROOT = Path(__file__).resolve().parents[2]
ENV_FILES = sorted((ROOT / "config" / "environments").glob("*.env.example"))
TEMPLATES = sorted((ROOT / "deploy" / "azure" / "containerapps").glob("*.yaml"))
SECRET_FIELDS = {
    name for name, field in Settings.model_fields.items() if "SecretStr" in str(field.annotation)
} | {"database_url", "redis_url"}
KEY_VAULT = "https://<KEY_VAULT_NAME>.vault.azure.net/secrets/"


def _pairs(path: Path) -> dict[str, str]:
    pairs = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            pairs[key] = value
    return pairs


def _load(name: str) -> dict:
    return yaml.safe_load((ROOT / "deploy" / "azure" / "containerapps" / name).read_text())


def test_templates_exist():
    assert {p.name for p in ENV_FILES} == {"production.env.example", "staging.env.example"}
    assert {p.name for p in TEMPLATES} == {
        "api.containerapp.yaml",
        "worker.containerapp.yaml",
        "frontend.containerapp.yaml",
        "migrate.job.yaml",
        "backup.job.yaml",
    }


@pytest.mark.parametrize("path", ENV_FILES, ids=lambda p: p.name)
def test_environment_templates_are_valid_paper_only_and_hold_no_secrets(path):
    pairs = _pairs(path)
    for key in pairs:
        assert key.lower() in Settings.model_fields, f"{key} is not a setting"
        assert key.lower() not in SECRET_FIELDS, f"{key} is a secret; use Key Vault"
    assert pairs["ENVIRONMENT"] == path.name.split(".")[0]
    assert pairs["TRADING_MODE"] == "paper"
    assert pairs["LIVE_TRADING_ENABLED"] == "false"
    assert pairs["REQUIRE_ADMIN_MFA"] == "true"


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_templates_keep_live_off_and_secrets_in_key_vault(path):
    doc = yaml.safe_load(path.read_text())
    app = path.name.split(".")[0]
    assert doc["name"] == f"ats-<ENV>-{app}"
    is_job = path.name.endswith(".job.yaml")
    assert doc["type"] == ("Microsoft.App/jobs" if is_job else "Microsoft.App/containerApps")
    (identity,) = doc["identity"]["userAssignedIdentities"]
    assert identity.endswith(f"/userAssignedIdentities/ats-<ENV>-{app}")
    props = doc["properties"]
    cfg = props["configuration"]
    # Images are pulled from ACR with the app's own managed identity: no registry password.
    assert cfg["registries"] == [{"server": "<ACR_NAME>.azurecr.io", "identity": identity}]
    secrets = cfg.get("secrets", [])
    for secret in secrets:
        assert set(secret) == {"name", "keyVaultUrl", "identity"}, "no inline secret values"
        assert secret["keyVaultUrl"] == KEY_VAULT + secret["name"]
        assert secret["identity"] == identity
        assert "live" not in secret["name"], "live keys are never part of a deploy"
    (container,) = props["template"]["containers"]
    assert container["image"].startswith("<ACR_NAME>.azurecr.io/ats-")
    assert container["image"].endswith(":<IMAGE_TAG>")
    env = {e["name"]: e for e in container["env"]}
    for name, var in env.items():
        if "secretRef" in var:
            assert var["secretRef"] in {s["name"] for s in secrets}
        else:
            assert name.lower() not in SECRET_FIELDS, f"{name} must come from Key Vault"
            field = Settings.model_fields.get(name.lower())
            if field is not None and "<" not in var["value"]:
                TypeAdapter(Annotated[field.annotation, field]).validate_python(var["value"])
    plain = {n: v["value"] for n, v in env.items() if "value" in v}
    assert plain.get("LIVE_TRADING_ENABLED", "false") == "false"
    assert plain.get("TRADING_MODE", "paper") == "paper"
    assert "LIVE_TRADING_CONFIRMATION" not in env
    if app in ("api", "worker", "migrate", "backup"):
        refs = {v.get("secretRef") for v in env.values()}
        assert env["DATABASE_URL"]["secretRef"] in {"app-database-url", "owner-database-url"}
        # Only migrations and backups connect as the schema owner.
        assert ("owner-database-url" in refs) == (app in ("migrate", "backup"))


def test_the_worker_runs_exactly_one_replica_with_a_liveness_probe():
    doc = _load("worker.containerapp.yaml")
    props = doc["properties"]
    assert "ingress" not in props["configuration"], "the worker serves no traffic"
    assert props["template"]["scale"] == {"minReplicas": 1, "maxReplicas": 1}
    assert props["template"]["terminationGracePeriodSeconds"] >= 120
    (container,) = props["template"]["containers"]
    assert container["args"] == ["worker"]
    env = {e["name"]: e.get("value") for e in container["env"]}
    (probe,) = container["probes"]
    assert probe["type"] == "Liveness"
    assert probe["httpGet"]["port"] == int(env["WORKER_HEALTH_PORT"])
    assert probe["httpGet"]["path"] == "/health"
    # The probe must not kill a worker in a long (but progressing) pass.
    assert int(env["WORKER_HEALTH_MAX_STALL_SECONDS"]) >= 900
    assert {"REDIS_URL", "DATABASE_URL"} <= set(env)


def test_only_the_frontend_is_public():
    api = _load("api.containerapp.yaml")["properties"]["configuration"]["ingress"]
    web = _load("frontend.containerapp.yaml")["properties"]["configuration"]["ingress"]
    assert api["external"] is False and api["targetPort"] == 8000
    assert web["external"] is True and web["allowInsecure"] is False
