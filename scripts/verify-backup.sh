#!/usr/bin/env bash
# Restore-check an encrypted archive in a uniquely created, disposable database.
# Never point application processes at the scratch database. Credentials stay in
# the environment; the source database is only read and receives one audit event.
set -euo pipefail
umask 077

die() { printf 'backup verification: %s\n' "$*" >&2; exit 1; }
[[ ${TRADING_MODE:-paper} == paper ]] || die "paper autopilot backup verification refuses non-paper mode"
archive="${1:?usage: verify-backup.sh ARCHIVE.tar.gpg}"
[[ $archive == *.tar.gpg && -f $archive ]] || die "an existing encrypted archive is required"
url="${DATABASE_URL:?DATABASE_URL is required}"
url="${url/postgresql+psycopg:/postgresql:}"
re='^postgres(ql)?://([^:/@]+)(:([^@]*))?@([^:/]+)(:([0-9]+))?/([^?]+)'
[[ $url =~ $re ]] || die "DATABASE_URL must be a PostgreSQL connection URL"
export PGUSER="${BASH_REMATCH[2]}" PGPASSWORD="${BASH_REMATCH[4]}" PGHOST="${BASH_REMATCH[5]}"
export PGPORT="${BASH_REMATCH[7]:-5432}" PGCONNECT_TIMEOUT=10
source_db="${BASH_REMATCH[8]}"
scratch="ats_restore_verify_$(date -u +%s)_${BASHPID}_${RANDOM}"
created=0

cleanup() {
  local result=$?
  trap - EXIT
  if [[ $created == 1 ]]; then
    if ! dropdb --maintenance-db="$source_db" -- "$scratch" < /dev/null; then
      printf 'backup verification: could not remove owned scratch database %s\n' "$scratch" >&2
      result=1
    fi
  fi
  if ! psql --dbname="$source_db" -Xq -v ON_ERROR_STOP=1 \
      -v outcome="$result" -v archive="$(basename "$archive")" <<'SQL'
INSERT INTO audit_events (ts, actor, action, entity_type, details)
VALUES (clock_timestamp(), 'system',
        CASE WHEN :'outcome' = '0' THEN 'backup.verified' ELSE 'backup.verification_failed' END,
        'backup',
        json_build_object('archive', :'archive', 'exit_status', :'outcome',
          'reason', 'Encrypted backup restore-check in a uniquely owned scratch database; no application or broker processes run there.'));
SQL
  then
    printf 'backup verification: could not record the verification audit\n' >&2
    result=1
  fi
  exit "$result"
}
trap cleanup EXIT
createdb --maintenance-db="$source_db" --template=template0 -- "$scratch" < /dev/null
created=1
# Deploy can stream this checker into an older image that only has restore.sh.
restore_script="$(command -v restore.sh || true)"
if [[ -z $restore_script ]]; then
  [[ -n ${BASH_SOURCE[0]:-} ]] || die "restore.sh is unavailable in this backup image"
  restore_script="$(dirname "${BASH_SOURCE[0]}")/restore.sh"
fi
DATABASE_URL="${url%/*}/$scratch" RESTORE_FILES_DIR='' \
  bash "$restore_script" "$archive" --yes < /dev/null
psql --dbname="$scratch" -X -v ON_ERROR_STOP=1 -Atqc \
  'SELECT version_num FROM alembic_version; SELECT count(*) FROM users; SELECT count(*) FROM orders; SELECT count(*) FROM trades;' < /dev/null
printf 'backup verification: encrypted archive restored successfully; removing %s\n' "$scratch" >&2
