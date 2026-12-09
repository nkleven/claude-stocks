"""scripts/backup.sh and scripts/restore.sh round trip on PostgreSQL: plain and
encrypted archives, artifacts, and refusal of a tampered archive."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from backend.core.enums import Role
from backend.core.security import hash_password
from backend.database.base import Base
from backend.database.repositories.system import AuditRepository, UserRepository
from backend.database.session import MIGRATIONS_DIR

ROOT = Path(__file__).resolve().parents[2]
RESTORE_DB = "ats_restore_check"

pytestmark = pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL", "").startswith("postgresql")
    or shutil.which("pg_dump") is None,
    reason="needs TEST_DATABASE_URL on PostgreSQL and pg_dump",
)


def run(script, *args, env, check=True, input=None):
    out = subprocess.run(  # noqa: S603 - fixed scripts from this repository
        [shutil.which("bash") or "/bin/bash", str(ROOT / "scripts" / script), *args],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
        input=input,
    )
    if check:
        assert out.returncode == 0, f"{script} failed:\n{out.stderr}"
    return out


def counts(url):
    engine = create_engine(url)
    with engine.connect() as c:
        out = {t: c.scalar(text(f"select count(*) from {t}")) for t in Base.metadata.tables}  # noqa: S608
        out["alembic"] = c.scalar(text("select version_num from alembic_version"))
    engine.dispose()
    return out


@pytest.fixture
def target():
    src = make_url(os.environ["TEST_DATABASE_URL"])
    admin = create_engine(src.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.exec_driver_sql(f"DROP DATABASE IF EXISTS {RESTORE_DB}")
        c.exec_driver_sql(f"CREATE DATABASE {RESTORE_DB}")
    yield src.set(database=RESTORE_DB).render_as_string(hide_password=False)
    with admin.connect() as c:
        c.exec_driver_sql(f"DROP DATABASE IF EXISTS {RESTORE_DB} WITH (FORCE)")
    admin.dispose()


@pytest.fixture
def seeded(db, clock):
    with db.session() as s:
        UserRepository(s).create(
            "ops", hash_password("Backup-Test-Passw0rd"), Role.ADMIN, clock.now()
        )
        for i in range(5):
            AuditRepository(s).record("ops", f"test.event{i}", clock.now())
    return db


def test_round_trip_plain_and_encrypted(seeded, target, tmp_path):
    source_url = os.environ["TEST_DATABASE_URL"]
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "model.bin").write_bytes(b"\x00model")
    env = {"DATABASE_URL": source_url, "MODEL_ARTIFACT_DIR": str(artifacts)}
    archive = Path(run("backup.sh", str(tmp_path / "b"), env=env).stdout.strip())
    assert archive.exists() and Path(f"{archive}.sha256").exists()
    expected = counts(source_url)
    assert expected["users"] == 1 and expected["audit_events"] >= 5

    out = tmp_path / "files"
    r = run(
        "restore.sh",
        str(archive),
        "--yes",
        env={"DATABASE_URL": target, "RESTORE_FILES_DIR": str(out)},
    )
    assert "alembic_revision=" in r.stderr
    assert counts(target) == expected
    assert (out / "model_artifacts" / "model.bin").read_bytes() == b"\x00model"

    # Encrypted, restored over the previous restore (contents replaced, not merged).
    secret = tmp_path / "pass"
    secret.write_text("correct horse battery staple\n")
    enc = Path(
        run(
            "backup.sh",
            str(tmp_path / "e"),
            env={"DATABASE_URL": source_url, "BACKUP_PASSPHRASE_FILE": str(secret)},
        ).stdout.strip()
    )
    assert enc.suffix == ".gpg" and b"audit_events" not in enc.read_bytes()
    run(
        "restore.sh",
        str(enc),
        "--yes",
        env={"DATABASE_URL": target, "BACKUP_PASSPHRASE_FILE": str(secret)},
    )
    assert counts(target) == expected
    wrong = tmp_path / "wrong"
    wrong.write_text("nope\n")
    bad = run(
        "restore.sh",
        str(enc),
        "--yes",
        check=False,
        env={"DATABASE_URL": target, "BACKUP_PASSPHRASE_FILE": str(wrong)},
    )
    assert bad.returncode != 0 and "decryption failed" in bad.stderr


def test_tampered_or_unconfirmed_restores_change_nothing(seeded, target, tmp_path):
    source_url = os.environ["TEST_DATABASE_URL"]
    archive = Path(run("backup.sh", str(tmp_path), env={"DATABASE_URL": source_url}).stdout.strip())
    no = run("restore.sh", str(archive), env={"DATABASE_URL": target}, check=False, input="other\n")
    assert no.returncode != 0 and "not confirmed" in no.stderr
    data = bytearray(archive.read_bytes())
    data[len(data) // 2] ^= 0xFF
    archive.write_bytes(bytes(data))
    bad = run("restore.sh", str(archive), "--yes", env={"DATABASE_URL": target}, check=False)
    assert bad.returncode != 0 and "checksum mismatch" in bad.stderr
    engine = create_engine(target)
    with engine.connect() as c:  # the target is still empty
        assert c.scalar(text("select count(*) from pg_tables where schemaname='public'")) == 0
    engine.dispose()


def test_dump_from_a_newer_pg_dump_is_refused_with_a_reason(seeded, target, tmp_path):
    import hashlib
    import tarfile

    archive = Path(
        run(
            "backup.sh", str(tmp_path / "b"), env={"DATABASE_URL": os.environ["TEST_DATABASE_URL"]}
        ).stdout.strip()
    )
    unpacked = tmp_path / "x"
    with tarfile.open(archive) as t:
        t.extractall(unpacked, filter="data")
    manifest = unpacked / "MANIFEST"
    lines = [
        "pg_dump=pg_dump (PostgreSQL) 99.0" if line.startswith("pg_dump=") else line
        for line in manifest.read_text().splitlines()
    ]
    manifest.write_text("\n".join(lines) + "\n")
    newer = tmp_path / "newer.tar"
    with tarfile.open(newer, "w") as t:
        for f in sorted(unpacked.iterdir()):
            t.add(f, arcname=f"./{f.name}")
    digest = hashlib.sha256(newer.read_bytes()).hexdigest()
    Path(f"{newer}.sha256").write_text(f"{digest}  newer.tar\n")
    out = run("restore.sh", str(newer), "--yes", env={"DATABASE_URL": target}, check=False)
    assert out.returncode != 0 and "made by pg_dump 99" in out.stderr


def scratch_databases(db):
    with db.engine.connect() as c:
        return set(
            c.scalars(
                text("SELECT datname FROM pg_database WHERE datname LIKE 'ats_restore_verify_%'")
            )
        )


def test_encrypted_restore_check_is_isolated_audited_and_cleans_up_on_failure(
    seeded, target, tmp_path
):
    secret = tmp_path / "pass"
    secret.write_text("synthetic restore verification passphrase\n")
    env = {
        "DATABASE_URL": os.environ["TEST_DATABASE_URL"],
        "BACKUP_PASSPHRASE_FILE": str(secret),
    }
    archive = Path(run("backup.sh", str(tmp_path / "archives"), env=env).stdout.strip())
    expected = counts(env["DATABASE_URL"])
    existing = scratch_databases(seeded)
    run("verify-backup.sh", str(archive), env=env)
    actual = counts(env["DATABASE_URL"])
    assert actual.pop("audit_events") == expected.pop("audit_events") + 1
    assert actual == expected and scratch_databases(seeded) == existing
    wrong = tmp_path / "wrong"
    wrong.write_text("deliberately wrong verification passphrase\n")
    failure = run(
        "verify-backup.sh",
        str(archive),
        env={**env, "BACKUP_PASSPHRASE_FILE": str(wrong)},
        check=False,
    )
    assert failure.returncode != 0 and "decryption failed" in failure.stderr
    assert scratch_databases(seeded) == existing
    with seeded.engine.connect() as c:
        events = c.execute(
            text(
                "SELECT actor, action, details FROM audit_events "
                "WHERE entity_type='backup' ORDER BY id"
            )
        ).all()
    assert [(row.actor, row.action) for row in events] == [
        ("system", "backup.verified"),
        ("system", "backup.verification_failed"),
    ]
    assert all(row.details["reason"] for row in events)
    refused = run(
        "verify-backup.sh",
        str(archive),
        env={**env, "TRADING_MODE": "live"},
        check=False,
    )
    assert refused.returncode != 0 and "refuses non-paper mode" in refused.stderr

    run("restore.sh", str(archive), "--yes", env={**env, "DATABASE_URL": target})
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", target.replace("%", "%%"))
    command.downgrade(cfg, "0021")
    legacy_env = {**os.environ, **env, "DATABASE_URL": target}
    old_archive = run("backup.sh", str(tmp_path / "legacy"), env=legacy_env).stdout.strip()
    streamed = subprocess.run(  # noqa: S603 - fixed local checker, as deploy does in the old image
        [shutil.which("bash") or "/bin/bash", "-s", "--", old_archive],
        input=(ROOT / "scripts" / "verify-backup.sh").read_text(),
        env={**legacy_env, "PATH": f"{ROOT / 'scripts'}:{os.environ['PATH']}"},
        text=True,
        capture_output=True,
    )
    assert streamed.returncode == 0, streamed.stderr
    assert "0021" in streamed.stdout
    assert scratch_databases(seeded) == existing


def test_backup_loop_only_marks_success_after_real_encrypted_restore(seeded, tmp_path):
    secret = tmp_path / "pass"
    secret.write_text("synthetic scheduled backup passphrase\n")
    dest = tmp_path / "backups"
    env = {
        "DATABASE_URL": os.environ["TEST_DATABASE_URL"],
        "BACKUP_PASSPHRASE_FILE": str(secret),
        "BACKUP_DIR": str(dest),
    }
    run("backup-loop.sh", "--once", env=env)
    marker = dest / ".last_verified_backup"
    stamp = marker.read_text()
    assert list(dest.glob("*.tar.gpg")) and not list(dest.glob("*.tar"))
    run("backup-loop.sh", "--health", env=env)
    shim = tmp_path / "bin"
    shim.mkdir()
    failure = shim / "createdb"
    failure.write_text("#!/bin/sh\nprintf 'injected database creation refusal\\n' >&2\nexit 1\n")
    failure.chmod(0o755)
    bad = run(
        "backup-loop.sh",
        "--once",
        env={**env, "PATH": f"{shim}:{os.environ['PATH']}"},
        check=False,
    )
    assert bad.returncode != 0 and "backup FAILED" in bad.stderr
    assert marker.read_text() == stamp
    marker.write_text("1\n")
    assert run("backup-loop.sh", "--health", env=env, check=False).returncode != 0
    secret.write_text("")
    assert run("backup-loop.sh", "--once", env=env, check=False).returncode != 0
    live = run("backup-loop.sh", "--once", env={**env, "TRADING_MODE": "live"}, check=False)
    assert live.returncode != 0 and "refuse non-paper mode" in live.stderr
