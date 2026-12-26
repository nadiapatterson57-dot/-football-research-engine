"""V15 — independent multi-market football research and chronological backtest.
No provider requests, production migration, booking, or automatic promotion.
Uses the existing canonical full-time history; second-half evidence is joined
to verified full-time matches from the locally archived Football-Data CSVs.
Python 3.12; standard library + existing project files.
"""
from __future__ import annotations
import argparse
from collections import Counter, defaultdict, deque
from contextlib import closing
import csv
from dataclasses import dataclass
from datetime import date, datetime, timezone, timedelta
from hashlib import sha256
import io
from itertools import groupby
import json
import math
from pathlib import Path, PurePosixPath
import re
import sqlite3
import zipfile

ROOT = Path(__file__).resolve().parent
UTC = timezone.utc
TRAIN_START = date(2025,7,1)
EVAL_START = date(2026,7,1)
LATER = date(2026,12,26)
MARKETS = ("Over 0.5", "Over 1.5", "Home win", "Draw", "Away win", "2H Over 0.5")
CUTS = (.70,.75,.80,.85,.90,.95)
GRID = tuple(i/10 for i in range(11))
MAX_FILE = 20_000_000
MIN_TRAIN = 300
VERSION = "markets-v15-research-1"

@dataclass(frozen=True)
class Game:
    day: date
    league: str
    home: str
    away: str
    hg: int
    ag: int
    @property
    def key(self):
        return self.day,self.league,self.home,self.away
    @property
    def total_class(self):
        return min(2,self.hg+self.ag)
    @property
    def win_class(self):
        return 0 if self.hg>self.ag else 2 if self.hg<self.ag else 1

def stable_hash(obj):
    return sha256(json.dumps(obj,sort_keys=True,separators=(",",":"),default=str).encode()).hexdigest()

def clip(x, lo=1e-9, hi=1-1e-9):
    return max(lo,min(hi,x))

def normalize(xs):
    total=sum(xs)
    if total<=0 or any(not math.isfinite(x) or x<0 for x in xs):
        raise ValueError("Invalid probability mass")
    return tuple(x/total for x in xs)

def distribution(lh,la):
    """Coherent categorical totals and 1X2, Dixon-Coles low-score correction.
    Clamp rho to the nonnegative support for these intensities.
    """
    if not (0<lh<=4.5 and 0<la<=4.5):
        raise ValueError("Invalid goal intensities")
    def poisson(lam):
        arr=[math.exp(-lam)]
        for j in range(1,40): arr.append(arr[-1]*lam/j)
        if abs(sum(arr)-1)>1e-10: raise ValueError("Poisson tail")
        return normalize(arr)
    h,a=poisson(lh),poisson(la)
    rho=max(-.08,-.999/max(lh,la))
    p00=h[0]*a[0]*(1-lh*la*rho)
    p10=h[1]*a[0]*(1+la*rho)
    p01=h[0]*a[1]*(1+lh*rho)
    p11=h[1]*a[1]*(1-rho)
    corrections=(p00-h[0]*a[0],p10-h[1]*a[0],p01-h[0]*a[1],p11-h[1]*a[1])
    win_h=0.; cdf=0.
    for hp,ap in zip(h,a):
        win_h+=hp*cdf
        cdf+=ap
    draw=sum(x*y for x,y in zip(h,a))
    win_a=1-win_h-draw
    bins=normalize((p00,p10+p01,1-p00-p10-p01))
    wins=normalize((win_h+corrections[1],draw+corrections[0]+corrections[3],win_a+corrections[2]))
    return bins,wins

def blend(x,y,w):
    return normalize(tuple(w*a+(1-w)*b for a,b in zip(x,y)))

