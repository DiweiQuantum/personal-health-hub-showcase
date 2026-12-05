#!/bin/bash
set -euo pipefail
umask 077

MAC_MINI_HOST="${1:-100.64.0.10}"
MAC_MINI_USER="${PERSONAL_HEALTH_HUB_MACMINI_USER:-hub}"
MAC_MINI_PID="${PERSONAL_HEALTH_HUB_MACMINI_PID:-75899}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEST_SCRIPT="$SCRIPT_DIR/macbook_h6_tunnel_test.sh"
SERVICE="${PERSONAL_HEALTH_HUB_KEYCHAIN_SERVICE:-personal-health-hub.healthkit.staging.origin-token}"
ACCOUNT="${PERSONAL_HEALTH_HUB_KEYCHAIN_ACCOUNT:-hub}"

if [[ ! -x "$TEST_SCRIPT" ]]; then
  printf 'missing test script: %s\n' "$TEST_SCRIPT" >&2
  exit 2
fi
if ! command -v ssh >/dev/null || ! command -v python3 >/dev/null; then
  printf '%s\n' 'ssh and python3 are required on the MacBook.' >&2
  exit 2
fi

# The remote helper emits the credential only to this process's stdin/stdout
# pipe. It never prints status, diagnostics, or the credential to the terminal.
read_token() {
  ssh -T -o BatchMode=yes -o ConnectTimeout=8 "$MAC_MINI_USER@$MAC_MINI_HOST" \
    SERVICE="$SERVICE" ACCOUNT="$ACCOUNT" PID="$MAC_MINI_PID" python3 - <<'PY'
import os
import re
import subprocess
import sys

service = os.environ["SERVICE"]
account = os.environ["ACCOUNT"]
pid = os.environ["PID"]

# Prefer a dedicated macOS Keychain item. A headless SSH session may refuse
# secret access; that is treated as unavailable without exposing diagnostics.
try:
    result = subprocess.run(
        ["security", "find-generic-password", "-a", account, "-s", service, "-w"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, timeout=3, check=False,
    )
    keychain_value = result.stdout.rstrip("\r\n")
    if result.returncode == 0 and keychain_value:
        sys.stdout.write(keychain_value)
        raise SystemExit(0)
except (OSError, subprocess.SubprocessError):
    pass

# Temporary H6 fallback: read the already-running staging process environment
# without restarting it or putting the token in an argument or log.
try:
    result = subprocess.run(
        ["ps", "eww", "-p", pid], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        timeout=3, check=False,
    )
except (OSError, subprocess.SubprocessError):
    raise SystemExit(3)
match = re.search(r"(?:^|[ \t])HEALTHKIT_INGESTION_TOKEN=([^ \t\r\n]+)", result.stdout)
if not match:
    raise SystemExit(4)
sys.stdout.write(match.group(1))
PY
}

# Disable shell tracing inherited from a caller before handling the secret.
set +x 2>/dev/null || true
TOKEN="$(read_token)" || {
  printf '%s\n' 'No usable staging credential was available from the Mac mini Keychain or PID environment.' >&2
  exit 1
}
if [[ -z "$TOKEN" || "$TOKEN" =~ [[:space:]] ]]; then
  printf '%s\n' 'Retrieved credential failed format checks.' >&2
  exit 1
fi

# Export in this shell so the test process inherits it without placing the
# value in the argv of `env`, the test script, or its Python children. The
# test script never prints it and removes its temporary files on exit.
export HEALTHKIT_INGESTION_TOKEN="$TOKEN"
exec "$TEST_SCRIPT" "$MAC_MINI_HOST"
