#!/bin/sh
set -eu
umask 077

: "${PERSONAL_HEALTH_HUB_RELEASE_ROOT:?missing release root}"
: "${PERSONAL_HEALTH_HUB_DB:?missing database path}"
: "${PERSONAL_HEALTH_HUB_SECRET_FILE:?missing secret file}"

case "$PERSONAL_HEALTH_HUB_RELEASE_ROOT" in
  */worktrees/*|*/.git/*) echo 'release root must be immutable' >&2; exit 2;;
esac
[ -x "$PERSONAL_HEALTH_HUB_RELEASE_ROOT/venv/bin/python" ] || { echo 'missing release python' >&2; exit 2; }
[ -x "$PERSONAL_HEALTH_HUB_RELEASE_ROOT/deploy/healthkit_service_wrapper.sh" ] || { echo 'missing wrapper' >&2; exit 2; }
[ -r "$PERSONAL_HEALTH_HUB_DB" ] || { echo 'database is not readable' >&2; exit 2; }
[ -r "$PERSONAL_HEALTH_HUB_SECRET_FILE" ] || { echo 'secret file is not readable' >&2; exit 2; }
[ "$(stat -f '%Mp%Lp' "$PERSONAL_HEALTH_HUB_SECRET_FILE")" = 0600 ] || { echo 'secret file mode is not 0600' >&2; exit 2; }
if lsof -nP -iTCP:18432 -sTCP:LISTEN >/dev/null 2>&1; then
  echo 'production port is already occupied' >&2
  exit 2
fi
printf '%s\n' 'static preflight passed: release path, venv, database, secret permissions, and port availability'
