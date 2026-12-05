import csv, json, sqlite3, statistics, sys
from datetime import date, timedelta
from pathlib import Path
from app.hubanalytics.jobs import hr_parameters
from app.hubanalytics.l2 import candidate_parameters, healthkit_candidate_rows, rebuild_candidates, update_session_features
from app.hubanalytics.weekly_load import build_consistency, build_multisport, p3_week_targets
from app.reconcile import canonical_activities
from app.hubanalytics.heart_zones import heart_zone_candidate, running_threshold, healthkit_quantity_rows
from app.hubanalytics.durability import build_retained_power_ratios
from app.hubanalytics.performance_fit import fit_banister, power_curve_points

src=Path(sys.argv[1]).resolve()
if not src.is_file() or src.name != 'snapshot.db' or not src.parent.name.startswith('phh-algo-audit.') or src.parent.stat().st_mode & 0o077:
    raise SystemExit('point to snapshot.db inside a private phh-algo-audit.* directory')
end=date.fromisoformat(sys.argv[2]); first=end-timedelta(days=364)
con=sqlite3.connect(':memory:')
with sqlite3.connect(src.as_uri()+'?mode=ro&immutable=1',uri=True) as snapshot:
    snapshot.execute('PRAGMA query_only=ON')
    snapshot.backup(con)
sessions=[r for r in canonical_activities(con) if r['date_local'] and r['date_local'] <= str(end)]
params=hr_parameters(con,[s for s in sessions if 'no_duration' not in s['flags']])
con.row_factory=None
batch,durability=rebuild_candidates(con,sessions,params,end,'offline')
print('batch',batch,'durability rebuild',durability,flush=True)
rows=con.execute('SELECT a.date_local,a.ctl,b.ctl_42 FROM derived_daily_load a LEFT JOIN derived_daily_load_candidate b USING(date_local) WHERE a.date_local BETWEEN ? AND ? ORDER BY date_local',(str(first),str(end))).fetchall()
with open(sys.argv[3],'x') as f:
    writer=csv.writer(f); writer.writerow(['day_index','legacy_ctl_trimp','candidate_ctl_tss','numeric_delta_different_units']); writer.writerows((i,old,new,None if new is None else new-old) for i,(_,old,new) in enumerate(rows,1))
diffs=[new-old for _,old,new in rows if new is not None]; print('ctl',len(rows),len(diffs), (statistics.mean(diffs),statistics.mean(map(abs,diffs)),min(diffs),max(diffs),diffs[-1]) if diffs else None,flush=True)
for sport in ('cycling','running'):
    p=heart_zone_candidate(con,end,sport); print('zones',sport,{k:v for k,v in p.items() if 'count' in k or 'sample' in k or k in ('status','hr_max','lthr','hr_rest')},flush=True)
p=running_threshold(con,end); print('run',{k:v for k,v in p.items() if k in ('status','threshold_pace_s_per_km') or 'sample' in k},flush=True)
r=build_retained_power_ratios(({'date':d,'durability':json.loads(p)} for d,p in con.execute('SELECT date_local,result_json FROM derived_ride_durability')),as_of=end); print('durability',r['series'],flush=True)
print('body-mass samples 90d',sum(end-timedelta(days=89)<=d<=end for d, *_ in healthkit_quantity_rows(con,'BodyMass')),flush=True)
consistency=build_consistency(con,end+timedelta(days=1),p3_week_targets(con))
print('consistency',{k:v for k,v in consistency.items() if k in ('streak','assessed_weeks','met_rate','gap_weeks')},flush=True)
multi=build_multisport(con,end+timedelta(days=1),include_threshold=False)
from collections import Counter
sport_counts=Counter(); unscored=Counter()
for week in multi['weeks']:
    for sport,item in week['sports'].items():
        sport_counts[sport]+=item['sessions']; unscored[sport]+=item['unscored_sessions']
print('multisport',dict(sport_counts),dict(unscored),flush=True)
a=con.execute('SELECT f.trimp_banister,s.trimp_points FROM derived_session_features f JOIN derived_session_load_candidate s USING(activity_id) WHERE s.date_local>=? AND s.trimp_samples>0 AND f.trimp_banister IS NOT NULL AND s.trimp_points IS NOT NULL',(str(first),)).fetchall(); ds=[y-x for x,y in a]; print('stream-vs-summary',len(ds),statistics.median(ds) if ds else None,flush=True)
# Fit with a calibration frozen before the holdout replay window (never using a future ride).
from app.hubanalytics.load import fit_trimp_to_tss
frozen = hr_parameters(con, [s for s in sessions if 'no_duration' not in s['flags']], through=first-timedelta(days=1))
legacy, candidate = candidate_parameters(con, frozen)
update_session_features(con,sessions,legacy,'frozen',candidate,candidate_mode='candidate')
extras = healthkit_candidate_rows(con,sessions,legacy,candidate,end)
fit0=fit_trimp_to_tss(con.execute("SELECT trimp_points,tss_points FROM derived_session_load_candidate WHERE sport='ride' AND trimp_samples>0 AND date_local<?",(str(first),)))
loads={}; missing=0
from itertools import chain
canonical_loads = con.execute('SELECT date_local,tss_points,trimp_points FROM derived_session_load_candidate WHERE date_local BETWEEN ? AND ?',(str(first),str(end)))
for d,p,t in chain(canonical_loads, ((d,p,t) for d,_,p,t,_ in extras if str(first)<=d<=str(end))):
    if p is None and t is not None and fit0['accepted']:
        p=t*fit0['slope']
    if p is None:
        missing+=1
    else:
        day=date.fromisoformat(d); loads[day]=loads.get(day,0)+p

print('banister calibration',fit0,'unscored sessions',missing,flush=True)
points=[{'date_local':d,'mmp_json':m} for d,m in con.execute("SELECT date_local,mmp_json FROM derived_session_features WHERE sport='ride' AND date_local BETWEEN ? AND ?",(str(first),str(end)))]
for window in (300,1200):
    by={}
    for d,w in power_curve_points(points,window): by[d]=max(w,by.get(d,0))
    if missing:
        print('banister',window,len(by),'baseline_42_7','incomplete_tss_inputs',None,flush=True)
    else:
        fit=fit_banister(loads,by.items()); print('banister',window,fit['n'],fit['selected'],fit['reason'],fit['metrics'],flush=True)
