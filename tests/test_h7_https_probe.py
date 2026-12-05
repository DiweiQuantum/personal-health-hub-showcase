import importlib.util
import io
import json
from pathlib import Path
from urllib.error import HTTPError

path = Path(__file__).parents[1] / "scripts" / "h7_https_probe.py"
spec = importlib.util.spec_from_file_location("h7_probe", path)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def test_probe_refuses_missing_credentials(monkeypatch):
    for key in ("CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET", "HEALTHKIT_INGESTION_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    assert probe.main() == 2


def test_probe_checks_ack_and_failure_statuses(monkeypatch):
    for key in ("CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET", "HEALTHKIT_INGESTION_TOKEN"):
        monkeypatch.setenv(key, "synthetic")
    statuses = iter([403, 401, 200, 200, 409, 422])
    seen = []

    class Response:
        status = 200
        def __init__(self, data): self.data = data
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, size): return self.data

    class FakeOpener:
        def open(self, req, timeout):
            code = next(statuses)
            seen.append((req.full_url, req.get_method(), code))
            if code != 200:
                raise HTTPError(req.full_url, code, "test", {}, io.BytesIO(b"{}"))
            env = json.loads(req.data)
            ack = {"request_id": env["request_id"], "payload_sha256": env["payload_sha256"],
                   "received": 1, "committed": True}
            return Response(json.dumps(ack).encode())

    monkeypatch.setattr(probe.urllib.request, "build_opener", lambda *args: FakeOpener())
    assert probe.main() == 0
    assert [item[2] for item in seen] == [403, 401, 200, 200, 409, 422]
    assert all(item[0] == probe.URL and item[1] == "POST" for item in seen)
