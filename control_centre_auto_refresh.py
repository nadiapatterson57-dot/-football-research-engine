"""Automatic fixture collection for the original local Football Research dashboard.

Launch with --serve; uses the same existing Centre.start('collect','') action
and its workflow lock, logging, and collector validation. No automated bookings,
history imports, or new grading actions. Existing V4 monitor remains optional.
"""
import argparse
from contextlib import closing
from datetime import datetime,timedelta,timezone
from html import escape
from pathlib import Path
import os,re,sqlite3,threading,time

UTC=timezone.utc
WAT=timezone(timedelta(hours=1))
ROOT=Path(__file__).resolve().parent

def now():return datetime.now(UTC)
def fmt(t):return t.astimezone(WAT).strftime("%d %b %Y, %H:%M:%S WAT") if t else "Not yet"

def fixture_counts(db,stamp):
    age=int(os.environ.get("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES","30"))
    if not 1<=age<=1440:raise ValueError("Invalid fixture snapshot age")
    local=stamp.astimezone(WAT)
    start=local.replace(hour=0,minute=0,second=0,microsecond=0)
    tomorrow=start+timedelta(days=1);end=tomorrow+timedelta(days=1)
    cutoff=stamp-timedelta(minutes=age)
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True,timeout=10)) as c:
        c.execute("PRAGMA query_only=ON")
        data=c.execute("""SELECT COUNT(*),
            COALESCE(SUM(CASE WHEN julianday(kickoff_utc)<julianday(?) THEN 1 ELSE 0 END),0),
            COALESCE(SUM(CASE WHEN julianday(kickoff_utc)>=julianday(?) AND julianday(kickoff_utc)<julianday(?) THEN 1 ELSE 0 END),0),
            COALESCE(SUM(CASE WHEN julianday(updated_at) BETWEEN julianday(?) AND julianday(?) THEN 1 ELSE 0 END),0),
            MAX(CASE WHEN julianday(updated_at)<=julianday(?) THEN updated_at END)
            FROM fixtures WHERE status='not start' AND julianday(kickoff_utc)>julianday(?)""",
            (tomorrow.isoformat(),tomorrow.isoformat(),end.isoformat(),cutoff.isoformat(),stamp.isoformat(),
             stamp.isoformat(),stamp.isoformat())).fetchone()
    return dict(total=data[0],today=data[1],tomorrow=data[2],fresh=data[3],
                stale=data[0]-data[3],latest=data[4],age=age)

class AutoState:
    def __init__(self,minutes):
        self.minutes=minutes
        self.mu=threading.Lock()
        self.due=time.monotonic()+5
        self.last_success=None
        self.last_attempt=None
        self.status="Waiting for initial refresh"
        self.log=None
    def info(self):
        with self.mu:return self.status,self.due,self.last_success,self.last_attempt,self.log
    def starting(self,name=None):
        with self.mu:
            self.last_attempt=now();self.log=name;self.status="Collecting fixtures and odds"
            self.due=float("inf")
    def completed(self,ok,name):
        with self.mu:
            if ok:self.last_success=now()
            self.status="Collector succeeded" if ok else "Collector unsuccessful — check log"
            self.log=name;self.due=time.monotonic()+60*self.minutes
    def retry(self,reason):
        with self.mu:
            if self.status=="Collecting fixtures and odds":return
            # Manual actions can delay collection; never launch over them.
            self.status=reason;self.due=time.monotonic()+30

def panel(c):
    status,due,success,attempt,log=c.auto.info()
    parts=["<section class='panel' id='auto-fixtures'><h2>Automatic fixture refresh</h2>",
           "<p class='muted'>Real football fixtures and odds · every "+str(c.auto.minutes)+" minutes while this server runs. Manual collection remains available below.</p>"]
    def cell(label,value):
        return "<div class='card'><small>"+escape(str(label))+"</small><strong>"+escape(str(value))+"</strong></div>"
    try:
        f=fixture_counts(c.db,now())
        parts.append("<div class='cards'>"+cell("Future fixtures · stored",f["total"])+cell("Today WAT",f["today"])+cell("Tomorrow WAT",f["tomorrow"])+cell("Fresh fixture records",f["fresh"])+"</div>")
        parts.append("<p class='muted'>Stale future records: "+str(f["stale"])+". Freshness is based on fixture timestamps (≤ "+str(f["age"])+" min), not proof that every odds market is fresh or complete.</p>")
        if f["latest"]:parts.append("<p>Latest stored future fixture timestamp: "+escape(f["latest"])+" (UTC)</p>")
    except Exception as exc:parts.append("<p>Fixture counts unavailable: "+escape(str(exc))+"</p>")
    eta="After current collection finishes" if due==float("inf") else fmt(now()+timedelta(seconds=max(0,due-time.monotonic())))
    parts.append("<p><strong>Status:</strong> "+escape(status)+"</p><p>Last successful collection this session: "+escape(fmt(success))+
                 " · Last attempt: "+escape(fmt(attempt))+" · Next automatic attempt: "+escape(eta)+"</p>")
    parts.append("<p class='muted'>Refresh this dashboard view to see the latest counters. Background collection continues without a browser tab. Stop the server to stop scheduling.</p>")
    if log:
        from urllib.parse import urlencode
        parts.append("<a class='btn secondary' href='/?"+escape(urlencode({"log":log}),quote=True)+"#logs'>View collection log</a> ")
    parts.append("<a class='btn secondary' href='/#operations'>Manual refresh</a></section>")
    return "".join(parts)