class History:
    """A period-specific prior-day model with shrunk venue and form strengths."""
    def __init__(self):
        self.league=deque(maxlen=300)
        self.teams=defaultdict(lambda:deque(maxlen=20))
        self.homes=defaultdict(lambda:deque(maxlen=15))
        self.aways=defaultdict(lambda:deque(maxlen=15))
    def add(self,g):
        self.league.append((g.day,g.hg,g.ag))
        self.teams[g.home].append((g.day,g.hg,g.ag))
        self.teams[g.away].append((g.day,g.ag,g.hg))
        self.homes[g.home].append((g.day,g.hg,g.ag))
        self.aways[g.away].append((g.day,g.ag,g.hg))
    def signals(self,day,h,a):
        def recent(rs,days):
            return [r for r in rs if 0<(day-r[0]).days<=days]
        L=recent(self.league,550)
        H,A=recent(self.teams.get(h,()),365),recent(self.teams.get(a,()),365)
        HV,AV=recent(self.homes.get(h,()),365),recent(self.aways.get(a,()),365)
        if len(L)<100 or min(len(H),len(A))<15 or min(len(HV),len(AV))<5: return None
        if max((day-H[-1][0]).days,(day-A[-1][0]).days)>120: return None
        # League means are specific to the period being modelled.
        mh=max(.10,sum(x for _,x,_ in L)/len(L))
        ma=max(.10,sum(y for _,_,y in L)/len(L))
        overall=(mh+ma)/2
        def avg(rs,i,prior,k=10):
            return (sum(r[i] for r in rs)+k*prior)/(len(rs)+k)
        def form(rs,i):
            return .5*avg(rs[-5:],i,overall)+.3*avg(rs[-10:],i,overall)+.2*avg(rs[-20:],i,overall)
        lh=clip(.55*avg(HV,1,mh)*avg(AV,2,mh)/mh+.45*form(H,1)*form(A,2)*mh/(overall**2),.10,4.5)
        la=clip(.55*avg(AV,1,ma)*avg(HV,2,ma)/ma+.45*form(A,1)*form(H,2)*ma/(overall**2),.10,4.5)
        raw=distribution(lh,la)
        t=Counter(min(2,x+y) for _,x,y in L)
        w=Counter(0 if x>y else 2 if x<y else 1 for _,x,y in L)
        base=(normalize(tuple(t[i]+1 for i in range(3))),normalize(tuple(w[i]+1 for i in range(3))))
        return base,raw,{"team_matches":[len(H),len(A)],"venue_matches":[len(HV),len(AV)],"league_matches":len(L),"expected_goals":[lh,la]}

def load_fulltime(db,stamp):
    import over15_intelligence_v2 as old
    model,rows,audit=old.load(db,stamp)
    return model,[Game(*r) for r in rows],dict(audit)

def strict_int(value):
    if not isinstance(value,str) or not re.fullmatch(r"[0-9]{1,2}",value.strip()):
        raise ValueError("Invalid score")
    return int(value)

def result(h,a):
    return "H" if h>a else "A" if h<a else "D"

HT_REQUIRED={"Div","Date","HomeTeam","AwayTeam","FTHG","FTAG","FTR","HTHG","HTAG","HTR"}

