"""The windowed raw reader returns what the full reader returns for that window."""
from app.hubanalytics import l2
from test_energy import LO, HI, energy, make_db, raw


def test_same_result_as_the_full_reader_inside_the_window():
    con = make_db()
    raw(con, energy.HK_HR, "plain", start=LO + 10, value=60)
    raw(con, energy.HK_HR, "newer", start=LO + 20, value=60)
    raw(con, energy.HK_HR, "newer", snapshot="v2", start=LO + 20, value=61)
    raw(con, energy.HK_HR, "partial", start=LO + 30, value=60)
    raw(con, energy.HK_HR, "partial", snapshot="v2", expected=2, start=LO + 30, value=99)      # incomplete: v1 stands
    raw(con, energy.HK_HR, "whole", expected=2, start=LO + 40, value=70)
    raw(con, energy.HK_HR, "whole", part=1, expected=2)
    raw(con, energy.HK_HR, "gone", start=LO + 50, value=60)
    con.execute("INSERT INTO healthkit_raw_tombstones(type,uuid) VALUES (?,?)", (energy.HK_HR, "gone"))
    raw(con, energy.HK_HR, "outside", start=HI + 10, value=60)
    raw(con, energy.HK_HR, "before", start=LO - 10, value=60)
    types = [energy.HK_HR]
    key = lambda rows: sorted((t, b["start"], b["value"]) for t, b in rows)
    full = [(t, b) for t, b in l2.healthkit_current_bodies(con, types) if LO <= b["start"] < HI]
    got = l2.healthkit_window_bodies(con, types, LO, HI)
    assert key(got) == key(full) == key(full) and [v for _, _, v in key(got)] == [60, 61, 60, 70]
    assert l2.healthkit_window_bodies(con, types, LO, HI) == got