def install(d,minutes):
    parent=d.v3.Centre
    original_render=d.v3.render
    instances=[]
    class AutoCentre(parent):
        def __init__(self,root):
            super().__init__(root)
            self.auto=AutoState(minutes)
            self.auto_stop=threading.Event()
            self.auto_thread=threading.Thread(target=self.auto_loop,daemon=True,name="fixture-auto-refresh")
            instances.append(self)
            self.auto_thread.start()
        def auto_loop(self):
            while not self.auto_stop.wait(1):
                status,due,*_=self.auto.info()
                if time.monotonic()<due:continue
                try:
                    job=self.snapshot()
                    if job and job["status"]=="running":
                        self.auto.retry("Waiting for current control action")
                        continue
                    self.start("collect","")
                except Exception:
                    # No tight retry loop or bypass of the existing workflow lock.
                    self.auto.retry("Collection deferred — existing action/lock or unavailable database")
        def execute(self,action,args,name):
            if action=="collect":self.auto.starting(name)
            try:super().execute(action,args,name)
            finally:
                if action=="collect":
                    try:
                        # Exact job log rather than possibly superseded shared job status.
                        last=self.read_log(name).strip().splitlines()[-1]
                        ok=bool(re.fullmatch(r"Finished UTC: .+ \| Exit: 0",last))
                    except Exception:ok=False
                    self.auto.completed(ok,name)
                    print("Auto fixture refresh:",self.auto.info()[0],flush=True)
        def stop_auto(self):
            self.auto_stop.set()
            if self.auto_thread is not threading.current_thread():self.auto_thread.join(timeout=5)
        def wait(self):
            self.stop_auto()
            return super().wait()
    def render(c,*args,**kwargs):
        html=original_render(c,*args,**kwargs)
        if not hasattr(c,"auto"):return html
        html=html.replace("Manual paper workflow","Automatic fixture refresh · paper workflow")
        html=html.replace("Manual execution only","Automatic fixture refresh")
        html=html.replace("No automatic history import, grade approval, restore, booking, or scheduling is exposed.","Automatic collection only; no automatic history import, grade approval, restore, or booking.")
        marker='<section class="panel" id="operations">'
        return html.replace(marker,panel(c)+marker,1) if marker in html else html
    d.v3.Centre=AutoCentre;d.v3.render=render
    return instances

def serve(minutes,port):
    import paper_dashboard_v4_repaired as d
    # Keep the current V4 prospective monitoring dashboard if installed;
    # otherwise use the existing V3 over-1.5 dashboard when available.
    monitor=ROOT/"over15_accuracy_monitor_v4.py"
    if monitor.is_file():
        import over15_accuracy_monitor_v4 as runner
    else:
        import over15_consensus_v3 as runner
    instances=install(d,minutes)
    print(f"Automatic fixture refresh: every {minutes} minutes | startup refresh in about 5 seconds",flush=True)
    try:runner.serve(port)
    finally:
        for c in instances:c.stop_auto()

def selftest():
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    with TemporaryDirectory() as td:
        db=Path(td)/"f.db";stamp=datetime(2026,12,23,10,tzinfo=UTC)
        with closing(sqlite3.connect(db)) as c,c:
            c.execute("CREATE TABLE fixtures(status text,kickoff_utc text,updated_at text)")
            for hours,minutes,status in ((1,5,"not start"),(26,70,"not start"),(-1,5,"not start"),(2,5,"finished")):
                c.execute("INSERT INTO fixtures VALUES (?,?,?)",(status,(stamp+timedelta(hours=hours)).isoformat(),(stamp-timedelta(minutes=minutes)).isoformat()))
        counts=fixture_counts(db,stamp)
        assert counts["total"]==2 and counts["today"]==counts["tomorrow"]==1
        assert counts["fresh"]==counts["stale"]==1
        a=AutoState(10);a.starting("test")
        assert a.info()[1]==float("inf")
        a.completed(True,"test")
        success=a.info()[2];assert success and a.info()[1]>time.monotonic()+590
        a.completed(False,"test");assert a.info()[2]==success
        assert "Fresh fixture records" in panel(SimpleNamespace(db=db,auto=a))
    print("PASS: WAT fixture windows, stale counts, refresh cadence and failure status (synthetic).")

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);g=p.add_mutually_exclusive_group(required=True)
    g.add_argument("--serve",action="store_true");g.add_argument("--self-test",action="store_true")
    p.add_argument("--interval",type=int,default=10,help="Refresh interval in minutes (5–25)")
    p.add_argument("--port",type=int,default=8770)
    a=p.parse_args()
    if not 5<=a.interval<=25:p.error("interval must be 5–25 minutes")
    if not 1024<=a.port<=65535:p.error("invalid port")
    if a.self_test:selftest()
    else:serve(a.interval,a.port)
