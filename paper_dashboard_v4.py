"""Local V4: V3 controls + reviewed booking-code sharing, never stake placement.
Run from project root. Existing model and booking module are unchanged.
"""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from math import isfinite, prod
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import os, re, secrets, sqlite3
import paper_dashboard_v3 as v3

ROOT = Path(__file__).resolve().parent
LABELS = {'over15': ('Over/Under','Over 1.5','Under 1.5'), 'home_win': ('1X2','Home','Draw','Away'), 'away_win': ('1X2','Away','Home','Draw')}
EXPECTED = {'over15': ('18','total=1.5','12'), 'home_win': ('1','','1'), 'away_win': ('1','','3')}
MODES = {'over15':'Over 1.5', 'core':'Core straight wins', 'longshot':'Longshot straight wins'}
TTL = timedelta(minutes=5)
UTC = timezone.utc

def utc(): return datetime.now(UTC)
def ts(x):
    d=datetime.fromisoformat(x.replace('Z','+00:00'))
    return d.astimezone(UTC) if d.tzinfo else d.replace(tzinfo=UTC)
def require(ok,msg):
    if not ok: raise ValueError(msg)
def valid_price(x): return type(x) in (int,float) and isfinite(x) and x>1

def fingerprints(root):
    return tuple(sha256((root/'src'/n).read_bytes()).hexdigest() for n in ('model.py','fixture_identity.py','team_aliases.py','booking.py','normalize.py','config.py','core.py','longshot.py','sportybet.py'))

def dependencies():
    from src import model, config, core, longshot, booking, normalize, sportybet
    from src.fixture_identity import fixture_history_competition
    from src.collector import local_day_window_utc
    require(model.MODEL_VERSION=='hybrid_v2','Unexpected model version')
    require(booking._MARKET_MAP==EXPECTED,'Booking mapping changed; review source')
    return SimpleNamespace(model=model,config=config,core=core,longshot=longshot,booking=booking,normalize=normalize,client=sportybet.SportyBetClient,identity=fixture_history_competition,window=local_day_window_utc)

def market_prices(con,eid,kind,now,max_age):
    market,*labels=LABELS[kind]; rows=con.execute('SELECT selection,odds,captured_at FROM odds WHERE event_id=? AND market=?',(eid,market)).fetchall(); prices={}
    for label,price,stamp in rows:
        if label not in labels: continue
        if label in prices or not valid_price(price) or not now-timedelta(minutes=max_age)<=ts(stamp)<=now: return None
        prices[label]=float(price)
    return prices if set(prices)==set(labels) else None

def select_legs(rows, mode,d):
    # Match legacy selection policies; strict prices and canonical league cap in longshot.
    order=lambda r:(-r['probability'],r['event_id'],r['market'])
    if mode=='over15':
        return sorted((r for r in rows if r['market']=='over15' and r['probability']>=d.config.MIN_SELECTION_PROBABILITY),key=order)[:d.config.MAX_ACCA_LEGS], 'Existing Over 1.5 probability threshold and leg cap.'
    def one_per_fixture(lo,hi,cap=0):
        chosen=[]; seen=set(); leagues={}
        for r in sorted(rows,key=order):
            if r['market']=='over15' or not lo<=r['probability']<=hi or r['event_id'] in seen: continue
            k=r['competition_key']
            if cap>0 and leagues.get(k,0)>=cap: continue
            seen.add(r['event_id']); leagues[k]=leagues.get(k,0)+1; chosen.append(r)
        return chosen
    if mode=='core': return one_per_fixture(d.core.MIN_PROB,d.core.MAX_PROB)[:d.core.MAX_LEGS], 'Existing strict core probability band; no widening.'
    lo,hi=d.longshot.MIN_PROB,d.longshot.MAX_PROB
    while True:
        pool=one_per_fixture(lo,hi,getattr(d.config,'MAX_LEGS_PER_COMPETITION',1))
        if len(pool)>=d.longshot.MIN_LEGS_TARGET or (lo<=d.longshot.FLOOR_MIN and hi>=d.longshot.FLOOR_MAX): break
        lo=max(d.longshot.FLOOR_MIN,round(lo-d.longshot.WIDEN_STEP,2)); hi=min(d.longshot.FLOOR_MAX,round(hi+d.longshot.WIDEN_STEP,2))
    selected=[]
    for r in pool[:d.longshot.MAX_LEGS]:
        selected.append(r)
        if prod(x['odds'] for x in selected)>=d.longshot.DEFAULT_TARGET_ODDS: break
    note=f'Legacy longshot band {lo:.0%}–{hi:.0%}; target {d.longshot.DEFAULT_TARGET_ODDS:g}; no guarantee of reaching target.'
    return (selected if len(selected)>=5 else []),note

