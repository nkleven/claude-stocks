#!/usr/bin/env bash
# Deploy, update or roll back the trading system on a single home server (an
# Intel NUC or similar), using the Docker Compose production stack.
#
# Run it on the server, from anywhere inside the repository checkout:
#   scripts/deploy-nuc.sh                 # deploy the latest origin/main
#   scripts/deploy-nuc.sh --ref v1.4.0    # deploy a tag, branch or commit (also: roll back)
#
# What it does, in order (it stops at the first failure):
#   1. Checks the host: Docker, Compose >= 2.24, .env and the secret files.
#   2. Refuses to run during US market hours (09:00-16:30 New York time, Mon-Fri),
#      when the worker may be in a trading cycle. Override: --allow-market-hours.
#   3. Fetches the code and shows what will change, including new migrations.
#   4. Takes an encrypted database backup with the running backup service.
#   5. Checks out the target commit and builds the images. If the build fails,
#      the previous checkout is restored and the running stack is untouched.
#   6. Starts the new stack. The migrate service applies migrations first; if it
#      fails, the API and worker do not start.
#   7. Waits for the API and dashboard to be healthy, checks /ready, the worker
#      and the trading status, and records the deploy in docker/deploy-history.log.
#
# It never changes trading mode, live authorization, the kill switch or halts.
# See docs/DEPLOYMENT_NUC.md.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/deploy-nuc.sh [options]

  --branch NAME          branch to deploy from origin (default: main)
  --ref REF              deploy this tag, branch or commit instead (also used to roll back)
  --rebuild              rebuild and restart even if already at the target commit
  --allow-market-hours   run between 09:00 and 16:30 New York time on a weekday
  --skip-backup          do not take a backup first (not recommended)
  -y, --yes              do not ask for confirmation
  -h, --help             show this help
EOF
}

BRANCH=main
REF=""
REBUILD=0
ALLOW_MARKET_HOURS=0
SKIP_BACKUP=0
ASSUME_YES=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --branch) BRANCH=${2:?--branch needs a value}; shift 2 ;;
    --ref) REF=${2:?--ref needs a value}; shift 2 ;;
    --rebuild) REBUILD=1; shift ;;
    --allow-market-hours) ALLOW_MARKET_HOURS=1; shift ;;
    --skip-backup) SKIP_BACKUP=1; shift ;;
    -y|--yes) ASSUME_YES=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
done

