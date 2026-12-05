#!/bin/bash
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${PERSONAL_HEALTH_HUB_STAGING_VENV:-$ROOT/.venv}"
STAGING_DIR="${PERSONAL_HEALTH_HUB_STAGING_DIR:-$HOME/.hermes/cache/scratch/healthkit-staging}"
CANONICAL_DB_PATH="$HOME/.hermes/cache/scratch/healthkit-staging/healthkit-staging.sqlite3"
DB_PATH="${PERSONAL_HEALTH_HUB_DB:-$CANONICAL_DB_PATH}"
PID_FILE="$STAGING_DIR/uvicorn.pid"
LOG_FILE="$STAGING_DIR/uvicorn.log"
HOST="${PERSONAL_HEALTH_HUB_STAGING_HOST:-127.0.0.1}"
PORT="${PERSONAL_HEALTH_HUB_STAGING_PORT:-28432}"

if [[ -z "${HEALTHKIT_INGESTION_TOKEN:-}" ]]; then
  printf '%s\n' 'HEALTHKIT_INGESTION_TOKEN must be supplied in the process environment.' >&2
  exit 2
fi
if [[ "$DB_PATH" != "$CANONICAL_DB_PATH" && "${PERSONAL_HEALTH_HUB_ALLOW_ALTERNATE_DB:-}" != "true" ]]; then
  printf 'refusing non-canonical staging database: %s (expected %s)\n' "$DB_PATH" "$CANONICAL_DB_PATH" >&2
  printf '%s\n' 'Set PERSONAL_HEALTH_HUB_ALLOW_ALTERNATE_DB=true only for an explicit isolated experiment.' >&2
  exit 2
fi
case "$DB_PATH" in
  "$HOME/Library/Application Support/PersonalHealthHub/"*)
    printf 'refusing production database path: %s\n' "$DB_PATH" >&2
    exit 2
    ;;
esac
if [[ ! -x "$VENV/bin/uvicorn" ]]; then
  printf 'Missing uvicorn: %s\n' "$VENV/bin/uvicorn" >&2
  exit 2
fi
mkdir -p "$STAGING_DIR"

if [[ -f "$PID_FILE" ]]; then
  pid="$(<"$PID_FILE")"
  if kill -0 "$pid" 2>/dev/null; then
    command="$(ps -p "$pid" -o command= 2>/dev/null || true)"
    if [[ "$command" != *"uvicorn app.main:app"* || "$command" != *"--port $PORT"* ]]; then
      printf 'refusing live PID file that is not the expected staging process: pid=%s\n' "$pid" >&2
      exit 1
    fi
    printf 'staging already running pid=%s host=%s port=%s db=%s raw=true\n' "$pid" "$HOST" "$PORT" "$DB_PATH"
    exit 0
  fi
  rm -f "$PID_FILE"
fi

if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  printf 'port %s is already listening; refusing to attach to an unmanaged process\n' "$PORT" >&2
  exit 1
fi

export PERSONAL_HEALTH_HUB_ENABLE_RAW=true
export PERSONAL_HEALTH_HUB_DB="$DB_PATH"
nohup "$VENV/bin/uvicorn" app.main:app --app-dir "$ROOT/backend" --host "$HOST" --port "$PORT" >>"$LOG_FILE" 2>&1 < /dev/null &
pid=$!
printf '%s\n' "$pid" > "$PID_FILE"

for _ in {1..50}; do
  if ! kill -0 "$pid" 2>/dev/null; then
    printf 'staging exited during startup; inspect %s\n' "$LOG_FILE" >&2
    rm -f "$PID_FILE"
    exit 1
  fi
  if curl -fsS --max-time 1 "http://$HOST:$PORT/health" >/dev/null 2>&1; then
    chmod 600 "$DB_PATH" 2>/dev/null || true
    printf 'staging started pid=%s url=http://%s:%s db=%s raw=%s\n' "$pid" "$HOST" "$PORT" "$DB_PATH" "$PERSONAL_HEALTH_HUB_ENABLE_RAW"
    exit 0
  fi
  sleep 0.1
done
printf 'staging did not become healthy; inspect %s\n' "$LOG_FILE" >&2
exit 1
