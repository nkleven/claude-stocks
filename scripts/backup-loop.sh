#!/usr/bin/env bash
# Encrypted backup + isolated restore at startup, then nightly at 07:00 UTC
# (02:00/03:00 New York, including DST). Failures retry after five minutes.
set -euo pipefail
umask 077
[[ ${TRADING_MODE:-paper} == paper ]] \
  || { printf 'paper autopilot backups refuse non-paper mode\n' >&2; exit 1; }
dest="${BACKUP_DIR:-/backups}"
case "${1:-}" in
  --health)
    read -r stamp < "$dest/.last_verified_backup"
    [[ $stamp =~ ^[0-9]+$ ]] || exit 1
    age=$(( $(date -u +%s) - 10#$stamp ))
    (( age >= 0 && age < 90000 ))
    exit
    ;;
  ""|--once) ;;
  *) printf 'usage: backup-loop.sh [--once|--health]\n' >&2; exit 2 ;;
esac
[[ -r ${BACKUP_PASSPHRASE_FILE:-} && -s ${BACKUP_PASSPHRASE_FILE:-} ]] \
  || { printf 'backup: a readable encryption passphrase file is required\n' >&2; exit 1; }
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
while true; do
  if archive="$(bash "$script_dir/backup.sh" "$dest")" \
      && bash "$script_dir/verify-backup.sh" "$archive"; then
    printf '%s\n' "$(date -u +%s)" > "$dest/.last_verified_backup.$$"
    mv -- "$dest/.last_verified_backup.$$" "$dest/.last_verified_backup"
    printf 'backup verified: %s\n' "$archive"
    [[ ${1:-} != --once ]] || exit 0
    now="$(date -u +%s)"
    next=$(( now / 86400 * 86400 + 7 * 3600 ))
    (( next > now )) || next=$(( next + 86400 ))
    sleep "$(( next - now ))"
  else
    printf 'backup FAILED: encrypted restore verification did not complete; retry in 5 minutes\n' >&2
    [[ ${1:-} != --once ]] || exit 1
    sleep 300
  fi
done
