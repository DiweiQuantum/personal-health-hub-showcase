#!/usr/bin/env python3
"""Offline PHH audit: explicit snapshot in, day/week aggregates to stdout.

Never imports app.main, writes SQLite, calls providers, or emits per-sample data.
Use a private .backup copy, not the live file. This is not a training prescription.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from statistics import fmean, median, quantiles, stdev
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.hubanalytics import l2, scores  # noqa: E402
from app.hubanalytics.features import hr_zones  # noqa: E402
from app.hubanalytics.hk_workouts import WORKOUT_TYPE, healthkit_extra_sessions  # noqa: E402
from app.reconcile import canonical_activities, parse_utc  # noqa: E402

ZONE = ZoneInfo("Asia/Hong_Kong")
RHR_TYPE = f"{l2.HK}RestingHeartRate"
POWER_EDGES_PCT = (55, 75, 90, 105, 120, 150)
ONE = timedelta(days=1)


def dates(start, end):
    return [start + i * ONE for i in range((end - start).days + 1)]


def snapshot(path):
    path = path.resolve(strict=True)
    live = Path.home() / "Library/Application Support/PersonalHealthHub/hub/state/health-hub.sqlite3"
    if live.is_file() and path.samefile(live):
        raise ValueError("use a private SQLite backup, not the live database")
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only = ON")
    return connection


def table_exists(con, table):
    return con.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'", (table,)).fetchone() is not None


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def stat(values, func=fmean):
    values = [v for v in values if v is not None]
    return func(values) if values else None


def load_rows(con, first, end):
    return {date.fromisoformat(r[0]): dict(zip(("sessions", "sessions_with_load", "trimp", "ctl", "atl", "tsb",
                                               "version", "computed_at"), r[1:]))
            for r in con.execute("SELECT date_local,sessions,sessions_with_load,trimp,ctl,atl,tsb,algorithm_version,computed_at"
                                 " FROM derived_daily_load WHERE date_local BETWEEN ? AND ?", (first.isoformat(), end.isoformat()))}


def health_rows(con, first, end):
    columns = (*scores.HEALTH_COLUMNS, "sleeping_hr", "algorithm_version", "computed_at")
    return {date.fromisoformat(r[0]): dict(zip(columns, r)) for r in con.execute(
        f"SELECT {','.join(columns)} FROM derived_daily_health WHERE date_local BETWEEN ? AND ?",
        (first.isoformat(), end.isoformat()))}


def sources(row):
    return json.loads(row.get("sources_json") or "{}")


def body_source(body):
    return (body.get("source") or {}).get("bundle") or "unknown"


def source_label(source):
    if source.startswith("healthkit:"):
        source = source[len("healthkit:"):]
    return ("Apple Health" if l2.source_rank(source) == 0 else
            "Garmin Connect" if source == "com.garmin.connect.mobile" else "other")


def trace_resting(con, first, end, zones):
    by_day = defaultdict(lambda: defaultdict(list))
    for _, body in l2.healthkit_current_bodies(con, [RHR_TYPE]):
        start, stop, value = body.get("start"), body.get("end"), body.get("value")
        if not finite(start) or not finite(value):
            continue
        tz = body.get("timezone") or (body.get("metadata") or {}).get("HKTimeZone")
        day = zones.local(start, tz).date()  # mirror daily-health-v4 bucket for provenance
        if first <= day <= end:
            by_day[day][body_source(body)].append((start, stop if finite(stop) else start, value))
    return by_day


def hrv_windows(day, rows):
    """Arithmetic milliseconds, one exact Apple source, disjoint windows; no forward fill."""
    recent_days = [day - i * ONE for i in range(7)]
    baseline_days = [day - i * ONE for i in range(7, 35)]

    def sample(d):
        row = rows.get(d, {})
        value = scores._apple_sdnn(row)
        return (sources(row)["hrv_sdnn_ms"], value) if value is not None else (None, None)

    latest_source = next((s for d in recent_days if (s := sample(d)[0]) is not None), None)
    recent, base = ([v for d in span for s, v in [sample(d)] if v is not None and s == latest_source]
                    for span in (recent_days, baseline_days))
    base_sd = stdev(base) if len(base) >= 14 else None
    return (stat(recent) if len(recent) >= 4 else None, len(recent),
            stat(base) if base_sd is not None else None, len(base), .5 * base_sd if base_sd is not None else None)


def session_intensity(duration, grids, ftp, hr_max):
    """Assign one method per session; keep separate denominators and unclassified time."""
    if grids.get("power") and finite(ftp) and ftp > 0:
        method, counts = "power", [0] * (len(POWER_EDGES_PCT) + 1)
        for power in grids["power"].values():
            counts[sum(100 * power >= ftp * edge for edge in POWER_EDGES_PCT)] += 1
    elif (result := hr_zones(grids.get("hr", {}), hr_max)) is not None:
        method, counts = "hr", result["zone_s"]
    else:
        return None, [], duration
    covered = sum(counts)
    # Recorder clock spans can exceed timer duration; cap total without moving seconds between bins.
    scale = min(1, duration / covered)
    return method, [value * scale for value in counts], max(0, duration - covered)


def rollup_sessions(con, first, end, hr_max, canonical, extras, loads):
    con.row_factory = None
    stream_rows = dict(con.execute("SELECT activity_id, stream_activity_id FROM derived_session_features"
                                   " WHERE date_local BETWEEN ? AND ?", (first.isoformat(), end.isoformat())))
    stream_meta = l2.stream_index(con)
    settings = list(con.execute("SELECT setting_name,value_json,effective_from,effective_to FROM athlete_settings_history"
                                " WHERE setting_name IN ('ftp_w','intervals_ftp_w','intervals_indoor_ftp_w')"
                                " ORDER BY effective_from DESC,id DESC"))

    def ftp_on(session):
        d, activity = session["date_local"], (session.get("activity_type") or "").lower()
        if l2.sport_of(activity) != "ride":
            return None
        names = ["ftp_w", "intervals_ftp_w"]
        if activity in ("virtualride", "indoor_cycling"):
            names.insert(0, "intervals_indoor_ftp_w")
        for name in names:
            for n, value, start, stop in settings:
                if n == name and start <= d and (stop is None or d < stop):
                    try:
                        value = float(json.loads(value))
                    except (TypeError, ValueError):
                        break
                    return value if math.isfinite(value) and value > 0 else None
        return None

    by_day = defaultdict(list)
    rides = set()
    for session in [*canonical, *extras]:
        if not session.get("date_local"):
            continue
        day = date.fromisoformat(session["date_local"])
        duration = session.get("duration_s")
        if not finite(duration) or duration <= 0:
            continue
        if l2.sport_of(session.get("activity_type")) == "ride" or session.get("activity_type") == "hk_13":
            rides.add(day)
        if not first <= day <= end:
            continue
        meta = stream_meta.get(stream_rows.get(session.get("activity_id")), [])
        axis = l2.choose_axis(meta)
        grids = {}
        if axis:
            picked = {role: sid for role, sid in axis[1].items() if role != "speed"}
            try:
                grids = l2.load_grids(con, picked)
            except (ValueError, TypeError, KeyError):
                grids = {}
        by_day[day].append((duration, *session_intensity(duration, grids, ftp_on(session), hr_max)))

    weekly = []
    for day in dates(first, end):
        monday = day - day.weekday() * ONE
        if not weekly or weekly[-1]["monday"] != monday:
            weekly.append(dict(monday=monday, start=day, end=day, sessions=0, sessions_with_load=0, timed=0, seconds=0,
                               trimp=0.0, load_days=0, power=[0.0]*7, hr=[0.0]*6, unclassified=0.0,
                               method=Counter(), tsbs=[]))
        w = weekly[-1]
        w["end"] = day
        for duration, method, bins, unknown in by_day[day]:
            w["timed"] += 1
            w["seconds"] += duration
            w["unclassified"] += unknown
            w["method"][method or "unclassified"] += 1
            if method:
                w[method] = [a + b for a, b in zip(w[method], bins)]
        row = loads.get(day)
        if row is not None:
            for name in ("sessions", "sessions_with_load", "trimp"):
                w[name] += row[name]
            w["load_days"] += 1
            w["tsbs"].append(row["tsb"])
    for w in weekly:
        before = loads.get(w["start"] - ONE, {}).get("ctl")
        after = loads.get(w["end"], {}).get("ctl")
        w["delta"] = after - before if before is not None and after is not None else None
        w["complete"] = w["start"] == w["monday"] and w["end"] == w["monday"] + 6 * ONE
    return weekly, rides


def workout_spans(con, canonical):
    """Clock intervals, not raw tracks. All HK workouts also improve wall-time coverage."""
    spans = []
    for s in canonical:
        start, duration = parse_utc(s.get("start_time_utc")), s.get("duration_s")
        if start is not None and finite(duration) and duration > 0:
            a = start.timestamp()
            spans.append((a, a + duration, l2.sport_of(s.get("activity_type")) == "ride"))
    for _, body in l2.healthkit_current_bodies(con, [WORKOUT_TYPE]):
        a, b = body.get("start"), body.get("end")
        if finite(a) and finite(b) and b > a:
            spans.append((a, b, str((body.get("attributes") or {}).get("activityType")) == "13"))
    return spans


def trace_probe_days(con, suspects, raw_rhr, rows, spans):
    targets = {}
    for d in suspects:
        recorded = sources(rows.get(d, {})).get("resting_hr", "")
        bundle = recorded.removeprefix("healthkit:")
        lower = datetime.combine(d, time.min, ZONE).timestamp()
        upper = datetime.combine(d + ONE, time.min, ZONE).timestamp()
        windows = [(max(a, lower), min(b, upper)) for a, b, _ in spans if a < upper and b > lower]
        ride_windows = [(max(a, lower), min(b, upper)) for a, b, ride in spans if ride and a < upper and b > lower]
        targets[d] = dict(bundle=bundle, recorded=recorded, windows=l2._merged(windows), rides=l2._merged(ride_windows),
                          raw=raw_rhr.get(d, {}), day_hr=[], inside=[], outside=[])
    if not targets:
        return targets
    for _, body in l2.healthkit_current_bodies(con, [l2.HK_HR]):
        stamp, value = body.get("start"), body.get("value")
        if not finite(stamp) or not finite(value) or not 25 <= value <= 230:
            continue
        day = datetime.fromtimestamp(stamp, ZONE).date()
        t = targets.get(day)
        if t is None or body_source(body) != t["bundle"]:
            continue
        t["day_hr"].append(value)
        t["inside" if any(a <= stamp < b for a, b in t["windows"]) else "outside"].append(value)
    return targets


def rhr_sensitive(rows, suspects, rides):
    """Remove flagged RHR independently of scores; bounded proxy sensitivity, not a correction."""
    omitted = {d: dict(r) for d, r in rows.items()}
    proxy = {d: dict(r) for d, r in rows.items()}
    alternatives = {}
    for d in suspects:
        if d not in rows or rows[d].get("resting_hr") is None:
            continue
        source = sources(rows[d]).get("resting_hr")
        reference = [rows[j]["resting_hr"] for j in dates(d - 28 * ONE, d - ONE) if j in rows and j not in rides
                     and j not in suspects and source and sources(rows[j]).get("resting_hr") == source
                     and rows[j].get("resting_hr") is not None]
        replacement = median(reference) if len(reference) >= 14 else None
        alternatives[d] = replacement, len(reference)
        omitted[d]["resting_hr"] = None
        proxy[d]["resting_hr"] = replacement
    return omitted, proxy, alternatives


def streaks(days, loads, threshold):
    runs = []
    for d in days:
        tsb = loads.get(d, {}).get("tsb")
        if tsb is None or tsb <= threshold:
            continue
        if not runs or runs[-1][-1] + ONE != d:
            runs.append([])
        runs[-1].append(d)
    return runs


def number(value, digits=2):
    return '—' if value is None else f'{value:.{digits}f}'


def row(*values):
    return '| ' + ' | '.join(str(v) for v in values) + ' |'


def header(*values):
    return [row(*values), row(*(['---'] * len(values)))]


def span_value(days, loads):
    values = [loads[d]["tsb"] for d in days]
    return f"{days[0]} 至 {days[-1]}：{len(days)} 天，{min(values):+.2f} 至 {max(values):+.2f}"


def verify_rebuild(end, days, input_rows, expected):
    """Cross-check audit values against the v2 batch writer, on memory-only tables."""
    names = ','.join(scores.HEALTH_COLUMNS)
    marks = ','.join('?' for _ in scores.HEALTH_COLUMNS)
    with closing(sqlite3.connect(':memory:')) as isolated:
        isolated.execute(f'CREATE TABLE derived_daily_health({names})')
        isolated.executemany(f'INSERT INTO derived_daily_health VALUES ({marks})',
                             (tuple(r[k] for k in scores.HEALTH_COLUMNS) for r in input_rows.values()))
        scores.build_scores(isolated, end, 'audit', days=days)
        got = {(date.fromisoformat(d), name): value for d, name, value in isolated.execute(
            f"SELECT date_local,score,value FROM {scores.SCORES_V2_TABLE} WHERE score IN ('recovery','sleep')")}
        if got != expected:
            raise ValueError('audit score mismatch against isolated v2 batch rebuild')
        return len(got)


def render(con, end, suspects, revision):
    first = end - 89 * ONE
    days = dates(first, end)
    rows = health_rows(con, first - 91 * ONE, end)
    loads = load_rows(con, first - ONE, end)
    job = con.execute("SELECT computed_at,params_json FROM derived_runs WHERE job='hubanalytics'"
                      " ORDER BY computed_at DESC LIMIT 1").fetchone()
    hr_max = json.loads(job[1]).get("load", {}).get("hr_max") if job else None
    canonical = canonical_activities(con)
    con.row_factory = None
    extras = healthkit_extra_sessions(con, [s for s in canonical if s.get("date_local") and s["date_local"] <= end.isoformat()
                                            and 'no_duration' not in s['flags']], end)
    weekly, ride_days = rollup_sessions(con, first, end, hr_max, canonical, extras, loads)
    spans = workout_spans(con, canonical)
    # Count HK-only and cross-midnight rides when forming no-ride controls.
    for a, b, ride in spans:
        if ride:
            ride_days.update(dates(datetime.fromtimestamp(a, ZONE).date(), datetime.fromtimestamp(b - 0.001, ZONE).date()))
    raw = trace_resting(con, first, end, l2._Zones('Asia/Singapore'))  # mirrors v4 fallback; UTC+8 in this window
    trace = trace_probe_days(con, suspects, raw, rows, spans)
    omitted, proxy, alternatives = rhr_sensitive(rows, suspects, ride_days)
    health_meta = sorted({(r['algorithm_version'], r['computed_at']) for d, r in rows.items() if d in days})
    load_meta = sorted({(r['version'], r['computed_at']) for d, r in loads.items() if d in days})
    checkins = table_exists(con, 'subjective_checkin')
    out = ['# P0｜90 天训练与恢复审计：可复算证据', '',
           f'- 审计代码 `{revision}`；香港日 {first} 至 {end}（含，共 {len(days)} 日）。截止日如尚未过午夜，训练量/日间指标未完结。',
           '- 输出只包含日/周合计及对照统计。不读取配置或调用模型；所有评分和假设对照均未校准（`custom_unvalidated`）。',
           '- `derived_daily_health`：' + '；'.join(f'{a} @ {ts}' for a, ts in health_meta),
           '- `derived_daily_load`：' + '；'.join(f'{a} @ {ts}' for a, ts in load_meta),
           f"- 快照中的 `subjective_checkin` 表：{'存在（未用此表推断保护状态）' if checkins else '不存在，不能核实打卡保护状态'}。",
           '- TSB = 前一日末 CTL−ATL；CTL/ATL 本行是当天负荷并入之后。使用中枢心率 TRIMP，不能等同功率 TSS 或厂商 CTL。',
           '- 分数由候选 `daily-scores-v2` 代码对存量每日健康输入重算（不落库），不是正式线上分数。']
    out.extend(['', '## 负荷、体量与强度', '',
                '周起于周一，边界不足一周标星。ΔCTL 从窗口首日的前一日末到末日末；训练次数/有负荷次数来自 daily load，计时体量为当前 canonical + 去重的 HealthKit 补充训练，有时与快照派生次数不同。',
                '每训练只用一种方法：有可用功率和训练当日有效骑行 FTP（不回填早于生效日）用功率；否则用带 HRmax 的心率流。仅有均值不推造区间。区间分钟按对齐秒网格（产品规则补 ≤10 秒断点），总秒数最多计到该次训练时长；余量单列。',
                f'功率七档边界：55/75/90/105/120/150% FTP；心率六档边界：50/60/70/80/90% HRmax（本快照 HRmax={number(hr_max, 0)} bpm）；刚好等于边界归入高档。两栏分别展示，不跨基准合并。', '',
                *header('香港日期', '训练/有负荷', '计时次数/小时', 'TRIMP', 'ΔCTL', 'TSB 最小/最大', '功率档分钟', '心率档分钟', '未分区分钟')])
    totals = Counter()
    for w in weekly:
        totals.update(w['method'])
        fmt_bins = lambda b: '/'.join(number(x / 60, 1) for x in w[b])
        out.append(row(f"{w['start']} ～ {w['end']}" + ('' if w['complete'] else '*'),
                       f"{w['sessions']}/{w['sessions_with_load']}", f"{w['timed']}/{number(w['seconds']/3600)}",
                       number(w['trimp'], 1) if w['load_days'] else '—', number(w['delta']),
                       f"{number(stat(w['tsbs'], min))}/{number(stat(w['tsbs'], max))}", fmt_bins('power'), fmt_bins('hr'),
                       number(w['unclassified']/60, 1)))
    whole = [w for w in weekly if w['complete'] and w['load_days'] == 7 and w['delta'] is not None]
    plausible = [w for w in whole if 5 <= w['delta'] <= 7]
    controlled = [w for w in plausible if sum(-25 <= x <= -10 for x in w['tsbs']) >= 4]
    out.extend(['', f"合计：负荷天 {sum(w['load_days'] for w in weekly)}/{len(days)}；训练 {sum(w['sessions'] for w in weekly)} 次（有负荷 {sum(w['sessions_with_load'] for w in weekly)} 次）；计时 {sum(w['timed'] for w in weekly)} 次、{sum(w['seconds'] for w in weekly)/3600:.2f} h；按功率 / 心率 / 无区间 {totals['power']} / {totals['hr']} / {totals['unclassified']} 次。",
                '累计区间分钟（按档）：功率 ' + '/'.join(number(sum(w['power'][i] for w in weekly)/60, 1) for i in range(7))
                + '；心率 ' + '/'.join(number(sum(w['hr'][i] for w in weekly)/60, 1) for i in range(6))
                + f"；未分区 {sum(w['unclassified'] for w in weekly)/60:.1f} 分钟。",
                f"完整且负荷覆盖 7/7 的周 {len(whole)}；ΔCTL +5～+7 周 {len(plausible)}；其中至少 4/7 天 TSB 在 [−25,−10] 的周 {len(controlled)}（描述性，不是最佳性检验）。"])
    review_days = days[-19:]
    for threshold in (0, 10):
        runs = streaks(review_days, loads, threshold)
        out.append(f"- 最近 {len(review_days)} 天 TSB 严格 >+{threshold} 的连续段：" + ('；'.join(span_value(run, loads) for run in runs) or '无'))
        if threshold == 10:
            recent = [r for r in runs if r[-1] == end]
            out.append(f"- 截止日连续 >+10：{len(recent[0]) if recent else 0} 天。")
    out.extend(['', '## 静息心率归因', '',
                '按最新完整、非删除的 `RestingHeartRate` 快照复核来源并比对同一 Apple bundle 的普通 `HeartRate`。运动段取 canonical 起始+时长及 HealthKit workout 起止的并集。普通 HR 为样本均值，不是时间加权；不在运动段也不等于真正静息。记录跨度非测量时刻，不据此推断 Apple 的内部采样。', '',
                *header('日期', '派生 RHR/来源', '同源 RHR 样本数/均值/平均跨度(h)', 'Garmin n/均值', '骑行并集(h)', '普通 HR 全日 n/均值', '运动内 n/均值', '运动外 n/均值', '睡眠 HR')])
    for d, t in sorted(trace.items()):
        r = rows.get(d, {})
        own = t['raw'].get(t['bundle'], [])
        garmin = t['raw'].get('com.garmin.connect.mobile', [])
        summary = lambda vals: f"{len(vals)}/{number(stat(vals), 1)}"
        out.append(row(d, f"{number(r.get('resting_hr'), 1)}/{source_label(t['recorded']) if t['recorded'] else '—'}",
                       summary([v for _, _, v in own]) + '/' + number(stat([(b-a)/3600 for a,b,_ in own])),
                       summary([v for _, _, v in garmin]), number(sum(b-a for a,b in t['rides'])/3600),
                       *(summary(t[k]) for k in ('day_hr', 'inside', 'outside')), number(r.get('sleeping_hr'), 1)))
    matched = missing = 0
    for d in days:
        r = rows.get(d, {})
        opts = [(fmean(v for _, _, v in vals), s, len(vals)) for s, vals in raw.get(d, {}).items()
                if s not in l2.EXCLUDED_SOURCES.get('resting_hr', ())]
        expected = max(opts, key=lambda x: (-l2.source_rank(x[1]), x[2], x[1])) if opts else None
        if expected and not l2.PLAUSIBLE['resting_hr'][0] <= expected[0] <= l2.PLAUSIBLE['resting_hr'][1]:
            expected = None
        stored = r.get('resting_hr')
        if stored is None and expected is None:
            missing += 1
        elif expected and stored is not None and math.isclose(stored, expected[0], abs_tol=1e-9) \
                and sources(r).get('resting_hr') == 'healthkit:' + expected[1]:
            matched += 1
    out.extend(['', f'v4 规则独立回放：来源及值一致 {matched} 日，双方无值 {missing} 日，其他（不一致）{len(days)-matched-missing} 日。', '',
                *header('分组（有 RHR）', 'n / 总日数', '最小/中位/最大 (bpm)', '25%/75% (bpm)')])
    for label, group in [('骑行日', [d for d in days if d in ride_days]), ('无记录骑行日', [d for d in days if d not in ride_days])]:
        vals = [rows[d]['resting_hr'] for d in group if d in rows and rows[d].get('resting_hr') is not None]
        q = quantiles(vals, n=4, method='inclusive')[::2] if len(vals) > 1 else [None, None]
        out.append(row(label, f'{len(vals)}/{len(group)}', '/'.join(number(stat(vals, f), 1) for f in (min, median, max)),
                       '/'.join(number(x, 1) for x in q)))
    out.extend(['', '## 逐日汇总与恢复分敏感性', '',
                'HRV：按最近 7 日内最新可用 Apple HRV 的同一 bundle，7 日算术均值（≥4 天）；之前独立 28 天均值和 SWC=0.5×样本 SD（≥14 天）。不混合设备，不填缺。仅描述，与恢复分内部的 ln HRV 方法不同。箭头以均值与基线−SWC 比较。',
                '恢复分对照只在内存批量替换指定可疑日 RHR（其余变量固定；后续 28 日基线联动）：①置空，沿用恢复 v2 现有的前日回退及缺失逻辑；②以前 28 日同源、非骑行、非可疑日的中位数替代（≥14 日）。代理值不是对真实 RHR 的估计；Δ=反事实−原值，缺失不算 0。', '',
                *header('日期', 'CTL/ATL/TSB', '睡眠 h/分', 'HRV7 (n)', '基线 (n)/SWC', 'RHR 原→代理 (n)',
                        '恢复原', 'RHR置空恢复 (Δ)', '代理恢复 (Δ)')])
    coverage = Counter()
    expected_scores = [{}, {}, {}]
    for d in days:
        load = loads.get(d, {})
        r = rows.get(d, {})
        tsb_history = [rows[j]['tsb'] for j in dates(d-91*ONE, d-2*ONE) if j in rows and rows[j].get('tsb') is not None]
        o, n, p = (scores.recovery(d, data, tsb_history, v2=True)['value'] if d in rows else None
                   for data in (rows, omitted, proxy))
        sh = r.get('sleep_s')
        sleep = scores.sleep(d, rows)['value']
        if d in rows:
            for expected, recovery in zip(expected_scores, (o, n, p)):
                expected[d, 'recovery'] = recovery
                expected[d, 'sleep'] = sleep
        avg, nr, base, nb, swc = hrv_windows(d, rows)
        below = avg is not None and swc is not None and avg < base - swc
        fmt_diff = lambda v: f"{number(v, 0)} ({v-o:+d})" if v is not None and o is not None else number(v, 0)
        value = number(r.get('resting_hr'), 1)
        if d in alternatives:
            v, count = alternatives[d]
            value += f' → {number(v, 1)} ({count})'
        coverage.update(k for k, available in [('健康行', bool(r)), ('恢复分', o is not None), ('睡眠分', sleep is not None),
                        ('睡眠时长', sh is not None), ('HRV7', avg is not None), ('HRV7与SWC', avg is not None and swc is not None),
                        ('HRV7低于SWC', below), ('RHR', r.get('resting_hr') is not None), ('置空改变恢复', n != o),
                        ('代理改变恢复', p != o)] if available)
        out.append(row(d, '/'.join(number(load.get(k)) for k in ('ctl', 'atl', 'tsb')),
                       f"{number(sh/3600 if sh is not None else None)}/{number(sleep, 0)}", f'{number(avg)} ({nr})' + (' ↓' if below else ''),
                       f'{number(base)} ({nb})/{number(swc)}', value, number(o, 0), fmt_diff(n), fmt_diff(p)))
    out.extend(['', '覆盖/影响（日）：' + '；'.join(f'{k} {coverage[k]}' for k in
                ('健康行', '恢复分', '睡眠分', '睡眠时长', 'HRV7', 'HRV7与SWC', 'HRV7低于SWC', 'RHR', '置空改变恢复', '代理改变恢复')) + '。'])
    verified = [verify_rebuild(end, len(days), data, expected) for data, expected in zip((rows, omitted, proxy), expected_scores)]
    out.append(f"与候选 v2 的独立内存批处理写入结果逐项一致（恢复＋睡眠）：原始 / 置空 / 代理分别 {verified[0]} / {verified[1]} / {verified[2]} 项。")
    return '\n'.join(out) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot', type=Path)
    parser.add_argument('--end', type=date.fromisoformat, required=True, help='inclusive Hong Kong calendar date')
    parser.add_argument('--suspect', type=date.fromisoformat, action='append', default=[])
    parser.add_argument('--revision', default='not supplied', help='Git revision of this audit checkout')
    args = parser.parse_args()
    suspect = set(args.suspect)
    if any(d < args.end - 89 * ONE or d > args.end for d in suspect):
        parser.error('--suspect must be inside the 90-day window')
    with closing(snapshot(args.snapshot)) as con:
        print(render(con, args.end, suspect, args.revision), end='')


if __name__ == '__main__':
    main()
