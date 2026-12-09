"""scripts/init_env.py: generates missing host secrets and never replaces set ones."""

from __future__ import annotations

import importlib.util
import stat
from pathlib import Path

from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("init_env", ROOT / "scripts" / "init_env.py")
assert _spec is not None and _spec.loader is not None
init_env = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(init_env)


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
