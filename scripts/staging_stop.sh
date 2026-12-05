#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STAGING_DIR="${PERSONAL_HEALTH_HUB_STAGING_DIR:-$HOME/.hermes/cache/scratch/healthkit-staging}"
PID_FILE="$STAGING_DIR/uvicorn.pid"

if [[ ! -f "$PID_FILE" ]]; then
  printf '%s\n' 'staging is not managed by this script (pid file absent)'
  exit 0
fi
pid="$(<"$PID_FILE")"
if ! [[ "$pid" =~ ^[0-9]+$ ]]; then
  printf 'invalid pid file: %s\n' "$PID_FILE" >&2
  exit 1
fi
if ! kill -0 "$pid" 2>/dev/null; then
  rm -f "$PID_FILE"
  printf 'removed stale pid file; staging was not running\n'
  exit 0
fi

kill "$pid"
for _ in {1..50}; do
  if ! kill -0 "$pid" 2>/dev/null; then
    rm -f "$PID_FILE"
    printf 'staging stopped pid=%s\n' "$pid"
    exit 0
  fi
  sleep 0.1
done
printf 'staging did not stop gracefully; refusing to SIGKILL automatically (pid=%s)\n' "$pid" >&2
exit 1
