#!/usr/bin/env bash
# Restore an archive made by scripts/backup.sh into a database.
#
# Usage: scripts/restore.sh ARCHIVE [--yes]
# Environment:
#   DATABASE_URL            the TARGET database (its current contents are replaced)
#   BACKUP_PASSPHRASE_FILE  needed for .gpg archives
#   RESTORE_FILES_DIR       if set, also unpack model artifacts and the simulated
#                           broker file there (never over the live directories)
# Stop the API and the worker first. Checks the archive's checksum file and the
# manifest's checksums before touching the database, then restores in a single
# transaction: on any error nothing is changed. Without --yes it asks you to type
# the target database name.
set -euo pipefail
umask 077

die() { echo "restore: $*" >&2; exit 1; }

archive="${1:?usage: restore.sh ARCHIVE [--yes]}"
confirm="${2:-}"
[[ -f "$archive" ]] || die "no such file: $archive"

url="${DATABASE_URL:?DATABASE_URL (the target database) is required}"
url="${url/postgresql+psycopg:/postgresql:}"
re='^postgres(ql)?://([^:/@]+)(:([^@]*))?@([^:/]+)(:([0-9]+))?/([^?]+)'
[[ "$url" =~ $re ]] || die "DATABASE_URL must look like postgresql://user:password@host:port/dbname"
export PGUSER="${BASH_REMATCH[2]}" PGPASSWORD="${BASH_REMATCH[4]}" PGHOST="${BASH_REMATCH[5]}"
export PGPORT="${BASH_REMATCH[7]:-5432}" PGDATABASE="${BASH_REMATCH[8]}"

if [[ -f "${archive}.sha256" ]]; then
  (cd "$(dirname "$archive")" && sha256sum --quiet -c "$(basename "$archive").sha256") \
    || die "archive checksum mismatch: refusing to restore"
else
  echo "restore: warning: no ${archive}.sha256 next to the archive; checking the manifest only" >&2
fi

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
tarball="$archive"
if [[ "$archive" == *.gpg ]]; then
  [[ -r "${BACKUP_PASSPHRASE_FILE:-}" ]] || die "encrypted archive: set BACKUP_PASSPHRASE_FILE"
  # gpg does not create a GNUPGHOME that is missing (e.g. /tmp/gnupg on a fresh tmpfs); umask 077 makes it private.
  if [[ -n "${GNUPGHOME:-}" ]]; then mkdir -p "$GNUPGHOME"; fi
  gpg --batch --quiet --pinentry-mode loopback --passphrase-file "$BACKUP_PASSPHRASE_FILE" \
      --decrypt --output "$work/archive.tar" "$archive" || die "decryption failed"
  tarball="$work/archive.tar"
fi
mkdir "$work/x"
tar -C "$work/x" -xf "$tarball"
[[ -f "$work/x/MANIFEST" && -f "$work/x/database.dump" ]] || die "not an ATS backup archive"
(cd "$work/x" && grep '^sha256 ' MANIFEST | sed 's/^sha256 //' | sha256sum --quiet -c -) \
  || die "manifest checksum mismatch: refusing to restore"
grep -v '^sha256 ' "$work/x/MANIFEST" >&2

# A dump from a newer pg_dump can contain settings an older server rejects
# (e.g. pg_dump 17+ writes `SET transaction_timeout`, unknown to PostgreSQL 16).
dump_major="$(sed -n 's/^pg_dump=.* \([0-9][0-9]*\)\..*/\1/p' "$work/x/MANIFEST" | head -1)"
server_major="$(psql -Atqc 'show server_version_num' < /dev/null | cut -c1-2)" || die "cannot connect to ${PGHOST}/${PGDATABASE}"
if [[ -n "$dump_major" && -n "$server_major" && "$dump_major" -gt "$server_major" ]]; then
  die "the archive was made by pg_dump ${dump_major}, newer than the target server (${server_major}); restore into PostgreSQL ${dump_major} or newer, or back up with pg_dump ${server_major}"
fi

if [[ "$confirm" != "--yes" ]]; then
  read -r -p "Replace the contents of database '${PGDATABASE}' on ${PGHOST}? Type its name: " typed
  [[ "$typed" == "$PGDATABASE" ]] || die "not confirmed; nothing changed"
fi

pg_restore --clean --if-exists --no-owner --no-privileges --single-transaction \
  --exit-on-error --dbname="$PGDATABASE" "$work/x/database.dump"
echo "restore: database '${PGDATABASE}' restored; alembic revision now:" \
  "$(psql -Atqc 'select version_num from alembic_version' < /dev/null)" >&2

if [[ -n "${RESTORE_FILES_DIR:-}" ]]; then
  mkdir -p "$RESTORE_FILES_DIR"
  if [[ -f "$work/x/model_artifacts.tar.gz" ]]; then
    mkdir -p "$RESTORE_FILES_DIR/model_artifacts"
    tar -C "$RESTORE_FILES_DIR/model_artifacts" -xzf "$work/x/model_artifacts.tar.gz"
  fi
  if [[ -f "$work/x/simulated_broker.json" ]]; then
    cp "$work/x/simulated_broker.json" "$RESTORE_FILES_DIR/"
  fi
  echo "restore: files unpacked under $RESTORE_FILES_DIR (move them into place yourself)" >&2
fi
