"""Secret scanning: no credential-shaped strings in tracked files.

A cheap, offline complement to a dedicated scanner (run one such as gitleaks in
CI as well). Test fixtures use obviously fake values that do not match these
patterns."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

PATTERNS = {
    "azure_storage_account_key": re.compile(r"AccountKey=[A-Za-z0-9+/]{86}=="),
    "azure_sas_signature": re.compile(r"[?&]sig=[A-Za-z0-9%+/]{40,}"),
    "azure_redis_access_key": re.compile(r"rediss?://:[A-Za-z0-9+/=]{40,}@"),
    "private_key": re.compile(r"-----BEGIN (RSA |EC |OPENSSH |)PRIVATE KEY-----"),
    "alpaca_key_id": re.compile(r"\b(PK|AK)[A-Z0-9]{18}\b"),
    "slack_token": re.compile(r"\bxox[abprs]-[0-9A-Za-z-]{10,}"),
    "github_token": re.compile(r"\bgh[pousr]_[0-9A-Za-z]{36}\b"),
    "fernet_key_assignment": re.compile(r"CREDENTIAL_ENCRYPTION_KEYS\s*=\s*[A-Za-z0-9_-]{43}="),
}
SKIP_SUFFIXES = {".png", ".jpg", ".ico", ".pdf", ".lock", ".woff", ".woff2"}


def tracked_files() -> list[Path]:
    git = shutil.which("git")
    if git is None:
        return []
    try:
        out = subprocess.run(  # noqa: S603 - fixed argv, no user input
            [git, "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    return [ROOT / p for p in out.splitlines() if Path(p).suffix not in SKIP_SUFFIXES]


def test_no_credentials_in_tracked_files():
    hits = []
    for path in tracked_files():
        if path.name == "package-lock.json" or not path.is_file():
            continue
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            continue
        for name, pattern in PATTERNS.items():
            for m in pattern.finditer(text):
                hits.append(f"{path.relative_to(ROOT)}: {name}: {m.group()[:8]}...")
    assert not hits, "possible secrets:\n" + "\n".join(hits)


def test_env_files_are_not_tracked():
    names = {p.name for p in tracked_files()}
    assert ".env" not in names
    assert not any(n.endswith(".pem") or n.endswith(".key") for n in names)