def preview(db,mode,day,d,now):
    require(mode in MODES and day in ('today','tomorrow','all'),'Invalid preview options')
    max_age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30')); require(1<=max_age<=1440,'Invalid snapshot age')
    offset={'today':0,'tomorrow':1,'all':None}[day]
    # Preserve legacy all-upcoming semantics: goals scans all eligible snapshots;
    # straight-win builders also use the configured window.
    window=d.window(offset) if offset is not None or mode!='over15' else None
    pool=[]
    with closing(v3.ro(db)) as c:
        c.execute('BEGIN')
        for r in d.model._analyse_at(c,now,max_age):
            p=r.get('probabilities')
            if r.get('status')!='modelled' or not p: continue
            eid=r['event_id']; f=c.execute('SELECT competition,home_team,away_team,kickoff_utc,raw_json,updated_at,status FROM fixtures WHERE event_id=?',(eid,)).fetchone()
            if not f: continue
            comp,h,a,k,raw,updated,status=f; start=ts(k)
            if status!='not start' or start<=now or not now-timedelta(minutes=max_age)<=ts(updated)<=now: continue
            if window and not window[0]<=start<window[1]: continue
            key=d.identity(raw)
            if not key: continue
            for kind in ('over15','home_win','away_win'):
                prob=p.get(kind)
                if type(prob) not in (int,float) or not isfinite(prob) or not 0<=prob<=1: continue
                prices=market_prices(c,eid,kind,now,max_age)
                if prices is None: continue
                selection=LABELS[kind][1]
                pool.append(dict(event_id=eid,competition=comp,competition_key=key,home_team=h,away_team=a,kickoff_utc=start.isoformat(),market=kind,selection=selection,probability=prob,odds=prices[selection],prices=prices))
    return select_legs(pool,mode,d)

def raw_prices(event,kind):
    mid,spec,oid=EXPECTED[kind]; market,*labels=LABELS[kind]
    ms=[m for m in event.get('markets',[]) if str(m.get('id'))==mid and (m.get('specifier') or '')==spec]
    require(len(ms)==1,'Market unavailable or duplicated')
    m=ms[0]; require(m.get('desc')==market and str(m.get('status'))=='0' and m.get('banned') is False,'Market not active')
    prices={}; ids=set()
    for o in m.get('outcomes',[]):
        label=o.get('desc'); ident=str(o.get('id')); price=float(o.get('odds'))
        require(label in labels and label not in prices and ident not in ids and str(o.get('isActive'))=='1' and valid_price(price),'Invalid live outcome')
        prices[label]=price; ids.add(ident)
        if label==labels[0]: require(ident==oid,'Outcome ID mismatch')
    require(set(prices)==set(labels),'Incomplete live market')
    return prices

