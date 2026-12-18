"""Rendered Compose stacks start a paper-only, privately probed worker by default."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "overlays",
    [
        [],
        ["docker/docker-compose.prod.yml"],
        ["docker/docker-compose.prod.yml", "docker/docker-compose.nuc.yml"],
    ],
)
def test_default_worker_in_every_compose_stack(overlays):
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker Compose is not installed")
    version = subprocess.run(  # noqa: S603 - fixed Docker command
        [docker, "compose", "version"],
        capture_output=True,
        text=True,
    )
    if version.returncode != 0:
        pytest.skip("Docker Compose plugin is not installed")
    args = [docker, "compose", "--env-file", "/dev/null", "-f", "docker/docker-compose.yml"]
    for overlay in overlays:
        args.extend(["-f", overlay])
    env = {
        **os.environ,
        "ATS_ENV_FILE": "/dev/null",
        "POSTGRES_PASSWORD": "test-only",
        "APP_DATABASE_PASSWORD": "test-only",
        "ATS_DOMAIN": "autopilot.example.com",
    }
    result = subprocess.run(  # noqa: S603 - fixed repository Compose files
        [*args, "config", "--format", "json"],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    # Parallel builds must not export different results to the same image tag.
    assert len({services[name]["image"] for name in ("api", "worker", "migrate")}) == 3
    assert services["api"]["build"] == services["worker"]["build"] == services["migrate"]["build"]
    worker = services["worker"]
    assert not worker.get("profiles")
    assert worker["command"] == ["paper-worker"]
    assert worker["restart"] == "unless-stopped"
    assert worker["environment"]["WORKER_HEALTH_PORT"] == "8081"
    assert not worker.get("ports")
    assert not worker["healthcheck"].get("disable")
    assert "http://127.0.0.1:8081/health" in worker["healthcheck"]["test"][-1]
