"""Suggest energy-model coefficients from the daily check-ins. Reads only; changes no configuration.

Pairs each day's energy (wake value, end-of-day value) with the next day's "how do you feel" answer. With at least
MIN_PAIRS pairs it tries a grid of the daytime coefficients c1 (recovery) and c2 (stress) and reports which gave the
highest correlation of the end-of-day value with the next day's answer. The wake value does not depend on them.
A handful of weeks and 25 combinations can easily fit noise: treat the result as a hint.
"""
from __future__ import annotations

import argparse
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from statistics import fmean

from app.hubanalytics import energy, energy_model

MIN_PAIRS = 21
C1_GRID = (0.6, 0.9, 1.2, 1.8, 2.4)
C2_GRID = (3.0, 4.5, 6.0, 9.0, 12.0)


def correlation(pairs: list) -> float | None:
    pairs = [(a, b) for a, b in pairs if a is not None and b is not None]
    if len(pairs) < 3:
        return None
    mx, my = fmean(a for a, _ in pairs), fmean(b for _, b in pairs)
    sx = sum((a - mx) ** 2 for a, _ in pairs) ** 0.5
    sy = sum((b - my) ** 2 for _, b in pairs) ** 0.5
    return None if not sx or not sy else sum((a - mx) * (b - my) for a, b in pairs) / sx / sy


def calibrate(connection: sqlite3.Connection) -> dict:
    try:
        feel = {date.fromisoformat(d): v for d, v in connection.execute(
            "SELECT date_local, feel FROM subjective_checkin WHERE feel IS NOT NULL").fetchall()}
    except sqlite3.OperationalError as error:
        if not str(error).startswith("no such table"):
            raise
        feel = {}
    if len(feel) < MIN_PAIRS:
        return {"status": "insufficient", "checkins": len(feel), "pairs": 0}
    first, last = min(feel) - timedelta(days=1), max(feel) - timedelta(days=1)

    def measure() -> dict:
        end, wake = [], []
        for payload in energy.build_days(connection, first, last):
            following = date.fromisoformat(payload["date_local"]) + timedelta(days=1)
            if following in feel and payload["current_value"] is not None:
                end.append((payload["current_value"], feel[following]))
                wake.append((payload["wake_value"], feel[following]))
        return {"pairs": len(end), "end": correlation(end), "wake": correlation(wake)}

    current = measure()
    if current["pairs"] < MIN_PAIRS:
        return {"status": "insufficient", "checkins": len(feel), "pairs": current["pairs"]}
    grid = []
    for c1 in C1_GRID:
        for c2 in C2_GRID:
            with energy_model.overridden(c1_recovery_per_hour=c1, c2_stress_per_hour=c2):
                got = measure()
            if got["end"] is not None:
                grid.append((got["end"], c1, c2))
    best = max(grid) if grid else None
    return {"status": "ok", "checkins": len(feel), "pairs": current["pairs"], "current": current,
            "configured": (energy_model.MODEL["c1_recovery_per_hour"], energy_model.MODEL["c2_stress_per_hour"]),
            "best": None if best is None else {"end": best[0], "c1": best[1], "c2": best[2]}, "tried": len(grid)}


def report(result: dict) -> str:
    if result["status"] != "ok":
        return f"不足以校准：打卡 {result['checkins']} 天，可配对 {result['pairs']} 天，至少需要 {MIN_PAIRS} 天。"
    number = lambda v: "无法计算" if v is None else f"{v:.3f}"
    current, best = result["current"], result["best"]
    lines = [f"可配对 {result['pairs']} 天。现配置 c1={result['configured'][0]} c2={result['configured'][1]}："
             f"日终值与次日感觉相关 {number(current['end'])}，起床值 {number(current['wake'])}。"]
    if best:
        lines.append(f"网格 {result['tried']} 组里日终值相关最高：c1={best['c1']} c2={best['c2']}，相关 {number(best['end'])}。")
    lines.append("仅为建议，未改任何配置；样本少时容易拟合到噪声。")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, type=Path)
    args = parser.parse_args()
    if not args.db.is_file():
        raise SystemExit("database not found")
    connection = sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        print(report(calibrate(connection)))
    finally:
        connection.close()


if __name__ == "__main__":
    main()
