"""Candidates in the real app: off by default, confirmations only by a signed-in user, legacy CTL untouched."""
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.hubanalytics import l2, training_plan, weekly_review
from app.hubanalytics.durability import rebuild_durability
from app.hubanalytics.weekly_load import p3_week_targets
from test_extras_integration import AUTH, USER, hub, refresh_extras

ROUTES = ("durability", "body-mass", "multisport", "consistency", "heart-zones/candidate", "running-threshold")


def candidates(db, day):
    with db:
        l2.ensure_tables(db)
        l2.build_candidate_daily(db, day, "now")
        rebuild_durability(db, [], day)


def test_off_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("PERSONAL_HEALTH_HUB_ENABLE_ANALYTICS_CANDIDATES", raising=False)
    app, db, day = hub(tmp_path)
    with TestClient(app) as client:
        for route in ROUTES:
            assert client.get("/api/analytics/" + route, headers=AUTH).status_code == 404
        assert client.get("/api/analytics/load-status", headers=AUTH).json()["state"] == "off"
    app.state.database.close()


def test_enabled_reads_confirmations_and_legacy_load(tmp_path, monkeypatch):
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_ENABLE_ANALYTICS_CANDIDATES", "1")
    app, db, day = hub(tmp_path)
    candidates(db, day)
    refresh_extras.refresh(db, day)
    legacy = db.execute("SELECT date_local, ctl FROM derived_daily_load ORDER BY date_local").fetchall()
    with TestClient(app) as client:
        for route in (*ROUTES, "load-status", "banister", "heart-zones/confirmed"):
            assert client.get("/api/analytics/" + route).status_code == 401, route
            assert client.get("/api/analytics/" + route, headers=AUTH).status_code == 200, route
        status = client.get("/api/analytics/load-status", headers=AUTH).json()
        assert status["state"] == "needs_ftp" and "确认 FTP 后启用功率负荷" in status["text"]
        assert client.get("/api/analytics/banister", headers=AUTH).json()["status"] == "insufficient_load"
        writes = (("/api/power/ftp-set", {"watts": 250}), ("/api/power/ftp-confirm", {"watts": 250}),
                  ("/api/analytics/heart-zones/confirm", {}), ("/api/training-plan/push", {"date": day.isoformat(), "content_hash": "0" * 16}),
                  ("/api/training-plan/withdraw", {"date": day.isoformat()}))
        for path, body in writes:
            assert client.post(path, json=body).status_code == 401, path
            assert client.post(path, headers=AUTH, json=body).status_code == 403, path
            assert client.post(path, headers={**AUTH, "Cf-Access-Jwt-Assertion": "forged"}, json=body).status_code == 403
        assert db.execute("SELECT count(*) FROM athlete_settings_history WHERE source_system='phh_user' AND setting_name='ftp_w'").fetchone()[0] == 0
        old = (day - timedelta(days=2000)).isoformat()
        assert client.post("/api/power/ftp-set", headers=USER, json={"watts": 250, "effective_from": old}).status_code == 422
        done = client.post("/api/power/ftp-set", headers=USER, json={"watts": 250})
        assert done.status_code == 200 and done.json()["ftp"] == {"watts": 250, "source": "hub_ftp_w"}
        assert client.get("/api/analytics/load-status", headers=AUTH).json()["state"] == "collecting"
    assert db.execute("SELECT date_local, ctl FROM derived_daily_load ORDER BY date_local").fetchall() == legacy
    app.state.database.close()


def test_plan_history_feeds_consistency_and_the_weekly_review(tmp_path):
    app, db, day = hub(tmp_path)
    monday = day - timedelta(days=day.weekday())
    earlier = monday - timedelta(weeks=1)

    def snapshot(connection, today):
        return ({}, {}, {"status": "planned", "decision": "train", "plan": "p", "target_ctl_growth": {"min": 5, "max": 7},
                         "brake_reasons": []})

    with db:
        db.execute("UPDATE derived_daily_load SET sessions=1, sessions_with_load=1")
    training_plan.save_drafts(db, earlier, snapshot)
    training_plan.save_drafts(db, monday, snapshot)
    issued = [r[0] for r in db.execute("SELECT issued FROM training_plan_history ORDER BY issued")]
    assert issued == [earlier.isoformat(), monday.isoformat()]        # a newer plan does not erase an older one
    with db:
        for week in (earlier, monday):
            db.execute("UPDATE training_plan_history SET summary_json=? WHERE issued=?",
                       (json.dumps({"today": week.isoformat(), "weeks": [{"week_start": week.isoformat(), "target_trimp": 250}]}),
                        week.isoformat()))
    targets = p3_week_targets(db)
    assert targets == {earlier: 250, monday: 250}
    review = weekly_review.compose(db, earlier)
    assert review["consistency"] is not None and "规律性" in weekly_review.render(review)
    app.state.database.close()
