"""V4 shadow monitoring added to existing Football Research dashboard.
Requires over15_accuracy_v4.py, V2/V3 scripts, original dashboard and data.
Only writes a separate V4 research journal; does not modify picks or booking.
"""
import argparse,json,sqlite3,threading
from collections import Counter,defaultdict
from contextlib import closing
from datetime import datetime,timedelta
from hashlib import sha256
from pathlib import Path
from html import escape
import over15_accuracy_v4 as a
import over15_consensus_v3 as g
import over15_intelligence_v2 as v

ROOT=Path(__file__).resolve().parent
DB=ROOT/"data"/"real_football.db"
JOURNAL=ROOT/"data"/"league_research"/"over15_v4_shadow.db"
LABELS=(("legacy","Hybrid V2"),("raw","Challenger raw"),("cal","Challenger calibrated"),("consensus","Consensus V3"),("v4","Low-score V4"),("market","Market de-vig"))
LOCK=threading.RLock()
STATUS="Waiting for first cycle"

def connect(write=False):
    if not write and not JOURNAL.exists():return None
    if write:JOURNAL.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(JOURNAL if write else JOURNAL.resolve().as_uri()+"?mode=ro",uri=not write,timeout=20)
    if write:
        with c:
            c.execute("CREATE TABLE IF NOT EXISTS model (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS paper (id TEXT PRIMARY KEY,body TEXT NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS grades (id TEXT PRIMARY KEY,hg INTEGER,ag INTEGER,source TEXT,sha TEXT,captured TEXT,graded TEXT)")
    return c

def snapshot():
    c=connect()
    if c is None:return [],{}
    with closing(c):
        c.execute("BEGIN")
        return ([json.loads(x[0]) for x in c.execute("SELECT body FROM paper ORDER BY id")],
                {r[0]:r[1:] for r in c.execute("SELECT id,hg,ag,source,sha,captured,graded FROM grades")})

def frozen_model(c,m,rows):
    rec=c.execute("SELECT body FROM model WHERE id=1").fetchone()
    if rec: return json.loads(rec[0])["weights"]
    train,_,_=a.walk(sorted(rows,key=lambda r:r[0]),m)
    weights=a.fit(train)
    if weights is None:raise ValueError("Insufficient training; no forecasts")
    body=dict(weights=weights,train_n=len(train),created=g.now().isoformat(),
              source_hash=sha256(repr(train).encode()).hexdigest(),version="low-score-v4-shadow-1")
    with c:
        c.execute("INSERT OR IGNORE INTO model VALUES (1,?)",(g.safe_json(body),))
    return json.loads(c.execute("SELECT body FROM model WHERE id=1").fetchone()[0])["weights"]

def known_rows(rows):
    known=defaultdict(set)
    for day,l,h,a,hg,ag in rows:known[(day,l,h,a)].add((hg,ag))
    return known

def current_fixtures(db):
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True)) as c:
        return {str(e):(h,a,k,raw) for e,h,a,k,raw in c.execute("SELECT event_id,home_team,away_team,kickoff_utc,raw_json FROM fixtures")}

def changed(m,r,fixtures):
    from src.fixture_identity import fixture_history_competition
    f=fixtures.get(str(r["id"]))
    if f is None:return False
    h,a,k,raw=f;l=r["competition"]
    try:
        return (fixture_history_competition(raw)!=l or g.canon(m,l,h)!=g.canon(m,l,r["home"]) or
                g.canon(m,l,a)!=g.canon(m,l,r["away"]) or
                datetime.fromisoformat(k.replace("Z","+00:00"))!=datetime.fromisoformat(r["kickoff"]))
    except (ValueError,TypeError,KeyError):return True

def cycle():
    global STATUS
    with LOCK:
        stamp=g.now();s=g.state(DB,stamp);base,_=s;m,rows=base[:2]
        new=0;graded=0;holds=Counter()
        with closing(connect(True)) as c:
            weights=frozen_model(c,m,rows)
            # Fit may take time; refresh the timestamp before reading fresh fixtures.
            stamp=g.now();s=g.state(DB,stamp);m,rows=s[0][:2]
            for day in ("today","tomorrow"):
                forecasts,held=g.upcoming(DB,stamp,day,s);holds.update(held)
                with c:
                    for r in forecasts:
                        if datetime.fromisoformat(r["kickoff"])<=g.now():continue
                        if any(r.get(k) is None for k,_ in LABELS if k!="v4"):continue
                        r=dict(r,v4=a.predict(r,weights),v4_version="low-score-v4-shadow-1")
                        new+=c.execute("INSERT OR IGNORE INTO paper VALUES (?,?)",(str(r["id"]),g.safe_json(r))).rowcount
            archive,_=g.archive_index(ROOT,stamp,m)
            known=known_rows(rows);fixtures=current_fixtures(DB)
            obs,existing=snapshot()
            keys=Counter(g.event_key(m,r) for r in obs)
            with c:
                for r in obs:
                    eid=str(r["id"])
                    if eid in existing:continue
                    if changed(m,r,fixtures):holds["Provider fixture identity changed"]+=1;continue
                    if keys[g.event_key(m,r)]!=1:holds["Duplicate fixture identity"]+=1;continue
                    grade,status=g.candidate(r,m,archive,known,stamp)
                    if grade is None:holds[status]+=1;continue
                    graded+=c.execute("INSERT OR IGNORE INTO grades VALUES (?,?,?,?,?,?,?)",(eid,*grade,stamp.isoformat())).rowcount
        STATUS=f"New first observations {new}; new grades {graded}; held {dict(holds)}"
        print("V4 shadow:",STATUS,flush=True)

