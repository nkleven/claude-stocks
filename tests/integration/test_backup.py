"""scripts/backup.sh and scripts/restore.sh round trip on PostgreSQL: plain and
encrypted archives, artifacts, and refusal of a tampered archive."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from backend.core.enums import Role
from backend.core.security import hash_password
from backend.database.base import Base
from backend.database.repositories.system import AuditRepository, UserRepository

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
