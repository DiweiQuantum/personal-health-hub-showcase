#!/bin/sh
set -eu
umask 077

: "${PERSONAL_HEALTH_HUB_RELEASE_ROOT:?missing release root}"
: "${PERSONAL_HEALTH_HUB_DB:?missing database path}"
: "${PERSONAL_HEALTH_HUB_SECRET_FILE:?missing secret file}"
: "${PERSONAL_HEALTH_HUB_LOG_DIR:?missing log directory}"

case "$PERSONAL_HEALTH_HUB_RELEASE_ROOT" in
  */worktrees/*|*/.git/*)
    echo 'refusing non-immutable release root' >&2
    exit 2
    ;;
esac
if [ ! -x "$PERSONAL_HEALTH_HUB_RELEASE_ROOT/venv/bin/python" ]; then
  echo 'release venv is missing' >&2
  exit 2
fi
if [ ! -r "$PERSONAL_HEALTH_HUB_SECRET_FILE" ]; then
  echo 'secret file is not readable' >&2
  exit 2
fi
if [ "$(stat -f '%Mp%Lp' "$PERSONAL_HEALTH_HUB_SECRET_FILE")" != 0600 ]; then
  echo 'secret file must be mode 0600' >&2
  exit 2
fi
mkdir -p -m 700 "$PERSONAL_HEALTH_HUB_LOG_DIR"
export HEALTHKIT_INGESTION_TOKEN="$(cat "$PERSONAL_HEALTH_HUB_SECRET_FILE")"
export PERSONAL_HEALTH_HUB_ENABLE_RAW=true
cd "$PERSONAL_HEALTH_HUB_RELEASE_ROOT"
exec "$PERSONAL_HEALTH_HUB_RELEASE_ROOT/venv/bin/python" -m uvicorn \
  app.main:app --app-dir "$PERSONAL_HEALTH_HUB_RELEASE_ROOT/backend" \
  --host 127.0.0.1 --port 18432 --no-access-log
