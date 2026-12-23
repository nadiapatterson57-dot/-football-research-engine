"""Experimental V3 screening in existing manual SportyBet share-code preview.
Requires over15_consensus_v3.py, over15_intelligence_v2.py and original dashboard.
No stake placement, automatic booking, or model promotion. No threshold is prospectively validated.
"""
import argparse
from collections import Counter
from contextlib import closing
from datetime import timedelta
from hashlib import sha256
from math import isfinite
from pathlib import Path
import json, os
import over15_consensus_v3 as c3
import over15_intelligence_v2 as v2

ROOT=Path(__file__).resolve().parent
MODE="over15_v3_screen"
MIN_AGREEMENT=.80
MAX_ONE=.15
MAX_RECENT_UNDER=.30
MAX_LEGS=3

def risk_reason(r):
    for k in ("legacy","cal","one","h_under","a_under","consensus"):
        p=r.get(k)
        if type(p) not in (int,float) or not isfinite(p) or not 0<=p<=1:return "Missing probability/evidence"
    if min(r["legacy"],r["cal"])<MIN_AGREEMENT:return "Models not both at 80%"
    if r["one"]>MAX_ONE:return "One-goal estimate above 15%"
    if max(r["h_under"],r["a_under"])>MAX_RECENT_UNDER:return "Recent under 1.5 frequency above 30%"
    return None

def gate_source():
    return tuple(sha256(Path(x).read_bytes()).hexdigest() for x in (__file__,c3.__file__,v2.__file__))

def choose(rows,cap):
    ordered=sorted(rows,key=lambda r:(-min(r["legacy"],r["cal"]),r["one"],r["event_id"]))
    selected=[];seen=set();teams=set()
    for r in ordered:
        # Avoid duplicate matches and repeated club identities within a league.
        ids={(r["competition_key"],t.casefold()) for t in r["canonical_teams"]}
        if r["event_id"] in seen or teams.intersection(ids):continue
        selected.append(r);seen.add(r["event_id"]);teams.update(ids)
        if len(selected)>=cap:break
    return selected

def preview(db,day,dep,stamp):
    import paper_dashboard_v4_repaired as dash
    if day not in ("today","tomorrow","all"):raise ValueError("Invalid date window")
    # All upcoming for V3 is explicitly today + tomorrow WAT only.
    s=c3.state(db,stamp)
    rs=[];held=Counter()
    for selected_day in (("today","tomorrow") if day=="all" else (day,)):
        rr,hh=c3.upcoming(db,stamp,selected_day,s);rs.extend(rr);held.update(hh)
    age=int(os.environ.get("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES","30"))
    if not 1<=age<=1440:raise ValueError("Invalid snapshot age")
    legs=[]
    with closing(dash.v3.ro(db)) as con:
        con.execute("BEGIN")
        for r in rs:
            reason=risk_reason(r)
            if reason:held[reason]+=1;continue
            try:
                f=con.execute("SELECT competition,home_team,away_team,kickoff_utc,raw_json,updated_at,status FROM fixtures WHERE event_id=?",(r["id"],)).fetchone()
                if not f:raise ValueError("Fixture missing")
                comp,h,a,k,raw,upd,status=f;ko=dash.ts(k)
                if not (status=="not start" and ko>stamp and stamp-timedelta(minutes=age)<=dash.ts(upd)<=stamp):raise ValueError("Snapshot stale")
                key=dep.identity(raw)
                if (key,h,a,ko.isoformat())!=(r["competition"],r["home"],r["away"],r["kickoff"]):raise ValueError("Fixture changed")
                event=json.loads(raw);n=dep.normalize.normalize(event)
                if not (n["event_id"]==r["id"] and n["is_prematch"] and n["status"]=="not start" and n["home"]==h and n["away"]==a and n["competition"]==comp and dash.ts(n["kickoff"])==ko):raise ValueError("Raw fixture mismatch")
                prices=dash.market_prices(con,r["id"],"over15",stamp,age)
                if prices is None or prices!=dash.raw_prices(event,"over15") or prices!={"Over 1.5":r["over"],"Under 1.5":r["under"]}:raise ValueError("Prices changed")
                teams=[dep.model.canonical_history_team(key,dep.model.resolve_team(t)) for t in (h,a)]
                if teams[0].casefold()==teams[1].casefold():raise ValueError("Club identity conflict")
                # Keep fields required by original live validation/share-code path.
                # Extra fields are stable and checked by the original review equality check.
                legs.append(dict(event_id=r["id"],competition=comp,competition_key=key,home_team=h,away_team=a,kickoff_utc=ko.isoformat(),
                    market="over15",selection="Over 1.5",probability=r["consensus"],odds=prices["Over 1.5"],prices=prices,
                    canonical_teams=teams,legacy=r["legacy"],cal=r["cal"],one=r["one"],h_under=r["h_under"],a_under=r["a_under"],market_prior=r["market"],
                    fixture_hash=sha256(raw.encode()).hexdigest()))
            except (ValueError,TypeError,AttributeError,KeyError,OverflowError):held["Changed or invalid evidence"]+=1
    cap=min(MAX_LEGS,int(dep.config.MAX_ACCA_LEGS))
    if cap<1:raise ValueError("Invalid leg cap")
    selected=choose(legs,cap)
    info="EXPERIMENTAL screening (not validated for betting): both models >=80%; exactly-one-goal estimate <=15%; each team's recent under-1.5 frequency <=30%; max "+str(cap)+" legs. No fallback, no target odds. All upcoming means today + tomorrow WAT. Eligible "+str(len(legs))+". Held: "+str(dict(held))+"."
    if selected:
        info+=" Review: "+"; ".join(f'{r["home_team"]} vs {r["away_team"]}: Hybrid {r["legacy"]:.1%}, challenger {r["cal"]:.1%}, exactly one {r["one"]:.1%}, last-10 under H/A {r["h_under"]:.0%}/{r["a_under"]:.0%}, market {r["market_prior"]:.1%}' for r in selected)
    return selected,info