def validate_live(legs,events,d,now):
    require(bool(legs),'No selections'); wanted={r['event_id'] for r in legs}; require(len(wanted)==len(legs),'Duplicate fixture')
    found={}
    for event in events:
        eid=event.get('eventId') or event.get('id')
        if eid not in wanted: continue
        require(eid not in found,'Duplicate live event'); found[eid]=event
    for r in legs:
        eid=r['event_id']; require(eid in found,'Reviewed fixture missing from provider response: '+eid)
        raw=found[eid]; x=d.normalize.normalize(raw)
        require(x['event_id']==eid and x['is_prematch'] and x['status']=='not start','Fixture is not upcoming: '+eid)
        require((x['home'],x['away'],x['competition'],d.identity(x['raw']))==(r['home_team'],r['away_team'],r['competition'],r['competition_key']),'Fixture identity changed: '+eid)
        require(ts(x['kickoff'])==ts(r['kickoff_utc']) and ts(x['kickoff'])>now,'Kickoff changed or passed: '+eid)
        require(raw_prices(raw,r['market'])==r['prices'],'Market prices changed: '+eid+'; collect and preview again')
    return True

@contextmanager
def guard(c):
    with c.mutex:
        require(not c.job or c.job['status']!='running','Another operation is running')
        with v3.daily.lock(c.root/'data'/'daily_paper_workflow.lock'):
            yield

def page(c,review=None,msg='',result=None):
    e=v3.e; token=e(c.token)
    html=f'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Prediction &amp; Booking | V4</title><style>{v3.CSS} table{{width:100%;border-collapse:collapse}}td,th{{padding:10px;text-align:left;border-bottom:1px solid var(--line)}}select,input{{padding:8px;border:1px solid var(--line);border-radius:6px}} .scroll{{overflow:auto}}</style></head><body><aside><div class="brand">Football Research<small>CONTROL CENTRE / V4</small></div><nav class="nav"><a href="/">Operations</a><a href="/analytics">Analytics</a><a href="/predictions">Prediction &amp; Booking</a></nav><div class="sidefoot">Local only · Manual review<br>No stake placement or scheduling</div></aside><main class="main"><header><div><div class="eyebrow">Hybrid V2 workspace</div><h1>Prediction &amp; Booking Centre</h1><p class="muted">Review stored predictions before requesting a share code.</p></div></header><section class="panel"><h2>Build preview</h2><p>First collect fixtures using Operations. Preview is read-only. No booking request is sent.</p><form method="post" action="/prediction-preview"><input type="hidden" name="token" value="{token}"><label>Strategy <select name="mode">'''
    html+=''.join(f'<option value="{k}">{e(v)}</option>' for k,v in MODES.items())
    html+='''</select></label> <label>Window <select name="day"><option value="today">Today (local)</option><option value="tomorrow">Tomorrow (local)</option><option value="all">All upcoming</option></select></label> <button>Preview predictions</button></form><p class="muted">Draw and double chance remain analytics-only. Longshot uses the original strategy defaults. No guarantee of winning or profitability.</p></section>'''
    if msg: html+=f'<section class="panel"><p>{e(msg)}</p></section>'
    if review:
        legs=review['legs']; html+=f'<section class="panel"><h2>{e(MODES[review["mode"]])} · {e(review["day"])} · {len(legs)} selections</h2><p>{e(review["note"])}</p>'
        if legs:
            html+=f'<p>Combined snapshot odds: {prod(r["odds"] for r in legs):.2f} · Individual probabilities are estimates; joint probability is not established.</p><div class="scroll"><table><thead><tr><th>Fixture</th><th>Kickoff UTC</th><th>Selection</th><th>Probability</th><th>Odds</th></tr></thead><tbody>'
            for r in legs: html+=f'<tr><td>{e(r["home_team"])} vs {e(r["away_team"])}<br><small>{e(r["competition_key"])}</small></td><td>{e(r["kickoff_utc"])}</td><td>{e(r["selection"])}</td><td>{r["probability"]:.2%}</td><td>{r["odds"]:.2f}</td></tr>'
            html+=f'''</tbody></table></div><p>Preview expires in five minutes. Submission fetches current provider markets and rejects changed prices or fixture identities.</p><form method="post" action="/prediction-share"><input type="hidden" name="token" value="{token}"><input type="hidden" name="review" value="{e(review['id'])}"><label><input type="checkbox" name="confirm" value="yes" required> I reviewed these exact selections and want a share code only.</label> <button>Generate SportyBet code</button></form>'''
        else: html+='<p>No qualifying fresh selections. Collect fixtures or choose a different date.</p>'
        html+='</section>'
    if result: html+=f'<section class="panel"><h2>Provider share code</h2><input readonly aria-label="Booking code" value="{e(result["shareCode"])}"><p>Select and copy this code. No bet was placed by this application.</p></section>'
    return html+'</main></body></html>'

