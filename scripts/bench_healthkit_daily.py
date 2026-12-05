"""Synthetic-only benchmark of HealthKit daily aggregation; never touches the real hub database.

    phh-python projects/personal-health-hub/scripts/bench_healthkit_daily.py            # replayed old path, in-process
    phh-python projects/personal-health-hub/scripts/bench_healthkit_daily.py \
        --hr 576000 --nights 400 --inside 0.33 --old-ref 944e419                       # real old code, one process each

With --old-ref the old run imports app.hubanalytics.l2 exactly as committed at that ref (git archive into a temporary
directory) and each variant runs in its own process, so time and peak RSS (SQLite included) are measured cleanly.
"""
import argparse
import gc
import json
import pickle
import resource
import sqlite3
import subprocess
import sys
import tracemalloc
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
if __name__ == "__main__" and "--worker" in sys.argv:
    sys.path.insert(0, sys.argv[sys.argv.index("--worker") + 1])
else:
    sys.path.insert(0, str(PROJECT / "backend"))
from app.hubanalytics import l2


APPLE = "com.apple.health"
NIGHTS = 30
HR_SAMPLES = 200_000
INSERT = ("INSERT INTO healthkit_raw_samples(type,uuid,part,hash,snapshot,expected,body_json)"
          " VALUES (?,?,?,?,?,?,?)")


def init_raw(connection):
    connection.executescript((PROJECT / "migrations/001_healthkit_raw.sql").read_text())


def legacy_daily(connection, default_tz):
    """Replay the original bulk HealthKit read and unfiltered HR collection.

    Use the same daily aggregation for both runs; only the HR loading path differs.
    """
    bulk_read = l2.healthkit_current_bodies
    heart = []

    def load_all(connection, types):
        for typ, body in bulk_read(connection, [*types, l2.HK_HR]):
            if typ != l2.HK_HR:
                yield typ, body
                continue
            start, value = body.get("start"), body.get("value")
            if not isinstance(start, (int, float)) or not isinstance(value, (int, float)):
                continue
            source = (body.get("source") or {}).get("bundle") or "unknown"
            if l2.source_rank(source) == 0 and 25 <= value <= 230:
                heart.append((float(start), float(value)))

    with patch.object(l2, "healthkit_current_bodies", load_all), patch.object(
            l2, "_sleep_heart", lambda _connection, _windows: sorted(heart)):
        return l2.healthkit_daily(connection, default_tz)


def synthetic_rows(nights=NIGHTS, hr_samples=HR_SAMPLES, inside=None):
    """One 8 h night per day. inside=None keeps the original layout (180 HR samples per night, the rest by day);
    otherwise that share of HR samples falls inside the nights and the rest spreads over the other 16 h."""
    base = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
    for night in range(nights):
        start = base + night * 86400
        body = {"start": start, "end": start + 8 * 3600, "categoryValue": 3,
                "source": {"bundle": APPLE}, "timezone": "UTC"}
        yield l2.HK_SLEEP, f"sleep-{night}", 0, "hash", "snapshot", 1, json.dumps(body)
    per_night = -(-hr_samples // nights)
    for i in range(hr_samples):
        night = i % nights
        n = i // nights
        if inside is None:
            start = base + night * 86400 + (n * 120 if n < 180 else 9 * 3600 + n * 7)
        else:
            k = int(per_night * inside)                         # first k samples of each night are asleep
            offset = n * 8 * 3600 / k if n < k else 8 * 3600 + (n - k) * 16 * 3600 / max(1, per_night - k)
            start = base + night * 86400 + offset
        ident = f"hr-{i:08d}"
        body = {"id": ident, "typeID": l2.HK_HR, "kind": "quantity", "part": 0,
                "schemaVersion": 1, "recordVersion": 1, "snapshotHash": "a" * 64, "snapshotParts": 1,
                "start": start, "end": start, "value": 48 + i % 10, "canonicalUnit": "count/min",
                "source": {"bundle": APPLE, "name": "Synthetic Watch"}, "timezone": "UTC",
                "metadata": {}, "attributes": {}, "points": [], "deleted": False, "privateLocation": False}
        yield l2.HK_HR, ident, 0, "hash", "snapshot", 1, json.dumps(body)


def measure(label, daily, database):
    with closing(sqlite3.connect(database)) as connection:
        gc.collect()
        tracemalloc.start()
        try:
            start = perf_counter()
            result = daily(connection, "UTC")
            elapsed = perf_counter() - start
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    print(f"{label}: {elapsed:.3f} s, {peak / 1024**2:.2f} MiB peak (tracemalloc)")
    return result


def worker(database, out):
    """Run healthkit_daily of whichever l2 is on sys.path; report wall time and peak RSS of this process."""
    with closing(sqlite3.connect(database)) as connection:
        start = perf_counter()
        result = l2.healthkit_daily(connection, "UTC")
        elapsed = perf_counter() - start
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024**2 if sys.platform == "darwin" else 1024)
    Path(out).write_bytes(pickle.dumps(result))
    print(json.dumps({"seconds": round(elapsed, 3), "peak_rss_mib": round(rss, 1), "days": len(result[0])}))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hr", type=int, default=HR_SAMPLES)
    parser.add_argument("--nights", type=int, default=NIGHTS)
    parser.add_argument("--inside", type=float, default=None, help="share of HR samples inside sleep (e.g. 0.33)")
    parser.add_argument("--old-ref", help="git ref whose l2.py is the old code (runs each variant in a subprocess)")
    parser.add_argument("--repeat", type=int, default=1)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="phh-hr-bench-") as directory:
        database = Path(directory) / "synthetic.sqlite3"
        with closing(sqlite3.connect(database)) as connection:
            init_raw(connection)
            connection.executemany(INSERT, synthetic_rows(args.nights, args.hr, args.inside))
            connection.commit()
        layout = "original layout" if args.inside is None else f"{args.inside:.0%} inside sleep"
        print(f"Synthetic data: {args.hr:,} HR samples, {args.nights} nights, {layout}")
        if not args.old_ref:
            old = measure("Old (bulk read)", legacy_daily, database)
            new = measure("New (sleep windows)", l2.healthkit_daily, database)
            assert old == new, "Daily outputs differ"
            print("Daily outputs match.")
            return
        old_root = Path(directory) / "old"
        old_root.mkdir()
        archive = subprocess.run(["git", "-C", str(PROJECT), "archive", args.old_ref, "backend"],
                                 check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", str(old_root)], input=archive, check=True)
        results = {}
        for label, backend in (("old", old_root / "backend"), ("new", PROJECT / "backend")):
            for run in range(args.repeat):
                out = Path(directory) / f"{label}.pickle"
                line = subprocess.run([sys.executable, __file__, "--worker", str(backend), str(database), str(out)],
                                      check=True, capture_output=True, text=True).stdout.strip().splitlines()[-1]
                print(f"{label} ({args.old_ref if label == 'old' else 'working tree'}) run {run + 1}: {line}")
            results[label] = pickle.loads(out.read_bytes())
        assert results["old"] == results["new"], "Daily outputs differ"
        print("Daily outputs match.")


if __name__ == "__main__":
    if "--worker" in sys.argv:
        _, _, _, database, out = sys.argv
        worker(database, out)
    else:
        main()
