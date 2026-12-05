#!/bin/bash
set -euo pipefail
umask 077

HOST_NAME="${1:-}"
LOCAL_PORT="${PERSONAL_HEALTH_HUB_TUNNEL_PORT:-28432}"
TOKEN="${HEALTHKIT_INGESTION_TOKEN:-}"

if [[ -z "$HOST_NAME" || -z "$TOKEN" ]]; then
  printf 'usage: HEALTHKIT_INGESTION_TOKEN=... %s <mac-mini-ssh-host-or-tailscale-name>\n' "$0" >&2
  exit 2
fi
if ! command -v python3 >/dev/null || ! command -v ssh >/dev/null; then
  printf '%s\n' 'python3 and ssh are required on the MacBook.' >&2
  exit 2
fi
if lsof -nP -iTCP:"$LOCAL_PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  printf 'local port %s is already in use; refusing to attach\n' "$LOCAL_PORT" >&2
  exit 1
fi

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/healthkit-h6.XXXXXX")"
TUNNEL_PID=""
cleanup() {
  if [[ -n "$TUNNEL_PID" ]] && kill -0 "$TUNNEL_PID" 2>/dev/null; then kill "$TUNNEL_PID" 2>/dev/null || true; fi
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

start_tunnel() {
  ssh -N -T -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 \
    -L "${LOCAL_PORT}:127.0.0.1:28432" "$HOST_NAME" >/dev/null 2>"$TMP_DIR/ssh.err" &
  TUNNEL_PID=$!
  for _ in {1..50}; do
    if ! kill -0 "$TUNNEL_PID" 2>/dev/null; then
      cat "$TMP_DIR/ssh.err" >&2
      exit 1
    fi
    if curl -fsS --max-time 1 "http://127.0.0.1:${LOCAL_PORT}/health" >"$TMP_DIR/health.json" 2>/dev/null; then
      cat "$TMP_DIR/health.json"
      return
    fi
    sleep 0.1
  done
  printf '%s\n' 'SSH tunnel did not expose /health.' >&2
  cat "$TMP_DIR/ssh.err" >&2
  exit 1
}

python3 - "$TMP_DIR/envelope.json" <<'PY'
import base64, hashlib, json, sys, uuid
record = {
    "schemaVersion": 1,
    "id": "00000000-0000-0000-0000-000000000099",
    "typeID": "HKQuantityTypeIdentifierBloodGlucose",
    "kind": "quantity", "part": 0, "recordVersion": 1,
    "snapshotHash": "b" * 64, "snapshotParts": 1,
    "pointTimeBasis": "utcEpochSeconds", "start": 1700000000.123456,
    "end": 1700000001.123456, "value": 95.12345678901235,
    "canonicalUnit": "mg/dL", "timezone": "UTC",
    "source": {"name": "H6 Synthetic", "bundle": "invalid.healthhub.h6", "osVersion": "synthetic"},
    "metadata": {}, "attributes": {}, "points": [], "deleted": False,
    "privateLocation": False,
}
payload = json.dumps([record], separators=(",", ":"), ensure_ascii=False).encode()
json.dump({"schema_version": 1, "request_id": str(uuid.uuid4()),
           "payload_sha256": hashlib.sha256(payload).hexdigest(),
           "payload_base64": base64.b64encode(payload).decode()}, open(sys.argv[1], "w"), separators=(",", ":"))
PY

start_tunnel
export HEALTHKIT_INGESTION_TOKEN="$TOKEN"
python3 - "$TMP_DIR/envelope.json" "$LOCAL_PORT" <<'PY'
import json, os, sys, urllib.error, urllib.request
envelope = json.load(open(sys.argv[1])); token=os.environ["HEALTHKIT_INGESTION_TOKEN"]; port=sys.argv[2]
url=f"http://127.0.0.1:{port}/api/v1/healthkit/raw-batches"
body=json.dumps(envelope, separators=(",", ":")).encode()
headers={"Content-Type":"application/json", "X-HealthKit-Token":token, "X-Request-ID":envelope["request_id"]}
def post():
    request=urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=5) as response:
        result=json.loads(response.read()); assert response.status == 200
        assert result == {"request_id": envelope["request_id"], "payload_sha256": envelope["payload_sha256"], "received": 1, "committed": True}
        return result
print("raw_first_ack", post())
print("raw_replay_ack", post())
PY

kill "$TUNNEL_PID"; wait "$TUNNEL_PID" 2>/dev/null || true; TUNNEL_PID=""
if curl -fsS --max-time 2 "http://127.0.0.1:${LOCAL_PORT}/health" >/dev/null 2>&1; then
  printf '%s\n' 'ERROR: /health remained reachable after tunnel disconnect' >&2
  exit 1
fi
printf '%s\n' 'tunnel_disconnect: refused as expected'
start_tunnel
python3 - "$TMP_DIR/envelope.json" "$LOCAL_PORT" <<'PY'
import json, os, sys, urllib.request
envelope=json.load(open(sys.argv[1])); token=os.environ["HEALTHKIT_INGESTION_TOKEN"]; port=sys.argv[2]
body=json.dumps(envelope, separators=(",", ":")).encode()
request=urllib.request.Request(f"http://127.0.0.1:{port}/api/v1/healthkit/raw-batches", data=body,
    headers={"Content-Type":"application/json", "X-HealthKit-Token":token, "X-Request-ID":envelope["request_id"]}, method="POST")
with urllib.request.urlopen(request, timeout=5) as response:
    result=json.loads(response.read()); assert response.status == 200
    assert result["committed"] is True and result["received"] == 1
    print("raw_reconnect_ack", result)
PY
printf '%s\n' 'H6 MacBook tunnel test passed'