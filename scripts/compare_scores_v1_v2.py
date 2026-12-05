#!/usr/bin/env python3
"""Compare score algorithms on an explicitly supplied private offline SQLite copy, read-only."""
import argparse
import csv
import json
import math
import os
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path
from statistics import mean, stdev

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.hubanalytics import scores as S

METRICS = ("recovery", "sleep", "load")
CSV_FIELDS = ["date_local", *(f"{version}_{metric}{suffix}" for version in ("v1", "v2")
                             for metric in METRICS for suffix in ("", "_reason"))]


def compare(rows, end, days=60, *, csv_rows=None):
    # Use the real v2 writer on a scratch database, never on the supplied file.
    cols = S.HEALTH_COLUMNS
    con = sqlite3.connect(":memory:")
    try:
        con.execute(f"CREATE TABLE derived_daily_health({', '.join(cols)})")
        con.executemany(f"INSERT INTO derived_daily_health VALUES ({','.join('?' for _ in cols)})",
                        [(d.isoformat(), *(r.get(c) for c in cols[1:])) for d, r in rows.items()])
        S.build_scores(con, end, "offline-comparison", days=days)
        written = {(date.fromisoformat(d), name): dict(value=value, coverage=cov, reason=reason,
                    components=json.loads(comps), missing=json.loads(missing))
                   for d, name, value, cov, comps, missing, reason, _, _ in S.read_score_rows(
                       con, (end - timedelta(days=days - 1)).isoformat(), end.isoformat())}
    finally:
        con.close()
    pairs, changes = [], []
    mismatches = {"sleep": 0, "load": 0}
    compared_days = 0
    previous = None
    for i in range(days - 1, -1, -1):
        day = end - timedelta(days=i)
        if day not in rows:
            if csv_rows is not None:
                csv_rows.append({"date_local": day.isoformat(), **{
                    f"{version}_{metric}_reason": "no_daily_health" for version in ("v1", "v2") for metric in METRICS}})
            previous = None
            continue
        tsb = [rows[d]["tsb"] for d in (day - timedelta(days=i) for i in range(2, 92))
               if d in rows and rows[d].get("tsb") is not None]
        k = S.load_k([rows[d].get("trimp") for d in (day - timedelta(days=i) for i in range(1, 181)) if d in rows])
        old = {"recovery": S.recovery(day, rows, tsb), "sleep": S.sleep(day, rows), "load": S.load(day, rows, k)}
        new = {metric: written[(day, metric)] for metric in METRICS}
        if csv_rows is not None:
            record = {"date_local": day.isoformat()}
            for version, results in (("v1", old), ("v2", new)):
                for metric, result in results.items():
                    value = result["value"]
                    record[f"{version}_{metric}"] = float(value) if value is not None else None
                    record[f"{version}_{metric}_reason"] = result["reason"]
            csv_rows.append(record)
        compared_days += 1
        mismatches["sleep"] += old["sleep"] != new["sleep"]
        mismatches["load"] += old["load"] != new["load"]
        a, b = old["recovery"]["value"], new["recovery"]["value"]
        if a is None or b is None:
            previous = None
            continue
        pairs.append((a, b))
        if previous and previous[0] == day - timedelta(days=1):
            changes.append((a - previous[1], b - previous[2]))
        previous = (day, a, b)
    def pearson(ps):
        if len(ps) < 2:
            return None
        xs, ys = zip(*ps)
        mx, my = mean(xs), mean(ys)
        denom = math.sqrt(sum((x-mx)**2 for x in xs) * sum((y-my)**2 for y in ys))
        return sum((x-mx)*(y-my) for x, y in ps) / denom if denom else None
    def change_stats(idx):
        vals = [p[idx] for p in changes]
        return {"sample_sd": stdev(vals) if len(vals) >= 2 else None,
                "mae_from_zero": mean(map(abs, vals)) if vals else None}
    return {"start": (end-timedelta(days=days-1)).isoformat(), "end": end.isoformat(),
            "recovery_pairs": len(pairs), "recovery_pearson": pearson(pairs),
            "consecutive_pairs": len(changes), "v1_changes": change_stats(0), "v2_changes": change_stats(1),
            "compared_days": compared_days, "sleep_load_mismatches": mismatches,
            "sleep_equal": mismatches["sleep"] == 0 if compared_days else None,
            "load_equal": mismatches["load"] == 0 if compared_days else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("offline_copy", type=Path)
    parser.add_argument("--end", required=True, type=date.fromisoformat)
    parser.add_argument("--csv", type=Path, help="new private CSV output file (60 calendar days, oldest first)")
    args = parser.parse_args()
    path = args.offline_copy.resolve(strict=True)
    if "PersonalHealthHub" in path.parts or path.name == "health-hub.sqlite3":
        parser.error("Use a private offline copy, never a live hub database")
    con = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        have = {r[1] for r in con.execute("PRAGMA table_info(derived_daily_health)")}
        cols = [c for c in S.HEALTH_COLUMNS if c in have]
        if not cols or cols[0] != "date_local":
            parser.error("missing derived_daily_health")
        rows = {date.fromisoformat(r[0]): dict(zip(cols, r)) for r in con.execute(f"SELECT {', '.join(cols)} FROM derived_daily_health")}
    finally:
        con.close()
    records = [] if args.csv else None
    summary = compare(rows, args.end, csv_rows=records)
    if args.csv and records is not None:
        if args.csv.resolve() == path:
            parser.error("CSV output must not be the input database")
        fd = os.open(args.csv, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as output:
            writer = csv.DictWriter(output, CSV_FIELDS)
            writer.writeheader()
            writer.writerows(records)
    print(json.dumps(summary, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