def handler(c,port):
    Base=v3.handler_for(c,port)
    class H(Base):
        def send_body(self,code,body,kind='text/html; charset=utf-8'):
            if self.command=='GET' and urlsplit(self.path).path=='/' and code==200:
                body=body.replace('<a href="/analytics">Read-only analytics</a>','<a href="/analytics">Read-only analytics</a><a href="/predictions">Prediction &amp; Booking</a>').replace('CONTROL CENTRE / V3','CONTROL CENTRE / V4').replace('No booking or Telegram','Share codes via separate reviewed page')
            return super().send_body(code,body,kind)
        def do_GET(self):
            if self.path=='/predictions':
                if not self.valid_host(): return self.send_body(403,'Forbidden host','text/plain')
                return self.send_body(200,page(c))
            return super().do_GET()
        def do_POST(self):
            if self.path not in ('/prediction-preview','/prediction-share'): return super().do_POST()
            if self.reject_bad_origin(): return
            try:
                require(self.headers.get_content_type()=='application/x-www-form-urlencoded' and not self.headers.get('Transfer-Encoding') and len(self.headers.get_all('Content-Length',[]))==1,'Invalid form')
                n=int(self.headers['Content-Length']); require(1<=n<=4096,'Invalid body size'); self.connection.settimeout(10)
                f=parse_qs(self.rfile.read(n).decode(),strict_parsing=True,max_num_fields=5); require(all(len(v)==1 for v in f.values()),'Duplicate fields'); f={k:v[0] for k,v in f.items()}
                require(secrets.compare_digest(f.get('token',''),c.token),'Invalid token')
                with guard(c):
                    if self.path=='/prediction-preview':
                        require(set(f)=={'token','mode','day'},'Invalid fields'); d=dependencies(); now=utc(); hashes=fingerprints(c.root); legs,note=preview(c.db,f['mode'],f['day'],d,now)
                        require(hashes==fingerprints(c.root),'Source changed during preview')
                        require(hashes==getattr(c,'startup_hashes',hashes),'Source changed since server launch; restart V4')
                        c.review=dict(id=secrets.token_urlsafe(24),created=now,hashes=hashes,legs=legs,note=note,mode=f['mode'],day=f['day']); body=page(c,c.review)
                    else:
                        require(set(f)=={'token','review','confirm'} and f['confirm']=='yes','Explicit confirmation required')
                        r=getattr(c,'review',None); require(r and secrets.compare_digest(f['review'],r['id']),'Preview missing or already used'); c.review=None
                        now=utc(); require(timedelta(0)<=now-r['created']<=TTL and now.date()==r['created'].date(),'Preview expired; create another')
                        require(r['hashes']==fingerprints(c.root)==getattr(c,'startup_hashes',r['hashes']),'Source changed; restart V4'); d=dependencies()
                        # Rebuild from current stored snapshot to detect all changed selections/probabilities.
                        legs,_=preview(c.db,r['mode'],r['day'],d,now); require(legs==r['legs'] and legs,'Stored selections changed; create another preview')
                        events=d.client().upcoming(); now=utc(); require(now-r['created']<=TTL and now.date()==r['created'].date(),'Preview expired during live validation')
                        validate_live(legs,events,d,now); require(r['hashes']==fingerprints(c.root),'Source changed during validation')
                        # Exactly one request, no automatic retry. A network failure may leave a provider-side code.
                        result=d.booking.create_booking_code(legs); require(isinstance(result.get('shareCode'),str) and bool(result['shareCode'].strip()),'Provider did not return a share code')
                        body=page(c,msg='Provider accepted the reviewed selections.',result=result)
                return self.send_body(200,body)
            except Exception as exc: return self.send_body(409,page(c,msg='STOPPED: '+str(exc)))
    return H