def parse_half_csv(blob,div,full,cutoff,resolve,canonical,candidates,conflicts,audit):
    from src.history_csv import DIVISION_NAMES
    from refresh_history_safe import parse_day
    if div not in DIVISION_NAMES: return
    league=DIVISION_NAMES[div]
    try: text=blob.decode("utf-8-sig")
    except UnicodeDecodeError: text=blob.decode("cp1252")
    reader=csv.reader(io.StringIO(text,newline=""))
    head=next(reader,[])
    if any(head.count(k)!=1 for k in HT_REQUIRED):
        audit["missing or duplicate required half-time headers"]+=1
        return
    idx={k:head.index(k) for k in HT_REQUIRED}
    maxcol=max(idx.values())
    local=set()
    for values in reader:
        if not values or not any(x.strip() for x in values): continue
        if len(values)<=maxcol:
            audit["truncated row"]+=1;continue
        r={k:values[i].strip() for k,i in idx.items()}
        if r["Div"]!=div or not r["HomeTeam"] or not r["AwayTeam"]:
            audit["division or team mismatch"]+=1;continue
        try: day=parse_day(r["Date"])
        except ValueError:
            audit["invalid date"]+=1;continue
        if day>=cutoff:
            audit["same-day/future excluded"]+=1;continue
        h,a=(canonical(league,resolve(r[k])) for k in ("HomeTeam","AwayTeam"))
        key=(day,league,h,a)
        match=full.get(key)
        if match is None or h==a:
            audit["no exact full-time identity"]+=1;continue
        # Scheduled rows and sources without half-time scores never become inferred scores.
        if not r["HTHG"] or not r["HTAG"] or not r["HTR"]:
            audit["missing half-time score"]+=1;continue
        try:
            ft=tuple(strict_int(r[k]) for k in ("FTHG","FTAG"))
            ht=tuple(strict_int(r[k]) for k in ("HTHG","HTAG"))
            if ft!=(match.hg,match.ag) or r["FTR"]!=result(*ft) or r["HTR"]!=result(*ht) or any(x>y for x,y in zip(ht,ft)):
                raise ValueError("Score contradiction")
        except ValueError:
            audit["score contradiction"]+=1;conflicts.add(key);continue
        if key in local:
            audit["duplicate within source file"]+=1;conflicts.add(key);continue
        local.add(key)
        if key in candidates and candidates[key]!=ht:
            conflicts.add(key);audit["conflicting archived half-time evidence"]+=1
        elif key in candidates: audit["identical archive overlap"]+=1
        else: candidates[key]=ht

def half_history(data,full_games,cutoff):
    """Read only existing local evidence, never fetch or extract archive members."""
    from src.history_csv import DIVISION_NAMES
    from src.team_aliases import resolve_fdcouk_team
    from src.fixture_identity import canonical_history_team
    full={g.key:g for g in full_games}
    candidates={};conflicts=set();audit=Counter();sources=[]
    hashes=set()
    def consume(blob,div,description):
        if len(blob)>MAX_FILE:
            audit["oversized file"]+=1;return
        h=sha256(blob).hexdigest()
        if (div,h) in hashes:
            audit["identical archived file"]+=1;return
        hashes.add((div,h))
        sources.append({"file":description,"sha256":h,"division":div})
        parse_half_csv(blob,div,full,cutoff,resolve_fdcouk_team,canonical_history_team,candidates,conflicts,audit)
    for path in sorted((data/"csv_staging").glob("*/*.csv")):
        if path.stem.upper() not in DIVISION_NAMES: continue
        if path.stat().st_size>MAX_FILE: audit["oversized file"]+=1;continue
        consume(path.read_bytes(),path.stem.upper(),path.relative_to(data).as_posix())
    for path in sorted((data/"history_batches").glob("*/source.zip")):
        try:
            if path.stat().st_size>MAX_FILE: raise ValueError("Oversized archive")
            manifest=json.loads(path.with_name("manifest.json").read_text(encoding="utf-8"))
            blob=path.read_bytes()
            if sha256(blob).hexdigest()!=manifest.get("archive_sha256"): raise ValueError("Archive checksum mismatch")
            with zipfile.ZipFile(io.BytesIO(blob)) as z:
                members=defaultdict(list)
                for item in z.infolist():
                    if not item.is_dir(): members[PurePosixPath(item.filename).name.upper()].append(item)
                for div in DIVISION_NAMES:
                    items=members[div+".CSV"]
                    if len(items)>1: audit["ambiguous archive member"]+=1;continue
                    if not items: continue
                    if items[0].file_size>MAX_FILE: audit["oversized file"]+=1;continue
                    consume(z.read(items[0]),div,path.relative_to(data).as_posix()+":"+div+".csv")
        except (OSError,ValueError,KeyError,RuntimeError,zipfile.BadZipFile):
            audit["archive unavailable or checksum failure"]+=1
    result_rows=[]
    for key,ht in candidates.items():
        if key in conflicts: continue
        g=full[key]
        result_rows.append(Game(*key,g.hg-ht[0],g.ag-ht[1]))
    result_rows.sort(key=lambda g:g.key)
    audit["conflicted identities held"]=len(conflicts)
    audit["verified joined half-time matches"]=len(result_rows)
    return result_rows,dict(audit),sources

