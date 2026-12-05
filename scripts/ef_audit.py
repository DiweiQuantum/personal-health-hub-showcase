#!/usr/bin/env python3
"""Independent, read-only rolling EF audit over derived session features."""
from __future__ import annotations
import argparse, csv, json, math, os, sqlite3
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

DEFAULT_DB = os.path.expanduser("~/Library/Application Support/PersonalHealthHub/hub/state/health-hub.sqlite3")

def finite_positive(x):
    try:
        v = float(x)
        return math.isfinite(v) and v > 0
    except (TypeError, ValueError):
        return False

def parse_end(value):
    return date.fromisoformat(value) if value else date.today()

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=os.environ.get("PERSONAL_HEALTH_HUB_DB", DEFAULT_DB))
    ap.add_argument("--end", dest="end", help="inclusive local date YYYY-MM-DD (default: today)")
    ap.add_argument("--days", type=int, default=365, help="number of daily endpoints (default: 365)")
    ap.add_argument("--out", default=os.path.expanduser("~/.local/state/dispatch/ef-audit"))
    args = ap.parse_args()
    if args.days < 1: ap.error("--days must be positive")
    end = parse_end(args.end); first = end - timedelta(days=args.days - 1); prefetch = first - timedelta(days=27)
    uri = Path(args.db).expanduser().resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    con.execute("BEGIN")
    try:
        # Read the global L2 session parameter; no production helper is imported.
        run = con.execute("SELECT params_json FROM derived_runs WHERE job='l2' ORDER BY id DESC LIMIT 1").fetchone()
        if not run: raise RuntimeError("no L2 derived run with session parameters")
        params = json.loads(run[0]); hr_max = params.get("session", {}).get("hr_max")
        if not finite_positive(hr_max): raise RuntimeError("global session.hr_max is missing or invalid")
        rows = con.execute("""
          SELECT date_local, sport, activity_type, stream_source, duration_s, avg_hr_stream,
                 hr_s, power_s, avg_power_w, np_w, efficiency_factor, ef_basis, decoupling_pct
          FROM derived_session_features
          WHERE lower(sport)='ride' AND date_local BETWEEN ? AND ?
        """, (prefetch.isoformat(), end.isoformat())).fetchall()
    finally:
        con.rollback(); con.close()

    groups = {}; allrows = []
    for r in rows:
        at = (r["activity_type"] or "").strip().lower(); ss = (r["stream_source"] or "").strip().lower()
        if not at or not ss: continue
        g = at + "|" + ss; groups[g] = True
        d = date.fromisoformat(str(r["date_local"])[:10]); allrows.append((d, g, r))
    counts = Counter(); accepted = []
    for d,g,r in allrows:
        in_report = d >= first
        def reject(reason):
            if in_report: counts[reason] += 1
        if r["ef_basis"] != "np_per_hr": reject("ef_basis"); continue
        if not finite_positive(r["duration_s"]) or float(r["duration_s"]) < 1200: reject("duration"); continue
        if not finite_positive(r["avg_hr_stream"]): reject("avg_hr_stream"); continue
        hrfrac = float(r["avg_hr_stream"])/float(hr_max)
        if not (.6 <= hrfrac <= .85): reject("avg_hr_fraction"); continue
        if not finite_positive(r["hr_s"]) or not finite_positive(r["power_s"]): reject("stream_duration"); continue
        hs=float(r["hr_s"])/float(r["duration_s"]); ps=float(r["power_s"])/float(r["duration_s"])
        if not (.80 <= hs <= 1.10): reject("hr_coverage"); continue
        if not (.80 <= ps <= 1.10): reject("power_coverage"); continue
        if not all(finite_positive(r[k]) for k in ("efficiency_factor","np_w","avg_power_w")): reject("finite_positive"); continue
        ratio=float(r["np_w"])/float(r["avg_power_w"])
        if not (.95 <= ratio <= 1.05): reject("np_avg_power_ratio"); continue
        dec=r["decoupling_pct"]
        if dec is not None and (not math.isfinite(float(dec)) or abs(float(dec)) > 5): reject("decoupling"); continue
        if dec is None and float(r["duration_s"]) >= 4200: reject("missing_decoupling"); continue
        accepted.append((d,g,float(r["efficiency_factor"])))
    by = defaultdict(list)
    for d,g,ef in accepted: by[g].append((d,ef))
    daily=[]
    for g in sorted(groups):
        vals=by[g]
        for i in range(args.days):
            day=first+timedelta(days=i); lo=day-timedelta(days=27)
            window=[ef for d,ef in vals if lo <= d <= day]
            total=sum(1 for d,gg,_ in allrows if gg==g and lo <= d <= day)
            window.sort(); med=(window[(len(window)-1)//2] + window[len(window)//2])/2 if window else None
            daily.append({"date":day.isoformat(),"group":g,"n":len(window),"total":total,
                          "median":med,"coverage":(len(window)/total if total else None),"gap":not bool(window)})
    report_accepted = [(d,g,ef) for d,g,ef in accepted if d >= first]
    plaus = {"accepted_finite_positive": len(report_accepted), "ef_nonfinite_or_nonpositive": sum(1 for d,g,r in allrows if d >= first and r["efficiency_factor"] is not None and not finite_positive(r["efficiency_factor"]))}
    out=Path(args.out); out.mkdir(parents=True, exist_ok=True)
    result={"schema":"ef-audit.v1","read_only":True,"window":{"start":first.isoformat(),"end":end.isoformat(),"days":args.days,"prefetch_start":prefetch.isoformat()},"hr_max":float(hr_max),"groups":sorted(groups),"filter_counts":dict(sorted(counts.items())),"plausibility":plaus,"daily":daily}
    (out/"ef_audit.json").write_text(json.dumps(result, indent=2, sort_keys=True)+"\n")
    with (out/"ef_audit_daily.csv").open("w",newline="") as f:
        w=csv.DictWriter(f,fieldnames=["date","group","n","total","median","coverage","gap"]); w.writeheader(); w.writerows(daily)
    with (out/"ef_audit_summary.csv").open("w",newline="") as f:
        w=csv.writer(f); w.writerow(["reason","count"]); w.writerows(sorted(counts.items())); w.writerow(["accepted",len(report_accepted)])
    print(json.dumps({"json":str(out/"ef_audit.json"),"daily_csv":str(out/"ef_audit_daily.csv"),"summary_csv":str(out/"ef_audit_summary.csv"),"hr_max":hr_max,"accepted":len(report_accepted),"groups":len(groups),"filter_counts":dict(sorted(counts.items()))}, sort_keys=True))

if __name__ == "__main__": main()
