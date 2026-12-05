"""Power-duration curve and eFTP (custom_unvalidated estimates; the user decides the FTP).

  bests      best mean power over WINDOWS seconds per ride (features.mean_max), cached in derived_power_bests
  eFTP       0.95 x best 20 min (Allen & Coggan). Cross-check: two-parameter critical power, least squares of
             work = CP * t + W' over the best 5/8/12/20-min efforts when at least 3 exist (Monod & Scherrer
             1965; Jones et al. 2010). With only one method the result says so.
  suggestion only when the 90-day eFTP differs from the current FTP by >= SUGGEST_PCT, in the same
             direction, on each of the last SUGGEST_DAYS days. Only an INCREASE can be confirmed: a low estimate
             usually means no recent maximal effort, so it is reported as a notice and never offered as the new
             FTP. Nothing is written without the user's confirmation;
             confirm_ftp() writes athlete_settings_history 'ftp_w', which l2.ftp_on (session TSS and the coach) reads.
"""
from __future__ import annotations

import json
import sqlite3
import statistics
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .features import mean_max
from .l2 import choose_axis, ftp_on, load_grids

POWER_ALGORITHM = "power-curve-v1"
EVIDENCE = "custom_unvalidated"
WINDOWS = (5, 60, 300, 480, 720, 1200, 3600)
CP_WINDOWS = (300, 480, 720, 1200)
EFTP_WINDOW_DAYS = 90
SUGGEST_PCT = 3.0
SUGGEST_DAYS = 14
ZONES = (("Z1 恢复", 0, 55), ("Z2 耐力", 56, 75), ("Z3 节奏", 76, 90), ("Z4 阈值", 91, 105),
         ("Z5 最大摄氧", 106, 120), ("Z6 无氧", 121, 150), ("Z7 神经肌肉", 151, None))   # Coggan, % of FTP
DDL = ("CREATE TABLE IF NOT EXISTS derived_power_bests(activity_id INTEGER PRIMARY KEY, date_local TEXT NOT NULL,"
       " mmp_json TEXT NOT NULL, input_fingerprint TEXT NOT NULL, algorithm_version TEXT NOT NULL, computed_at TEXT NOT NULL)")


def ride_bests(connection: sqlite3.Connection, stream_activity_id: int) -> dict[str, float]:
    meta = [tuple(r) for r in connection.execute(
        "SELECT id, stream_name, time_basis, length(values_json) FROM activity_streams WHERE activity_id=?"
        " AND stream_name IN ('timestamp','time','heart_rate','heartrate','power','watts')", (stream_activity_id,))]
    choice = choose_axis(meta)
    if not choice or "power" not in choice[1]:
        return {}
    try:
        grid = load_grids(connection, choice[1]).get("power", {})
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return {}
    return {k: round(v, 1) for k, v in mean_max(grid, WINDOWS).items() if v}


def build_power_bests(connection: sqlite3.Connection, computed_at: str | None = None) -> dict[str, int]:
    """Incremental: a ride is recomputed only when its session-feature fingerprint changed."""
    computed_at = computed_at or datetime.now(timezone.utc).isoformat()
    stats = {"computed": 0, "kept": 0, "removed": 0}
    with connection:
        connection.execute(DDL)
        old = {r[0]: (r[1], r[2]) for r in connection.execute(
            "SELECT activity_id, input_fingerprint, algorithm_version FROM derived_power_bests")}
        rides = [tuple(r) for r in connection.execute(
            "SELECT activity_id, date_local, stream_activity_id, input_fingerprint FROM derived_session_features"
            " WHERE sport='ride' AND power_s>0 AND stream_activity_id IS NOT NULL")]
        for aid, day, stream_id, fingerprint in rides:
            if old.get(aid) == (fingerprint, POWER_ALGORITHM):
                connection.execute("UPDATE derived_power_bests SET date_local=? WHERE activity_id=?", (day, aid))
                stats["kept"] += 1
                continue
            connection.execute("INSERT OR REPLACE INTO derived_power_bests VALUES (?,?,?,?,?,?)",
                               (aid, day, json.dumps(ride_bests(connection, stream_id)), fingerprint,
                                POWER_ALGORITHM, computed_at))
            stats["computed"] += 1
        for aid in set(old) - {r[0] for r in rides}:
            connection.execute("DELETE FROM derived_power_bests WHERE activity_id=?", (aid,))
            stats["removed"] += 1
    return stats