@dataclass(frozen=True)
class Observation:
    match: Game
    baseline: tuple
    raw: tuple
    legacy: float|None = None

def walk(games,legacy_model=None):
    histories=defaultdict(History)
    legacy_hist={}
    if legacy_model is not None:
        import over15_intelligence_v2 as old
        legacy_hist=defaultdict(lambda:old.History(legacy_model))
    train=[];evaluation=[];counts=Counter()
    for day,group in groupby(sorted(games,key=lambda g:g.key),key=lambda g:g.day):
        batch=list(group)
        if day>=TRAIN_START:
            target=train if day<EVAL_START else evaluation
            phase="train" if day<EVAL_START else "eval"
            for g in batch:
                counts[phase+" total"]+=1
                f=histories[g.league].signals(day,g.home,g.away)
                if f is None: continue
                legacy=None
                if legacy_model is not None:
                    oldf=legacy_hist[g.league].features(day,g.home,g.away)
                    if oldf is not None: legacy=oldf["legacy"]
                target.append(Observation(g,f[0],f[1],legacy))
                counts[phase+" eligible"]+=1
        # No completed score on day D can enter another forecast on day D.
        for g in batch:
            histories[g.league].add(g)
            if legacy_model is not None:
                legacy_hist[g.league].add(g.day,g.home,g.away,g.hg,g.ag)
    return histories,train,evaluation,dict(counts)

def family(o,kind):
    if kind=="totals": return o.baseline[0],o.raw[0],o.match.total_class
    if kind=="winner": return o.baseline[1],o.raw[1],o.match.win_class
    if kind=="second":
        return (o.baseline[0][0],1-o.baseline[0][0]),(o.raw[0][0],1-o.raw[0][0]),int(o.match.hg+o.match.ag>=1)
    raise ValueError("Unknown family")

def fit_weight(train,kind):
    rows=[family(o,kind) for o in train]
    n=len(rows);k=2 if kind=="second" else 3
    classes=Counter(y for _,_,y in rows)
    # Unbalanced small samples do not earn a fitted model.
    if n<MIN_TRAIN or min(classes[i] for i in range(k))<30: return None
    def loss(w):
        return -sum(math.log(clip(blend(raw,base,w)[y])) for base,raw,y in rows)/n
    # Tie prefers leaner league baseline. Weights frozen before the eval window.
    return min(GRID,key=lambda w:(loss(w),w))

def estimates(o,kind,weight):
    base,raw,y=family(o,kind)
    return base,raw,None if weight is None else blend(raw,base,weight),y

def binary_predictions(o,market,weights):
    if market=="2H Over 0.5":
        b,r,m,y=estimates(o,"second",weights["second"])
        return {"League":b[1],"Score model":r[1],"Fitted blend":None if m is None else m[1]},y
    kind="totals" if market.startswith("Over") else "winner"
    b,r,m,y=estimates(o,kind,weights[kind])
    if kind=="totals":
        threshold=1 if market=="Over 0.5" else 2
        select=lambda p:sum(p[threshold:]) if p is not None else None
        actual=int(y>=threshold)
    else:
        index={"Home win":0,"Draw":1,"Away win":2}[market]
        select=lambda p:p[index] if p is not None else None
        actual=int(y==index)
    p={"League":select(b),"Score model":select(r),"Fitted blend":select(m)}
    if market=="Over 1.5": p["Hybrid V2"]=o.legacy
    return p,actual

def wilson(hits,n,z=1.96):
    if not n:return None
    p=hits/n
    return (p+z*z/(2*n)-z*math.sqrt(p*(1-p)/n+z*z/(4*n*n)))/(1+z*z/n)

def metrics(rows):
    if not rows:return None
    n=len(rows);hits=sum(y for _,y in rows)
    return dict(n=n,actual=hits/n,mean_probability=sum(p for p,_ in rows)/n,
                brier=sum((p-y)**2 for p,y in rows)/n,
                log_loss=-sum(y*math.log(clip(p))+(1-y)*math.log(clip(1-p)) for p,y in rows)/n)

