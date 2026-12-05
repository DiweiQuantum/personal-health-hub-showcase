"""Cross-source activity reconciliation (incremental) and the canonical activity view.

The October import built canonical groups with rule ``reconciliation-v3``: two
activities from different sources are the same session when their start times are
within 15 s and duration and distance agree within about 1 %. This module keeps that
rule for activities added later (hourly Garmin ingest, future HealthKit workouts):

* exactly one matching group in another source  -> join it (reason incremental_match)
* no match                                      -> new singleton group
* matches in more than one group                -> new group, status review_required
  (never merged automatically)

2026-11-23, rule v4 (user-approved): the same real-world session is often recorded with
different durations (Garmin/Strava store elapsed time, intervals.icu moving time) and was
sometimes uploaded twice to Strava (a second device can start a minute or so later). Two
activities now match when they start within 120 s
and, when both have a distance of at least 500 m, the distances agree within 1 % (100 m
floor), whatever the durations. Short or distance-less activities keep the v3 rule (15 s,
duration and distance within 1 %). Same-source duplicates (different record IDs) match too.
``merge_duplicate_groups`` applies this to groups created earlier: matching resolved groups
(and review_required groups the v3 run left split, which are then resolved) are merged into the group holding the highest-priority member, the others are marked
``merged`` (never deleted), and the merged group's canonical fields are rebuilt
(duration = longest member, i.e. elapsed time).

intervals.icu cannot hand out activities it got from Strava; its API returns a stub with the
Strava activity ID as its own ID, a local start and nothing else. Such a stub matches the
Strava export row with the same ID (merged by ``merge_duplicate_groups``). A member with
neither duration nor distance is never chosen as a group's representative.

``canonical_activities`` returns one row per real-world session for analytics:
one representative per resolved group, and one per ambiguous component for the
review_required groups that the October run left split (so they are not counted
twice). Dates come from a trusted start_time_local (any source but Strava, whose export
writes UTC into its "local" column); otherwise from the UTC start in DEFAULT_TZ (flag
``date_from_utc``). A UTC start more than 26 h away from the local start is treated as
corrupt (flag ``utc_conflict``).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

RULE_VERSION = "reconciliation-v4-start-distance"
START_TOLERANCE_S = 15.0
V4_START_TOLERANCE_S = 120.0
V4_MIN_DISTANCE_M = 500.0
DEFAULT_TZ = "Asia/Hong_Kong"
UNTRUSTED_LOCAL = {"strava_export"}  # its "local" start is UTC
LOCAL_FIX_FLAG = "local_time_fix:v1"  # set by strava_time_fix: that row's local start is now real local time
SOURCE_PRIORITY = {"garmin_fit": 0, "intervals_icu": 1, "strava_export": 2}
SUMMARY_FIELDS = ("activity_type", "start_time_utc", "start_time_local", "duration_s", "distance_m",
                  "elevation_gain_m", "average_power_w", "normalized_power_w", "average_hr_bpm",
                  "max_hr_bpm", "average_cadence_rpm")


def parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value or value == "unknown":
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def parse_local(value: Any) -> datetime | None:
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return datetime.fromisoformat(value.replace(" ", "T")[:19])
    except ValueError:
        return None


def _tolerance(a: float | None, b: float | None, floor: float) -> bool:
    if a is None or b is None:
        return True  # missing on one side: do not reject on this field
    return abs(a - b) <= max(floor, 0.01 * max(abs(a), abs(b)))


def _matches(a: sqlite3.Row, b: sqlite3.Row) -> bool:
    sa, sb = parse_utc(a["start_time_utc"]), parse_utc(b["start_time_utc"])
    if sa is None or sb is None:
        return False
    gap = abs((sa - sb).total_seconds())
    da, db = a["distance_m"], b["distance_m"]
    if da is not None and db is not None and min(da, db) >= V4_MIN_DISTANCE_M:
        return gap <= V4_START_TOLERANCE_S and abs(da - db) <= max(100.0, 0.01 * max(da, db))
    if gap > START_TOLERANCE_S:
        return False
    if a["duration_s"] is None and b["duration_s"] is None:
        return False
    return _tolerance(a["duration_s"], b["duration_s"], 30.0) and _tolerance(a["distance_m"], b["distance_m"], 100.0)


def _trusted_local(row) -> bool:
    if row["source_system"] not in UNTRUSTED_LOCAL:
        return True
    return "quality_flags" in row.keys() and LOCAL_FIX_FLAG in (row["quality_flags"] or "")


def _identity(row: sqlite3.Row) -> str:
    return f"{row['source_system']}:{row['source_record_id']}:{row['source_revision']}"


def _new_group(connection: sqlite3.Connection, row: sqlite3.Row, status: str, evidence: dict[str, Any]) -> int:
    key = hashlib.sha256(f"{RULE_VERSION}|{_identity(row)}".encode()).hexdigest()
    cursor = connection.execute(
        "INSERT INTO canonical_activity_groups(group_key, rule_version, evidence_json, status) VALUES (?,?,?,?)",
        (key, RULE_VERSION, json.dumps(evidence, sort_keys=True), status))
    group_id = cursor.lastrowid
    reason = json.dumps({"basis": "singleton_source_fields", "rule_version": RULE_VERSION}, sort_keys=True)
    for name in SUMMARY_FIELDS:
        value = row[name]
        if value is not None and value != "unknown":
            connection.execute(
                "INSERT INTO canonical_activity_fields(group_id, field_name, value_json, source_activity_id, source_system, reason)"
                " VALUES (?,?,?,?,?,?)", (group_id, name, json.dumps(value), row["id"], row["source_system"], reason))
    return group_id


def reconcile_new(connection: sqlite3.Connection) -> dict[str, int]:
    """Assign every activity that has no canonical group yet. Idempotent."""
    connection.row_factory = sqlite3.Row
    result = {"examined": 0, "joined": 0, "singletons": 0, "ambiguous": 0}
    pending = connection.execute(
        "SELECT * FROM activities WHERE id NOT IN (SELECT activity_id FROM canonical_activity_members) ORDER BY id").fetchall()
    for row in pending:
        result["examined"] += 1
        start = parse_utc(row["start_time_utc"])
        groups: dict[int, list[int]] = {}
        if start is not None:
            low = (start - timedelta(seconds=V4_START_TOLERANCE_S)).isoformat()[:19]
            high = (start + timedelta(seconds=V4_START_TOLERANCE_S)).isoformat()[:19]
            candidates = connection.execute(
                "SELECT a.*, m.group_id FROM activities a JOIN canonical_activity_members m ON m.activity_id = a.id"
                " WHERE NOT (a.source_system = ? AND a.source_record_id = ?) AND a.start_time_utc != 'unknown'"
                " AND substr(a.start_time_utc, 1, 19) BETWEEN ? AND ?",
                (row["source_system"], row["source_record_id"], low, high)).fetchall()
            for candidate in candidates:
                if _matches(row, candidate):
                    groups.setdefault(candidate["group_id"], []).append(candidate["id"])
        with connection:
            if len(groups) == 1:
                group_id = next(iter(groups))
                connection.execute(
                    "INSERT INTO canonical_activity_members(group_id, activity_id, confidence, reason) VALUES (?,?,?,?)",
                    (group_id, row["id"], "high", "incremental_match"))
                result["joined"] += 1
            elif not groups:
                group_id = _new_group(connection, row, "resolved", {"members": [_identity(row)], "rule_version": RULE_VERSION})
                connection.execute(
                    "INSERT INTO canonical_activity_members(group_id, activity_id, confidence, reason) VALUES (?,?,?,?)",
                    (group_id, row["id"], "single", "singleton"))
                result["singletons"] += 1
            else:
                group_id = _new_group(connection, row, "review_required",
                                      {"members": [_identity(row)], "matching_groups": sorted(groups),
                                       "rule_version": RULE_VERSION})
                connection.execute(
                    "INSERT INTO canonical_activity_members(group_id, activity_id, confidence, reason) VALUES (?,?,?,?)",
                    (group_id, row["id"], "review", "ambiguous_unmerged"))
                result["ambiguous"] += 1
    return result


def _effective_times(row: dict[str, Any], local_trusted: bool = True,
                     tz: str = DEFAULT_TZ) -> tuple[str | None, str | None, list[str]]:
    """(date_local, start_time_utc or None, flags). An untrusted local start is really UTC."""
    flags: list[str] = []
    utc = parse_utc(row.get("start_time_utc"))
    local = parse_local(row.get("start_time_local"))
    if utc is not None and local is not None:
        naive = utc.replace(tzinfo=None)
        if abs((naive - local).total_seconds()) > 26 * 3600:
            flags.append("utc_conflict")
            utc = None
    if local is not None and local_trusted:
        date = local.date().isoformat()
    elif utc is not None or local is not None:
        moment = utc if utc is not None else local.replace(tzinfo=timezone.utc)
        date = moment.astimezone(ZoneInfo(tz)).date().isoformat()
        flags.append("date_from_utc")
    else:
        date = None
    return date, (utc.isoformat() if utc else None), flags


def canonical_activities(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    """One row per real-world session (see module docstring)."""
    connection.row_factory = sqlite3.Row
    rows = connection.execute(
        "SELECT a.*, m.group_id, g.status AS group_status, g.evidence_json FROM activities a"
        " JOIN canonical_activity_members m ON m.activity_id = a.id"
        " JOIN canonical_activity_groups g ON g.id = m.group_id").fetchall()
    fields: dict[int, dict[str, Any]] = {}
    for group_id, name, value in connection.execute(
            "SELECT group_id, field_name, value_json FROM canonical_activity_fields"):
        fields.setdefault(group_id, {})[name] = json.loads(value)

    def rank(row: sqlite3.Row) -> tuple:
        filled = sum(row[name] is not None for name in SUMMARY_FIELDS)
        return (_is_stub(row), SOURCE_PRIORITY.get(row["source_system"], 9), -filled, row["id"])

    buckets: dict[Any, list[sqlite3.Row]] = {}
    for row in rows:
        key: Any = ("group", row["group_id"])
        if row["group_status"] == "review_required":
            component = json.loads(row["evidence_json"] or "{}").get("ambiguous_component")
            if component:
                key = ("component", tuple(sorted(component)))
        buckets.setdefault(key, []).append(row)

    out = []
    for key, members in buckets.items():
        best = min(members, key=rank)
        merged = {name: best[name] for name in SUMMARY_FIELDS}
        if key[0] == "group":  # resolved groups carry quality-scored canonical fields
            for name, value in fields.get(best["group_id"], {}).items():
                if name in merged and value is not None:
                    merged[name] = value
        trusted = [m for m in sorted(members, key=rank)
                   if _trusted_local(m) and parse_local(m["start_time_local"])]
        trusted.sort(key=lambda m: m["source_system"] in UNTRUSTED_LOCAL)  # a native local time wins over a repaired one
        if trusted:
            merged["start_time_local"] = trusted[0]["start_time_local"]
        date, start_utc, flags = _effective_times(merged, local_trusted=bool(trusted))
        if merged.get("duration_s") is None:
            flags.append("no_duration")
        out.append({
            "group_id": best["group_id"], "activity_id": best["id"], "source_system": best["source_system"],
            "members": len(members), "review_required": best["group_status"] == "review_required",
            "date_local": date, "start_time_utc": start_utc, "flags": flags,
            **{name: merged[name] for name in SUMMARY_FIELDS if name not in ("start_time_utc", "start_time_local")},
        })
    out.sort(key=lambda r: (r["date_local"] or "", r["start_time_utc"] or "", r["activity_id"]))
    return out


def _is_stub(row: Any) -> bool:
    return row["duration_s"] is None and row["distance_m"] is None


def merge_duplicate_groups(connection: sqlite3.Connection, apply: bool = True) -> dict[str, Any]:
    """Merge resolved canonical groups whose members match under rule v4. Idempotent."""
    connection.row_factory = sqlite3.Row
    rows = connection.execute(
        "SELECT a.*, m.group_id FROM activities a JOIN canonical_activity_members m ON m.activity_id = a.id"
        " JOIN canonical_activity_groups g ON g.id = m.group_id WHERE g.status IN ('resolved', 'review_required')").fetchall()
    timed = sorted(((parse_utc(r["start_time_utc"]), r) for r in rows if parse_utc(r["start_time_utc"])),
                   key=lambda x: x[0])
    parent: dict[int, int] = {}

    def find(g: int) -> int:
        while parent.get(g, g) != g:
            g = parent[g]
        return g

    for i, (start, a) in enumerate(timed):
        for later, b in timed[i + 1:]:
            if (later - start).total_seconds() > V4_START_TOLERANCE_S:
                break
            if a["group_id"] != b["group_id"] and _matches(a, b):
                ga, gb = find(a["group_id"]), find(b["group_id"])
                if ga != gb:
                    parent[max(ga, gb)] = min(ga, gb)
    strava_ids = {r["source_record_id"]: r["group_id"] for r in rows if r["source_system"] == "strava_export"}
    for r in rows:  # intervals.icu stub of a Strava activity: same ID
        if r["source_system"] == "intervals_icu" and r["source_record_id"] in strava_ids:
            ga, gb = find(r["group_id"]), find(strava_ids[r["source_record_id"]])
            if ga != gb:
                parent[max(ga, gb)] = min(ga, gb)
    components: dict[int, set[int]] = {}
    for g in {r["group_id"] for r in rows}:
        components.setdefault(find(g), set()).add(g)
    by_group: dict[int, list[sqlite3.Row]] = {}
    for r in rows:
        by_group.setdefault(r["group_id"], []).append(r)

    def rank(row: sqlite3.Row) -> tuple:
        return (_is_stub(row), SOURCE_PRIORITY.get(row["source_system"], 9),
                -sum(row[n] is not None for n in SUMMARY_FIELDS), row["id"])

    merges = []
    for groups in components.values():
        if len(groups) < 2:
            continue
        members = [m for g in groups for m in by_group[g]]
        best = min(members, key=rank)
        target, others = best["group_id"], sorted(groups - {best["group_id"]})
        merges.append({"target": target, "merged": others, "activities": sorted(m["id"] for m in members),
                       "sources": sorted(m["source_system"] for m in members)})
        if not apply:
            continue
        with connection:
            marks = ",".join("?" * len(others))
            connection.execute(f"UPDATE canonical_activity_members SET group_id=?, reason='merge_v4' WHERE group_id IN ({marks})",
                               (target, *others))
            for g in others:
                ev = json.loads(connection.execute("SELECT evidence_json FROM canonical_activity_groups WHERE id=?",
                                                   (g,)).fetchone()[0] or "{}")
                ev.update({"merged_into": target, "merge_rule": RULE_VERSION})
                connection.execute("UPDATE canonical_activity_groups SET status='merged', evidence_json=? WHERE id=?",
                                   (json.dumps(ev, sort_keys=True), g))
            ev = json.loads(connection.execute("SELECT evidence_json FROM canonical_activity_groups WHERE id=?",
                                               (target,)).fetchone()[0] or "{}")
            ev["merged_from"] = sorted(set(ev.get("merged_from", [])) | set(others))
            ev["merge_rule"] = RULE_VERSION
            previous = connection.execute("SELECT status FROM canonical_activity_groups WHERE id=?", (target,)).fetchone()[0]
            if previous != "resolved":
                ev["status_before_merge"] = previous
                ev.pop("ambiguous_component", None)
            connection.execute("UPDATE canonical_activity_groups SET status='resolved', evidence_json=? WHERE id=?",
                               (json.dumps(ev, sort_keys=True), target))
            connection.execute("DELETE FROM canonical_activity_fields WHERE group_id=?", (target,))
            reason = json.dumps({"basis": "merge_v4_priority", "rule_version": RULE_VERSION}, sort_keys=True)
            ordered = sorted(members, key=rank)
            for name in SUMMARY_FIELDS:
                if name == "duration_s":
                    pick = max((m for m in members if m[name] is not None), key=lambda m: m[name], default=None)
                elif name == "start_time_local":
                    pick = next((m for m in ordered if m[name] and m["source_system"] not in UNTRUSTED_LOCAL), None) \
                        or next((m for m in ordered if m[name] and _trusted_local(m)), None)
                else:
                    pick = next((m for m in ordered if m[name] is not None and m[name] != "unknown"), None)
                if pick is not None:
                    connection.execute(
                        "INSERT INTO canonical_activity_fields(group_id, field_name, value_json, source_activity_id,"
                        " source_system, reason) VALUES (?,?,?,?,?,?)",
                        (target, name, json.dumps(pick[name]), pick["id"], pick["source_system"], reason))
    return {"apply": apply, "merges": len(merges), "groups_removed": sum(len(m["merged"]) for m in merges),
            "detail": merges}


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys
    parser = argparse.ArgumentParser(description="Merge duplicate canonical activity groups (rule v4).")
    parser.add_argument("--db", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    uri = f"file:{args.db}" + ("" if args.apply else "?mode=ro")
    connection = sqlite3.connect(uri, uri=True, timeout=60)
    try:
        result = merge_duplicate_groups(connection, apply=args.apply)
    finally:
        connection.close()
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