def all_bests(connection: sqlite3.Connection) -> list[tuple[str, int, dict]] | None:
    try:
        return [(r[0], r[1], json.loads(r[2])) for r in connection.execute(
            "SELECT date_local, activity_id, mmp_json FROM derived_power_bests ORDER BY date_local, activity_id")]
    except sqlite3.OperationalError:
        return None


def curve(rows: list[tuple[str, int, dict]], first: date, last: date) -> dict[str, dict]:
    best: dict[str, dict] = {}
    lo, hi = first.isoformat(), last.isoformat()
    for day, aid, mmp in rows:
        if lo <= day <= hi:
            for window, watts in mmp.items():
                if watts > best.get(window, {}).get("watts", 0):
                    best[window] = {"watts": watts, "date": day, "activity_id": aid}
    return best


def critical_power(best: dict[str, dict]) -> dict[str, Any] | None:
    points = [(w, best[str(w)]["watts"] * w) for w in CP_WINDOWS if str(w) in best]
    if len(points) < 3:
        return None
    cp, w_prime = statistics.linear_regression([t for t, _ in points], [j for _, j in points])
    if cp <= 0 or w_prime < 1000:      # a real W' is several kJ; below 1 kJ the fit is meaningless
        return None
    return {"cp_w": round(cp), "w_prime_kj": round(w_prime / 1000, 1), "efforts": len(points),
            "rides": len({best[str(w)]["activity_id"] for w, _ in points})}


def eftp(best: dict[str, dict]) -> dict[str, Any]:
    p20 = best.get("1200")
    cp = critical_power(best)
    value = 0.95 * p20["watts"] if p20 else cp["cp_w"] if cp else None
    methods = (["20min_x_0.95"] if p20 else []) + (["cp_2param"] if cp else [])
    difference = None if not (p20 and cp) else round(100 * (cp["cp_w"] / (0.95 * p20["watts"]) - 1), 1)
    return {"watts": None if value is None else round(value), "primary": methods[0] if methods else None,
            "methods": methods, "single_source": len(methods) == 1, "cp": cp, "cp_vs_20min_pct": difference}


def current_ftp(connection: sqlite3.Connection, today: date) -> dict[str, Any] | None:
    watts = ftp_on(connection, today.isoformat())
    if watts:
        return {"watts": round(watts), "source": "hub_ftp_w"}
    try:
        row = connection.execute("SELECT value_json FROM athlete_settings_history WHERE setting_name='intervals_ftp_w'"
                                 " ORDER BY effective_from DESC LIMIT 1").fetchone()
        return {"watts": round(float(json.loads(row[0]))), "source": "intervals_ftp_w"} if row else None
    except (sqlite3.OperationalError, ValueError, TypeError):
        return None


def suggestion(rows: list, current: dict | None, today: date) -> dict[str, Any] | None:
    if not current:
        return None
    values = []
    for i in range(SUGGEST_DAYS):
        day = today - timedelta(days=i)
        got = eftp(curve(rows, day - timedelta(days=EFTP_WINDOW_DAYS - 1), day))["watts"]
        if got is None:
            return None
        values.append(got)
    changes = [100 * (v / current["watts"] - 1) for v in values]
    if not (all(c >= SUGGEST_PCT for c in changes) or all(c <= -SUGGEST_PCT for c in changes)):
        return None
    watts = round(statistics.median(values))
    return {"watts": watts, "current_w": current["watts"], "change_pct": round(100 * (watts / current["watts"] - 1), 1),
            "held_days": SUGGEST_DAYS, "requires_confirmation": True}


