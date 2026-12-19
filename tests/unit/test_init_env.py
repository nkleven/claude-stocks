"""scripts/init_env.py: generates missing host secrets and never replaces set ones."""

from __future__ import annotations

import importlib.util
import stat
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("init_env", ROOT / "scripts" / "init_env.py")
assert _spec is not None and _spec.loader is not None
init_env = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(init_env)


@pytest.fixture(autouse=True)
def _no_host_registries(monkeypatch):
    # Keep tests independent of this machine's pip/npm configuration.
    monkeypatch.setattr(init_env, "detect_registries", lambda: {})


def _values(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            out[key] = value
    return out


def test_creates_env_from_the_example_with_every_secret(tmp_path):
    env = tmp_path / ".env"
    assert init_env.main(["--env", str(env), "--example", str(ROOT / ".env.example")]) == 0
    values = _values(env)
    for name in init_env.GENERATED:
        assert len(values[name]) >= 32, name
    assert values["POSTGRES_PASSWORD"] != "change-me"
    Fernet(values["CREDENTIAL_ENCRYPTION_KEYS"].encode())  # a valid vault key
    assert len(set(values[name] for name in init_env.GENERATED)) == len(init_env.GENERATED)
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    # Everything else from the template is kept.
    assert values["TRADING_MODE"] == "paper" and values["BROKER"] == "simulated"


def test_existing_values_and_placeholders_are_kept(tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text("POSTGRES_PASSWORD=change-me\nJWT_SECRET=keep-this-one\nMODEL_SIGNING_KEY=\n")
    assert init_env.main(["--env", str(env), "--example", str(tmp_path / "missing")]) == 0
    values = _values(env)
    assert values["POSTGRES_PASSWORD"] == "change-me"  # an existing database may use it
    assert values["JWT_SECRET"] == "keep-this-one"
    assert len(values["MODEL_SIGNING_KEY"]) >= 32
    # Names absent from the file are appended.
    assert {"APP_DATABASE_PASSWORD", "CREDENTIAL_ENCRYPTION_KEYS"} <= values.keys()
    captured = capsys.readouterr()
    assert "POSTGRES_PASSWORD is still" in captured.err
    assert values["MODEL_SIGNING_KEY"] not in captured.out  # values are never printed


def test_second_run_changes_nothing(tmp_path):
    env = tmp_path / ".env"
    args = ["--env", str(env), "--example", str(ROOT / ".env.example")]
    init_env.main(args)
    before = env.read_text()
    init_env.main(args)
    assert env.read_text() == before


MIRROR = {
    "PIP_INDEX_URL": "https://feed.example/pypi/simple/",
    "NPM_CONFIG_REGISTRY": "https://feed.example/npm/",
}


def test_registries_are_copied_from_the_host_into_empty_settings():
    text = "PIP_INDEX_URL=\nNPM_CONFIG_REGISTRY=\nOTHER=1\n"
    out, names, skipped = init_env.add_registries(text, detect=lambda: dict(MIRROR))
    assert out == (
        "PIP_INDEX_URL=https://feed.example/pypi/simple/\n"
        "NPM_CONFIG_REGISTRY=https://feed.example/npm/\nOTHER=1\n"
    )
    assert names == ["PIP_INDEX_URL", "NPM_CONFIG_REGISTRY"] and skipped == []


def test_registries_absent_from_the_file_are_appended():
    out, names, _ = init_env.add_registries("A=1", detect=lambda: dict(MIRROR))
    assert out.startswith("A=1\n") and "NPM_CONFIG_REGISTRY=https://feed.example/npm/\n" in out
    assert names == ["PIP_INDEX_URL", "NPM_CONFIG_REGISTRY"]


def test_registries_keep_set_values_and_skip_public_defaults_and_credentials():
    def detect():
        return {
            "PIP_INDEX_URL": "https://user:token@feed.example/pypi/simple/",
            "NPM_CONFIG_REGISTRY": "https://registry.npmjs.org/",
        }

    out, names, skipped = init_env.add_registries("PIP_INDEX_URL=\n", detect=detect)
    assert out == "PIP_INDEX_URL=\n" and names == [] and skipped == ["PIP_INDEX_URL"]

    text = "PIP_INDEX_URL=https://mine/\nNPM_CONFIG_REGISTRY=https://mine/npm/\n"
    called = []
    out, names, _ = init_env.add_registries(text, detect=lambda: called.append(1) or MIRROR)
    assert out == text and names == [] and called == []  # nothing to fill: no detection


def test_main_writes_detected_registries(tmp_path, monkeypatch):
    monkeypatch.setattr(init_env, "detect_registries", lambda: dict(MIRROR))
    env = tmp_path / ".env"
    assert init_env.main(["--env", str(env), "--example", str(ROOT / ".env.example")]) == 0
    assert _values(env)["PIP_INDEX_URL"] == MIRROR["PIP_INDEX_URL"]


def test_pip_index_is_read_from_merged_config_listing():
    listing = (
        "global.index-url='https://machine.example/simple/'\n"
        "global.timeout='60'\n"
        "install.index-url='https://user.example/simple/'\n"
    )
    assert init_env.pip_index_from_config_list(listing) == "https://user.example/simple/"
    assert init_env.pip_index_from_config_list("") == ""
