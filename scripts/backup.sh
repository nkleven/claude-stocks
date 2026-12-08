#!/usr/bin/env bash
# Back up the trading database (and, if given, the model artifacts and the
# simulated broker's account file) into one archive with a manifest of SHA-256
# checksums, optionally encrypted, and prune old archives.
#
# Usage: scripts/backup.sh [DEST_DIR]            (default: $BACKUP_DIR or ./backups)
# Environment:
#   DATABASE_URL            postgresql[+psycopg]://user:password@host:port/dbname (required)
#   BACKUP_KEEP_DAYS        delete archives older than this (default 14; 0 keeps all)
#   BACKUP_PASSPHRASE_FILE  if set, encrypt with gpg (AES-256) using the passphrase in it
#   MODEL_ARTIFACT_DIR      if set, include this directory (trained model files)
#   SIMULATED_BROKER_STATE_PATH  if set and present, include the simulated account file
# Prints the path of the archive. The password is passed to pg_dump through the
# environment, never on the command line. Needs pg_dump of the server's major
# version or newer (run it inside the postgres container to be sure).
set -euo pipefail
umask 077

die() { echo "backup: $*" >&2; exit 1; }

url="${DATABASE_URL:?DATABASE_URL is required}"
url="${url/postgresql+psycopg:/postgresql:}"
re='^postgres(ql)?://([^:/@]+)(:([^@]*))?@([^:/]+)(:([0-9]+))?/([^?]+)'
[[ "$url" =~ $re ]] || die "DATABASE_URL must look like postgresql://user:password@host:port/dbname"
export PGUSER="${BASH_REMATCH[2]}" PGPASSWORD="${BASH_REMATCH[4]}" PGHOST="${BASH_REMATCH[5]}"
export PGPORT="${BASH_REMATCH[7]:-5432}" PGDATABASE="${BASH_REMATCH[8]}"

dest="${1:-${BACKUP_DIR:-./backups}}"
keep="${BACKUP_KEEP_DAYS:-14}"
mkdir -p "$dest"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
name="ats-${stamp}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

pg_dump --format=custom --no-owner --no-privileges --file="$work/database.dump"
revision="$(psql -Atqc 'select version_num from alembic_version' < /dev/null 2>/dev/null || echo unknown)"

if [[ -n "${MODEL_ARTIFACT_DIR:-}" && -d "${MODEL_ARTIFACT_DIR}" ]]; then
  tar -C "$MODEL_ARTIFACT_DIR" -czf "$work/model_artifacts.tar.gz" .
fi
if [[ -n "${SIMULATED_BROKER_STATE_PATH:-}" && -f "${SIMULATED_BROKER_STATE_PATH}" ]]; then
  cp "$SIMULATED_BROKER_STATE_PATH" "$work/simulated_broker.json"
fi

{
  echo "created_utc=${stamp}"
  echo "database=${PGDATABASE}"
  echo "alembic_revision=${revision}"
  echo "pg_dump=$(pg_dump --version)"
  (cd "$work" && shopt -s nullglob && sha256sum -- *.dump *.gz *.json | sed 's/^/sha256 /')
} > "$work/MANIFEST"

archive="$dest/${name}.tar"
tar -C "$work" -cf "$archive" .
if [[ -n "${BACKUP_PASSPHRASE_FILE:-}" ]]; then
  [[ -r "$BACKUP_PASSPHRASE_FILE" ]] || die "cannot read BACKUP_PASSPHRASE_FILE"
  # gpg does not create a GNUPGHOME that is missing (e.g. /tmp/gnupg on a fresh tmpfs); umask 077 makes it private.
  if [[ -n "${GNUPGHOME:-}" ]]; then mkdir -p "$GNUPGHOME"; fi
  if ! gpg --batch --yes --quiet --pinentry-mode loopback --passphrase-file "$BACKUP_PASSPHRASE_FILE" \
      --symmetric --cipher-algo AES256 --output "${archive}.gpg" "$archive"; then
    # Never leave an unencrypted dump behind when encryption was asked for.
    rm -f "$archive" "${archive}.gpg"
    die "encrypting the archive failed"
  fi
  rm -f "$archive"
  archive="${archive}.gpg"
fi
(cd "$dest" && sha256sum "$(basename "$archive")" > "$(basename "$archive").sha256")

if [[ "$keep" =~ ^[0-9]+$ && "$keep" -gt 0 ]]; then
  find "$dest" -maxdepth 1 -type f -name 'ats-*.tar*' -mtime "+$keep" -delete
fi
echo "$archive"