def split_suggestion(found: dict | None) -> tuple[dict | None, dict | None]:
    """(confirmable increase, low-estimate notice)."""
    if not found or found["watts"] > found["current_w"]:
        return found, None
    return None, {"estimate_w": found["watts"], "current_w": found["current_w"], "change_pct": found["change_pct"]}


def intervals_eftp(connection: sqlite3.Connection, today: date) -> dict[str, Any] | None:
    try:
        row = connection.execute("SELECT eftp, date_local FROM intervals_activity_reference WHERE eftp IS NOT NULL"
                                 " AND date_local<=? ORDER BY date_local DESC LIMIT 1", (today.isoformat(),)).fetchone()
    except sqlite3.OperationalError:
        return None
    return {"watts": round(row[0]), "date": row[1]} if row else None


def low_estimate_notice(low: dict, estimate: dict, reference: dict | None) -> dict[str, Any]:
    """estimate = the live 90-day eftp() result."""
    cp = estimate.get("cp")
    sample = f"CP 样本仅 {cp['rides']} 次骑行" if cp else "样本不够做 CP 校验"
    other = f"；intervals.icu 估算 {reference['watts']} W" if reference else ""
    text = (f"最近 {EFTP_WINDOW_DAYS} 天估算 eFTP {low['estimate_w']} W（{sample}）{other}。最大努力样本太少时会低估，"
            "建议做一次 FTP 测试（20 分钟或 ramp）后再决定。")
    return {**low, "cp_rides": cp["rides"] if cp else None, "intervals_eftp": reference, "text": text}


def zones(ftp_w: float) -> list[dict[str, Any]]:
    return [{"name": n, "min_w": round(ftp_w * lo / 100), "max_w": None if hi is None else round(ftp_w * hi / 100)}
            for n, lo, hi in ZONES]


def _year_before(day: date) -> date:
    try:
        return day.replace(year=day.year - 1)
    except ValueError:
        return day.replace(year=day.year - 1, day=28)


def power_curve(connection: sqlite3.Connection, today: date, days: int = 90,
                compare: str | None = None) -> dict[str, Any] | None:
    """None when derived_power_bests has not been built."""
    rows = all_bests(connection)
    if rows is None:
        return None
    first = today - timedelta(days=days - 1)
    current = current_ftp(connection, today)
    increase, low = split_suggestion(suggestion(rows, current, today))
    estimate = eftp(curve(rows, today - timedelta(days=EFTP_WINDOW_DAYS - 1), today))
    if low:
        low = low_estimate_notice(low, estimate, intervals_eftp(connection, today))
    out: dict[str, Any] = {
        "algorithm": POWER_ALGORITHM, "evidence_level": EVIDENCE, "today": today.isoformat(), "days": days,
        "windows_s": list(WINDOWS), "curve": curve(rows, first, today), "compare": None,
        "eftp": {"window_days": EFTP_WINDOW_DAYS, **estimate},
        "ftp": current, "zones": zones(current["watts"]) if current else None,
        "suggestion": increase, "low_estimate": low,
        "note": "eFTP is an estimate from your own rides; without recent maximal efforts it reads low."}
    if compare == "last_year":
        lo, hi = _year_before(first), _year_before(today)
        out["compare"] = {"label": "last_year", "start": lo.isoformat(), "end": hi.isoformat(), "curve": curve(rows, lo, hi)}
    return out


def confirm_ftp(connection: sqlite3.Connection, watts: int, today: date) -> dict[str, Any]:
    """Write the FTP only when it equals the live suggestion (raises ValueError otherwise)."""
    got = power_curve(connection, today)
    if not got or not got["suggestion"] or got["suggestion"]["watts"] != watts:
        raise ValueError("no_matching_suggestion")
    with connection:
        connection.execute(
            "INSERT INTO athlete_settings_history(setting_name,value_json,unit,effective_from,source_system,source_record_id)"
            " VALUES ('ftp_w',?,'W',?,'phh_user','power-curve-confirm')"
            " ON CONFLICT(setting_name,effective_from,source_system) DO UPDATE SET value_json=excluded.value_json",
            (json.dumps(watts), today.isoformat()))
    return {"ftp": current_ftp(connection, today), "zones": zones(watts)}