def validated():
    obs,grades=snapshot();stamp=g.now()
    if not grades:return obs,[],len(obs)
    s=g.state(DB,stamp);m,rows=s[0][:2]
    archive,_=g.archive_index(ROOT,stamp,m)
    known=known_rows(rows);fixtures=current_fixtures(DB)
    keys=Counter(g.event_key(m,r) for r in obs)
    out=[]
    for r in obs:
        if keys[g.event_key(m,r)]!=1 or changed(m,r,fixtures):continue
        stored=grades.get(str(r["id"]))
        if not stored:continue
        fresh,_=g.candidate(r,m,archive,known,stamp)
        if fresh and tuple(fresh[:2])==tuple(stored[:2]):out.append((r,*stored[:2]))
    return obs,out,len(obs)-len(out)

def section():
    obs,graded,held=validated()
    pairs=[(r,int(h+a>=2)) for r,h,a in graded]
    table=v.table
    out='<section class="panel" id="v4-shadow"><h2>V4 · prospective model comparison</h2>'
    out+='<p>Frozen V4 weights, identical pre-match observations for every model. Paper only. No promotion, booking or stake placement. Grades require exact dated source match; conflicts are held.</p>'
    out+='<p>'+escape(STATUS)+'</p>'
    out+=table(["First observations","Common graded","Pending or held"],[(len(obs),len(graded),held)])
    out+=table(["Model","N","Actual","Mean P","Brier","Log loss"],[g.met(label,[(r[k],y) for r,y in pairs]) for k,label in LABELS])
    bins=[]
    for k,label in LABELS:
        for floor in (.75,.80,.85,.90):
            ss=[(r,y) for r,y in pairs if r[k]>=floor];n=len(ss);hits=sum(y for _,y in ss)
            bins.append((label,v.fmt(floor),n,v.fmt(hits/n) if n else "N/A",v.fmt(g.wilson(hits,n))))
    out+=table(["Model","Estimate band ≥","Graded","Observed","Nominal Wilson lower"],bins)
    gr={str(r["id"]):(h,a) for r,h,a in graded}
    upcoming=sorted((r for r in obs if datetime.fromisoformat(r["kickoff"])>g.now()),key=lambda r:r["kickoff"])
    out+='<h3>Upcoming first-recorded experimental estimates</h3>'
    out+=table(["Fixture","League","Kickoff WAT","V2","V3","V4","Market"],[(r["home"]+" vs "+r["away"],r["competition"],datetime.fromisoformat(r["kickoff"]).astimezone(v.WAT).strftime("%d %b %H:%M"),v.fmt(r["legacy"]),v.fmt(r["consensus"]),v.fmt(r["v4"]),v.fmt(r["market"])) for r in upcoming])
    out+='<h3>Latest graded observations</h3>'
    out+=table(["Fixture","Score","V2","V3","V4"],[(r["home"]+" vs "+r["away"],f"{h}-{a}",v.fmt(r["legacy"]),v.fmt(r["consensus"]),v.fmt(r["v4"])) for r,h,a in sorted(graded,key=lambda z:z[0]["kickoff"],reverse=True)[:100]])
    return out+'</section>'

def page(c,day):
    html=g.page(c,day)
    try:extra=section()
    except Exception as exc:extra='<section class="panel"><h2>V4 shadow held</h2><p>'+escape(str(exc))+'</p></section>'
    return html.replace("</main>",extra+"</main>",1)

def worker(stop):
    global STATUS
    while not stop.is_set():
        try:cycle()
        except Exception as exc:STATUS="Held: "+str(exc);print("V4 shadow",STATUS,flush=True)
        stop.wait(180)

def serve(port):
    # Preserve V3's existing cycle and all of V2's main dashboard routes.
    v.page=page
    stop=threading.Event()
    threads=[threading.Thread(target=f,args=(stop,),daemon=True) for f in (g.worker,worker)]
    for t in threads:t.start()
    try:v.serve(port)
    finally:
        stop.set()
        for t in threads:t.join(timeout=5)

def selftest():
    from tempfile import TemporaryDirectory
    global JOURNAL
    old=JOURNAL
    try:
        with TemporaryDirectory() as td:
            JOURNAL=Path(td)/"test.db"
            assert snapshot()==([], {})
            with closing(connect(True)) as c,c:
                assert c.execute("INSERT OR IGNORE INTO paper VALUES (?,?)",("1",'{"id":"1"}')).rowcount==1
                assert c.execute("INSERT OR IGNORE INTO paper VALUES (?,?)",("1",'{"id":"different"}')).rowcount==0
                assert c.execute("INSERT OR IGNORE INTO grades VALUES (?,?,?,?,?,?,?)",("1",2,1,"source","sha","date","date")).rowcount==1
            obs,grades=snapshot()
            assert obs==[{"id":"1"}] and grades["1"][:2]==(2,1)
    finally:JOURNAL=old
    a.selftest()
    print("PASS: isolated immutable shadow storage and grade schema.")

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    m=p.add_mutually_exclusive_group(required=True)
    for n in ("self-test","cycle","serve"):m.add_argument("--"+n,action="store_true")
    p.add_argument("--port",type=int,default=8770);args=p.parse_args()
    if args.self_test:selftest()
    elif args.cycle:cycle()
    else:serve(args.port)
