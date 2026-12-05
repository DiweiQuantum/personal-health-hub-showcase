"""FTP estimates from the hub's own mean-maximal power, with intervals.icu figures as reference.

Methods (each is an estimate; the user decides what to set as ftp_w):
  ftp_20min_95  0.95 x best 20-min mean power in the window (Allen & Coggan, Training and Racing
                with a Power Meter).
  cp_2param     two-parameter critical power from the best 5-min and 20-min powers:
                work = CP * t + W'  ->  CP = (P20 * 1200 - P5 * 300) / 900,  W' = (P5 - CP) * 300
                (Monod & Scherrer 1965; Jones et al. 2010, Med Sci Sports Exerc 42:1876). CP is
                typically close to or slightly above FTP.
Best efforts in a window may come from different rides; a window without both a 5-min and a
20-min effort gives no CP. Efforts are only as good as the rides: an estimate from rides with no
hard 20-min effort will be low.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from typing import Any

FTP_ALGORITHM = "ftp-estimates-v1"
WINDOWS = (42, 90)


def _best(connection: sqlite3.Connection, since: str, until: str) -> dict[str, tuple[float, str]]:
    best: dict[str, tuple[float, str]] = {}
    try:
        rows = connection.execute("SELECT date_local, mmp_json FROM derived_session_features WHERE mmp_json IS NOT NULL"
                                  " AND date_local BETWEEN ? AND ?", (since, until)).fetchall()
    except sqlite3.OperationalError:
        return best
    for day, mmp in rows:
        for window, value in json.loads(mmp).items():
            if value is not None and value > best.get(window, (-1.0, ""))[0]:
                best[window] = (float(value), day)
    return best


def ftp_estimates(connection: sqlite3.Connection, today: date) -> dict[str, Any]:
    out: dict[str, Any] = {"algorithm": FTP_ALGORITHM, "as_of": today.isoformat(), "windows": {}}
    for days in WINDOWS:
        since = (today - timedelta(days=days - 1)).isoformat()
        best = _best(connection, since, today.isoformat())
        entry: dict[str, Any] = {"days": days}
        p5, p20 = best.get("300"), best.get("1200")
        if p20:
            entry["best_20min_w"] = {"watts": round(p20[0]), "date": p20[1]}
            entry["ftp_20min_95_w"] = round(0.95 * p20[0])
        if p5:
            entry["best_5min_w"] = {"watts": round(p5[0]), "date": p5[1]}
        if p5 and p20 and p5[0] > p20[0]:
            cp = (p20[0] * 1200 - p5[0] * 300) / 900
            entry["cp_2param_w"] = round(cp)
            entry["w_prime_kj"] = round((p5[0] - cp) * 300 / 1000, 1)
        out["windows"][f"last_{days}_days"] = entry
    ref: dict[str, Any] = {}
    try:
        row = connection.execute("SELECT eftp, date_local FROM intervals_activity_reference WHERE eftp IS NOT NULL"
                                 " ORDER BY date_local DESC LIMIT 1").fetchone()
        if row:
            ref["intervals_eftp_latest_w"] = {"watts": round(row[0]), "date": row[1]}
        row = connection.execute("SELECT MAX(eftp) FROM intervals_activity_reference WHERE date_local >= ?",
                                 ((today - timedelta(days=41)).isoformat(),)).fetchone()
        if row and row[0]:
            ref["intervals_eftp_max_42d_w"] = round(row[0])
    except sqlite3.OperationalError:
        pass
    for name, key in (("intervals_ftp_w", "intervals_ftp_setting_w"), ("ftp_w", "hub_ftp_setting_w")):
        row = connection.execute("SELECT value_json, effective_from, source_system FROM athlete_settings_history"
                                 " WHERE setting_name=? ORDER BY effective_from DESC LIMIT 1", (name,)).fetchone()
        if row:
            ref[key] = {"watts": round(float(json.loads(row[0]))), "since": row[1], "source": row[2]}
    out["reference"] = ref
    out["note"] = ("Estimates only. IF/TSS use ftp_w, which is set by the user. A low estimate can mean no recent "
                   "maximal 20-min effort rather than lost fitness.")
    return out
