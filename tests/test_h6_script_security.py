from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).parents[1]
TUNNEL = (ROOT / "scripts/macbook_h6_tunnel_test.sh").read_text()
SECURE = (ROOT / "scripts/macbook_h6_secure_token_test.sh").read_text()


def test_synthetic_credential_is_not_in_child_argv():
    token = f"synthetic-{os.getpid()}-{time.time_ns()}"
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(2)"],
        env={**os.environ, "HEALTHKIT_INGESTION_TOKEN": token},
    )
    try:
        result = subprocess.run(
            ["ps", "-p", str(child.pid), "-o", "command="],
            check=True,
            capture_output=True,
            text=True,
        )
        assert token not in result.stdout
    finally:
        child.terminate()
        child.wait(timeout=5)


def test_h6_scripts_read_token_from_environment_not_positional_argv():
    assert "token=sys.argv" not in TUNNEL
    assert '"$TOKEN" "$LOCAL_PORT"' not in TUNNEL
    assert "env HEALTHKIT_INGESTION_TOKEN=\"$TOKEN\"" not in SECURE
    assert 'export HEALTHKIT_INGESTION_TOKEN="$TOKEN"' in SECURE
    assert 'os.environ["HEALTHKIT_INGESTION_TOKEN"]' in TUNNEL
    assert 'exec "$TEST_SCRIPT" "$MAC_MINI_HOST"' in SECURE
