"""Daily scores v0: golden values on synthetic data (2026-11-23)."""
import json
import math
import sqlite3
from datetime import date, timedelta

import pytest

from app.hubanalytics import scores as S

DAY = date(2026, 11, 23)


def history(n=28, hrv=60.0, rhr=55.0, sleep_h=7.5, resp=15.0, wobble=True):
    rows = {}
    for i in range(1, n + 1):
        d = DAY - timedelta(days=i)
        w = (i % 3 - 1) if wobble else 0          # -1, 0, +1 pattern: median = centre, MAD = 1 step
        rows[d] = {"hrv_sdnn_ms": hrv * math.exp(0.1 * w), "resting_hr": rhr + 2 * w, "sleep_s": sleep_h * 3600,
                   "respiration_rpm": resp + 0.5 * w, "sleep_deep_s": 3600.0, "sleep_rem_s": 5400.0,
                   "trimp": 100.0 if i % 2 else 0.0, "tsb": float(w * 5)}
    return rows


def test_robust_z_and_sub_score():
    assert S.robust_z(10, [1] * 13, 0.1) is None
    z, med = S.robust_z(12.0, [8, 9, 10, 11, 12] * 3, 0.1)
    assert med == 10 and z == pytest.approx(2 / (1 * 1.4826), abs=1e-3)
    assert S.z_to_sub(0) == 50 and S.z_to_sub(3) == 100 and S.z_to_sub(-9) == 0


def test_recovery_on_baseline_day_is_about_50_and_moves_with_signals():
    rows = history()
    rows[DAY] = {"hrv_sdnn_ms": 60.0, "resting_hr": 55.0, "sleep_s": 7.5 * 3600, "respiration_rpm": 15.0}
    r = S.recovery(DAY, rows, [])
    names = {c["name"] for c in r["components"]}
    assert names == {"hrv", "resting_hr", "sleep", "respiration"}
    assert r["missing"] == ["wrist_temperature", "tsb"]
    # hrv/rhr/resp at baseline -> 50 each; sleep 100 % of need -> 100; weights renormalised over .87
    expected = (0.35 * 50 + 0.20 * 50 + 0.07 * 50 + 0.25 * 100) / 0.87
    assert r["value"] == round(expected) and r["coverage"] == 0.87
    assert sum(c["weight"] for c in r["components"]) == pytest.approx(1.0, abs=0.01)
    good = dict(rows[DAY], hrv_sdnn_ms=80.0, resting_hr=50.0)
    bad = dict(rows[DAY], hrv_sdnn_ms=45.0, resting_hr=62.0)
    assert S.recovery(DAY, {**rows, DAY: good}, [])["value"] > r["value"] > S.recovery(DAY, {**rows, DAY: bad}, [])["value"]


def test_recovery_needs_both_baselines():
    rows = history(n=10)
    rows[DAY] = {"hrv_sdnn_ms": 60.0, "resting_hr": 55.0}
    r = S.recovery(DAY, rows, [])
    assert r["value"] is None and r["reason"] == "baseline_insufficient"
    assert S.recovery(DAY, {DAY: {"resting_hr": 55.0}}, [])["reason"] == "no_hrv_or_resting_hr_today"
    # morning: today's HRV / resting HR not written yet -> yesterday's values, flagged
    r = S.recovery(DAY, {**history(), DAY: {"sleep_s": 7.5 * 3600}}, [])
    assert r["value"] is not None and r["reason"] == "inputs_from_previous_day"
    assert next(c for c in r["components"] if c["name"] == "hrv")["from_previous_day"] is True


def test_sleep_score_duration_and_stages():
    rows = history(sleep_h=8.0)
    rows[DAY] = {"sleep_s": 6 * 3600, "sleep_deep_s": 0.5 * 3600, "sleep_rem_s": 1.0 * 3600}
    r = S.sleep(DAY, rows)
    dur = next(c for c in r["components"] if c["name"] == "duration")
    stages = next(c for c in r["components"] if c["name"] == "stages")
    assert dur["sub_score"] == 75.0 and stages["sub_score"] == pytest.approx(62.5)
    assert r["value"] == round((0.45 * 75 + 0.05 * 62.5) / 0.5)
    assert set(r["missing"]) == {"efficiency", "regularity", "onset"}
    assert S.sleep_need_h(DAY, history(sleep_h=5.0)) == 7.0 and S.sleep_need_h(DAY, history(sleep_h=10.0)) == 9.0


