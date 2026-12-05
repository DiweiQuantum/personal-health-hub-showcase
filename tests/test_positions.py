"""Garmin rides keep their positions, appear as routes, and older ones can be filled in and reverted. Synthetic."""
import json
import sqlite3

from app.cli import backfill_positions
from app.garmin_ingest import ingest, sha256_file
from app.hubanalytics.routes import track_payload
from test_garmin_ingest import add_fit, fake_decoder, setup  # noqa: F401  (fixture)

SEMI = 2**31 / 180


def positioned(path):
    decoded = fake_decoder(path)
    n = 120
    decoded["streams"] = {"timestamp": [f"2026-11-19T00:{i // 60:02d}:{i % 60:02d}+00:00" for i in range(n)],
                          "power": [150] * n, "heart_rate": [130] * n, "cadence": []}
    decoded["positions"] = {"position_lat": [None] + [int((22.50 + i * .00008) * SEMI) for i in range(1, n)],
                            "position_long": [None] + [int(114.05 * SEMI)] * (n - 1)}
    return decoded


def test_a_new_ride_gets_a_route(setup):  # noqa: F811
    db, root = setup
    add_fit(root, "ride", b"FIT-GPS", activity_id="7")
    result = ingest(db, root, decoder=positioned)
    assert result["imported"] == 1 and result["routes"] == 1
    con = sqlite3.connect(db)
    got = track_payload(con, 1, 200.0)
    assert got["reason"] is None and got["segments"] and abs(got["segments"][0][0][0] - 114.05) < .001
    con.close()


def test_backfill_is_dry_by_default_aligned_only_and_reversible(setup, tmp_path):  # noqa: F811
    db, root = setup
    add_fit(root, "ride", b"FIT-OLD", activity_id="8")

    def without(path):
        return {**positioned(path), "positions": None}
    ingest(db, root, decoder=without)
    raw = tmp_path / "rawfit"
    raw.mkdir()
    (raw / "copy.fit").write_bytes(b"FIT-OLD")
    dry = backfill_positions.run(db, raw, decoder=positioned)
    assert dry == {"without_positions": 1, "files": 1, "with_positions": 1, "unaligned": 0, "added": 0, "applied": 0}

    def short(path):
        d = positioned(path)
        d["positions"] = {k: v[:-1] for k, v in d["positions"].items()}
        return d
    assert backfill_positions.run(db, raw, apply=True, decoder=short)["unaligned"] == 1
    done = backfill_positions.run(db, raw, apply=True, decoder=positioned)
    assert done["added"] == 2 and done["routes"] == 1
    assert backfill_positions.run(db, raw, apply=True, decoder=positioned)["without_positions"] == 0
    assert backfill_positions.revert(db) == {"removed": 2, "routes": 0}
    con = sqlite3.connect(db)
    assert con.execute("SELECT count(*) FROM activity_streams WHERE stream_name LIKE 'position%'").fetchone()[0] == 0
    assert con.execute("SELECT count(*) FROM activity_streams").fetchone()[0] >= 3
    con.close()