def backtest():
    s=c3.state(ROOT/"data"/"real_football.db",c3.now(),True);ev=c3.evaluation(s)
    print("RETROSPECTIVE ONLY | fixed experimental gates; previously inspected period, not a fresh holdout")
    for name,rows in (("All matched",ev),("Hybrid >=80%",[r for r in ev if r["legacy"]>=.8]),("Both >=80%",[r for r in ev if min(r["legacy"],r["cal"])>=.8]),("V3 full screen",[r for r in ev if risk_reason(r) is None])):
        n=len(rows);k=sum(r["hg"]+r["ag"]>=2 for r in rows)
        bad=Counter(f'{r["hg"]}-{r["ag"]}' for r in rows if r["hg"]+r["ag"]<2)
        print(f"{name} | N={n} | actual {c3.fmt(k/n if n else None)} | nominal Wilson lower {c3.fmt(c3.wilson(k,n))} | failures {dict(bad)}")
    print("Fixture-level only; no historic price or accumulator performance test. No guarantee.")

def serve(port):
    import paper_dashboard_v4_repaired as dash
    original=dash.preview
    old_page=dash.page
    hashes=gate_source()
    dash.MODES={MODE:"Over 1.5 · V3 experimental screen",**dict(dash.MODES)}
    dash.MODES["over15"]="Over 1.5 · original Hybrid V2"
    def wrapped(db,mode,day,dep,stamp):
        if mode!=MODE:return original(db,mode,day,dep,stamp)
        if gate_source()!=hashes:raise ValueError("V3 source changed; restart server")
        result=preview(db,day,dep,stamp)
        if gate_source()!=hashes:raise ValueError("V3 source changed during preview")
        return result
    dash.preview=wrapped
    # Original handler uses wrapped preview at both initial review and share.
    # Existing token, origin, TTL, snapshot equality, and live validations remain.
    def page(*args,**kwargs):
        return old_page(*args,**kwargs).replace("Hybrid V2 workspace","V3 experimental screen + original workspace",1).replace("Review stored predictions before requesting a share code.","Experimental V3 screening is separate from validated accuracy. Review before requesting a non-staking share code.",1)
    dash.page=page
    print("V3 screen enabled in Predictions & booking. Original strategies unchanged.",flush=True)
    c3.serve(port)

def selftest():
    c3.selftest()
    f=dict(legacy=.84,cal=.83,consensus=.835,one=.13,h_under=.2,a_under=.3)
    assert risk_reason(f) is None
    for k,x in (("legacy",.79),("cal",.79),("one",.151),("h_under",.4),("a_under",.4),("one",float("nan"))):
        assert risk_reason(dict(f,**{k:x})) is not None
    def item(e,h,a):return dict(f,event_id=e,competition_key="L",canonical_teams=[h,a])
    assert [r["event_id"] for r in choose([item("a","A","B"),item("b","B","C"),item("c","D","E")],3)]==["a","c"]
    assert len(choose([item("a","A","B"),item("c","D","E")],1))==1
    print("PASS: full screening gates, nonfinite rejection, cap, repeated-club exclusion; original booking handler delegated.")

def main():
    p=argparse.ArgumentParser();g=p.add_mutually_exclusive_group(required=True)
    g.add_argument("--self-test",action="store_true");g.add_argument("--backtest",action="store_true");g.add_argument("--serve",action="store_true");g.add_argument("--preview",choices=("today","tomorrow","all"));p.add_argument("--port",type=int,default=8770);a=p.parse_args()
    if a.self_test:selftest()
    elif a.backtest:backtest()
    elif a.serve:serve(a.port)
    else:
        import paper_dashboard_v4_repaired as d
        legs,note=preview(ROOT/"data"/"real_football.db",a.preview,d.dependencies(),c3.now())
        print(note)
        for r in legs:print(r["home_team"],"vs",r["away_team"],f'{r["probability"]:.1%}',r["odds"])
if __name__=="__main__":main()
