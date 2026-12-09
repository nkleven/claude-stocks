#!/bin/sh
# Container entrypoint.
#   api      run the API server (migrations are applied by the separate `migrate` service)
#   migrate  apply database migrations (and the app role, if configured) and exit
#   worker   run the trading schedule (needs BROKER and REDIS_URL; see docs/SETUP.md)
#   paper-worker  default Compose worker; refuses every non-paper mode
#   *        any other `trading` CLI command, e.g. `ingest bars --symbols AAPL`
set -eu
case "${1:-api}" in
  api)
    exec uvicorn backend.api.app:app_factory --factory --host 0.0.0.0 --port 8000 \
      --proxy-headers --forwarded-allow-ips="${FORWARDED_ALLOW_IPS:-127.0.0.1}" --no-server-header
    ;;
  migrate)
    trading init-db
    # With APP_DATABASE_PASSWORD set, also create/refresh the least-privilege role
    # that the API and worker connect as (row-level security applies to it).
    if [ -n "${APP_DATABASE_PASSWORD:-}" ]; then
      exec trading grant-app-role
    fi
    ;;
  worker)
    exec trading worker run
    ;;
  paper-worker)
    exec trading worker run --paper-only
    ;;
  *)
    exec trading "$@"
    ;;
esac
