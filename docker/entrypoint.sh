#!/bin/sh
# Container entrypoint.
#   api      run the API server (migrations are applied by the separate `migrate` service)
#   migrate  apply database migrations and exit
#   worker   run the trading schedule (needs BROKER and REDIS_URL; see docs/SETUP.md)
#   *        any other `trading` CLI command, e.g. `ingest bars --symbols AAPL`
set -eu
case "${1:-api}" in
  api)
    exec uvicorn backend.api.app:app_factory --factory --host 0.0.0.0 --port 8000 \
      --proxy-headers --forwarded-allow-ips="${FORWARDED_ALLOW_IPS:-127.0.0.1}" --no-server-header
    ;;
  migrate)
    exec trading init-db
    ;;
  worker)
    exec trading worker run
    ;;
  *)
    exec trading "$@"
    ;;
esac