def threshold_table(rows):
    output=[]
    for t in CUTS:
        selected=[y for p,y in rows if p>=t]
        n=len(selected);hits=sum(selected)
        output.append(dict(cutoff=t,n=n,hits=hits,hit_rate=hits/n if n else None,wilson_lower=wilson(hits,n)))
    return output

def summarize(obs,market,weights):
    predicted=[binary_predictions(o,market,weights) for o in obs]
    names=["League","Score model","Fitted blend"]
    if market=="Over 1.5": names.append("Hybrid V2")
    # Fair comparison on common available predictions. Held model does not
    # remove valid baseline/score rows; missing legacy restricts only comparison.
    available=[name for name in names if any(p.get(name) is not None for p,_ in predicted)]
    core=[(p,y) for p,y in predicted if all(p.get(name) is not None for name in available)]
    results={}
    n_top=len(core)//4
    for name in available:
        rows=[(p[name],y) for p,y in core]
        order=sorted(rows,key=lambda r:-r[0])
        results[name]={"metrics":metrics(rows),"thresholds":threshold_table(rows),
                       "top_quarter":metrics(order[:n_top])}
    return {"eligible":len(obs),"common":len(core),"models":results}

def run_backtest(data,db,stamp):
    model,full,audit=load_fulltime(db,stamp)
    if not full: raise ValueError("No valid full-time history")
    half,half_audit,sources=half_history(data,full,stamp.date())
    _,ft_train,ft_eval,ft_counts=walk(full,model)
    _,sh_train,sh_eval,sh_counts=walk(half)
    weights={"totals":fit_weight(ft_train,"totals"),"winner":fit_weight(ft_train,"winner"),"second":fit_weight(sh_train,"second")}
    report={"version":VERSION,"cutoff_utc":stamp.date().isoformat(),"calibration_start":TRAIN_START.isoformat(),
            "evaluation_start":EVAL_START.isoformat(),"later_start":LATER.isoformat(),"frozen_weights":weights,
            "fulltime_matches":len(full),"second_half_matches":len(half),"fulltime_audit":audit,
            "half_time_audit":half_audit,"half_time_sources":sources,"fulltime_counts":ft_counts,"second_half_counts":sh_counts,
            "fulltime_fingerprint":stable_hash([(*g.key,g.hg,g.ag) for g in full]),
            "second_half_fingerprint":stable_hash([(*g.key,g.hg,g.ag) for g in half]),
            "markets":{}}
    for market in MARKETS:
        ev=sh_eval if market=="2H Over 0.5" else ft_eval
        old=[x for x in ev if x.match.day<LATER];later=[x for x in ev if x.match.day>=LATER]
        report["markets"][market]={"retrospective":summarize(old,market,weights),
                                    "later":summarize(later,market,weights),
                                    "competition":{l:summarize([x for x in old if x.match.league==l],market,weights)
                                                   for l in sorted({x.match.league for x in old})}}
    return report

def pct(x):
    return "N/A" if x is None else f"{x:.2%}"

def show(report):
    print("V15 | MULTI-MARKET RESEARCH | NO PRODUCTION OR BETTING CHANGES")
    print("Full-time history:",report["fulltime_matches"],"|",report["fulltime_counts"])
    print("Verified half-time matches:",report["second_half_matches"],"|",report["second_half_counts"])
    print("Half-time audit:",report["half_time_audit"])
    print("Training:",TRAIN_START,"through",EVAL_START-timedelta(days=1),
          "| evaluation starts:",EVAL_START)
    print("Frozen score-model mixture weights (0=league, 1=score):",report["frozen_weights"])
    for market,info in report["markets"].items():
        for window in ("retrospective","later"):
            group=info[window]
            print("\n",market,"|",window,"| common sample:",group["common"],"| eligible:",group["eligible"])
            print("Model | N | Actual | Mean P | Brier | Log loss")
            for name,value in group["models"].items():
                v=value["metrics"]
                if v:
                    print(f"{name:15s} | {v['n']:5d} | {pct(v['actual']):>7s} | {pct(v['mean_probability']):>7s} | {v['brier']:.6f} | {v['log_loss']:.6f}")
                if window=="retrospective":
                    for x in value["thresholds"]:
                        if x["cutoff"] in (.80,.85,.90):
                            print(f"  >= {x['cutoff']:.0%}: {x['hits']}/{x['n']} | actual {pct(x['hit_rate'])} | nominal Wilson lower {pct(x['wilson_lower'])}")
    print("\nNo historical odds-price evaluation. Previously examined dates are not independent.")
    print("Second-half score evidence does not establish a live second-half market. No model promotion.")