log() { printf '\n==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() { printf 'deploy-nuc: %s\n' "$*" >&2; exit 1; }

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$REPO_ROOT"

PROJECT=ai-trading-system   # the `name:` in docker/docker-compose.yml
HISTORY_FILE=docker/deploy-history.log

# Value of KEY in .env (last assignment wins; surrounding quotes removed).
env_value() {
  local v
  v=$(grep -E "^[[:space:]]*$1[[:space:]]*=" .env | tail -n 1 | cut -d= -f2-) || true
  v=${v#"${v%%[![:space:]]*}"}
  v=${v%"${v##*[![:space:]]}"}
  v=${v%\"}; v=${v#\"}; v=${v%\'}; v=${v#\'}
  printf '%s' "$v"
}

confirm() {
  [[ $ASSUME_YES -eq 1 ]] && return 0
  [[ -t 0 ]] || die "not running interactively; pass --yes to confirm"
  local answer
  read -r -p "$1 [y/N] " answer
  [[ $answer == [yY] || $answer == [yY][eE][sS] ]]
}

# ---- 1. Host checks ---------------------------------------------------------------
log "Checking the host"
command -v git >/dev/null || die "git is not installed"
command -v docker >/dev/null || die "Docker is not installed (docs/DEPLOYMENT_NUC.md, step 3)"
docker info >/dev/null 2>&1 \
  || die "cannot talk to Docker: is it running, and is $(id -un) in the docker group?"
compose_version=$(docker compose version --short 2>/dev/null) \
  || die "the Docker Compose plugin is not installed"
compose_version=${compose_version#v}
if [[ $(printf '2.24.0\n%s\n' "$compose_version" | sort -V | head -n 1) != 2.24.0 ]]; then
  die "Docker Compose $compose_version is too old; 2.24 or newer is required"
fi

[[ -f .env ]] || die ".env not found in $REPO_ROOT (docs/DEPLOYMENT_NUC.md, step 6)"
env_mode=$(stat -c %a .env)
[[ $env_mode == 600 ]] || warn ".env has mode $env_mode; run: chmod 600 .env"

missing=()
for key in POSTGRES_PASSWORD APP_DATABASE_PASSWORD JWT_SECRET MODEL_SIGNING_KEY \
           CREDENTIAL_ENCRYPTION_KEYS METRICS_TOKEN ATS_DOMAIN; do
  [[ -n $(env_value "$key") ]] || missing+=("$key")
done
[[ ${#missing[@]} -eq 0 ]] || die "set these in .env: ${missing[*]}"
[[ $(env_value POSTGRES_PASSWORD) != change-me ]] || die "POSTGRES_PASSWORD is still change-me"
[[ $(env_value ENVIRONMENT) == production ]] || die "set ENVIRONMENT=production in .env"

for f in docker/secrets/metrics_token docker/secrets/backup_passphrase \
         docker/secrets/alertmanager_smtp_password docker/monitoring/alertmanager.yml; do
  [[ -s $f ]] || die "$f is missing or empty (docs/DEPLOYMENT_NUC.md, step 7)"
done

# The backup container runs as the postgres user (uid 999) and must write here.
backup_dir=$(env_value BACKUP_HOST_DIR)
backup_dir=${backup_dir:-./backups}
[[ $backup_dir == /* ]] || backup_dir="docker/${backup_dir#./}"
if [[ ! -d $backup_dir || $(stat -c %u "$backup_dir") != 999 ]]; then
  die "$backup_dir must exist and belong to uid 999 (the backup container's user). Run:
  mkdir -p $backup_dir && sudo chown 999:999 $backup_dir && sudo chmod 700 $backup_dir"
fi

NUC_ACCESS=$(env_value NUC_ACCESS)
NUC_ACCESS=${NUC_ACCESS:-tailscale}
COMPOSE=(docker compose --env-file .env -f docker/docker-compose.yml -f docker/docker-compose.prod.yml)
case "$NUC_ACCESS" in
  tailscale) COMPOSE+=(-f docker/docker-compose.nuc.yml) ;;
  public) ;;
  *) die "NUC_ACCESS must be tailscale or public, not '$NUC_ACCESS'" ;;
esac
"${COMPOSE[@]}" config --quiet || die "the Compose configuration is invalid (see above)"

broker=$(env_value BROKER)
[[ ${broker:-none} == none || $broker == simulated || $broker == alpaca ]] \
  || die "unsupported paper broker: choose a paper connection in Setup"
mode=$(env_value TRADING_MODE)
[[ ${mode:-paper} == paper ]] || die "autopilot deployment refuses non-paper mode"
printf 'Access: %s | Broker: %s | Trading mode: %s | Live enabled: %s\n' \
  "$NUC_ACCESS" "${broker:-none}" "$(env_value TRADING_MODE)" "$(env_value LIVE_TRADING_ENABLED)"

# ---- 2. Market hours --------------------------------------------------------------
dow=$(TZ=America/New_York date +%u)
hm=$(TZ=America/New_York date +%H%M)
if (( dow <= 5 && 10#$hm >= 900 && 10#$hm < 1630 )); then
  if [[ $ALLOW_MARKET_HOURS -eq 1 ]]; then
    warn "deploying during market hours ($(TZ=America/New_York date '+%a %H:%M') New York)"
  else
    die "it is $(TZ=America/New_York date '+%a %H:%M') in New York: deploy after 16:30 or at the weekend (override: --allow-market-hours)"
  fi
fi

# ---- 3. Code ----------------------------------------------------------------------
log "Fetching code"
[[ -z $(git status --porcelain --untracked-files=no) ]] \
  || die "the checkout has local changes to tracked files; commit or discard them first"
fetched=0
for attempt in 1 2 3 4; do
  if git fetch --quiet --tags origin "+refs/heads/$BRANCH:refs/remotes/origin/$BRANCH"; then
    fetched=1; break
  fi
  warn "git fetch failed (attempt $attempt); retrying"
  sleep $(( attempt * 5 ))
done
[[ $fetched -eq 1 ]] || die "could not fetch from origin"

target_ref=${REF:-origin/$BRANCH}
target=$(git rev-parse --verify --quiet "$target_ref^{commit}") || die "unknown ref: $target_ref"
current=$(git rev-parse HEAD)
previous_checkout=$(git symbolic-ref --quiet --short HEAD || echo "$current")

stack_running=0
if "${COMPOSE[@]}" ps --status running --services 2>/dev/null | grep -qx api; then
  stack_running=1
fi
first_deploy=1
if docker volume inspect "${PROJECT}_pgdata" >/dev/null 2>&1; then
  first_deploy=0
fi

if [[ $target == "$current" && $REBUILD -eq 0 && $stack_running -eq 1 ]]; then
  printf 'Already running %s. Nothing to deploy (use --rebuild to rebuild anyway).\n' \
    "$(git log -1 --format='%h %s' "$current")"
  exit 0
fi

printf 'Current: %s\nTarget:  %s\n' \
  "$(git log -1 --format='%h %s (%cd)' --date=short "$current")" \
  "$(git log -1 --format='%h %s (%cd)' --date=short "$target")"
if [[ $target != "$current" ]]; then
  if git merge-base --is-ancestor "$current" "$target"; then
    printf '\nNew commits:\n'
    git log --oneline --no-decorate "$current..$target" | head -n 30
  else
    warn "the target is not ahead of the current commit (a rollback or another branch)."
    warn "Migrations are never reversed: if the database schema changed since the target,"
    warn "restore the backup taken before the newer deploy (docs/DEPLOYMENT_NUC.md, Rollback)."
  fi
  new_migrations=$(git diff --name-only --diff-filter=A "$current" "$target" \
    -- backend/database/migrations/versions)
  if [[ -n $new_migrations ]]; then
    printf '\nDatabase migrations in this deploy:\n%s\n' "$new_migrations"
  fi
fi
echo
confirm "Deploy $(git rev-parse --short "$target")?" || die "cancelled"

# ---- 4. Backup --------------------------------------------------------------------
backup_path="none"
if [[ $SKIP_BACKUP -eq 1 ]]; then
  warn "skipping the pre-deploy backup (--skip-backup)"
elif [[ $first_deploy -eq 1 ]]; then
  log "First deploy: no database yet, nothing to back up"
else
  log "Backing up the database"
  "${COMPOSE[@]}" ps --status running --services 2>/dev/null | grep -qx backup \
    || die "the backup service is not running; start the stack (ats up -d) or pass --skip-backup"
  backup_output=$("${COMPOSE[@]}" exec -T backup backup.sh /backups) \
    || { printf '%s\n' "$backup_output" >&2; die "the backup failed; nothing was changed"; }
  backup_path=$(printf '%s\n' "$backup_output" | tail -n 1)
  "${COMPOSE[@]}" exec -T backup bash -s -- "$backup_path" < scripts/verify-backup.sh \
    || die "the encrypted backup could not be restored; nothing was changed"
  printf 'Backup: %s (on the host: %s/%s)\n' "$backup_path" "$backup_dir" "$(basename "$backup_path")"
fi

# ---- 5. Check out and build ---------------------------------------------------------
restore_checkout() {
  git checkout --quiet "$previous_checkout" 2>/dev/null || git checkout --quiet --detach "$current"
}
log "Checking out $(git rev-parse --short "$target")"
git checkout --quiet --detach "$target"

log "Building images (the running stack is not touched yet)"
if ! "${COMPOSE[@]}" pull --ignore-buildable --quiet || ! "${COMPOSE[@]}" build --pull; then
  restore_checkout
  die "the build failed; restored the previous checkout. The running stack was not changed."
fi

# ---- 6. Start ---------------------------------------------------------------------
log "Starting the new version (migrations run first)"
if ! "${COMPOSE[@]}" up -d --remove-orphans; then
  "${COMPOSE[@]}" logs --no-color --tail 50 migrate >&2 || true
  restore_hint="the backup $backup_path"
  [[ $backup_path != none ]] || restore_hint="your latest backup"
  die "starting the stack failed (migrate logs above). To go back: scripts/deploy-nuc.sh --ref $current (and restore $restore_hint if migrations ran)"
fi

# ---- 7. Verify --------------------------------------------------------------------
log "Waiting for the API, dashboard and worker to become healthy"
health() {
  local id
  id=$("${COMPOSE[@]}" ps -q "$1" 2>/dev/null) || true
  [[ -n $id ]] || { echo missing; return; }
  docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$id"
}
healthy=0
for _ in $(seq 1 60); do
  if [[ $(health api) == healthy && $(health frontend) == healthy && $(health worker) == healthy ]]; then
    healthy=1; break
  fi
  sleep 5
done
if [[ $healthy -ne 1 ]]; then
  "${COMPOSE[@]}" ps >&2 || true
  "${COMPOSE[@]}" logs --no-color --tail 40 api frontend worker >&2 || true
  die "the API, dashboard or worker did not become healthy within 5 minutes (status and logs above)"
fi

ready=$("${COMPOSE[@]}" exec -T api python -c "
import urllib.request
print(urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=10).read().decode())
" 2>&1) || die "/ready failed: $ready"
printf '/ready: %s\n' "$ready"

worker_id=$("${COMPOSE[@]}" ps -q worker) || true
[[ -n $worker_id ]] || die "the worker container does not exist"
read -r worker_status worker_restarts < <(docker inspect -f '{{.State.Status}} {{.RestartCount}}' "$worker_id")
if [[ $worker_status != running || $(health worker) != healthy ]]; then
  "${COMPOSE[@]}" logs --no-color --tail 40 worker >&2 || true
  die "the worker is not healthy (state: $worker_status; logs above)"
fi
[[ $worker_restarts == 0 ]] || warn "the worker has restarted $worker_restarts time(s); check: ats logs worker"
printf 'Worker: healthy (waiting safely for Setup if no paper account is connected)\n'

log "Waiting for an encrypted backup and isolated restore check"
backup_healthy=0
for _ in $(seq 1 60); do
  if [[ $(health backup) == healthy ]]; then backup_healthy=1; break; fi
  sleep 5
done
[[ $backup_healthy == 1 ]] || die "backup restore verification is not healthy; inspect backup logs"

if [[ $NUC_ACCESS == tailscale ]]; then
  if command -v curl >/dev/null && ! curl -fsS -o /dev/null http://127.0.0.1:3000/login; then
    warn "the dashboard does not answer on http://127.0.0.1:3000"
  fi
fi

log "Trading status"
"${COMPOSE[@]}" exec -T api trading trade status || warn "could not read the trading status"

printf '%s deployed %s (was %s) by %s; backup: %s\n' \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(git rev-parse --short "$target")" \
  "$(git rev-parse --short "$current")" "$(id -un)" "$backup_path" >> "$HISTORY_FILE"

log "Deployed $(git log -1 --format='%h %s' "$target")"
if [[ $first_deploy -eq 1 ]]; then
  echo "First deploy: open /setup, sign in as the default administrator and complete the wizard."
fi
echo "Roll back with: scripts/deploy-nuc.sh --ref $(git rev-parse --short "$current")"
