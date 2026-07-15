#!/bin/sh
set -eu

python -m production

case "${1:-web}" in
  web)
    python -m migration_bootstrap
    exec uvicorn app:app --host 0.0.0.0 --port 8000
    ;;
  worker)
    exec rq worker --url "${REDIS_URL}" "${TASK_QUEUE:-documents}"
    ;;
  *)
    exec "$@"
    ;;
esac