def selftest():
    import random
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    from src.fixture_identity import canonical_history_team
    from src.team_aliases import resolve_fdcouk_team
    # Coherence, symmetry and nesting across very different scoring rates.
    for h,a in ((.1,.1),(1.7,1.1),(4.5,.1),(.1,4.5),(4.5,4.5)):
        totals,winner=distribution(h,a)
        totals2,winner2=distribution(a,h)
        assert abs(sum(totals)-1)<1e-12 and abs(sum(winner)-1)<1e-12
        assert all(0<=p<=1 for p in totals+winner)
        assert 0<=totals[2]<=1-totals[0]<=1
        assert abs(totals2[0]-totals[0])<1e-12
        assert all(abs(x-y)<1e-12 for x,y in zip(winner,reversed(winner2)))
    assert distribution(2,2)[0][0]<distribution(.5,.5)[0][0]
    assert distribution(2,1)[1][0]>distribution(1,2)[1][0]
    assert wilson(9,10)<.9 and wilson(0,0) is None

    # Exact join and contradictory half-time/full-time evidence isolation.
    d=date(2026,6,1)
    g=Game(d,"Premier League",canonical_history_team("Premier League",resolve_fdcouk_team("Arsenal")),canonical_history_team("Premier League",resolve_fdcouk_team("Chelsea")),2,1)
    full={g.key:g}
    c={};bad=set();audit=Counter()
    head="Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HTHG,HTAG,HTR,Optional,Optional\n"
    good="E0,01/06/26,Arsenal,Chelsea,2,1,H,1,0,H,,\n"
    parse=lambda text:parse_half_csv((head+text).encode(),"E0",full,date(2026,6,2),resolve_fdcouk_team,canonical_history_team,c,bad,audit)
    parse(good)
    assert c=={g.key:(1,0)} and not bad
    parse(good)
    assert audit["identical archive overlap"]==1
    parse(good.replace(",1,0,H,,",",0,0,D,,"))
    assert g.key in bad
    c.clear();bad.clear()
    parse(good.replace(",1,0,H,,",",3,0,H,,"))
    assert g.key in bad and not c
    c.clear();bad.clear()
    parse(good.replace(",1,0,H,,",",,,,"));assert not c
    c.clear();bad.clear()
    parse(good+good);assert g.key in bad
    with TemporaryDirectory() as tmp:
        data=Path(tmp)
        stage=data/"csv_staging"/"2526";stage.mkdir(parents=True)
        (stage/"E0.csv").write_text(head+good,encoding="utf-8")
        ht,audit,source=half_history(data,[g],date(2026,6,2))
        assert len(ht)==1 and (ht[0].hg,ht[0].ag)==(1,1)
        assert source[0]["sha256"]==sha256((stage/"E0.csv").read_bytes()).hexdigest()
        assert half_history(data,[g],d)[0]==[]
        archive=data/"history_batches"/"example";archive.mkdir(parents=True)
        with zipfile.ZipFile(archive/"source.zip","w") as z:z.writestr("E0.csv",head+good)
        (archive/"manifest.json").write_text(json.dumps({"archive_sha256":"incorrect"}))
        ht,audit,_=half_history(data,[g],date(2026,6,2))
        assert len(ht)==1 and audit["archive unavailable or checksum failure"]==1

    # Observe the actual walker: no same-day scores have been added before signals.
    class Tracking(History):
        def signals(self,day,h,a):
            assert all(r[0]<day for r in self.league)
            return super().signals(day,h,a)
    rng=random.Random(15)
    teams=[f"Team {i}" for i in range(12)]
    games=[]
    start=date(2025,1,1)
    def score():
        return rng.choices([0,1,2,3,4],[30,34,20,12,4])[0]
    for i in range(620):
        shuffled=teams[:];rng.shuffle(shuffled)
        day=start+timedelta(days=i)
        for j in range(0,12,2):
            games.append(Game(day,"Test",shuffled[j],shuffled[j+1],score(),score()))
    with patch(__name__+".History",Tracking):
        _,train,ev,counts=walk(games)
    assert len(train)>1000 and len(ev)>100
    assert all(TRAIN_START<=x.match.day<EVAL_START for x in train)
    assert all(x.match.day>=EVAL_START for x in ev)
    weights={k:fit_weight(train,k) for k in ("totals","winner","second")}
    assert all(w in GRID for w in weights.values()),weights
    assert fit_weight(train[:20],"totals") is None
    for o in ev[:30]:
        p05,_=binary_predictions(o,"Over 0.5",weights)
        p15,_=binary_predictions(o,"Over 1.5",weights)
        ph,_=binary_predictions(o,"Home win",weights)
        pd,_=binary_predictions(o,"Draw",weights)
        pa,_=binary_predictions(o,"Away win",weights)
        for name in ("League","Score model","Fitted blend"):
            assert p15[name]<=p05[name]+1e-12
            assert abs(ph[name]+pd[name]+pa[name]-1)<1e-12
    group=summarize(ev,"Home win",weights)
    assert group["common"]==len(ev) and group["models"]["Fitted blend"]["metrics"]["n"]==len(ev)
    assert summarize([],"2H Over 0.5",weights)["common"]==0
    # Actual scoring: a correct high probability scores better than the opposite.
    assert metrics([(.9,1)])["brier"]<metrics([(.1,1)])["brier"]
    print("PASS: coherent probabilities, 1X2 symmetry, exact HT/FT joins, conflicting/duplicate/missing scores, archive integrity, chronological split and same-day isolation, frozen calibration and common-sample scoring.")
    print("Synthetic tests only; your actual history must be evaluated locally.")

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--self-test",action="store_true")
    group.add_argument("--backtest",action="store_true")
    group.add_argument("--audit",action="store_true")
    parser.add_argument("--data",type=Path,default=ROOT/"data",help="Existing local data folder (default project data)")
    args=parser.parse_args()
    if args.self_test:
        selftest();return
    data=args.data.resolve()
    db=data/"real_football.db"
    if not db.is_file(): raise SystemExit("Master DB missing. Run from the original project folder.")
    stamp=datetime.now(UTC)
    if args.audit:
        _,full,audit=load_fulltime(db,stamp)
        half,ht_audit,sources=half_history(data,full,stamp.date())
        print("Full-time matches:",len(full),"| audit:",audit)
        print("Matched second-half records:",len(half),"| half-time audit:",ht_audit)
        print("Sources read:",len(sources))
        f=Counter(g.league for g in full);h=Counter(g.league for g in half)
        for league,n in sorted(f.items()):
            print(f"{league:25s} | FT {n:5d} | verified HT {h[league]:5d} | coverage {h[league]/n:.1%}")
        print("No database changes, no provider requests.")
        return
    report=run_backtest(data,db,stamp)
    show(report)
    # Append-only dated research files, no changes to the cloud snapshot.
    out=data/"market_research_v15"
    out.mkdir(exist_ok=True)
    path=out/("backtest_"+stamp.strftime("%Y%m%d_%H%M%S_%f")+".json")
    with path.open("x",encoding="utf-8") as f:
        json.dump(report,f,ensure_ascii=False,indent=2,allow_nan=False)
    print("Saved report:",path)
    print("Production database, live model, provider quota and deployed dashboard unchanged.")

if __name__=="__main__":
    main()