def test_load_scale():
    k = S.load_k([100.0] * 20)
    assert 21 * (1 - math.exp(-k * 100)) == pytest.approx(17.0)
    assert S.load_k([100.0] * 5) is None
    r = S.load(DAY, {DAY: {"trimp": 0.0}}, k)
    assert r["value"] == 0.0
    assert S.load(DAY, {DAY: {"trimp": 1000.0}}, k)["value"] <= 21


def test_build_scores_writes_table():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE derived_daily_health(date_local TEXT PRIMARY KEY, trimp REAL, tsb REAL, resting_hr REAL,"
                " hrv_sdnn_ms REAL, sleep_s REAL, sleep_deep_s REAL, sleep_rem_s REAL, respiration_rpm REAL, sources_json TEXT)")
    rows = history(n=60)
    rows[DAY] = {"hrv_sdnn_ms": 60.0, "resting_hr": 55.0, "sleep_s": 7.5 * 3600, "trimp": 50.0, "tsb": 0.0}
    for d, r in rows.items():
        con.execute("INSERT INTO derived_daily_health VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (d.isoformat(), r.get("trimp"), r.get("tsb"), r.get("resting_hr"), r.get("hrv_sdnn_ms"),
                     r.get("sleep_s"), r.get("sleep_deep_s"), r.get("sleep_rem_s"), r.get("respiration_rpm"), json.dumps({"hrv_sdnn_ms": "healthkit:com.apple.health.watch"})))
    out = S.build_scores(con, DAY, "now", days=30)
    assert out["scored_days"]["recovery"] == 30
    value, comps, ver, ev = con.execute("SELECT value, components_json, algorithm_version, evidence_level FROM derived_scores_v2"
                                        " WHERE date_local=? AND score='recovery'", (DAY.isoformat(),)).fetchone()
    assert value is not None and ver == S.SCORES_ALGORITHM and ev == "custom_unvalidated"
    assert {c["name"] for c in json.loads(comps)} >= {"hrv", "resting_hr", "sleep", "tsb"}
    S.build_scores(con, DAY, "again", days=30)                      # idempotent
    assert con.execute("SELECT COUNT(*) FROM derived_scores_v2 WHERE score='recovery'").fetchone()[0] == 30


def test_scores_reach_api_and_ai_tool(tmp_path):
    """End to end on the L3 fixture hub: compute() writes derived_scores; API and tool read it."""
    from fastapi.testclient import TestClient
    from app.knowledge.tools import TOOLS, ToolContext
    from app.main import create_app
    from test_l3 import READ, TODAY, hub as hub_fixture  # noqa: F401
    gen = hub_fixture.__wrapped__(tmp_path) if hasattr(hub_fixture, "__wrapped__") else None
    if gen is None:
        pytest.skip("fixture not unwrappable")
    db, path, _ = next(gen)
    con = db.connection
    assert con.execute("SELECT COUNT(*) FROM derived_scores_v2 WHERE score=\x27load\x27").fetchone()[0] > 0
    out = TOOLS["get_scores"].fn(con, {"days": 7}, ToolContext(today=TODAY, run_id=0))
    assert out["evidence_level"] == "custom_unvalidated" and out["days"]
    app = create_app(path / "hub.sqlite3", read_token=READ)
    body = TestClient(app).get("/api/analytics/scores?days=400", headers={"Authorization": f"Bearer {READ}"}).json()
    assert body["items"] and "load" in body["items"][-1]
    app.state.database.close()
    next(gen, None)


def test_sleep_score_efficiency_regularity_onset():
    rows = history(sleep_h=8.0)
    for d in rows:
        rows[d]["sleep_onset_min"] = -60.0
    rows[DAY] = {"sleep_s": 8 * 3600, "sleep_efficiency": 0.85, "sleep_sri": 80.0, "sleep_onset_min": 0.0}
    r = S.sleep(DAY, rows)
    comps = {c["name"]: c for c in r["components"]}
    assert comps["efficiency"]["sub_score"] == pytest.approx(75.0)
    assert comps["regularity"]["sub_score"] == pytest.approx(80.0)
    assert comps["onset"]["baseline"] == -60.0 and comps["onset"]["sub_score"] == pytest.approx(50.0)
    assert set(r["missing"]) == {"stages"}