def self_test():
    import copy
    from tempfile import TemporaryDirectory
    from http.client import HTTPConnection
    from urllib.parse import urlencode
    from unittest.mock import patch
    import threading
    now=datetime(2026,12,14,12,tzinfo=UTC); start=(now+timedelta(hours=2)).isoformat()
    raw={'eventId':'e','markets':[dict(id='18',specifier='total=1.5',desc='Over/Under',status=0,banned=False,outcomes=[dict(id='12',desc='Over 1.5',odds='1.5',isActive=1),dict(id='13',desc='Under 1.5',odds='2.5',isActive=1)])]}
    d=SimpleNamespace(normalize=SimpleNamespace(normalize=lambda x:dict(event_id='e',home='A',away='B',competition='League',kickoff=start,status='not start',is_prematch=True,raw='raw')),identity=lambda x:'League')
    leg=dict(event_id='e',home_team='A',away_team='B',competition='League',competition_key='League',kickoff_utc=start,market='over15',selection='Over 1.5',probability=.75,odds=1.5,prices={'Over 1.5':1.5,'Under 1.5':2.5})
    assert validate_live([leg],[raw],d,now)
    def rejects(fn):
        try: fn()
        except ValueError: return
        raise AssertionError('Unsafe state accepted')
    for field,value in [('status',2),('banned',True)]:
        x=copy.deepcopy(raw); x['markets'][0][field]=value; rejects(lambda:validate_live([leg],[x],d,now))
    for field,value in [('odds','1.6'),('id','99'),('isActive',0)]:
        x=copy.deepcopy(raw); x['markets'][0]['outcomes'][0][field]=value; rejects(lambda:validate_live([leg],[x],d,now))
    rejects(lambda:validate_live([leg],[],d,now)); rejects(lambda:validate_live([leg],[raw],d,now+timedelta(hours=3)))
    rejects(lambda:validate_live([leg,leg],[raw],d,now))
    with TemporaryDirectory() as t:
        root=Path(t); (root/'data').mkdir(); c=v3.Centre(root)
        with closing(sqlite3.connect(c.db)) as db:
            db.execute('CREATE TABLE odds(event_id,market,selection,odds,captured_at)'); db.executemany('INSERT INTO odds VALUES(?,?,?,?,?)',[('e','Over/Under',k,v,now.isoformat()) for k,v in leg['prices'].items()]); db.commit()
            assert market_prices(db,'e','over15',now,30)==leg['prices']; assert market_prices(db,'e','over15',now+timedelta(minutes=31),30) is None
        assert 'Preview predictions' in page(c)
        s=ThreadingHTTPServer(('127.0.0.1',0),BaseHTTPRequestHandler); s.RequestHandlerClass=handler(c,s.server_port); th=threading.Thread(target=s.serve_forever,daemon=True); th.start()
        try:
            with closing(HTTPConnection('127.0.0.1',s.server_port,timeout=3)) as h:
                h.request('GET','/predictions'); r=h.getresponse(); assert r.status==200; r.read()
            with closing(HTTPConnection('127.0.0.1',s.server_port,timeout=3)) as h:
                h.request('POST','/prediction-share','token=bad',{'Origin':'http://evil.example','Content-Type':'application/x-www-form-urlencoded'}); r=h.getresponse(); assert r.status==403; r.read()
            # Full simulated POST flow with the real HTTP handler; no external calls.
            calls=[]
            live=copy.deepcopy(raw)
            d.client=lambda:SimpleNamespace(upcoming=lambda:[live])
            d.booking=SimpleNamespace(create_booking_code=lambda legs: calls.append(legs) or {'shareCode':'SYNTHETIC'})
            start_live=(utc()+timedelta(hours=2)).isoformat()
            live_leg=dict(leg,kickoff_utc=start_live)
            d.normalize.normalize=lambda x:dict(event_id='e',home='A',away='B',competition='League',kickoff=start_live,status='not start',is_prematch=True,raw='raw')
            def post(path,fields,headers=None):
                with closing(HTTPConnection('127.0.0.1',s.server_port,timeout=3)) as h:
                    h.request('POST',path,urlencode(fields),headers if headers is not None else {'Origin':f'http://127.0.0.1:{s.server_port}','Content-Type':'application/x-www-form-urlencoded'}); r=h.getresponse(); return r.status,r.read().decode()
            module=__import__(__name__)
            with patch.object(module,'dependencies',return_value=d), patch.object(module,'fingerprints',return_value=('hash',)), patch.object(module,'preview',return_value=([live_leg],'test')):
                fields=dict(token=c.token,mode='over15',day='all')
                same={'Origin':'null','Sec-Fetch-Site':'same-origin','Content-Type':'application/x-www-form-urlencoded'}
                assert post('/prediction-preview',fields,dict(same,**{'Sec-Fetch-Site':'cross-site'}))[0]==403
                assert post('/prediction-preview',fields,dict(same,Origin='http://evil.example'))[0]==403
                assert post('/prediction-preview',fields,dict(same,Referer='http://evil.example/'))[0]==403
                assert post('/prediction-preview',dict(fields,token='bad'),same)[0]==409 and not calls
                assert post('/prediction-preview',fields,same)[0]==200 and not calls
                assert post('/prediction-preview',fields,{'Sec-Fetch-Site':'same-origin','Content-Type':'application/x-www-form-urlencoded'})[0]==200 and not calls
                assert post('/prediction-preview',fields)[0]==200 and not calls
                payload=dict(token=c.token,review=c.review['id'],confirm='no')
                assert post('/prediction-share',payload)[0]==409 and not calls
                payload['confirm']='yes'
                live['markets'][0]['outcomes'][0]['odds']='1.6'
                assert post('/prediction-share',payload)[0]==409 and not calls
                live['markets'][0]['outcomes'][0]['odds']='1.5'
                assert post('/prediction-preview',dict(token=c.token,mode='over15',day='all'))[0]==200
                payload['review']=c.review['id']
                status,body=post('/prediction-share',payload); assert status==200 and 'SYNTHETIC' in body and len(calls)==1
                assert post('/prediction-share',payload)[0]==409 and len(calls)==1
        finally: s.shutdown(); s.server_close(); th.join()
    print('V4 tests passed: active complete market, price and outcome ID changes, missing/duplicate fixtures, kickoff, stale price, local HTTP, cross-origin rejection, confirmation, changed-price rejection and single-use mocked submission. No provider calls.')

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__); g=p.add_mutually_exclusive_group(required=True); g.add_argument('--self-test',action='store_true'); g.add_argument('--serve',action='store_true'); p.add_argument('--port',type=int,default=8768); a=p.parse_args()
    if a.self_test: self_test()
    else:
        require(1024<=a.port<=65535,'Invalid port'); c=v3.Centre(ROOT)
        c.startup_hashes=fingerprints(ROOT); dependencies(); require(c.startup_hashes==fingerprints(ROOT),'Source changed during startup')
        with ThreadingHTTPServer(('127.0.0.1',a.port),handler(c,a.port)) as s:
            print(f'Control Centre V4 (origin fix 2): http://127.0.0.1:{a.port}/ | Ctrl+C to stop',flush=True)
            try: s.serve_forever()
            except KeyboardInterrupt: pass
        c.wait()
