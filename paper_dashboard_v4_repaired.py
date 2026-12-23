"""Local V4: V3 controls + reviewed booking-code sharing, never stake placement.
Run from project root. Existing model and booking module are unchanged.
"""
import argparse
from contextlib import closing, contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from math import exp, isfinite, log, prod, sqrt
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import json, os, re, secrets, sqlite3
import ipaddress
import sys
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
    html=f'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Prediction &amp; Booking | V4</title><style>{v3.CSS} table{{width:100%;border-collapse:collapse}}td,th{{padding:10px;text-align:left;border-bottom:1px solid var(--line)}}select,input{{padding:8px;border:1px solid var(--line);border-radius:6px}} .scroll{{overflow:auto}}</style></head><body><aside><div class="brand">Football Research<small>CONTROL CENTRE / V4 REPAIRED</small></div><nav class="nav"><a href="/">Operations</a><a href="/analytics">Analytics</a><a href="/predictions">Prediction &amp; Booking</a><a href="/expanded">Private expanded leagues</a></nav><div class="sidefoot">Local only · Manual review<br>No stake placement or scheduling</div></aside><main class="main"><header><div><div class="eyebrow">Hybrid V2 workspace</div><h1>Prediction &amp; Booking Centre</h1><p class="muted">Review stored predictions before requesting a share code.</p></div></header><section class="panel pro-build"><h2>Build preview</h2><p>First collect fixtures using Operations. Preview is read-only. No booking request is sent.</p><form method="post" action="/prediction-preview"><input type="hidden" name="token" value="{token}"><label>Strategy <select name="mode">'''
    html+=''.join(f'<option value="{k}">{e(v)}</option>' for k,v in MODES.items())
    html+='''</select></label> <label>Window <select name="day"><option value="today">Today (local)</option><option value="tomorrow">Tomorrow (local)</option><option value="all">All upcoming</option></select></label> <button>Preview predictions</button></form><p class="muted">Draw and double chance remain analytics-only. Longshot uses the original strategy defaults. No guarantee of winning or profitability.</p></section>'''
    if msg: html+=f'<section class="panel pro-notice{" good" if result else ""}"><p>{e(msg)}</p></section>'
    if review:
        legs=review['legs']; html+=f'<section class="panel pro-fixtures"><h2>{e(MODES[review["mode"]])} · {e(review["day"])} · {len(legs)} selections</h2><p>{e(review["note"])}</p>'
        if legs:
            html+=pro_tiles([('Selections',len(legs)),('Combined snapshot odds',f'{prod(r["odds"] for r in legs):.2f}')])+f'<p class="muted">Individual probabilities are estimates; joint probability is not established.</p><div class="scroll"><table><thead><tr><th>Fixture</th><th>Kickoff UTC</th><th>Selection</th><th>Probability</th><th>Odds</th></tr></thead><tbody>'
            for r in legs: html+=f'<tr><td>{e(r["home_team"])} vs {e(r["away_team"])}<br><small>{e(r["competition_key"])}</small></td><td>{pro_time(r["kickoff_utc"])}</td><td>{e(r["selection"])}</td><td><span class="pro-estimate"><b>{r["probability"]:.2%}</b></span></td><td>{r["odds"]:.2f}</td></tr>'
            html+=f'''</tbody></table></div><p>Preview expires in five minutes. Submission fetches current provider markets and rejects changed prices or fixture identities.</p><form method="post" action="/prediction-share"><input type="hidden" name="token" value="{token}"><input type="hidden" name="review" value="{e(review['id'])}"><div class="pro-review-actions"><label><input type="checkbox" name="confirm" value="yes" required> I reviewed these exact selections and want a share code only.</label> <button>Generate SportyBet code</button></div></form>'''
        else: html+='<p>No qualifying fresh selections. Collect fixtures or choose a different date.</p>'
        html+='</section>'
    if result: html+=f'<section class="pro-booking-code"><h2>Provider share code</h2><input readonly aria-label="Booking code" value="{e(result["shareCode"])}"><p>Select and copy this code. No bet was placed by this application.</p></section>'
    return html+'</main></body></html>'

def private_identity(raw, identity, research):
    country,cat,tour,tid=identity.fixture_identity(raw)
    target=(country,tour)
    expected=research.PROVIDER_IDS.get(target)
    if target not in research.EXPANSION_SHORTLIST or not expected or (cat,tid)!=('sr:category:'+expected[0],'sr:tournament:'+expected[1]):
        return None
    return ' | '.join((country,tour,cat,tid))


def private_snapshot(root, db, d, now):
    """Reuse the screened research path, with no mutation of production analyse()."""
    import league_research as lr
    import research_challenger_check as check
    import research_models_v3 as research
    from src import fixture_identity as identity
    require(lr.ROOT.resolve()==root.resolve(),'Unexpected research module path')
    sources=lr.trial_hashes(); hashes=fingerprints(root)
    require(d.model.MODEL_VERSION=='hybrid_v2','Unexpected production model')
    require(lr.DB.is_file(),'Research archive missing; run the existing league research download first')
    age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'))
    require(1<=age<=1440,'Invalid snapshot age')
    with closing(lr.db_open(lr.DB)) as con, closing(lr.db_open(db)) as pc:
        con.execute('BEGIN'); pc.execute('BEGIN')
        require(con.execute('PRAGMA integrity_check').fetchone()[0]=='ok','Research archive integrity failure')
        data=lr.latest(con)
        summary=lr.backtest(con,data=data,selected=lr.EXPANSION_SHORTLIST,verbose=False)
        screen,_=lr.expansion_screen(summary)
        original=d.model._analyse_at(pc,now,age)
        provisional,counts,_=lr.trial_prepare({t:data[t] for t in screen if t in data},pc,identity,d.model,research.Dynamic,check.predict,now,age,{},sources)
        rows=lr.expansion_rows(provisional,original,screen,pc,d.model._market_probability)
        provisional_by_id={x['event_id']:x for x in provisional}
        items=[]
        for row in rows:
            eid=row['event_id']; p=provisional_by_id[eid]
            f=pc.execute('SELECT competition,home_team,away_team,kickoff_utc,raw_json,updated_at,status FROM fixtures WHERE event_id=?',(eid,)).fetchone()
            if not f: continue
            comp,h,a,k,raw,up,status=f
            key=private_identity(raw,identity,lr)
            require(key and key==' | '.join((p['country'],p['competition'],p['category_id'],p['tournament_id'])),'Research fixture identity mismatch')
            require((h,a,ts(k).isoformat(),raw)==(p['home'],p['away'],p['kickoff_utc'],p['fixture_raw_json']),'Stored fixture differs from research snapshot')
            require(status=='not start' and ts(k)>now and now-timedelta(minutes=age)<=ts(up)<=now,'Stale private fixture')
            item={'event_id':eid,'fixture':row['fixture'],'league':' | '.join(row['league']),'kickoff_utc':row['kickoff_utc'],
                  'canonical_home':p['canonical_home'],'canonical_away':p['canonical_away'],'forecast':{},'choices':{}}
            for group,info in row['market_groups'].items():
                item['forecast'].update(info['forecast'])
                if not info['complete_market']: continue
                for kind,prob in info['forecast'].items():
                    if kind not in LABELS: continue # draw is analytic only in the existing booking module
                    if not (type(prob) in (int,float) and isfinite(prob) and 0<=prob<=1): continue
                    try:
                        prices=market_prices(pc,eid,kind,now,age)
                        if prices is None or prices!=raw_prices(json.loads(raw),kind): continue
                    except (ValueError,TypeError,KeyError,OverflowError): continue
                    selection=LABELS[kind][1]
                    item['choices'][kind]=dict(event_id=eid,competition=comp,competition_key=key,home_team=h,away_team=a,
                        kickoff_utc=p['kickoff_utc'],market=kind,selection=selection,probability=prob,odds=prices[selection],prices=prices,
                        canonical_home=p['canonical_home'],canonical_away=p['canonical_away'],history_sha256=p['history_sha256'],identity_status='user_review_required')
            items.append(item)
        require(sources==lr.trial_hashes() and hashes==fingerprints(root),'Sources changed during expansion preview')
    return dict(items=items,baseline=sum(x.get('status')=='modelled' for x in original),counts=dict(counts),
                sources=sources,hashes=hashes,screened=len(screen),credit=lr.CREDIT)


def private_evidence(value):
    # An external reference is an attestation by the local user, not a URL we
    # fetch, an independently verified claim, or a persistent alias approval.
    require(isinstance(value,str),'Invalid identity reference')
    value=value.strip()
    if not value: return ''  # manual identity attestation is required even without a link
    require(len(value)<=2048 and not any(ord(ch)<33 or ord(ch)==127 for ch in value),'Use a valid HTTPS reference or leave the optional field blank')
    u=urlsplit(value)
    require(u.scheme=='https' and bool(u.hostname) and not u.username and not u.password,'Use a valid HTTPS reference or leave the optional field blank')
    return value


def private_choose(items, fields, max_legs):
    expected={'token','review','confirm'} | {f'{name}{i}' for i in range(len(items)) for name in ('pick','proof')}
    require(set(fields)==expected and fields['confirm']=='yes','Confirm verified identities and use the displayed fixture form')
    legs=[]; evidence={}; events=set()
    require(type(max_legs) is int and 1<=max_legs<=100,'Invalid configured leg cap')
    for i,item in enumerate(items):
        pick=fields[f'pick{i}']; proof=fields[f'proof{i}']
        if pick=='none': continue
        require(pick in item['choices'],'Unavailable or unscreened selection')
        leg=item['choices'][pick]
        require(leg['event_id']==item['event_id'] and leg['event_id'] not in events,'Duplicate or changed fixture')
        try: evidence[leg['event_id']]=private_evidence(proof)
        except ValueError as exc: raise ValueError(f"{item['fixture']}: {exc}") from exc
        events.add(leg['event_id']); legs.append(leg)
    require(1<=len(legs)<=max_legs,f'Select 1 to {max_legs} unique fixtures')
    return legs,evidence


def private_recheck(review, snapshot):
    require(review['sources']==snapshot['sources'] and review['hashes']==snapshot['hashes'],'Sources changed; preview again')
    available={item['event_id']:item['choices'] for item in snapshot['items']}
    legs=[]
    for old in review['legs']:
        new=available.get(old['event_id'],{}).get(old['market'])
        require(new==old,'Reviewed market, identity, prices or forecast changed; preview again')
        legs.append(new)
    require(legs and len({x['event_id'] for x in legs})==len(legs),'No selections or duplicate fixture')
    return legs


def private_page(c, state=None, msg='', result=None, submitted=None):
    e=v3.e; token=e(c.token)
    html=f'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Private League Expansion</title><style>{v3.CSS} .scroll{{overflow:auto}} table{{width:100%;border-collapse:collapse}} th,td{{padding:10px;text-align:left;border-bottom:1px solid var(--line);vertical-align:top}} select,input{{padding:8px;border:1px solid var(--line);border-radius:6px}} .privateproof{{width:190px;max-width:100%}}</style></head><body><aside><div class="brand">Football Research<small>PRIVATE EXPANSION</small></div><nav class="nav"><a href="/">Operations</a><a href="/analytics">Analytics</a><a href="/predictions">Original Prediction &amp; Booking</a><a href="/expanded">Private expanded leagues</a></nav><div class="sidefoot">Personal use · No Telegram<br>Manual identity review</div></aside><main class="main"><header><div><div class="eyebrow">Hybrid V2 / private</div><h1>Expanded league predictions</h1><p class="muted">Historical-screened markets only. Live performance is not established.</p></div></header><section class="panel pro-build"><h2>Fixture preview</h2><p>Data by football-charts.com. Personal use only. This does not change the original model, automated selectors, paper logs or Telegram.</p><form method="post" action="/expanded-preview"><input type="hidden" name="token" value="{token}"><button>Preview expanded fixtures</button></form><p class="muted">Collect fixtures through Operations first. Review identities against an official fixture listing and club identity evidence before choosing a selection.</p></section>'''
    if msg: html+=f'<section class="panel pro-notice{" good" if result else ""}"><p>{e(msg)}</p></section>'
    if state and state['stage']=='choose':
        s=state['snapshot']; items=s['items']; eligible=sum(bool(x['choices']) for x in items); submitted=submitted or {}
        html+='<section class="panel pro-coverage pro-fixtures"><h2>Fixture coverage</h2>'+pro_tiles([('Original production',s['baseline']),('Provisional expanded',len(items)),('Fixtures with fresh markets',eligible),('Screened leagues',s['screened'])])+'<p>All new identities are provisional. No selections are preselected. Draw is shown for analysis only. Verify every selected fixture manually and tick the confirmation below. Reference links are optional; the dashboard does not verify them.</p>'
        if items:
            html+=f'<form method="post" action="/expanded-review"><input type="hidden" name="token" value="{token}"><input type="hidden" name="review" value="{e(state["id"])}"><div class="scroll"><table><thead><tr><th>Fixture / historical names</th><th>Kickoff UTC</th><th>Model estimates</th><th>Selection / snapshot price</th><th>Reference (optional)</th></tr></thead><tbody>'
            for i,x in enumerate(items):
                probs='<div class="pro-estimates">'+''.join(f'<span class="pro-estimate">{e(LABELS[k][1] if k in LABELS else "Draw")}<b>{p:.1%}</b></span>' for k,p in x['forecast'].items())+'</div>'
                prior=submitted.get(f'pick{i}','none')
                proof=submitted.get(f'proof{i}','')[:2048]
                html+=f'<tr><td>{e(x["fixture"])}<br><small>{e(x["league"])}<br>History: {e(x["canonical_home"])} vs {e(x["canonical_away"])}</small></td><td>{pro_time(x["kickoff_utc"])}</td><td>{probs}</td><td><select name="pick{i}" aria-label="Selection for {e(x["fixture"])}"><option value="none">No selection</option>'
                for k,leg in x['choices'].items(): html+=f'<option value="{e(k)}"{" selected" if prior==k else ""}>{e(leg["selection"])} @ {leg["odds"]:.2f}</option>'
                html+=f'</select></td><td><input class="privateproof" name="proof{i}" type="text" inputmode="url" maxlength="2048" value="{e(proof)}" placeholder="Optional HTTPS link" aria-label="Identity reference for {e(x["fixture"])}"></td></tr>'
            html+='</tbody></table></div><div class="pro-review-actions"><p><label><input type="checkbox" name="confirm" value="yes" required> I manually checked the actual fixture, competition, kickoff and both historical team identities for every selected match. I understand that these identities remain provisional and the application has not independently verified my checks or links.</label></p><button>Review selected fixtures</button></div></form>'
        else: html+='<p>No current screened fixtures. Check the history cutoff and refresh fixtures.</p>'
        html+='</section>'
    if state and state['stage']=='share':
        legs=state['legs']; evidence=state['evidence']
        html+='<section class="panel pro-fixtures"><h2>Final private review</h2>'+pro_tiles([('Selections',len(legs)),('Combined snapshot odds',f'{prod(x["odds"] for x in legs):.2f}')])+'<p>Identity checks are manually attested by you, not independently verified by the application. Optional references are user supplied.</p><div class="scroll"><table><thead><tr><th>Fixture / historical names</th><th>Selection</th><th>Model estimate</th><th>Price</th><th>Manual check / optional reference</th></tr></thead><tbody>'
        for x in legs:
            html+=f'<tr><td>{e(x["home_team"])} vs {e(x["away_team"])}<br><small>{e(x["canonical_home"])} vs {e(x["canonical_away"])}</small></td><td>{e(x["selection"])}</td><td>{x["probability"]:.1%}</td><td>{x["odds"]:.2f}</td><td>{e(evidence[x["event_id"]] or "Manually checked — no link supplied")}</td></tr>'
        html+=f'''</tbody></table></div><p>Submitting performs the same live kickoff, identity, market and price checks as the original booking page. A share code is not a placed bet. No guarantee of winning.</p><form method="post" action="/expanded-share"><input type="hidden" name="token" value="{token}"><input type="hidden" name="review" value="{e(state['id'])}"><div class="pro-review-actions"><label><input type="checkbox" name="confirm" value="yes" required> Generate a personal share code for these exact selections only.</label> <button>Generate SportyBet code</button></div></form></section>'''
    if result: html+=f'<section class="pro-booking-code"><h2>Provider share code</h2><input readonly aria-label="Booking code" value="{e(result["shareCode"])}"><p>No bet was placed by this application. Keep this result private.</p></section>'
    return html+'</main></body></html>'


def private_live_identity(raw):
    import league_research as lr
    from src import fixture_identity as identity
    return private_identity(raw,identity,lr)


def private_alive(state,now):
    require(state and timedelta(0)<=now-state['created']<=(timedelta(minutes=15) if state['stage']=='choose' else TTL) and now.date()==state['created'].date(),'Preview expired; create another')


# Presentation layer only: the original form endpoints, validation, data and
# security headers remain unchanged. No external assets or browser scripts.
PRO_CSS = '''
body.pro{--bg:#f3f5f8;--panel:#ffffff;--ink:#182535;--muted:#617083;--line:#e0e6ed;--accent:#087f68;--accent-strong:#056653;--soft:#e3f4ee;--nav:#10231f;--console:#10231f;--consoletext:#cde7da;--tablehead:#f5f8fa;--rowhover:#f3faf7;--field:#fff;--warn:#a25b10;--warnbg:#fff5e5;--sidebar:250px;--shadow:0 3px 14px #17322706;color-scheme:light;font:14px/1.55 "Segoe UI",system-ui,sans-serif;background:var(--bg);color:var(--ink);margin:0;overflow-x:hidden}
body.pro.dark{--bg:#101916;--panel:#182520;--ink:#e6eee9;--muted:#a4b6ae;--line:#304139;--accent:#5cd6a7;--accent-strong:#8de8c3;--soft:#21463a;--nav:#0b1713;--console:#0b1713;--consoletext:#c5dfd2;--tablehead:#202f29;--rowhover:#20352c;--field:#13201b;--warn:#f7c078;--warnbg:#402e1e;--shadow:none;color-scheme:dark}
.pro *{box-sizing:border-box}.pro a{color:inherit}.pro main,.pro section,.pro article,.pro div{min-width:0}
.pro aside.pro-side{position:fixed;inset:0 auto 0 0;width:var(--sidebar);height:100dvh;overflow-y:auto;background:var(--nav);border-right:1px solid #304a3c;color:#c5d8ce;padding:25px 17px 20px;z-index:5;display:flex;flex-direction:column}
.pro-brand{display:flex;gap:11px;align-items:center;text-decoration:none;padding:0 4px 25px;border-bottom:1px solid #304a3c;margin-bottom:18px;flex-shrink:0}
.pro-mark{background:#57d0a1;color:#10231f;border-radius:12px;width:39px;height:39px;display:grid;place-items:center;font-size:15px;font-weight:850;letter-spacing:-.065em;flex:0 0 39px}
.pro-brand-name{font-size:17px;line-height:1.2;letter-spacing:-.025em;color:#f4fbf8;font-weight:750}
.pro-brand-sub{display:block;font-size:11px;font-weight:450;letter-spacing:.02em;color:#9ab9a9;margin-top:5px}
.pro-group{margin:8px 0 18px}.pro-group-label{display:block;color:#83a394;font-size:10px;font-weight:700;letter-spacing:.10em;text-transform:uppercase;margin:0 7px 7px}
.pro-nav{display:flex;flex-direction:column;gap:4px}
.pro-nav a{display:flex;align-items:center;gap:11px;text-decoration:none;padding:10px 11px;border-radius:8px;font-size:13px;font-weight:600;color:#c5d8ce;border:1px solid transparent;line-height:1.35}
.pro-nav a:hover{background:#20382e;color:#fff}
.pro-nav a.active{background:#25483a;border-color:#3b6653;color:#e1fff0}
.pro-nav a.active .pro-icon{color:#75e3b7}
.pro-icon{font-size:16px;color:#9ebfae;min-width:18px;text-align:center;font-weight:650}
.pro-subnav{border-left:1px solid #365146;padding-left:8px;margin:0 0 0 13px}
.pro-subnav a{padding:7px 10px;font-size:12px;font-weight:500}
.pro-side-end{margin-top:auto;padding:16px 8px 0;border-top:1px solid #304a3c;color:#9ab9a9;font-size:11px}
.pro-side-end strong{display:block;color:#e5f3eb;font-size:12px;margin-bottom:3px}
.pro-dot{display:inline-block;background:#6fdbab;width:7px;height:7px;border-radius:50%;margin-right:6px;vertical-align:1px}
.pro .main{margin-left:var(--sidebar);padding:23px clamp(20px,3vw,44px) 48px;max-width:1850px;min-width:0}
.pro-topbar{display:flex;justify-content:space-between;align-items:center;gap:14px;margin:0 0 26px;padding-bottom:15px;border-bottom:1px solid var(--line);font-size:12px;color:var(--muted);font-weight:550;flex-wrap:wrap}
.pro-topbar strong{color:var(--ink);font-weight:700}.pro-topbar-actions{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.pro .pro-theme{display:inline-flex;align-items:center;gap:7px;border:1px solid var(--line);border-radius:8px;background:var(--panel);color:var(--ink);padding:7px 11px;text-decoration:none;font-size:12px;font-weight:600}
.pro .pro-theme:hover{border-color:var(--accent)}
.pro header{display:flex;align-items:flex-start;justify-content:space-between;gap:16px;flex-wrap:wrap;margin:0 0 25px}
.pro h1{font-size:clamp(27px,2.9vw,38px);line-height:1.14;letter-spacing:-.04em;margin:5px 0 8px;color:var(--ink);font-weight:750}
.pro h2{font-size:18px;font-weight:720;letter-spacing:-.018em;line-height:1.3;margin:0 0 12px}
.pro h3{font-size:15px;line-height:1.3;font-weight:700;margin:0 0 8px}
.pro .eyebrow{font-size:11px;letter-spacing:.095em;color:var(--accent);text-transform:uppercase;font-weight:750}
.pro p{margin:6px 0;line-height:1.55}.pro .muted,.pro small{color:var(--muted)}
.pro .panel,.pro .card,.pro .kpi,.pro .filterbox,.pro .action{background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow);min-width:0}
.pro .panel,.pro .filterbox{padding:23px;margin:0 0 18px;scroll-margin-top:20px}
.pro .panel-head{margin-bottom:15px}.pro .panel-head p{color:var(--muted);font-size:13px}
.pro .cards,.pro .kpis,.pro .pro-metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin-bottom:21px}
.pro .pro-metrics-pair{grid-template-columns:repeat(2,minmax(0,1fr))}
.pro .card,.pro .kpi,.pro .pro-metric{padding:18px 19px;min-height:100px}
.pro .pro-metric{background:var(--panel);border:1px solid var(--line);border-radius:11px;box-shadow:var(--shadow)}
.pro .card small,.pro .kpi span,.pro .pro-metric small{display:block;color:var(--muted);font-size:12px;font-weight:650;line-height:1.3}
.pro .card strong,.pro .kpi strong,.pro .pro-metric strong{display:block;font-size:clamp(24px,2.6vw,33px);font-weight:750;letter-spacing:-.04em;line-height:1.15;margin:8px 0 5px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.pro .kpi small{display:block;font-size:11px;line-height:1.4;color:var(--muted)}
.pro .kpi:nth-child(4),.pro .pro-metric:nth-child(3){background:var(--soft);border-color:var(--line)}
.pro .pro-coverage .pro-metrics{margin:16px 0}
.pro .actions{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:13px}
.pro .action{padding:17px;box-shadow:none;min-height:170px;display:flex;flex-direction:column}
.pro .action p{font-size:13px;color:var(--muted);margin:0 0 10px}
.pro .action form{margin-top:auto}
.pro .action label{display:block;margin:10px 0;font-size:12px;color:var(--muted)}
.pro .action button{width:100%;text-align:left;font-size:12px;padding:10px 12px}
.pro .action:nth-child(n+6) button{background:var(--panel);border-color:var(--line);color:var(--ink)}
.pro .action:nth-child(n+6) button:hover{border-color:var(--accent);color:var(--accent-strong)}
.pro button,.pro .btn{background:var(--accent);border:1px solid var(--accent);border-radius:8px;color:white;font:inherit;font-size:13px;font-weight:650;cursor:pointer;text-decoration:none;padding:10px 15px;display:inline-flex;align-items:center;justify-content:center;gap:7px;min-height:38px;transition:background .12s,border-color .12s}
.pro.dark button,.pro.dark .btn:not(.secondary){color:#0c2117}
.pro button:hover,.pro .btn:not(.secondary):hover{background:var(--accent-strong);border-color:var(--accent-strong)}
.pro button:disabled{cursor:not-allowed;opacity:.45}
.pro .secondary,.pro .btn.secondary{background:var(--panel);color:var(--ink);border:1px solid var(--line)}
.pro .secondary:hover{border-color:var(--accent)}
.pro .top,.pro .top-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.pro .note{background:var(--soft);color:var(--ink);border:1px solid var(--line);border-left:3px solid var(--accent);border-radius:8px;padding:13px 14px;font-size:12px;line-height:1.6;margin:0 0 16px}
.pro .status,.pro .pill{background:var(--soft);color:var(--accent-strong);padding:5px 10px;border-radius:999px;border:1px solid var(--line);font-size:12px;font-weight:650;display:inline-block}
.pro .danger,.pro .pro-notice{background:var(--warnbg);color:var(--warn);border:1px solid var(--line);border-left:3px solid var(--warn);border-radius:8px;padding:13px 15px}
.pro .pro-notice p{margin:0;font-weight:600;overflow-wrap:anywhere}
.pro .pro-notice.good{background:var(--soft);color:var(--ink);border-left-color:var(--accent)}
.pro form{min-width:0}.pro input:not([type=hidden]):not([type=checkbox]),.pro select{background:var(--field);color:var(--ink);border:1px solid var(--line);border-radius:8px;min-width:0;padding:9px 10px;font:inherit;font-size:13px;min-height:39px;max-width:100%}
.pro input[type=checkbox]{accent-color:var(--accent);width:15px;height:15px;vertical-align:-3px;margin-right:6px;cursor:pointer}
.pro .filters{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;align-items:end}
.pro .filters label{font-size:11px;color:var(--muted);font-weight:650;gap:6px}
.pro .filters .actions{display:flex;gap:8px;flex-wrap:wrap}.pro .filters .actions .btn{flex:1}
.pro .filter-title{margin-bottom:15px}.pro .filter-title h2{margin:0}
.pro .two{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;align-items:start}
.pro .two>.panel{min-width:0}
.pro .bar-row{margin:12px 0}.pro .track{height:9px;background:var(--line);border-radius:30px}.pro .track i{background:var(--accent);border-radius:30px}
.pro .table-wrap,.pro .scroll{overflow:auto;border:1px solid var(--line);border-radius:10px;max-width:100%;background:var(--panel);scrollbar-color:var(--muted) var(--tablehead);margin:12px 0}
.pro table{width:100%;border-collapse:separate;border-spacing:0;table-layout:auto;font-size:12px;font-variant-numeric:tabular-nums;color:var(--ink)}
.pro th,.pro td{padding:12px 13px;border-bottom:1px solid var(--line);vertical-align:middle;text-align:left}
.pro th{font-size:10px;font-weight:750;text-transform:uppercase;letter-spacing:.045em;background:var(--tablehead);color:var(--muted);white-space:nowrap}
.pro td{min-width:64px}.pro td:first-child{white-space:normal;font-weight:650;min-width:156px}
.pro tbody tr:hover td{background:var(--rowhover)}.pro tbody tr:last-child td{border-bottom:0}
.pro .pro-fixtures table{min-width:860px}.pro .pro-fixtures .scroll{max-height:58vh}
.pro .pro-fixtures th{position:sticky;top:0;z-index:1}
.pro .pro-fixtures td:first-child{min-width:205px;max-width:280px}
.pro .pro-fixtures td:nth-child(2){min-width:115px}.pro .pro-fixtures td small{display:block;font-size:11px;line-height:1.45;margin-top:4px;font-weight:450}
.pro .pro-fixtures select{width:100%;min-width:134px}.pro .pro-fixtures .privateproof{width:100%;min-width:142px}
.pro .pro-estimates{display:flex;flex-wrap:wrap;gap:5px;max-width:330px}
.pro .pro-estimate{display:inline-flex;align-items:center;gap:6px;padding:5px 7px;border-radius:6px;background:var(--tablehead);border:1px solid var(--line);font-size:11px;white-space:nowrap}
.pro .pro-estimate b{color:var(--accent-strong);font-weight:750}
.pro .pro-time{font-weight:650;white-space:nowrap}
.pro .fixture{border-color:var(--line)}.pro .fixture summary{padding:16px 8px;gap:12px}
.pro .fixture summary:hover{background:var(--rowhover)}
.pro .detail-meta>div{background:var(--tablehead);border:1px solid var(--line);border-radius:7px}
.pro .state{font-size:11px;padding:5px 8px}.pro.dark .state{background:#2b3832;color:#c1d1c8}
.pro.dark .state.future{background:#243b49;color:#a5d5f4}.pro.dark .state.pending,.pro.dark .state.review{background:#493924;color:#ffd28a}.pro.dark .state.graded{background:var(--soft);color:var(--accent)}
.pro .empty-state{background:var(--tablehead);border-color:var(--line);padding:36px 16px}.pro .empty-state strong{color:var(--ink)}
.pro .cal-chart text{fill:var(--muted)}.pro.dark .cal-chart line{stroke:#41554a}
.pro .log{background:var(--console);color:var(--consoletext);border-radius:10px;border:1px solid #284438;font-size:12px;padding:18px;line-height:1.65}
.pro .filelist{border:1px solid var(--line);border-radius:8px;padding:0 12px}
.pro .pro-build form[action$="-preview"]{display:flex;align-items:flex-end;gap:12px;flex-wrap:wrap;margin:15px 0}
.pro .pro-build form[action$="-preview"] label{display:flex;flex-direction:column;gap:5px;font-size:12px;color:var(--muted);font-weight:600}
.pro .pro-review-actions{background:var(--tablehead);border:1px solid var(--line);border-radius:9px;padding:13px 16px;margin:14px 0 0;display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap}
.pro .pro-review-actions p,.pro .pro-review-actions label{margin:0;font-size:13px;flex:1 1 350px}.pro .pro-review-actions button{flex-shrink:0}
.pro .pro-review-actions label{cursor:pointer}
.pro .pro-booking-code{border:1px solid var(--accent);background:var(--soft);border-radius:12px;padding:24px;margin-bottom:20px}
.pro .pro-booking-code input[readonly]{font-size:26px;letter-spacing:.14em;font-weight:750;max-width:100%;width:330px;color:var(--ink);padding:13px 16px;text-align:center}
.pro .footer{color:var(--muted)}
.pro a:focus-visible,.pro button:focus-visible,.pro input:focus-visible,.pro select:focus-visible,.pro summary:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
@media(max-width:1200px){.pro .main{padding:22px 24px 35px}.pro .cards,.pro .kpis,.pro .pro-metrics{grid-template-columns:repeat(2,minmax(0,1fr))}.pro .actions{grid-template-columns:repeat(2,minmax(0,1fr))}.pro .filters{grid-template-columns:repeat(2,minmax(0,1fr))}.pro .two{grid-template-columns:1fr}}
@media(max-width:800px){body.pro{--sidebar:0px}.pro aside.pro-side{position:static;width:100%;height:auto;padding:14px 15px;border-right:0;overflow:visible}.pro-brand{padding:0 2px 11px;margin-bottom:0;border:0}.pro-brand-sub{display:none}.pro-mark{height:32px;width:32px;flex-basis:32px;font-size:13px}.pro-brand-name{font-size:15px}.pro-group{margin:6px 0}.pro-group-label,.pro-subnav,.pro-side-end{display:none}.pro-nav{flex-direction:row;flex-wrap:wrap;gap:5px}.pro-nav a{padding:8px 9px;gap:7px;font-size:12px}.pro-icon{font-size:14px;min-width:13px}.pro .main{margin:0;padding:18px 15px 33px}.pro-topbar{margin-bottom:18px}.pro header{margin-bottom:18px}.pro .panel,.pro .filterbox{padding:15px}.pro .cards,.pro .kpis,.pro .pro-metrics{gap:9px}.pro .card,.pro .kpi,.pro .pro-metric{padding:14px;min-height:90px}.pro .pro-fixtures .scroll{max-height:65vh}.pro .pro-review-actions{padding:12px;gap:10px}.pro .pro-review-actions button{width:100%}.pro .fixture summary{grid-template-columns:minmax(0,1fr) 80px 14px;gap:8px}.pro .fixture-status{grid-row:2;grid-column:1}.pro .fixture-prob{grid-column:2;grid-row:1}.pro .chevron{grid-column:3;grid-row:1}}
@media(max-width:480px){.pro .actions,.pro .filters{grid-template-columns:1fr}.pro .card strong,.pro .kpi strong,.pro .pro-metric strong{font-size:26px}.pro .pro-build form[action$="-preview"] label{flex:1 1 100%}.pro .pro-build form[action$="-preview"] select{width:100%}}
'''

def pro_tiles(entries):
    e=v3.e
    return '<div class="pro-metrics'+(' pro-metrics-pair' if len(entries)==2 else '')+'">'+''.join(f'<article class="pro-metric"><small>{e(label)}</small><strong>{e(value)}</strong></article>' for label,value in entries)+'</div>'


def pro_time(value):
    try: return '<span class="pro-time">'+v3.e(ts(value).strftime('%d %b %Y'))+'</span><br><small>'+v3.e(ts(value).strftime('%H:%M UTC'))+'</small>'
    except (ValueError,TypeError,AttributeError): return v3.e(value)


def pro_theme_href(route,query,theme):
    # Preserve analytics filters while changing presentation only; form endpoints never change.
    from urllib.parse import urlencode
    try: pairs=parse_qs(query,keep_blank_values=True,max_num_fields=20)
    except ValueError: pairs={}
    pairs.pop('theme',None); pairs['theme']=[theme]
    return route+'?'+urlencode(pairs,doseq=True)


def professional_layout(body,route,query,theme):
    """Decorate already-rendered local HTML. Do not touch forms or action URLs."""
    if '<aside>' not in body or '</head>' not in body or '<main' not in body: return body
    e=v3.e
    active='match-results' if route.startswith('/match-results') else 'daily-two' if route.startswith('/daily-two') else 'analytics' if route=='/analytics' else 'predictions' if route.startswith('/prediction') else 'expanded' if route.startswith('/expanded') else 'draws' if route=='/draws' else 'intelligence' if route.startswith('/draw-intelligence') else 'connection' if route=='/connection-check' else 'operations'
    home='/?theme='+theme
    links=[('operations',home,'▦','Control centre'),('analytics','/analytics','▥','Performance'),('predictions','/predictions','▤','Predictions & booking'),('daily-two','/daily-two','◉','Daily 2 Odds'),('match-results','/match-results','▤','Match Results'),('expanded','/expanded','⊞','Expanded leagues'),('draws','/draws','≋','Full-time draw engine'),('intelligence','/draw-intelligence','◈','Draw Intelligence')]
    nav=lambda values: ''.join(f'<a href="{e(href)}"'+(' class="active" aria-current="page"' if active==key else '')+f'><span class="pro-icon" aria-hidden="true">{icon}</span>{e(label)}</a>' for key,href,icon,label in values)
    subs=[('','/#operations','·','Actions'),('','/#evidence','·','Historical evidence'),('','/#logs','·','System logs'),('','/#backups','·','Backups')]
    if active=='analytics': subs=[('','#fixtures','·','Fixture explorer'),('','#performance','·','Market performance'),('','#calibration','·','Calibration'),('','#competitions','·','Competitions'),('','#provenance','·','Evidence')]
    if active=='operations': subs=[(k,home+href[1:],icon,label) for k,href,icon,label in subs]
    show_sub=nav(subs) if active in ('analytics','operations') else ''
    aside='<aside class="pro-side"><a class="pro-brand" href="'+home+'"><span class="pro-mark" aria-hidden="true">FR</span><span class="pro-brand-name">Football Research<span class="pro-brand-sub">Local control centre</span></span></a><div class="pro-group"><span class="pro-group-label">Workspace</span><nav class="pro-nav" aria-label="Main navigation">'+nav(links)+'</nav></div>'
    if show_sub: aside+='<div class="pro-group"><span class="pro-group-label">On this page</span><nav class="pro-nav pro-subnav" aria-label="Page sections">'+show_sub+'</nav></div>'
    aside+='<div class="pro-group system"><span class="pro-group-label">System</span><nav class="pro-nav" aria-label="System">'+nav([('connection','/connection-check','◈','Connection check')])+'</nav></div><div class="pro-side-end"><strong><span class="pro-dot"></span>Local workspace</strong>Personal use · No Telegram</div></aside>'
    # Theme link on a POST response returns to the corresponding GET page;
    # no repeat submission or automatic share request is performed.
    target={'operations':'/','analytics':'/analytics','predictions':'/predictions','daily-two':'/daily-two','match-results':'/match-results','expanded':'/expanded','draws':'/draws','intelligence':'/draw-intelligence','connection':'/connection-check'}[active]
    label={'operations':'Control centre','analytics':'Performance','predictions':'Predictions & booking','daily-two':'Daily 2 Odds','match-results':'Match Results','expanded':'Expanded leagues','draws':'Full-time draw engine','intelligence':'Draw Intelligence','connection':'Connection check'}[active]
    if route=='/draw-intelligence-results':target=route;label='Draw results & performance'
    if route.startswith('/draw-intelligence-ethiopia'):target='/draw-intelligence-ethiopia';label='Ethiopian Draw Intelligence'
    toggle=e(pro_theme_href(target,query if route==target else '', 'light' if theme=='dark' else 'dark'))
    theme_control=('<a class="pro-theme" href="'+toggle+'">'+('☀ Light appearance' if theme=='dark' else '☾ Dark appearance')+'</a>') if route==target else ''
    bar=f'<div class="pro-topbar"><span>Workspace <span aria-hidden="true">/</span> <strong>{e(label)}</strong></span><div class="pro-topbar-actions">{theme_control}</div></div>'
    body=re.sub(r'<aside>.*?</aside>',lambda _:aside,body,count=1,flags=re.S)
    body=re.sub(r'<body(?:\s+class="[^"]*")?>',lambda _:f'<body class="pro {theme} pro-{active}">',body,count=1)
    body=body.replace('</head>','<style>'+PRO_CSS+'</style></head>',1)
    body=re.sub(r'(<main\b[^>]*>)',lambda m:m[1]+bar,body,count=1)
    # V3 already supplies a theme button; the unified topbar replaces just that
    # link. Other original refresh, filter and action controls stay intact.
    body=re.sub(r'<a class="btn secondary" href="/\?theme=(?:light|dark)">(?:Light|Dark) mode</a>','',body,count=1)
    return body


# Separate, fixed draw-only research model. No production changes or booking.
DRAW_VERSION = 'Draw Venue v1'
DRAW_DEV_START = date(2025,7,1)
DRAW_EVAL_START = date(2026,7,1)
DRAW_TARGET = .85
DRAW_MIN_SELECTED = 100

class DrawHistory:
    """Only completed prior-day scores; league shrinkage and recent venue form."""
    def __init__(self):
        from collections import defaultdict, deque
        self.n=self.hg=self.ag=self.draws=0
        self.form=defaultdict(lambda:deque(maxlen=20))
        self.home=defaultdict(lambda:deque(maxlen=20))
        self.away=defaultdict(lambda:deque(maxlen=20))
    def add(self,h,a,hg,ag):
        self.n+=1; self.hg+=hg; self.ag+=ag; self.draws+=int(hg==ag)
        self.form[h].append(hg==ag); self.form[a].append(hg==ag)
        self.home[h].append((hg,ag)); self.away[a].append((ag,hg))
    def predict(self,h,a):
        if h==a or self.n<50: return None
        hf,af=self.form.get(h,()),self.form.get(a,())
        hv,av=self.home.get(h,()),self.away.get(a,())
        if min(len(hf),len(af))<10 or min(len(hv),len(av))<5: return None
        mh,ma=self.hg/self.n,self.ag/self.n
        if min(mh,ma)<=0: return None
        prior=8
        def rate(records,idx,base):
            return (sum(r[idx] for r in records)+prior*base)/(len(records)+prior)
        lh=max(.05,min(6,rate(hv,0,mh)*rate(av,1,mh)/mh))
        la=max(.05,min(6,rate(av,0,ma)*rate(hv,1,ma)/ma))
        league=(self.draws+1)/(self.n+2)
        # Probability that two independent Poisson counts are equal.
        term=total=1.
        for k in range(1,31):
            term*=lh*la/(k*k); total+=term
        poisson=exp(-lh-la)*total
        observed=((sum(hf)+prior*league)/(len(hf)+prior)+(sum(af)+prior*league)/(len(af)+prior))/2
        raw=.75*poisson+.25*observed
        return dict(raw=raw,league=league,lh=lh,la=la,home_n=len(hf),away_n=len(af),home_venue=len(hv),away_venue=len(av))

def draw_adjust(raw,offset):
    p=min(1-1e-6,max(1e-6,raw))
    z=log(p/(1-p))+offset
    return 1/(1+exp(-z))

def draw_calibrate(samples):
    # Intercept only, fixed ridge penalty. Calibration labels never include evaluation dates.
    if len(samples)<400 or sum(y for p,b,y in samples)<50 or sum(1-y for p,b,y in samples)<50:
        return None
    lo,hi=-8.,8.
    for _ in range(50):
        mid=(lo+hi)/2
        grad=sum(draw_adjust(p,mid)-y for p,b,y in samples)+5*mid
        if grad>0: hi=mid
        else: lo=mid
    return (lo+hi)/2

def draw_wilson(hits,n):
    if not n: return None
    p=hits/n; z=1.959963984540054
    return max(0.,(p+z*z/(2*n)-z*sqrt(p*(1-p)/n+z*z/(4*n*n)))/(1+z*z/n))

def draw_metrics(samples,offset):
    n=len(samples); scored=[(draw_adjust(p,offset),b,y) for p,b,y in samples]
    selected=[y for p,b,y in scored if p>=DRAW_TARGET]
    hits=sum(selected); count=len(selected); lower=draw_wilson(hits,count)
    return dict(n=n,draws=sum(y for p,b,y in scored),selected=count,hits=hits,
                hit_rate=hits/count if count else None,lower=lower,
                brier=sum((p-y)**2 for p,b,y in scored)/n if n else None,
                baseline=sum((b-y)**2 for p,b,y in scored)/n if n else None,
                mean=sum(p for p,b,y in scored)/n if n else None)

def draw_screen(metrics,offset):
    return (offset is not None and metrics['selected']>=DRAW_MIN_SELECTED
            and metrics['lower'] is not None and metrics['lower']>=DRAW_TARGET
            and metrics['brier'] is not None and metrics['brier']<=metrics['baseline'])

def draw_walk(rows,cutoff):
    from itertools import groupby
    from collections import defaultdict
    histories=defaultdict(DrawHistory); dev=[]; evaluation=[]; targets=0
    for day,group in groupby(sorted(rows,key=lambda r:r[:4]),key=lambda r:r[0]):
        if day>=cutoff: raise ValueError('Draw history cutoff violation')
        batch=list(group)
        for _,league,h,a,hg,ag in batch:
            if day>=DRAW_EVAL_START: targets+=1
            if day<DRAW_DEV_START: continue
            p=histories[league].predict(h,a)
            if p is not None:
                (evaluation if day>=DRAW_EVAL_START else dev).append((p['raw'],p['league'],int(hg==ag)))
        for _,league,h,a,hg,ag in batch: histories[league].add(h,a,hg,ag)
    offset=draw_calibrate(dev)
    metrics=draw_metrics(evaluation,offset if offset is not None else 0.)
    return histories,offset,dict(metrics,targets=targets,dev=len(dev),validated=draw_screen(metrics,offset))

def draw_snapshot(db,now,model=None):
    if model is None:
        from src import model
    from collections import Counter
    require(model.MODEL_VERSION=='hybrid_v2','Unrecognised production identity adapter')
    max_age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'))
    require(1<=max_age<=1440,'Invalid snapshot age')
    supported={league for mapping in model.COUNTRY_LEAGUES.values() for league in mapping.values()}
    items=[]; counts=Counter()
    with closing(v3.ro(db)) as con:
        con.execute('BEGIN')
        rows,audit=model._load_prior_rows(con,model.canonical_history_team,supported,now.date())
        histories,offset,m=draw_walk(rows,now.date())
        fixtures=con.execute("""SELECT event_id,competition,home_team,away_team,kickoff_utc,raw_json,updated_at
            FROM fixtures WHERE status='not start' AND julianday(kickoff_utc)>julianday(?)
            AND julianday(updated_at) BETWEEN julianday(?,?) AND julianday(?) ORDER BY event_id""",
            (now.isoformat(),now.isoformat(),f'-{max_age} minutes',now.isoformat())).fetchall()
        seen=set()
        for eid,comp,home,away,k,raw,updated in fixtures:
            if not now<ts(k) or not now-timedelta(minutes=max_age)<=ts(updated)<=now:
                counts['ineligible']+=1; continue
            league=model.fixture_history_competition(raw)
            if league not in supported:
                counts['unsupported']+=1; continue
            h,a=(model.canonical_history_team(league,model.resolve_team(t)) for t in (home,away))
            require(h!=a,'Canonical self-match: '+str(eid))
            # If an event appears more than once under canonical identities, do not present it.
            key=(league,h,a,ts(k))
            require(key not in seen,'Duplicate canonical fixture; review collection')
            seen.add(key)
            p=histories[league].predict(h,a)
            if p is None:
                counts['insufficient history']+=1; continue
            probability=draw_adjust(p['raw'],offset if offset is not None else 0.)
            items.append(dict(event_id=eid,home=home,away=away,league_name=league,kickoff=k,
                      probability=probability,qualified=m['validated'] and probability>=DRAW_TARGET,**p))
        counts['modelled']=len(items)
    return dict(now=now,history=len(rows),latest=rows[-1][0] if rows else None,metrics=m,
                offset=offset,max_age=max_age,counts=dict(counts),items=sorted(items,key=lambda x:(-x['probability'],x['event_id'])))

def draw_page(c,data=None,error=None):
    e=v3.e
    head='<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Full-time draw engine</title><style>'+v3.CSS+'''</style></head><body><aside></aside><main class="main">
    <header><div><h1>Full-time draw engine</h1><p class="muted">Independent research model · Full-time 90-minute draw</p></div><a class="btn secondary" href="/draws">Refresh analysis</a></header>'''
    end='</main></body></html>'
    if error is not None:
        return head+'<section class="panel"><h2>Analysis unavailable</h2><p>'+e(error)+'</p><p class="muted">No predictions were generated. Check the local database, collect fixtures and refresh.</p></section>'+end
    m=data['metrics']; items=data['items']; qualified=sum(x['qualified'] for x in items)
    pct=lambda x:'N/A' if x is None else f'{x:.1%}'
    score=lambda x:'N/A' if x is None else f'{x:.4f}'
    screen='Passed historical screen' if m['validated'] else '85% target not validated'
    body=pro_tiles([('Target draw hit rate','85%'),('Historical selected hit rate',pct(m['hit_rate'])),('Qualified upcoming fixtures',str(qualified)),('Modelled upcoming fixtures',str(len(items)))])
    body+='<section class="panel"><h2>'+e(screen)+'</h2><p>'+('The fixed historical screen passed; future performance is not guaranteed.' if m['validated'] else 'No fixture can qualify until the model demonstrates the required historical evidence. Research probabilities below are estimates, not recommendations.')+'</p><p class="muted">Historical screen: at least 100 predictions at 85% estimated probability or higher, a nominal 95% Wilson lower bound of at least 85%, sufficient earlier calibration data and Brier score no worse than the league baseline. Matches are not independent; the interval is descriptive, not a guarantee.</p></section>'
    body+='<section class="panel"><h2>Chronological evaluation</h2><p class="muted">'+e(f'{DRAW_VERSION} · Calibration: {DRAW_DEV_START} to {DRAW_EVAL_START} (exclusive). Evaluation: {DRAW_EVAL_START} to {data["now"].date()} (exclusive). Previously examined historical dates; not an independent prospective test.')+'</p>'
    body+='<div class="scroll"><table><thead><tr><th>Evaluation fixtures</th><th>Actual draw rate</th><th>Selected / correct</th><th>95% lower bound</th><th>Model Brier</th><th>League Brier</th></tr></thead><tbody><tr>'+''.join('<td>'+e(v)+'</td>' for v in (f'{m["n"]:,} / {m["targets"]:,}',pct(m['draws']/m['n'] if m['n'] else None),f'{m["selected"]:,} / {m["hits"]:,}',pct(m['lower']),score(m['brier']),score(m['baseline'])))+'</tr></tbody></table></div>'
    body+='<p class="muted">'+e(f'Calibration sample: {m["dev"]:,} · '+('Fitted on earlier dates only' if data['offset'] is not None else 'Insufficient calibration; raw probabilities only')+f' · Prior history: {data["history"]:,} matches · Latest: {data["latest"] or "N/A"}')+'</p></section>'
    body+='<section class="panel"><h2>Upcoming draw forecasts</h2><p class="muted">'+e(f'As of {data["now"].strftime("%d %b %Y, %H:%M UTC")} · Fresh snapshots ≤ {data["max_age"]} minutes · Approved production league identities only · Ranked by estimated probability')+'</p>'
    if not qualified: body+='<p><strong>No qualifying draw predictions.</strong></p>'
    if not items:
        body+='<p class="muted">No fresh fixtures with enough verified historical data. Use Control centre → Collect fixtures and odds, then refresh.</p>'
    else:
        body+='<div class="scroll"><table><thead><tr><th>Fixture / competition</th><th>Kickoff</th><th>Draw probability</th><th>League prior</th><th>Venue history H / A</th><th>Status</th></tr></thead><tbody>'
        for x in items:
            body+='<tr><td><strong>'+e(x['home']+' vs '+x['away'])+'</strong><br><small>'+e(x['league_name'])+'</small></td><td>'+pro_time(x['kickoff'])+'</td><td><strong>'+e(pct(x['probability']))+'</strong></td><td>'+e(pct(x['league']))+'</td><td>'+e(f'{x["home_venue"]} / {x["away_venue"]}')+'</td><td>'+('Meets historical screen' if x['qualified'] else 'Research only')+'</td></tr>'
        body+='</tbody></table></div>'
    body+='<p class="muted">'+e(' · '.join(f'{key}: {n}' for key,n in data['counts'].items()) or 'No eligible snapshots')+'</p></section>'
    body+='<section class="panel"><h2>Model methodology</h2><p>The draw estimate combines a venue-adjusted Poisson score model (75%) with smoothed recent team draw frequencies (25%). At least 50 prior league matches, 10 per team and 5 relevant venue matches are required. Every historical match is predicted using earlier calendar dates only. No future results, odds, or artificial probability boosting are used.</p><p class="muted">Read-only. No automatic selections, booking codes, model promotion or modification of the existing paper logs. No profitability claims.</p></section>'
    return head+body+end


# Draw League Intelligence: descriptive source-separated audit only.
AUDIT_MIN_MATCHES=100
AUDIT_MIN_DRAW=.30
AUDIT_MAX_GOALS=2.50
DRAW_WATCH=(
 ('Iran','Pro League'),('Iran','Azadegan League'),('Algeria','Ligue 1'),
 ('South Africa','Premiership'),('Argentina','Primera Nacional'),('Argentina','Liga Profesional'),
 ('Tunisia','Ligue 1'),('Morocco','Botola Pro'),('Egypt','Premier League'),
 ('Egypt','2. Division A'),('Egypt','Egypt Second Division B'),('Kenya','Premier League'),
 ('Ethiopia','Premier League'),('Iraq','Stars League'),('Colombia','Primera B'),
 ('China','League Two'),('Montenegro','First League'),('Italy','Serie B'),('France','Ligue 2'),
)
def audit_season(day,calendar=False):
    if calendar: return str(day.year)
    year=day.year if day.month>=7 else day.year-1
    return f'{year}-{year+1}'

def audit_period(season):
    require(bool(re.fullmatch(r'\d{4}(?:-\d{4})?',season)),'Invalid season label')
    year=int(season[:4])
    if len(season)==4: return date(year,1,1),date(year+1,1,1)
    require(int(season[-4:])==year+1,'Invalid season label')
    return date(year,7,1),date(year+1,7,1)

def audit_stats(rows):
    n=len(rows); require(n>0,'Empty league sample')
    hg=sum(r[3] for r in rows); ag=sum(r[4] for r in rows)
    nd=sum(r[3]==r[4] for r in rows)
    return dict(n=n,draws=nd,draw=nd/n,gpg=(hg+ag)/n,
        zero=sum(r[3]==r[4]==0 for r in rows)/n,
        one=sum(r[3]==r[4]==1 for r in rows)/n,
        under=sum(r[3]+r[4]<=2 for r in rows)/n,
        home=sum(r[3]>r[4] for r in rows)/n,away=sum(r[3]<r[4] for r in rows)/n,
        first=min(r[0] for r in rows),last=max(r[0] for r in rows))

def audit_group(source,country,league,seasons,cutoff):
    seen=set(); periods=[]; totals=[]; season_stats={}
    for season,rows in sorted(seasons.items(),key=lambda kv:audit_period(kv[0])[0]):
        start,end=audit_period(season)
        require(bool(rows),'Empty audit season')
        for day,h,a,hg,ag in rows:
            require(isinstance(day,date) and day<cutoff and isinstance(h,str) and isinstance(a,str) and h and a and h!=a
                    and type(hg) is int and type(ag) is int and 0<=hg<=30 and 0<=ag<=30,'Invalid audit row')
            # Provider season labels can differ from nominal Jul-Jun boundaries;
            # keep source labels; do not silently reassign those matches.
            require(start.year<=day.year<=end.year,'Result outside labelled season years')
            key=(day,h,a); require(key not in seen,'Cross-season duplicate match'); seen.add(key)
        stats=audit_stats(rows); stats['ended']=end<=cutoff; season_stats[season]=stats
        periods.append((stats['first'],stats['last'])); totals.extend(rows)
    require(all(a[1]<b[0] for a,b in zip(periods,periods[1:])),'Overlapping source season periods')
    ended=[(s,v) for s,v in season_stats.items() if v['ended']]
    reference=ended[-2:]
    enough=len(reference)==2 and all(v['n']>=AUDIT_MIN_MATCHES for s,v in reference)
    consecutive=enough and audit_period(reference[0][0])[1]==audit_period(reference[1][0])[0]
    passes=bool(consecutive and all(v['draw']>=AUDIT_MIN_DRAW and v['gpg']<=AUDIT_MAX_GOALS for s,v in reference))
    status='SCREEN PASS' if passes else ('BELOW SCREEN' if consecutive else 'MORE SEASONS/EVIDENCE NEEDED')
    return dict(source=source,country=country,league=league,summary=audit_stats(totals),
                seasons=season_stats,reference=[s for s,v in reference],status=status)

def audit_production(root,cutoff,model=None):
    from collections import defaultdict
    if model is None: from src import model
    identity={}
    for c,mapping in model.COUNTRY_LEAGUES.items():
        for league in set(mapping.values()):
            require(identity.get(league,c)==c,'Ambiguous production competition country: '+league)
            identity[league]=c
    path=root/'data'/'real_football.db'
    with closing(v3.ro(path)) as con:
        con.execute('BEGIN')
        require(con.execute('PRAGMA integrity_check').fetchone()[0]=='ok','Production integrity failure')
        rows,issues=model._load_prior_rows(con,model.canonical_history_team,set(identity),cutoff)
    groups=defaultdict(lambda:defaultdict(list))
    for day,league,h,a,hg,ag in rows:
        country=identity[league]
        groups[(country.title(),league)][audit_season(day,country=='brazil')].append((day,h,a,hg,ag))
    result=[audit_group('PRODUCTION',c,n,ss,cutoff) for (c,n),ss in groups.items()]
    return result,dict(issues)

def audit_expanded(root,cutoff,research=None):
    if research is None: import league_research as research
    path=root/'data'/'league_research'/'remaining_leagues.db'
    if not path.is_file(): return [],['No staged expanded-league DB']
    result=[]; issues=[]
    # latest verifies each normalized result row against archived raw data/hash
    # and its exact country/competition catalogue binding.
    with closing(research.db_open(path)) as con:
        con.execute('BEGIN')
        require(con.execute('PRAGMA integrity_check').fetchone()[0]=='ok','Expanded research integrity failure')
        data=research.latest(con)
    for (country,name),ss in data.items():
        try:
            keys=set(); ids=set(); seasons={}
            for season,(snap,rows) in ss.items():
                keys.add(snap[3]); require(date.fromisoformat(snap[5])<=cutoff,'Future snapshot cutoff')
                require(ts(snap[6]).date()<=cutoff,'Future snapshot capture')
                visible=[]
                for mid,day,k,h,a,hg,ag in rows:
                    require(mid not in ids,'Repeated match ID across seasons'); ids.add(mid)
                    d=date.fromisoformat(day)
                    require(d<cutoff,'Future result in snapshot')
                    visible.append((d,h,a,hg,ag))
                seasons[season]=visible
            require(len(keys)==1,'Provider league key changed across seasons')
            result.append(audit_group('EXPANDED',country,name,seasons,cutoff))
        except (ValueError,TypeError,KeyError) as exc: issues.append(country+' | '+name+': '+str(exc))
    return result,issues

def audit_scottish(root,cutoff):
    from collections import defaultdict
    path=root/'data'/'league_research'/'scotland'
    folders=sorted((p for p in path.glob('*') if p.is_dir() and re.fullmatch(r'\d{8}_\d{6}_\d{6}',p.name) and (p/'manifest.json').is_file()),reverse=True)
    if not folders:return [],['No staged Scottish archive']
    import stage_scottish_history as stage
    import refresh_history_safe as refresh
    folder=folders[0]; m=json.loads((folder/'manifest.json').read_text(encoding='utf-8'))
    staged_cutoff=date.fromisoformat(m['cutoff'])
    require(staged_cutoff<=cutoff and ts(m['staged_at_utc']).date()<=cutoff,'Future Scottish evidence')
    groups=defaultdict(dict)
    for season,entry in sorted(m['seasons'].items()):
        require(re.fullmatch(r'\d{4}',season) is not None,'Invalid Scottish season label')
        blob=(folder/(season+'.zip')).read_bytes()
        require(entry['source_url']==f'{refresh.BASE}/{season}/data.zip' and refresh.digest(blob)==entry['archive_sha256'],'Scottish archive provenance mismatch')
        files,rows,reports=stage.validate(blob,season,staged_cutoff)
        require(reports==entry['reports'],'Scottish report mismatch')
        for div,rs in rows.items():
            require((folder/f'{div}_{season}.csv').read_bytes()==files[div],'Scottish CSV differs from archive')
            groups[stage.DIVS[div][0]][f'{2000+int(season[:2])}-{2000+int(season[2:])}']=[
                  (date.fromisoformat(ds),h,a,hg,ag) for ds,h,a,hg,ag,_,_ in rs]
    return [audit_group('SCOTTISH','Scotland',name,ss,cutoff) for name,ss in groups.items()],['Stage '+folder.name]

def audit_output(rows,cutoff):
    def vals(s):
        return f'{s["n"]:5d} | {s["draw"]:6.1%} | {s["gpg"]:4.2f} | {s["zero"]:6.1%} | {s["one"]:6.1%} | {s["under"]:6.1%}'
    print('\nDRAW LEAGUE INTELLIGENCE | exclusive UTC cutoff:',cutoff)
    print('Sample-only descriptive statistics. Sources are not merged. No completeness or future hit-rate guarantee.')
    print(f'Initial research screen: two consecutive ended nominal season windows; >= {AUDIT_MIN_MATCHES} results, >= {AUDIT_MIN_DRAW:.0%} draws and <= {AUDIT_MAX_GOALS:.2f} goals/match in EACH window.')
    print('Screen thresholds fixed for this initial audit, not a model performance claim. Ended window does not prove source completeness.')
    print('\nSOURCE | COUNTRY | COMPETITION | N | DRAW | G/M | 0-0 | 1-1 | U2.5 | STATUS')
    for r in sorted(rows,key=lambda x:(x['status']!='SCREEN PASS',-x['summary']['draw'],x['summary']['gpg'],x['country'],x['league'])):
        print(f'{r["source"]:10} | {r["country"]} | {r["league"]} | {vals(r["summary"])} | {r["status"]}')
        for season,s in r['seasons'].items():
            print(f'  {season} {"ended window" if s["ended"] else "ongoing":12} | {vals(s)} | {s["first"]} to {s["last"]}')
    from collections import Counter
    print('\nSTATUS COUNTS:',dict(Counter(r['status'] for r in rows)))
    print('League/source groups:',len(rows),'| Match observations (not globally deduplicated):',sum(r['summary']['n'] for r in rows))
    print('\nWATCHLIST | LOCAL HISTORY COVERAGE (not fixture or model eligibility)')
    for country,league in DRAW_WATCH:
        found=[r for r in rows if (r['country'].casefold(),r['league'].casefold())==(country.casefold(),league.casefold())]
        print(country,'|',league,'|',('; '.join(f'{r["source"]}: {r["summary"]["n"]} rows / {len(r["seasons"])} windows / {r["status"]}' for r in found) or 'NO VERIFIED LOCAL SAMPLE'))
    print('\nREAD ONLY. No downloads, production/research database writes, predictions, aliases, model promotion, codes or scheduling.')

def run_draw_league_audit(root):
    sys.dont_write_bytecode=True; cutoff=utc().date(); rows=[]; failed=[]
    for name,loader in (('Production',audit_production),('Expanded',audit_expanded),('Scottish',audit_scottish)):
        try:
            result,issues=loader(root,cutoff); rows.extend(result)
            print(name,'| leagues:',len(result),'| audit:',issues)
        except (ValueError,RuntimeError,sqlite3.Error,OSError,ImportError,KeyError,TypeError) as exc:
            failed.append(name); print(name,'| UNAVAILABLE:',str(exc))
    audit_output(rows,cutoff)
    if failed: print('WARNING: Source groups unavailable:',', '.join(failed),'; audit is partial.')
    return 1 if failed else 0

def league_audit_self_test():
    from tempfile import TemporaryDirectory
    cutoff=date(2026,12,17)
    def sample(y,n=100,draws=35):
        return [(date(y,8,1)+timedelta(days=i),f'H{i}',f'A{i}',1 if i<draws else 1,1 if i<draws else 0) for i in range(n)]
    a=sample(2024); b=sample(2025); c=sample(2026)
    r=audit_group('TEST','Country','League',{'2024-2025':a,'2025-2026':b,'2026-2027':c},cutoff)
    assert r['status']=='SCREEN PASS' and r['summary']['n']==300 and r['summary']['draw']==.35 and r['summary']['one']==.35
    assert r['summary']['zero']==0 and r['summary']['under']==1 and r['reference']==['2024-2025','2025-2026']
    bad=audit_group('TEST','Country','League',{'2024-2025':a,'2025-2026':sample(2025,draws=20)},cutoff)
    assert bad['status']=='BELOW SCREEN'
    assert audit_group('TEST','Country','League',{'2025-2026':b,'2026-2027':c},cutoff)['status']=='MORE SEASONS/EVIDENCE NEEDED'
    for seasons in ({'2024-2025':a+a},{'2026-2027':[(cutoff,'X','Y',0,0)]}):
        try: audit_group('TEST','Country','League',seasons,cutoff)
        except ValueError: pass
        else:raise AssertionError('Invalid league sample accepted')
    assert audit_stats([(date(2026,1,1),'X','Y',0,0)])['zero']==1.
    with TemporaryDirectory() as tmp:
        root=Path(tmp); (root/'data').mkdir(); path=root/'data'/'real_football.db'
        with closing(sqlite3.connect(path)) as db:
            db.execute('CREATE TABLE test(x)'); db.commit()
        old=sha256(path.read_bytes()).digest()
        def load(con,*args):
            assert con.execute('PRAGMA query_only').fetchone()[0]==1
            return [(d,'League',h,awa,hg,ag) for d,h,awa,hg,ag in a+b],{}
        model=SimpleNamespace(COUNTRY_LEAGUES={'country':{'league':'League'}},canonical_history_team=lambda league,name:name,_load_prior_rows=load)
        rs,_=audit_production(root,cutoff,model)
        assert len(rs)==1 and rs[0]['status']=='SCREEN PASS'
        assert sha256(path.read_bytes()).digest()==old
    print('Draw league audit tests passed: actual score metrics, two-window screen, insufficient evidence, duplicates, cutoff and read-only production.')

REPAIR_VERSION = 'V4 professional / draw league intelligence'


def handler(c,port):
    Base=v3.handler_for(c,port)
    if not hasattr(Base,'reject_bad_origin'):
        raise RuntimeError('This repair requires the V3 dependency from Origin Fix 2. Installed: '+str(v3.__file__))
    expected_host=f'127.0.0.1:{port}'
    expected_origin='http://'+expected_host
    class H(Base):
        def origin_error(self):
            # Synchronizer-token CSRF protection is mandatory on all POST routes.
            # Optional browser metadata is defense in depth, not authentication.
            # Exact Host + loopback peer prevent DNS rebinding; no CORS, no framing.
            if not self.valid_host(): return 'Host does not match '+expected_host
            try:
                if not ipaddress.ip_address(self.client_address[0]).is_loopback: return 'Non-loopback peer'
            except ValueError: return 'Invalid peer'
            origins=self.headers.get_all('Origin',[])
            refs=self.headers.get_all('Referer',[])
            sites=self.headers.get_all('Sec-Fetch-Site',[])
            if any(len(x)>1 for x in (origins,refs,sites)): return 'Duplicate security headers'
            if origins and origins not in ([expected_origin],['null'],['']): return 'Explicit foreign Origin'
            if refs and refs[0]:
                try:
                    ref=urlsplit(refs[0])
                    if ref.scheme!='http' or ref.netloc!=expected_host: return 'Explicit foreign Referer'
                except ValueError: return 'Invalid Referer'
            if sites and sites[0].lower()=='cross-site': return 'Browser reports cross-site request'
            # Missing/null Origin, omitted Referer and absent Fetch Metadata
            # are permitted. The POST handler still requires the unguessable token.
            return None
        def reject_bad_origin(self):
            error=self.origin_error()
            if not error: return False
            # Only the security-header names/values, never the POST body or token.
            details='; '.join(k+'='+repr(self.headers.get(k,'<missing>'))[:180] for k in ('Host','Origin','Referer','Sec-Fetch-Site'))
            print('['+REPAIR_VERSION+'] '+error+' | '+details,flush=True)
            self.send_body(403,REPAIR_VERSION+' | '+error+' | '+details+' | Open '+expected_origin+' directly in a fresh browser tab.','text/plain; charset=utf-8')
            return True
        def connection_page(self,passed=False):
            label='Connection test PASSED. Your form token was accepted.' if passed else 'This test checks the browser form connection without touching the database or provider.'
            return '<!doctype html><html><head><meta charset="utf-8"><title>Connection check</title><style>'+v3.CSS+'</style></head><body><aside></aside><main class="main"><section class="panel"><h1>'+v3.e(REPAIR_VERSION)+'</h1><p>'+v3.e(label)+'</p><form method="post" action="/connection-check"><input type="hidden" name="token" value="'+v3.e(c.token)+'"><button type="submit">Test connection</button></form><p><a href="/">Return to dashboard</a></p></section></main></body></html>'

        def send_body(self,code,body,kind='text/html; charset=utf-8'):
            if urlsplit(self.path).path=='/' and code==200:
                body=body.replace('<a href="/analytics">Read-only analytics</a>','<a href="/analytics">Read-only analytics</a><a href="/predictions">Prediction &amp; Booking</a><a href="/expanded">Private expanded leagues</a>').replace('CONTROL CENTRE / V3','CONTROL CENTRE / V4 REPAIRED').replace('<a href="#operations">Operations</a>','<a href="#operations">Operations</a><a href="/connection-check">Connection check</a>').replace('No booking or Telegram','Share codes via separate reviewed page')
            if kind.startswith('text/html') and '<aside>' in body:
                parts=urlsplit(self.path)
                # Appearance preference is process-local only. A theme change
                # never changes a fixture, form token, market or response status.
                theme=getattr(c,'ui_theme','light')
                if self.command=='GET' and code==200:
                    try: requested=parse_qs(parts.query,max_num_fields=20).get('theme',[])
                    except ValueError: requested=[]
                    if requested in (['light'],['dark']): theme=requested[0]
                    if parts.path=='/' and not requested: theme='light'
                    c.ui_theme=theme
                body=professional_layout(body,parts.path,parts.query,theme)
            return super().send_body(code,body,kind)
        def do_GET(self):
            if not self.valid_host(): return self.send_body(403,'Forbidden host','text/plain')
            if len(self.path)>4096: return self.send_body(414,'Request too long','text/plain')
            route=urlsplit(self.path).path
            if route=='/match-results':
                try:
                    q=parse_qs(urlsplit(self.path).query,keep_blank_values=True,max_num_fields=10)
                    require(set(q)<={'period','from','to','country','league','page','theme'} and all(len(v)==1 for v in q.values()),'Invalid result filters')
                    return self.send_body(200,results_page(c,{k:v[0] for k,v in q.items()}))
                except Exception as exc:
                    return self.send_body(409,'Match Results unavailable: '+str(exc),'text/plain; charset=utf-8')
            if route=='/daily-two':
                try:
                    query=parse_qs(urlsplit(self.path).query,keep_blank_values=True,max_num_fields=4)
                    days=query.get('day',['today']);require(len(days)==1 and days[0] in ('today','tomorrow'),'Choose today or tomorrow')
                    return self.send_body(200,daily_two_page(c,day=days[0]))
                except ValueError as exc:return self.send_body(400,daily_two_page(c,message=str(exc),error=True))
            if route=='/draws':
                try: return self.send_body(200,draw_page(c,draw_snapshot(c.db,utc())))
                except Exception as exc: return self.send_body(409,draw_page(c,error=str(exc)))
            if route=='/draw-intelligence-ethiopia': return self.send_body(200,eth_auto_page(c))
            if route=='/draw-intelligence-results':
                try:return self.send_body(200,intel_results_page(c))
                except Exception as exc:return self.send_body(409,intel_results_page(c,error=str(exc)))
            if route=='/draw-intelligence':
                try: return self.send_body(200,intel_page(c,intel_snapshot(c,utc())))
                except Exception as exc: return self.send_body(409,intel_page(c,error=str(exc)))
            if route=='/expanded': return self.send_body(200,private_page(c))
            if route=='/connection-check': return self.send_body(200,self.connection_page())
            if route=='/predictions': return self.send_body(200,page(c))
            return super().do_GET()
        def private_post(self):
            if self.reject_bad_origin(): return
            try:
                require(self.headers.get_content_type()=='application/x-www-form-urlencoded' and not self.headers.get('Transfer-Encoding') and len(self.headers.get_all('Content-Length',[]))==1,'Invalid form')
                n=int(self.headers['Content-Length']); require(1<=n<=131072,'Invalid body size'); self.connection.settimeout(10)
                f=parse_qs(self.rfile.read(n).decode(),strict_parsing=True,keep_blank_values=True,max_num_fields=1203)
                require(all(len(v)==1 for v in f.values()),'Duplicate form fields'); f={k:v[0] for k,v in f.items()}
                require(secrets.compare_digest(f.get('token','').encode(),c.token.encode()),'Invalid token')
                status=200
                with guard(c):
                    if self.path=='/expanded-preview':
                        require(set(f)=={'token'},'Invalid preview fields'); c.private_review=None
                        d=dependencies(); now=utc(); s=private_snapshot(c.root,c.db,d,now)
                        require(s['hashes']==getattr(c,'startup_hashes',s['hashes']),'Source changed since startup; restart dashboard')
                        require(len(s['items'])<=600,'Too many fixtures to review; narrow research scope')
                        c.private_review=dict(stage='choose',id=secrets.token_urlsafe(24),created=now,snapshot=s)
                        body=private_page(c,c.private_review)
                    else:
                        r=getattr(c,'private_review',None)
                        require(r and secrets.compare_digest(f.get('review',''),r['id']),'Review missing or already used')
                        c.private_review=None # every accepted review token is single use
                        now=utc(); private_alive(r,now)
                        if self.path=='/expanded-review':
                            require(r['stage']=='choose','Wrong review stage')
                            d=dependencies(); s=r['snapshot']
                            require(s['hashes']==fingerprints(c.root)==getattr(c,'startup_hashes',s['hashes']),'Source changed; restart dashboard')
                            try:
                                legs,evidence=private_choose(s['items'],f,d.config.MAX_ACCA_LEGS)
                            except ValueError as exc:
                                # Keep the original snapshot lifetime and retire the submitted token.
                                # Only a fresh token for the choose stage is issued; no booking occurs.
                                c.private_review=dict(r,id=secrets.token_urlsafe(24))
                                status=409
                                body=private_page(c,c.private_review,msg='Review incomplete: '+str(exc),submitted=f)
                            else:
                                c.private_review=dict(stage='share',id=secrets.token_urlsafe(24),created=now,legs=legs,evidence=evidence,sources=s['sources'],hashes=s['hashes'])
                                body=private_page(c,c.private_review)
                        else:
                            require(r['stage']=='share' and set(f)=={'token','review','confirm'} and f['confirm']=='yes','Final explicit confirmation required')
                            d=dependencies(); require(r['hashes']==fingerprints(c.root)==getattr(c,'startup_hashes',r['hashes']),'Source changed; restart dashboard')
                            legs=private_recheck(r,private_snapshot(c.root,c.db,d,now)); now=utc(); private_alive(r,now)
                            events=d.client().upcoming(); now=utc(); private_alive(r,now)
                            private_deps=SimpleNamespace(**{**vars(d),'identity':private_live_identity})
                            validate_live(legs,events,private_deps,now)
                            import league_research as lr
                            require(r['hashes']==fingerprints(c.root) and r['sources']==lr.trial_hashes(),'Source changed during live validation')
                            result=d.booking.create_booking_code(legs)
                            require(isinstance(result.get('shareCode'),str) and bool(result['shareCode'].strip()),'Provider did not return a share code')
                            body=private_page(c,msg='Provider accepted your manually reviewed private selections.',result=result)
                return self.send_body(status,body)
            except Exception as exc: return self.send_body(409,private_page(c,msg='STOPPED: '+str(exc)))
        def do_POST(self):
            if self.path=='/match-results-refresh':
                if self.reject_bad_origin():return
                try:
                    require(self.headers.get_content_type()=='application/x-www-form-urlencoded' and not self.headers.get('Transfer-Encoding') and len(self.headers.get_all('Content-Length',[]))==1,'Invalid form')
                    n=int(self.headers['Content-Length']);require(1<=n<=4096,'Invalid form size');self.connection.settimeout(10)
                    q=parse_qs(self.rfile.read(n).decode(),strict_parsing=True,max_num_fields=1)
                    require(set(q)=={'token'} and len(q['token'])==1 and secrets.compare_digest(q['token'][0].encode(),c.token.encode()),'Invalid form token')
                    message=results_refresh(c.root,force=True)
                    return self.send_body(200,results_page(c,message=message))
                except Exception as exc:return self.send_body(409,'Stopped: '+str(exc),'text/plain; charset=utf-8')
            if self.path in ('/daily-two-record','/daily-two-grade'):
                if self.reject_bad_origin():return
                try:
                    require(self.headers.get_content_type()=='application/x-www-form-urlencoded' and not self.headers.get('Transfer-Encoding') and len(self.headers.get_all('Content-Length',[]))==1,'Invalid form')
                    n=int(self.headers['Content-Length']);require(1<=n<=8192,'Invalid form size');self.connection.settimeout(10)
                    q=parse_qs(self.rfile.read(n).decode(),strict_parsing=True,max_num_fields=8)
                    require(all(len(v)==1 for v in q.values()),'Duplicate fields');f={k:v[0] for k,v in q.items()}
                    require(secrets.compare_digest(f.get('token','').encode(),c.token.encode()),'Invalid form token')
                    now=utc();view='today'
                    with guard(c):
                        if self.path=='/daily-two-record':
                            view=daily_two_mode(now,daily_two_target(now,f.get('day','today')))
                            daily_two_record(c,f,now);message='First paper slip for the selected date recorded.'
                        else:daily_two_grade(c,f,now);message='Source-attested result recorded.'
                    return self.send_body(200,daily_two_page(c,now,message=message,day=view))
                except Exception as exc:return self.send_body(409,daily_two_page(c,message='Stopped: '+str(exc),error=True,day=locals().get('view','today')))
            if self.path=='/draw-intelligence-ethiopia-cycle':
                if self.reject_bad_origin():return
                try:
                    require(self.headers.get_content_type()=='application/x-www-form-urlencoded' and not self.headers.get('Transfer-Encoding') and len(self.headers.get_all('Content-Length',[]))==1,'Invalid form')
                    n=int(self.headers['Content-Length']);require(1<=n<=4096,'Invalid form size');self.connection.settimeout(10)
                    f=parse_qs(self.rfile.read(n).decode(),strict_parsing=True,max_num_fields=1)
                    require(set(f)=={'token'} and len(f['token'])==1 and secrets.compare_digest(f['token'][0].encode(),c.token.encode()),'Invalid form token')
                    r=eth_auto_cycle(c.root,c.db,force=True)
                    message=('Updated sources. ' if r['updated'] else 'Source check complete; refresh cooldown may apply. ')+f'Recorded {r["recorded"]}; graded {r["graded"]}.'
                    if r['error']:message='Refresh paused: '+r['error']
                    return self.send_body(200 if not r['error'] else 409,eth_auto_page(c,message))
                except Exception as exc:return self.send_body(409,eth_auto_page(c,'Update stopped: '+str(exc)))
            if self.path=='/draw-intelligence-grade':
                if self.reject_bad_origin():return
                try:
                    require(self.headers.get_content_type()=='application/x-www-form-urlencoded' and not self.headers.get('Transfer-Encoding') and len(self.headers.get_all('Content-Length',[]))==1,'Invalid form')
                    n=int(self.headers['Content-Length']);require(1<=n<=8192,'Invalid body size');self.connection.settimeout(10)
                    f=parse_qs(self.rfile.read(n).decode(),strict_parsing=True,max_num_fields=7)
                    require(all(len(v)==1 for v in f.values()),'Duplicate fields');f={k:v[0] for k,v in f.items()}
                    require(secrets.compare_digest(f.get('token','').encode(),c.token.encode()),'Invalid form token')
                    with guard(c):intel_grade_record(c.root,f,utc())
                    return self.send_body(200,intel_results_page(c,message='Result recorded. Original forecast unchanged.'))
                except Exception as exc:return self.send_body(409,intel_results_page(c,error=str(exc)))
            if self.path=='/draw-intelligence-record':
                if self.reject_bad_origin(): return
                try:
                    require(self.headers.get_content_type()=='application/x-www-form-urlencoded' and not self.headers.get('Transfer-Encoding') and len(self.headers.get_all('Content-Length',[]))==1,'Invalid form')
                    n=int(self.headers['Content-Length']);require(1<=n<=4096,'Invalid body size');self.connection.settimeout(10)
                    f=parse_qs(self.rfile.read(n).decode(),strict_parsing=True,max_num_fields=2)
                    require(set(f)=={'token','confirm'} and f['confirm']==['yes'] and len(f['token'])==1 and secrets.compare_digest(f['token'][0].encode(),c.token.encode()),'Invalid form token or confirmation')
                    with guard(c):
                        data=intel_snapshot(c,utc());count=intel_record(c.root,data,utc())
                    return self.send_body(200,intel_page(c,data,message=f'Recorded {count} new research observations. Previous records unchanged.'))
                except Exception as exc:return self.send_body(409,intel_page(c,error=str(exc)))
            if self.path in ('/expanded-preview','/expanded-review','/expanded-share'): return self.private_post()
            if self.path=='/connection-check':
                if self.reject_bad_origin(): return
                try:
                    require(self.headers.get_content_type()=='application/x-www-form-urlencoded' and not self.headers.get('Transfer-Encoding') and len(self.headers.get_all('Content-Length',[]))==1,'Invalid form')
                    n=int(self.headers['Content-Length']); require(1<=n<=4096,'Invalid body size'); self.connection.settimeout(10)
                    f=parse_qs(self.rfile.read(n).decode(),strict_parsing=True,max_num_fields=1)
                    require(set(f)=={'token'} and len(f['token'])==1 and secrets.compare_digest(f['token'][0].encode(),c.token.encode()),'Invalid form token. Reload the dashboard.')
                    return self.send_body(200,self.connection_page(True))
                except Exception as exc: return self.send_body(403,'Connection check rejected: '+v3.e(exc),'text/plain; charset=utf-8')
            if self.path not in ('/prediction-preview','/prediction-share'): return super().do_POST()
            if self.reject_bad_origin(): return
            try:
                require(self.headers.get_content_type()=='application/x-www-form-urlencoded' and not self.headers.get('Transfer-Encoding') and len(self.headers.get_all('Content-Length',[]))==1,'Invalid form')
                n=int(self.headers['Content-Length']); require(1<=n<=4096,'Invalid body size'); self.connection.settimeout(10)
                f=parse_qs(self.rfile.read(n).decode(),strict_parsing=True,max_num_fields=5); require(all(len(v)==1 for v in f.values()),'Duplicate fields'); f={k:v[0] for k,v in f.items()}
                require(secrets.compare_digest(f.get('token','').encode(),c.token.encode()),'Invalid token')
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

def professional_self_test():
    """Layout regression tests independent of provider, model and real database."""
    from html.parser import HTMLParser
    from tempfile import TemporaryDirectory
    from http.client import HTTPConnection
    import threading
    import paper_predictions as paper
    class FormParser(HTMLParser):
        def __init__(self): super().__init__(); self.forms=[]; self.current=None
        def handle_starttag(self,tag,attrs):
            d=dict(attrs)
            if tag=='form':
                self.current=[d,[]]; self.forms.append(self.current)
            elif self.current is not None and tag in ('input','select','option','button'):
                self.current[1].append((tag,d))
        def handle_endtag(self,tag):
            if tag=='form': self.current=None
    def form_signature(html):
        p=FormParser(); p.feed(html); return p.forms
    with TemporaryDirectory() as t:
        root=Path(t); (root/'data').mkdir(); c=v3.Centre(root)
        with closing(sqlite3.connect(c.db)) as db:
            db.executescript(paper.SCHEMA+'; CREATE TABLE team_matches(id); CREATE TABLE predictions_log(id);')
            db.commit()
        old=sha256(c.db.read_bytes()).digest()
        now=utc(); fixture='Home <club> vs Other'; leg={'event_id':'e','home_team':'Home <club>','away_team':'Other','competition_key':'Example league','canonical_home':'Home','canonical_away':'Other','selection':'Over 1.5','probability':.75,'odds':1.4,'kickoff_utc':(now+timedelta(days=1)).isoformat()}
        item=dict(event_id='e',fixture=fixture,league='Example league',kickoff_utc=leg['kickoff_utc'],canonical_home='Home',canonical_away='Other',forecast={'over15':.75},choices={'over15':leg})
        choose=dict(stage='choose',id='review-token',snapshot=dict(items=[item],baseline=2,screened=1))
        share=dict(stage='share',id='share-token',legs=[leg],evidence={'e':''})
        raw_pages=[(v3.render(c,'light'),'/',''),(v3.analytics(c,'q=Example'),'/analytics','q=Example'),(page(c),'/predictions',''),(private_page(c),'/expanded',''),(private_page(c,choose),'/expanded-preview',''),(private_page(c,share),'/expanded-review','')]
        for raw,route,query in raw_pages:
            styled=professional_layout(raw,route,query,'dark')
            assert 'class="pro dark pro-' in styled and styled.count('class="pro-side"')==1
            assert 'aria-current="page"' in styled and form_signature(raw)==form_signature(styled)
            assert '<script' not in styled and '<link rel="stylesheet"' not in styled
        assert 'value="review-token"' in professional_layout(raw_pages[4][0],'/expanded-preview','','light')
        assert 'Home &lt;club&gt;' in professional_layout(raw_pages[4][0],'/expanded-preview','','light')
        assert 'q=Example&amp;theme=light' in professional_layout(raw_pages[1][0],'/analytics','q=Example','dark')
        server=ThreadingHTTPServer(('127.0.0.1',0),BaseHTTPRequestHandler);server.RequestHandlerClass=handler(c,server.server_port)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            for path,theme,active in [('/?theme=dark','dark','operations'),('/analytics?q=Example','dark','analytics'),('/predictions?theme=light','light','predictions'),('/expanded','light','expanded'),('/connection-check','light','connection')]:
                with closing(HTTPConnection('127.0.0.1',server.server_port,timeout=5)) as h:
                    h.request('GET',path); response=h.getresponse(); html=response.read().decode()
                    assert response.status==200,(path,response.status)
                    assert f'class="pro {theme} pro-{active}"' in html,(path,theme,active)
                    assert 'frame-ancestors' in response.getheader('Content-Security-Policy','')
            assert sha256(c.db.read_bytes()).digest()==old
        finally: server.shutdown();server.server_close();thread.join()
    print('Professional UI tests passed: unified routes, theme navigation, intact form fields and tokens, escaped fixture names, security headers, database unchanged.')


def private_self_test():
    import copy, threading
    from tempfile import TemporaryDirectory
    from http.client import HTTPConnection
    from urllib.parse import urlencode
    from unittest.mock import patch
    import league_research as lr
    now=utc(); start=(now+timedelta(hours=2)).isoformat()
    key='Germany | 3. Liga | sr:category:30 | sr:tournament:491'
    leg=dict(event_id='x',competition='3. Liga',competition_key=key,home_team='A <club>',away_team='B',canonical_home='A',canonical_away='B',kickoff_utc=start,market='home_win',selection='Home',probability=.60,odds=1.6,prices={'Home':1.6,'Draw':3.2,'Away':4.0},history_sha256='test-history',identity_status='user_review_required')
    item=dict(event_id='x',fixture='A <club> vs B',league='Germany | 3. Liga',kickoff_utc=start,canonical_home='A',canonical_away='B',forecast={'home_win':.6,'draw':.2,'away_win':.2},choices={'home_win':leg})
    sample=dict(items=[item],baseline=166,counts={},sources={'hash':'test'},hashes=('test',),screened=1,credit='test')
    review=dict(sources=sample['sources'],hashes=sample['hashes'],legs=[leg])
    def reject(fn):
        try: fn()
        except ValueError: return
        raise AssertionError('Unsafe private state accepted')
    form=dict(token='token',review='review',confirm='yes',pick0='home_win',proof0='https://example.com/fixture')
    assert private_choose([item],form,10)==([leg],{'x':form['proof0']})
    assert private_choose([item],dict(form,proof0=''),10)==([leg],{'x':''})
    assert private_choose([item],dict(form,proof0='  https://example.com/fixture#teams  '),10)==([leg],{'x':'https://example.com/fixture#teams'})
    for bad in (dict(form,pick0='over15'),dict(form,confirm='no'),dict(form,proof0='javascript:bad'),dict(form,proof0='https://user@host.test/')):
        reject(lambda:private_choose([item],bad,10))
    reject(lambda:private_choose([item,item],dict(form,pick1='home_win',proof1=form['proof0']),10))
    assert private_recheck(review,sample)==[leg]
    s=copy.deepcopy(sample); s['items'][0]['choices']['home_win']['odds']=1.7
    reject(lambda:private_recheck(review,s))
    reject(lambda:private_recheck(review,dict(sample,sources={'hash':'different'})))
    reject(lambda:private_alive(dict(stage='share',created=now-timedelta(minutes=6)),now))
    raw={'eventId':'x','markets':[dict(id='1',desc='1X2',status=0,banned=False,outcomes=[dict(id='1',desc='Home',odds='1.6',isActive=1),dict(id='2',desc='Draw',odds='3.2',isActive=1),dict(id='3',desc='Away',odds='4.0',isActive=1)])]}
    with TemporaryDirectory() as t:
        root=Path(t); (root/'data').mkdir(); c=v3.Centre(root); c.startup_hashes=('test',)
        with closing(sqlite3.connect(c.db)) as db: db.execute('CREATE TABLE untouched(id)'); db.commit()
        old_hash=sha256(c.db.read_bytes()).digest(); calls=[]
        deps=SimpleNamespace(config=SimpleNamespace(MAX_ACCA_LEGS=10),client=lambda:SimpleNamespace(upcoming=lambda:[raw]),
          normalize=SimpleNamespace(normalize=lambda x:dict(event_id='x',home='A <club>',away='B',competition='3. Liga',kickoff=start,status='not start',is_prematch=True,raw='raw')),
          booking=SimpleNamespace(create_booking_code=lambda legs:calls.append(legs) or {'shareCode':'MOCK-PRIVATE'}))
        server=ThreadingHTTPServer(('127.0.0.1',0),BaseHTTPRequestHandler);server.RequestHandlerClass=handler(c,server.server_port)
        th=threading.Thread(target=server.serve_forever,daemon=True); th.start()
        module=__import__(__name__)
        def post(path,fields,headers=None):
            with closing(HTTPConnection('127.0.0.1',server.server_port,timeout=5)) as h:
                h.request('POST',path,urlencode(fields),headers or {'Content-Type':'application/x-www-form-urlencoded'}); r=h.getresponse(); return r.status,r.read().decode()
        try:
            with patch.object(module,'dependencies',return_value=deps), patch.object(module,'fingerprints',return_value=('test',)), patch.object(module,'private_snapshot',return_value=sample) as snap, patch.object(module,'private_live_identity',return_value=key), patch.object(lr,'trial_hashes',return_value=sample['sources']):
                with closing(HTTPConnection('127.0.0.1',server.server_port,timeout=5)) as h:
                    h.request('GET','/expanded'); r=h.getresponse(); assert r.status==200 and 'Preview expanded fixtures' in r.read().decode()
                assert post('/expanded-preview',{'token':c.token},{'Content-Type':'application/x-www-form-urlencoded','Origin':'http://evil.example'})[0]==403
                assert post('/expanded-preview',{'token':'bad'})[0]==409 and not calls
                status,body=post('/expanded-preview',{'token':c.token}); assert status==200 and 'A &lt;club&gt;' in body and 'value="home_win"' in body and 'value="over15"' not in body
                payload=dict(form,token=c.token,review=c.private_review['id'])
                bad_payload=dict(payload,proof0='invalid reference')
                status,body=post('/expanded-review',bad_payload)
                assert status==409 and 'Review incomplete:' in body and 'value="home_win" selected' in body and 'value="invalid reference"' in body and not calls
                assert c.private_review['id']!=payload['review'] and c.private_review['stage']=='choose'
                # The old token cannot be replayed, but the corrected form can proceed.
                assert post('/expanded-review',payload)[0]==409 and not calls
                payload['review']=c.private_review['id']; payload['proof0']=''
                status,body=post('/expanded-review',dict(payload,confirm='no'))
                assert status==409 and 'value="home_win" selected' in body and not calls
                payload['review']=c.private_review['id']
                status,body=post('/expanded-review',payload)
                assert status==200 and 'Manually checked — no link supplied' in body and not calls
                share=dict(token=c.token,review=c.private_review['id'],confirm='yes')
                raw['markets'][0]['outcomes'][0]['odds']='1.7'; assert post('/expanded-share',share)[0]==409 and not calls
                raw['markets'][0]['outcomes'][0]['odds']='1.6'
                assert post('/expanded-preview',{'token':c.token})[0]==200; payload['review']=c.private_review['id']; assert post('/expanded-review',payload)[0]==200
                share['review']=c.private_review['id']; status,body=post('/expanded-share',share); assert status==200 and 'MOCK-PRIVATE' in body and len(calls)==1
                assert post('/expanded-share',share)[0]==409 and len(calls)==1
            assert sha256(c.db.read_bytes()).digest()==old_hash
        finally: server.shutdown();server.server_close();th.join()
    print('Private expansion tests passed: optional identity reference, mandatory identity attestation, corrected review with preserved selections and rotated token, exact markets, duplicates, stale/changed review, HTTP and origin checks, live-price rejection, one mocked share, database unchanged.')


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
            db.executescript('CREATE TABLE team_matches(id); CREATE TABLE predictions_log(id); CREATE TABLE odds(event_id,market,selection,odds,captured_at);'); import paper_predictions as paper; db.execute(paper.SCHEMA); db.executemany('INSERT INTO odds VALUES(?,?,?,?,?)',[('e','Over/Under',k,v,now.isoformat()) for k,v in leg['prices'].items()]); db.commit()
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
            # Exercise the inherited operations endpoint against a real temporary DB.
            # Extract the actual hidden token emitted by GET /, not a guessed value.
            from html.parser import HTMLParser
            class TokenParser(HTMLParser):
                token=None
                def handle_starttag(self,tag,attrs):
                    a=dict(attrs)
                    if tag=='input' and a.get('name')=='token': self.token=a.get('value')
            with closing(HTTPConnection('127.0.0.1',s.server_port,timeout=3)) as h:
                h.request('GET','/'); r=h.getresponse(); assert r.status==200
                parser=TokenParser(); parser.feed(r.read().decode()); assert parser.token==c.token
            ct={'Content-Type':'application/x-www-form-urlencoded'}
            no_metadata=ct.copy()
            privacy=dict(ct,Origin='null')
            browser_none=dict(privacy,**{'Sec-Fetch-Site':'none'})
            same_site=dict(privacy,**{'Sec-Fetch-Site':'same-site'})
            contexts=(no_metadata,privacy,browser_none,same_site)
            original=sha256(c.db.read_bytes()).digest()
            for hdr in contexts:
                fields_health=dict(token=parser.token,action='health',confirm='yes',theme='light')
                assert post('/action',dict(fields_health,token='bad'),hdr)[0]==403
                assert post('/action',dict(fields_health,confirm='no'),hdr)[0]==403
                assert post('/connection-check',dict(token='bad'),hdr)[0]==403
                status,body=post('/connection-check',dict(token=parser.token),hdr); assert status==200 and 'Connection test PASSED' in body
                assert post('/action',fields_health,hdr)[0]==303
                c.wait(); assert c.snapshot()['status']=='complete' and 'Integrity: ok' in c.read_log(c.snapshot()['log'])
            for hdr in (dict(ct,Origin='http://evil.example'),dict(ct,Referer='http://evil.example/'),dict(ct,Host='evil.example'),dict(ct,**{'Sec-Fetch-Site':'cross-site'})):
                assert post('/action',fields_health,hdr)[0]==403
                assert post('/connection-check',dict(token=parser.token),hdr)[0]==403
            assert sha256(c.db.read_bytes()).digest()==original
            module=__import__(__name__)
            with patch.object(module,'dependencies',return_value=d), patch.object(module,'fingerprints',return_value=('hash',)), patch.object(module,'preview',return_value=([live_leg],'test')):
                fields=dict(token=c.token,mode='over15',day='all')
                same={'Origin':'null','Sec-Fetch-Site':'same-origin','Content-Type':'application/x-www-form-urlencoded'}
                assert post('/prediction-preview',fields,dict(same,**{'Sec-Fetch-Site':'cross-site'}))[0]==403
                assert post('/prediction-preview',fields,dict(same,Origin='http://evil.example'))[0]==403
                assert post('/prediction-preview',fields,dict(same,Referer='http://evil.example/'))[0]==403
                assert post('/prediction-preview',dict(fields,token='bad'),same)[0]==409 and not calls
                for hdr in contexts:
                    assert post('/prediction-preview',dict(fields,token='bad'),hdr)[0]==409 and not calls
                    assert post('/prediction-preview',fields,hdr)[0]==200 and not calls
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
    print('REPAIR 3 passed: actual GET form token, inherited health POST, diagnostic POST, missing/null browser headers, explicit foreign context rejected, invalid tokens and confirmations rejected, database unchanged.')
    print('V4 tests passed: active complete market, price and outcome ID changes, missing/duplicate fixtures, kickoff, stale price, local HTTP, cross-origin rejection, confirmation, changed-price rejection and single-use mocked submission. No provider calls.')

def draw_self_test():
    from tempfile import TemporaryDirectory
    from http.client import HTTPConnection
    import threading
    from unittest.mock import patch
    # Draw formula and eligibility: balanced 1-1 history, strict venue evidence.
    hist=DrawHistory()
    assert hist.predict('A','B') is None
    for i in range(60):
        hist.add('A','B',1,1) if i%2 else hist.add('B','A',1,1)
    p=hist.predict('A','B')
    assert p and abs(p['lh']-1)<1e-12 and abs(p['la']-1)<1e-12 and 0<p['raw']<.85
    assert hist.predict('A','unknown') is None
    # Calibration must be fit only on earlier samples; no selected sample means N/A.
    assert draw_calibrate([(0.3,0.3,1)]*400) is None
    sample=[(.3,.3,i%2) for i in range(500)]
    offset=draw_calibrate(sample)
    assert offset is not None and .49<draw_adjust(.3,offset)<.50
    empty=draw_metrics(sample,0)
    assert empty['selected']==0 and empty['hit_rate'] is None and empty['lower'] is None
    assert not draw_screen(empty,offset)
    assert not draw_screen(draw_metrics([(.99,.3,1)]*99,0),0)
    assert draw_screen(draw_metrics([(.99,.3,1)]*100,0),0)
    assert not draw_screen(draw_metrics([(.99,.3,1)]*100,0),None)
    # Last day score changes cannot alter that day's predictions or calibration.
    start=date(2024,7,1); cutoff=date(2026,7,4)
    rows=[]
    for i in range((cutoff-start).days):
        day=start+timedelta(days=i)
        rows.append((day,'Example','A' if i%2 else 'B','B' if i%2 else 'A',i%4,1))
        rows.append((day,'Example','C' if i%2 else 'D','D' if i%2 else 'C',i%3,1))
    histories,fit,metrics=draw_walk(rows,cutoff)
    assert fit is not None and metrics['n']==6 and metrics['dev']>=400
    changed=rows[:-2]+[(*r[:4],9,9) for r in rows[-2:]]
    _,fit2,m2=draw_walk(changed,cutoff)
    assert fit==fit2 and metrics['mean']==m2['mean']
    try: draw_walk(rows,cutoff-timedelta(days=1))
    except ValueError: pass
    else: raise AssertionError('Future history not rejected')
    with TemporaryDirectory() as t:
        root=Path(t); (root/'data').mkdir(); c=v3.Centre(root); now=datetime(2026,7,4,12,tzinfo=UTC)
        with closing(sqlite3.connect(c.db)) as db:
            db.executescript('CREATE TABLE fixtures(event_id TEXT PRIMARY KEY,competition,home_team,away_team,kickoff_utc,raw_json,updated_at,status);')
            fresh=now.isoformat(); future=(now+timedelta(hours=2)).isoformat(); stale=(now-timedelta(days=1)).isoformat(); past=(now-timedelta(hours=1)).isoformat()
            db.executemany('INSERT INTO fixtures VALUES(?,?,?,?,?,?,?,?)',[
                ('1','Example','A <club>','B',future,'Example',fresh,'not start'),
                ('2','Example','A','B',future,'Example',stale,'not start'),
                ('3','Example','A','B',past,'Example',fresh,'not start'),
                ('4','Other','A','B',future,'Other',fresh,'not start'),
                ('5','Example','A','Unknown',future,'Example',fresh,'not start')])
            db.commit()
        original=sha256(c.db.read_bytes()).digest()
        def canonical(league,name): return 'A' if name=='A <club>' else name
        def load(con,canonical,supported,cutoff): return rows,{}
        model=SimpleNamespace(MODEL_VERSION='hybrid_v2',COUNTRY_LEAGUES={'Country':{'division':'Example'}},canonical_history_team=canonical,resolve_team=lambda x:x,fixture_history_competition=lambda x:x,_load_prior_rows=load)
        data=draw_snapshot(c.db,now,model)
        assert data['counts']=={'unsupported':1,'insufficient history':1,'modelled':1}
        assert len(data['items'])==1 and not data['items'][0]['qualified']
        body=draw_page(c,data)
        assert 'A &lt;club&gt;' in body and 'No qualifying draw predictions' in body
        assert 'N/A' in body and '85% target not validated' in body
        styled=professional_layout(body,'/draws','','dark')
        assert 'pro dark pro-draws' in styled and 'href="/draws" class="active"' in styled
        assert '<form' not in styled and 'Analysis unavailable' in draw_page(c,error='<error>')
        server=ThreadingHTTPServer(('127.0.0.1',0),BaseHTTPRequestHandler);server.RequestHandlerClass=handler(c,server.server_port)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with patch(__name__+'.draw_snapshot',return_value=data):
                with closing(HTTPConnection('127.0.0.1',server.server_port,timeout=5)) as h:
                    h.request('GET','/draws?theme=dark'); res=h.getresponse(); html=res.read().decode()
                    assert res.status==200 and 'pro dark pro-draws' in html and 'No qualifying draw predictions' in html
                    assert 'frame-ancestors' in res.getheader('Content-Security-Policy','')
                with closing(HTTPConnection('127.0.0.1',server.server_port,timeout=5)) as h:
                    h.request('GET','/draws',headers={'Host':'evil.example'}); res=h.getresponse(); res.read()
                    assert res.status==403
            assert sha256(c.db.read_bytes()).digest()==original
        finally: server.shutdown();server.server_close();thread.join()
    print('Draw engine tests passed: formula, evidence gates, calibration isolation, same-day scores, future cutoff, abstention, minimum sample, lower-bound gate, fresh fixtures, escaped HTML, sidebar, actual HTTP and read-only database.')

# Isolated, fixed North African draw research. Never used by /draws or booking.
WATCHLIST_LEAGUES=(('Algeria','Ligue 1'),('Egypt','Premier League'),('Morocco','Botola Pro'))
WATCHLIST_SEASONS=('2025-2026','2026-2027')
WATCHLIST_RHO=-.10
WATCHLIST_THRESHOLDS=(.30,.35,.40,.45,.50,.60,.85)

def watchlist_load(root,cutoff,research=None):
    """Verify archived source evidence; no writes and no change to the original catalogue."""
    if research is None: import league_research as research
    base=root/'data'/'league_research'
    original=research.TARGETS
    data={}
    try:
        for filename,targets,identities in (
            ('remaining_leagues.db',original,WATCHLIST_LEAGUES[:2]),
            ('draw_history.db',[('Morocco','Botola Pro',0,(),('Botola Pro',))],WATCHLIST_LEAGUES[2:])):
            research.TARGETS=targets
            with closing(research.db_open(base/filename)) as con:
                con.execute('BEGIN')
                require(con.execute('PRAGMA integrity_check').fetchone()[0]=='ok','Research DB integrity failure: '+filename)
                # Only verify the explicitly selected competitions and seasons.
                for ident in identities:
                    seasons={}; evidence={}; seen=set(); keys=set()
                    for season in WATCHLIST_SEASONS:
                        snap=con.execute('SELECT * FROM snapshots WHERE country=? AND competition=? AND season=? ORDER BY cutoff DESC,id DESC LIMIT 1',(*ident,season)).fetchone()
                        require(snap is not None,'Missing source snapshot: '+str((ident,season)))
                        require(date.fromisoformat(snap[5])<=cutoff and ts(snap[6]).date()<=cutoff,'Future source evidence')
                        rows=research.verify_snapshot(con,snap)
                        keys.add(snap[3]); evidence[season]=(snap[5],snap[9],len(rows))
                        seasons[season]=[]
                        for mid,ds,k,h,a,hg,ag in rows:
                            require(mid not in seen,'Repeated source match ID across seasons: '+str(ident)); seen.add(mid)
                            seasons[season].append((date.fromisoformat(ds),h,a,hg,ag))
                    require(len(keys)==1,'Provider league key changed: '+str(ident))
                    audit_group('WATCHLIST',*ident,seasons,cutoff)
                    data[ident]=(seasons,evidence)
    finally:
        research.TARGETS=original
    return data

def watchlist_dc(p,rho=WATCHLIST_RHO):
    # Dixon-Coles low-score correction only, not a fitted DC attack/defence model.
    # The original V1 retains its exact goal rates and 75/25 blend.
    lh,la=p['lh'],p['la']
    require(all(x>=0 for x in (1-lh*la*rho,1+lh*rho,1+la*rho,1-rho)),'Invalid DC score correction')
    # Change to P(0-0)+P(1-1) = -2*rho*P(1-1).
    adjusted=p['raw']+.75*(-2*rho)*lh*la*exp(-lh-la)
    require(0<adjusted<1,'Invalid DC draw probability')
    return adjusted

def watchlist_walk(seasons,cutoff):
    from itertools import groupby
    hist=DrawHistory(); dev=[]; evaluation=[]
    audit_group('WATCHLIST','test','test',seasons,cutoff)
    rows=[(day,s,h,a,hg,ag) for s,rs in seasons.items() for day,h,a,hg,ag in rs]
    require(set(seasons)==set(WATCHLIST_SEASONS),'Unexpected watchlist season')
    for day,g in groupby(sorted(rows),key=lambda x:x[0]):
        batch=list(g)
        # Score EVERY fixture on the day before any same-day result is added.
        for _,s,h,a,hg,ag in batch:
            p=hist.predict(h,a)
            if p is None: continue
            sample=(day,h,a,int(hg==ag),p['league'],p['raw'],watchlist_dc(p))
            (dev if s==WATCHLIST_SEASONS[0] else evaluation).append(sample)
        for _,s,h,a,hg,ag in batch: hist.add(h,a,hg,ag)
    return dev,evaluation,len(seasons[WATCHLIST_SEASONS[1]])

def watchlist_offsets(dev):
    # Fit a separate intercept for each model, on the SAME earlier matches only.
    return tuple(draw_calibrate([(r[i],r[4],r[3]) for r in dev]) for i in (5,6))

def watchlist_predictions(rows,offsets):
    return [(r[3],r[4],r[5],r[6],
             draw_adjust(r[5],offsets[0]) if offsets[0] is not None else None,
             draw_adjust(r[6],offsets[1]) if offsets[1] is not None else None) for r in rows]

def watchlist_score(rows,i):
    require(i in range(1,6),'Invalid model index')
    if not rows or any(r[i] is None for r in rows): return None
    probs=[(r[i],r[0]) for r in rows]
    n=len(probs)
    require(all(isfinite(p) and 0<p<1 and y in (0,1) for p,y in probs),'Invalid scored sample')
    return dict(n=n,mean=sum(p for p,y in probs)/n,actual=sum(y for p,y in probs)/n,
                brier=sum((p-y)**2 for p,y in probs)/n,
                loss=-sum(log(p if y else 1-p) for p,y in probs)/n,
                ece=sum(abs(sum(p-y for p,y in b)) for j in range(10)
                        if (b:=[(p,y) for p,y in probs if min(9,int(p*10))==j]))/n)

def watchlist_threshold(rows,i,threshold):
    require(i in range(1,6),'Invalid model index')
    if any(r[i] is None for r in rows): return None
    selected=[r[0] for r in rows if r[i]>=threshold]
    hit=sum(selected); n=len(selected)
    return n,hit,hit/n if n else None,draw_wilson(hit,n)

def run_watchlist_backtest(root):
    cutoff=utc().date()
    data=watchlist_load(root,cutoff)
    reports={ident:watchlist_walk(seasons,cutoff) for ident,(seasons,_) in data.items()}
    dev=[r for a,b,c in reports.values() for r in a]
    offsets=watchlist_offsets(dev)
    print('NORTH AFRICAN DRAW RESEARCH | Data by football-charts.com | cutoff exclusive:',cutoff)
    print('Earlier season: 2025-2026; evaluation: 2026-2027 (ongoing). Previously inspected data; NOT an independent holdout.')
    print('Fixed rho:',WATCHLIST_RHO,'| separate intercepts fitted on earlier common sample only:',offsets if all(x is not None for x in offsets) else 'insufficient calibration data (N/A)')
    print('Calibration matches:',len(dev),'| source SHA256:',sha256(Path(__file__).read_bytes()).hexdigest())
    pooled=[]; total_targets=0
    model_names=('league prior','venue V1 raw','DC blend raw','venue V1 calibrated','DC blend calibrated')
    def output(label,rows,targets):
        print('\n'+label,'| scored:',len(rows),'/',targets)
        print('MODEL | MEAN P | DRAW RATE | BRIER | LOG LOSS | ECE')
        for i,name in enumerate(model_names,1):
            m=watchlist_score(rows,i)
            if m is None: print(name,'| N/A');continue
            print(f'{name:21} | {m["mean"]:.2%} | {m["actual"]:.2%} | {m["brier"]:.6f} | {m["loss"]:.6f} | {m["ece"]:.6f}')
        m1=watchlist_score(rows,4); m2=watchlist_score(rows,5)
        if m1 and m2:
            print(f'Paired calibrated DC minus V1: log loss {m2["loss"]-m1["loss"]:+.6f}, Brier {m2["brier"]-m1["brier"]:+.6f}')
    for ident,(earlier,later,targets) in sorted(reports.items()):
        print('\nSOURCE:',*ident)
        for s,(c,h,n) in data[ident][1].items(): print(s,'| N',n,'| snapshot cutoff',c,'| SHA256',h)
        rows=watchlist_predictions(later,offsets)
        pooled.extend(rows);total_targets+=targets
        output(' / '.join(ident),rows,targets)
    output('POOLED (match-weighted, common sample)',pooled,total_targets)
    print('\nDESCRIPTIVE THRESHOLD DIAGNOSTICS | not tuned or approved')
    print('MODEL | THRESHOLD | SELECTED / SCORED | CORRECT | SELECTED HIT RATE | NOMINAL 95% LOWER BOUND')
    for i in (4,5):
        for t in WATCHLIST_THRESHOLDS:
            v=watchlist_threshold(pooled,i,t)
            if v is None: print(model_names[i-1],f'{t:.0%}','N/A');continue
            n,h,rate,low=v
            print(model_names[i-1],f'{t:.0%}',f'{n}/{len(pooled)}',h,
                  f'{rate:.2%}' if rate is not None else 'N/A',f'{low:.2%}' if low is not None else 'N/A')
        v=watchlist_threshold(pooled,i,DRAW_TARGET)
        screen=bool(v and v[0]>=DRAW_MIN_SELECTED and v[3] is not None and v[3]>=DRAW_TARGET)
        print(model_names[i-1],'| 85% sample/lower-bound check:', 'PASS (descriptive only)' if screen else 'NOT VALIDATED')
    print('READ ONLY. No provider requests, production changes, forecasts, booking, retuning or promotion.')
    return 0

def watchlist_self_test():
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from collections import defaultdict
    import league_research as research
    cutoff=date(2026,12,17)
    # Use actual provider schema and archived bytes, not invented production columns.
    # Synthetic scores are for regression tests only.
    fixture_teams=('A','B','C','D')
    def sample(start,n):
        result=[]
        for i in range(n):
            h=fixture_teams[i%4]; a=fixture_teams[(i+1+i//4%3)%4]
            result.append((start+timedelta(days=i//2),h,a,i%3,(i//3)%3))
        return result
    seasons={WATCHLIST_SEASONS[0]:sample(date(2025,8,1),160),
             WATCHLIST_SEASONS[1]:sample(date(2026,8,1),80)}
    dev,evaluation,targets=watchlist_walk(seasons,cutoff)
    assert dev and evaluation and targets==80
    assert all(r[6]>=r[5] and 0<r[6]<1 for r in dev+evaluation)
    p=DrawHistory()
    for day,h,a,hg,ag in seasons[WATCHLIST_SEASONS[0]]: p.add(h,a,hg,ag)
    pp=p.predict('A','B')
    assert pp and abs(watchlist_dc(pp,0)-pp['raw'])<1e-12
    assert abs(watchlist_dc(pp)-pp['raw']-.75*.20*pp['lh']*pp['la']*exp(-pp['lh']-pp['la']))<1e-12
    changed={s:list(rs) for s,rs in seasons.items()}
    day=changed[WATCHLIST_SEASONS[1]][0][0]
    changed[WATCHLIST_SEASONS[1]]=[(d,h,a,5,0) if d==day else (d,h,a,hg,ag) for d,h,a,hg,ag in changed[WATCHLIST_SEASONS[1]]]
    dev2,eval2,_=watchlist_walk(changed,cutoff)
    assert dev2==dev
    assert [(r[:3],r[4:]) for r in evaluation if r[0]==day]==[(r[:3],r[4:]) for r in eval2 if r[0]==day]
    assert watchlist_offsets(dev)==(None,None)  # insufficient calibration must not be disguised
    offs=watchlist_offsets(dev*10)
    assert all(x is not None for x in offs)
    preds=watchlist_predictions(evaluation,offs)
    assert all(watchlist_score(preds,i)['n']==len(evaluation) for i in range(1,6))
    assert watchlist_score(watchlist_predictions(evaluation,(None,None)),4) is None
    assert watchlist_threshold([(1,.2,.2,.2,.2,.2)],5,.85)==(0,0,None,None)
    # Evidence verification with the two separate databases and unchanged source/rows.
    original=research.TARGETS
    with TemporaryDirectory() as tmp:
        root=Path(tmp); base=root/'data'/'league_research'
        for filename,idents in (('remaining_leagues.db',WATCHLIST_LEAGUES[:2]),('draw_history.db',WATCHLIST_LEAGUES[2:])):
            with closing(research.db_open(base/filename,True)) as con:
                entries=[dict(country=c,name=n,type='league',league='league'+str(WATCHLIST_LEAGUES.index((c,n))),seasons=list(WATCHLIST_SEASONS)) for c,n in idents]
                now=datetime(2026,12,17,12,tzinfo=UTC)
                blob=json.dumps(dict(leagues=entries,count=len(entries))).encode()
                cid=research.save_catalog(con,blob,now)
                for e,ident in zip(entries,idents):
                    target=(*ident,0,(),(ident[1],))
                    for s,rs in seasons.items():
                        matches=[dict(id=f'{s}-{i}',date=d.isoformat(),homeTeam=h,awayTeam=a,score=f'{hg}:{ag}',stage='league') for i,(d,h,a,hg,ag) in enumerate(rs)]
                        raw=json.dumps(dict(league=e['league'],season=s,count=len(matches),matches=matches)).encode()
                        research.save_results(con,target,e,s,cutoff,cid,raw,now)
        hashes={x:sha256(x.read_bytes()).hexdigest() for x in base.glob('*.db')}
        loaded=watchlist_load(root,cutoff,research)
        assert set(loaded)==set(WATCHLIST_LEAGUES) and research.TARGETS is original
        assert hashes=={x:sha256(x.read_bytes()).hexdigest() for x in base.glob('*.db')}
        with closing(research.db_open(base/'draw_history.db',True)) as con:
            with con: con.execute('UPDATE rows SET home_goals=20')
        try:watchlist_load(root,cutoff,research)
        except ValueError:pass
        else:raise AssertionError('Tampered evidence accepted')
        assert research.TARGETS is original
    print('Watchlist tests passed: verified separate sources, chronology, same-day isolation, fixed DC correction, earlier calibration, common sample, abstention, read-only database and tamper rejection.')


# Older API-Football history: isolated staging only, no production integration.
DRAW_API_URL='https://v3.football.api-sports.io/fixtures'
DRAW_API_LEAGUES=((233,'Egypt','Premier League'),(186,'Algeria','Ligue 1'),(200,'Morocco','Botola Pro'))
DRAW_API_YEARS=(2022,2023,2024)
DRAW_API_SCHEMA="""
CREATE TABLE IF NOT EXISTS api_archive(
 league_id INTEGER NOT NULL, season INTEGER NOT NULL, fetched_utc TEXT NOT NULL,
 source_url TEXT NOT NULL, request_json TEXT NOT NULL, raw_sha256 TEXT NOT NULL,
 raw BLOB NOT NULL, accepted INTEGER NOT NULL, skipped_json TEXT NOT NULL,
 PRIMARY KEY (league_id,season));
CREATE TABLE IF NOT EXISTS api_matches(
 league_id INTEGER NOT NULL, season INTEGER NOT NULL, fixture_id INTEGER NOT NULL UNIQUE,
 kickoff_utc TEXT NOT NULL, phase TEXT NOT NULL,
 home_id INTEGER NOT NULL, home_name TEXT NOT NULL,
 away_id INTEGER NOT NULL, away_name TEXT NOT NULL,
 home_goals INTEGER NOT NULL, away_goals INTEGER NOT NULL,
 PRIMARY KEY (league_id,season,fixture_id),
 FOREIGN KEY (league_id,season) REFERENCES api_archive(league_id,season));
"""

def draw_api_path(root):
    return root/'data'/'league_research'/'draw_api_history.db'

def draw_api_params(league_id,season):
    return dict(league=league_id,season=season,timezone='UTC')

def draw_api_open(path,write=False):
    if write:
        path.parent.mkdir(parents=True,exist_ok=True)
        con=sqlite3.connect(path,timeout=20)
        con.execute('PRAGMA foreign_keys=ON')
        con.executescript(DRAW_API_SCHEMA)
    else:
        con=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=20)
        con.execute('PRAGMA query_only=ON')
    return con

def draw_api_parse(raw,ident,season,cutoff,leagues=None):
    """Strictly verify identity, fully paged response, status and full-time scores."""
    from collections import Counter
    league_id,country,name=ident
    require(season in DRAW_API_YEARS and ident in (DRAW_API_LEAGUES if leagues is None else leagues),'Unrecognised API-Football target')
    d=json.loads(raw)
    require(isinstance(d,dict) and d.get('get')=='fixtures','Unexpected API-Football endpoint response')
    require(d.get('errors') in ([],{}),'API returned an error (check plan, quota and access)')
    params=d.get('parameters',{})
    require(isinstance(params,dict) and str(params.get('league'))==str(league_id) and str(params.get('season'))==str(season),'Response parameters do not match request')
    require(params.get('timezone','UTC')=='UTC','Unexpected response timezone')
    page=d.get('paging',{})
    require(page.get('current')==1 and page.get('total')==1,'Unexpected pagination; stop rather than silently stage a partial season')
    matches=d.get('response')
    require(isinstance(matches,list) and matches and type(d.get('results')) is int and d['results']==len(matches),'Empty or inconsistent response')
    rows=[]; seen=set(); identities=set(); skipped=Counter()
    for item in matches:
        league=item['league']; fixture=item['fixture']; teams=item['teams']
        require(league['id']==league_id and league['country']==country and league['name']==name and league['season']==season,'Response competition/season mismatch')
        fid=fixture['id']; require(type(fid) is int and fid>0 and fid not in seen,'Invalid or duplicate API fixture ID'); seen.add(fid)
        h,a=teams['home'],teams['away']
        hid,aid=h['id'],a['id']; hn,an=h['name'],a['name']
        require(type(hid) is int and type(aid) is int and hid>0 and aid>0 and hid!=aid,'Invalid team IDs')
        require(all(isinstance(x,str) and x and x.strip()==x for x in (hn,an)) and hn.casefold()!=an.casefold(),'Invalid team names')
        status=fixture['status']['short']; require(isinstance(status,str) and bool(re.fullmatch(r'[A-Z0-9]{1,5}',status)),'Invalid match status')
        # Walkovers, abandoned, extra time and non-final fixtures are NOT FT results.
        if status!='FT':
            skipped[status]+=1; continue
        rawdate=fixture['date']; dt=datetime.fromisoformat(rawdate.replace('Z','+00:00'))
        require(dt.tzinfo is not None and dt.utcoffset()==timedelta(0),'Non-UTC or naive fixture date')
        require(type(fixture['timestamp']) is int and dt.timestamp()==fixture['timestamp'],'Fixture timestamp mismatch')
        require(season<=dt.year<=season+1 and dt.date()<cutoff,'Final score outside eligible historical dates')
        phase=league['round']; require(isinstance(phase,str) and phase.strip()==phase and phase,'Missing league round/phase')
        key=(dt.date(),hid,aid); require(key not in identities,'Duplicate fixture day/team identity'); identities.add(key)
        score=item['score']['fulltime']; hg,ag=score['home'],score['away']
        require(type(hg) is int and type(ag) is int and 0<=hg<=30 and 0<=ag<=30,'Invalid or missing FT goals')
        require(item['goals']['home']==hg and item['goals']['away']==ag,'Final/full-time score mismatch')
        rows.append((league_id,season,fid,dt.astimezone(UTC).isoformat(),phase,hid,hn,aid,an,hg,ag))
    require(rows,'No eligible regular-time final results')
    return sorted(rows,key=lambda r:r[2]),dict(sorted(skipped.items()))

def draw_api_verify(con,ident,season,leagues=None):
    archive=con.execute('SELECT fetched_utc,source_url,request_json,raw_sha256,raw,accepted,skipped_json FROM api_archive WHERE league_id=? AND season=?',(ident[0],season)).fetchone()
    if archive is None: return None
    stamp,url,req,hash_,raw,n,skipped=archive
    stamp=datetime.fromisoformat(stamp)
    require(stamp.tzinfo is not None and stamp.utcoffset()==timedelta(0) and stamp<=utc(),'Invalid evidence capture time')
    require(url==DRAW_API_URL and json.loads(req)==draw_api_params(ident[0],season),'Invalid archived API request identity')
    require(sha256(raw).hexdigest()==hash_,'Raw API evidence hash mismatch')
    parsed,exclusions=draw_api_parse(raw,ident,season,stamp.date(),leagues)
    actual=con.execute('SELECT * FROM api_matches WHERE league_id=? AND season=? ORDER BY fixture_id',(ident[0],season)).fetchall()
    require(actual==parsed and n==len(parsed) and json.loads(skipped)==exclusions,'Stored API records differ from raw evidence')
    return parsed,exclusions,hash_

def draw_api_save(con,ident,season,raw,now):
    require(now.tzinfo is not None and now.utcoffset()==timedelta(0) and now<=utc(),'Invalid evidence time')
    rows,skipped=draw_api_parse(raw,ident,season,now.date())
    league_id=ident[0]
    before=draw_api_verify(con,ident,season)
    if before is not None: return len(before[0]),False
    with con:
        con.execute('INSERT INTO api_archive VALUES(?,?,?,?,?,?,?,?,?)',(league_id,season,now.isoformat(),DRAW_API_URL,json.dumps(draw_api_params(league_id,season),sort_keys=True),sha256(raw).hexdigest(),raw,len(rows),json.dumps(skipped,sort_keys=True)))
        con.executemany('INSERT INTO api_matches VALUES(?,?,?,?,?,?,?,?,?,?,?)',rows)
    return len(rows),True

def draw_api_inventory(con,verbose=True,leagues=None):
    from collections import Counter
    require(con.execute('PRAGMA integrity_check').fetchone()[0]=='ok','API research DB integrity failure')
    require(not con.execute('PRAGMA foreign_key_check').fetchall(),'API research DB foreign key failure')
    leagues=tuple(DRAW_API_LEAGUES if leagues is None else leagues)
    targets={(t[0],s) for t in leagues for s in DRAW_API_YEARS}
    existing=set(con.execute('SELECT league_id,season FROM api_archive'))
    require(existing<=targets,'Unexpected league/season in draw API research database')
    missing=[]; total=0
    for ident in leagues:
        for season in DRAW_API_YEARS:
            v=draw_api_verify(con,ident,season,leagues)
            if v is None:
                missing.append((ident,season))
                if verbose: print('MISSING:',ident[1],ident[2],f'{season}/{season+1}')
                continue
            rows,skips,digest=v; total+=len(rows)
            phases=Counter(re.sub(r'\s+-\s+\d+$','',r[4]) for r in rows)
            if verbose:
                print('VERIFIED:',ident[1],ident[2],f'{season}/{season+1}','| FT:',len(rows),
                      '| draws:',f'{sum(r[-2]==r[-1] for r in rows)/len(rows):.1%}',
                      '| avg goals:',f'{sum(r[-2]+r[-1] for r in rows)/len(rows):.2f}')
                print('  phases:',dict(phases),'| non-FT excluded:',skips)
                print('  date range:',min(r[3][:10] for r in rows),'to',max(r[3][:10] for r in rows),'| raw SHA256:',digest)
    if verbose: print('Verified league-seasons:',len(targets)-len(missing),'/',len(targets),'| FT observations:',total)
    return missing,total

def draw_api_report(root):
    path=draw_api_path(root)
    if not path.is_file():
        print('No API-Football history staged. Run --draw-history-download first.')
        return 1
    with closing(draw_api_open(path)) as con:
        con.execute('BEGIN')
        missing,total=draw_api_inventory(con)
    print('STAGED EVIDENCE ONLY. Provider completeness, competition phases and cross-source club identities require review before modeling.')
    print('READ ONLY. No network, production database or dashboard changes.')
    return 1 if missing else 0

class DrawApiClient:
    """Nine authorised historical requests maximum, spaced below free-plan minute limit."""
    def __init__(self,key):
        import requests
        self.session=requests.Session()
        # Avoid authentication being forwarded to a redirect or configured proxy.
        self.session.trust_env=False
        self.key=key; self.calls=0; self.last=None; self.remaining=None
    def close(self):
        self.session.close()
    def fetch(self,ident,season):
        print('Downloading',ident[1],ident[2],f'{season}/{season+1}','...',flush=True)
        return self.get_raw(DRAW_API_URL,draw_api_params(ident[0],season))
    def get_raw(self,url,params):
        import time
        import requests
        require(url in (DRAW_API_URL,DRAW_API_URL+'/statistics'),'Unexpected API endpoint')
        require(self.calls<9,'Local nine-request budget reached')
        require(self.remaining is None or self.remaining>0,'Daily API quota exhausted; resume another day')
        if self.last is not None:
            remaining=7.0-(time.monotonic()-self.last)
            if remaining>0: time.sleep(remaining)
        self.calls+=1; self.last=time.monotonic()
        try:
            with self.session.get(url,params=params,
                                  headers={'x-apisports-key':self.key,'Accept':'application/json'},
                                  timeout=(15,60),allow_redirects=False,stream=True) as res:
                require(res.status_code==200,'API HTTP '+str(res.status_code)+'; no retry, resume after resolving access or quota')
                quota=res.headers.get('x-ratelimit-requests-remaining')
                if quota is not None and quota.isdigit(): self.remaining=int(quota)
                chunks=[]; size=0
                for chunk in res.iter_content(65536):
                    size+=len(chunk); require(size<=24*1024*1024,'API response too large')
                    chunks.append(chunk)
                raw=b''.join(chunks)
        except requests.RequestException:
            # Never echo request objects, headers or the key.
            raise RuntimeError('API network request failed; previous verified seasons retained') from None
        return raw

def draw_api_download(root,client_factory=None,prompt=None):
    from getpass import getpass
    path=draw_api_path(root)
    with closing(draw_api_open(path,True)) as con:
        missing,total=draw_api_inventory(con,verbose=False)
        print('API-FOOTBALL | historical staging | missing league-seasons:',len(missing),'| existing FT rows:',total)
        if missing:
            key=(prompt or getpass)('API-Football key (hidden): ').strip()
            require(bool(key) and not any(x.isspace() for x in key),'Empty or invalid API key')
            client=(client_factory or DrawApiClient)(key)
            key=None
            try:
                for ident,season in missing:
                    raw=client.fetch(ident,season)
                    count,new=draw_api_save(con,ident,season,raw,utc())
                    print('STAGED' if new else 'CACHED',ident[1],ident[2],season,'| eligible FT:',count,flush=True)
            finally:
                client.close()
        else: print('All nine league-seasons are already cached and verified. No API requests.')
    return draw_api_report(root)

def draw_api_self_test():
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    ident=DRAW_API_LEAGUES[0]; now=datetime(2026,12,17,12,tzinfo=UTC)
    def sample(ident,season):
        d=datetime(season,8,1,18,tzinfo=UTC)
        base=dict(fixture=dict(id=ident[0]*10000+season,date=d.isoformat(),timestamp=int(d.timestamp()),status=dict(short='FT')),
                  league=dict(id=ident[0],country=ident[1],name=ident[2],season=season,round='Regular Season - 1'),
                  teams=dict(home=dict(id=1,name='Home'),away=dict(id=2,name='Away')),
                  goals=dict(home=1,away=1),score=dict(fulltime=dict(home=1,away=1)))
        return dict(get='fixtures',parameters=draw_api_params(ident[0],season),errors=[],results=1,paging=dict(current=1,total=1),response=[base])
    blob=lambda x:json.dumps(x).encode()
    good=sample(ident,2022)
    rows,skips=draw_api_parse(blob(good),ident,2022,now.date())
    assert len(rows)==1 and rows[0][-2:]==(1,1) and not skips
    for modify in (
        lambda d:d.update(errors={'plan':'access denied'}),
        lambda d:d.update(paging=dict(current=1,total=2)),
        lambda d:d.update(results=2),
        lambda d:d['response'][0]['league'].update(id=1),
        lambda d:d['response'][0]['fixture'].update(timestamp=0),
        lambda d:d['response'][0]['score']['fulltime'].update(home=None),
        lambda d:d['response'][0]['goals'].update(away=2),
        lambda d:(d['response'].append(d['response'][0]),d.update(results=2))):
        bad=sample(ident,2022);modify(bad)
        try: draw_api_parse(blob(bad),ident,2022,now.date())
        except ValueError:pass
        else:raise AssertionError('Invalid API evidence accepted')
    unfinished=sample(ident,2022); extra=sample(ident,2022)['response'][0]
    extra['fixture']['id']+=1; extra['fixture']['status']['short']='AWD'
    unfinished['response'].append(extra);unfinished['results']=2
    assert draw_api_parse(blob(unfinished),ident,2022,now.date())[1]=={'AWD':1}
    with TemporaryDirectory() as tmp, patch(__name__+'.utc',return_value=now):
        root=Path(tmp); path=draw_api_path(root)
        with closing(draw_api_open(path,True)) as con:
            assert draw_api_save(con,ident,2022,blob(good),now)==(1,True)
            assert draw_api_save(con,ident,2022,blob(good),now)==(1,False)
            assert len(draw_api_inventory(con,False)[0])==8
        before=sha256(path.read_bytes()).digest()
        with closing(draw_api_open(path)) as con: assert draw_api_verify(con,ident,2022)
        assert sha256(path.read_bytes()).digest()==before
        attempted=[]
        class FakeClient:
            def __init__(self,key): assert key=='synthetic'
            def fetch(self,ident,season):
                attempted.append((ident,season));return blob(sample(ident,season))
            def close(self):pass
        with patch(__name__+'.draw_api_report',return_value=0):
            assert draw_api_download(root,FakeClient,lambda _:'synthetic')==0
            assert len(attempted)==8
            assert draw_api_download(root,FakeClient,lambda _:None)==0
            assert len(attempted)==8
        with closing(draw_api_open(path)) as con: assert draw_api_inventory(con,False)==([],9)
        with closing(draw_api_open(path,True)) as con:
            with con:con.execute('UPDATE api_matches SET home_goals=20 WHERE league_id=? AND season=?',(ident[0],2022))
        with closing(draw_api_open(path)) as con:
            try:draw_api_verify(con,ident,2022)
            except ValueError:pass
            else:raise AssertionError('Tampered normalized rows accepted')
    print('API history tests passed: exact target, FT score/UTC, pagination, duplicates, non-FT exclusion, raw evidence, cache/resume, read-only verification and tamper rejection. No API calls.')


# Explicit research-only cross-source identity bridges. No production alias mutation.
# API team IDs are from the user's verified archive; spelling variants are scoped
# to the exact competition. Unknown clubs keep a separate Charts identity.
ADV_LINKS={
 233:{
 'Al Ahly':(1577,'Al Ahly'),'Al Ittihad':(1572,'Al Ittihad'),'Al Masry':(1031,'AL Masry'),
 'Arab Contractors':(1575,'El Mokawloon'),'Ceramica Cleopatra':(14651,'Ceramica Cleopatra'),
 'El Gaish':(1039,'El Geish'),'El Gouna':(1574,'El Gouna FC'),'El Ismaily':(1030,'Ismaily SC'),
 'Enppi':(1037,'Enppi'),'Ghazl El Mahallah':(13819,'Ghazl El Mehalla'),
 'Haras El Hodood':(1576,'Haras El Hodood'),'Modern Sport':(16431,'Future FC'),
 'National Bank Egypt':(15570,'National Bank of Egypt'),'Petrojet':(1041,'Petrojet'),
 'Pharco':(15736,'Pharco'),'Pyramids':(1036,'Pyramids FC'),'Smouha':(1044,'Smouha SC'),
 'ZED':(7520,'Masr'),'Zamalek':(1040,'Zamalek SC')},
 186:{
 'ASO Chlef':(931,'ASO Chlef'),'Ben Aknoun':(10792,'Ben Aknoun'),'Biskra':(909,'US Biskra'),
 'CR Belouizdad':(904,'CR Belouizdad'),'Constantine':(911,'CS Constantine'),'ES Setif':(905,'ES Setif'),
 'El Bayadh':(10743,'El Bayadh'),'Kabylie':(918,'JS Kabylie'),'Khenchela':(10752,'Khenchela'),
 'MC Alger':(906,'MC Alger'),'Mostaganem':(1070,'Mostaganem'),'Olympique Akbou':(10780,'Olympique Akbou'),
 'Oran':(907,'MC Oran'),'Paradou':(915,'Paradou AC'),'Saoura':(914,'JS Saoura'),'USM Alger':(910,'USM Alger')},
 200:{
 'Berkane':(962,'Renaissance Berkane'),'COD Meknes':(22218,'CODM Meknès'),
 'Dcheira':(3454,'Olympique Dcheïra'),'Difaa El Jadidi':(964,'Difaa EL Jadida'),
 'FAR Rabat':(969,'FAR Rabat'),'FUS Rabat':(977,'FUS Rabat'),'Hassania Agadir':(973,'Hassania Agadir'),
 'IR Tanger':(974,'Ittihad Tanger'),'Maghreb Fez':(3453,'Maghreb Fès'),'Moghreb Tetouan':(965,'Moghreb Tetouan'),
 'Olympique de Safi':(975,'Olympique Safi'),'Raja Casablanca':(976,'Raja Casablanca'),
 'Renaissance Zemamra':(3449,'CR Khemis Zemamra'),'Union Touarga':(14806,'UTS Rabat'),'Wydad AC':(968,'Wydad AC')}}
ADV_FEATURES=('venue draw logit','league draw logit','goal total','goal imbalance',
              'Elo strength gap','recent draw tendency','venue draw tendency','head-to-head draw tendency')
ADV_RIDGE=.08
ADV_TRAIN=(2023,2024)
ADV_EVAL=(2025,2026)

def adv_api_key(team_id): return 'api:'+str(team_id)

def adv_bridge(lid,observed,charts):
    links=ADV_LINKS[lid]; result={}; unlinked=[]
    require(len({pair[0] for pair in links.values()})==len(links),'Duplicate cross-source target')
    for name in sorted(charts):
        if name in links:
            team_id,api_name=links[name]
            require(api_name in observed.get(team_id,set()),'Cross-source identity evidence missing: '+name+' / '+api_name)
            result[name]=adv_api_key(team_id)
        else:
            result[name]='charts:'+name
            unlinked.append(name)
    require(len(set(result.values()))==len(result),'Cross-source identity collision')
    return result,unlinked

def adv_validate(rows,cutoff,seasons=None):
    from collections import defaultdict
    periods=defaultdict(lambda:defaultdict(list)); seen=set()
    for day,year,lid,h,a,hg,ag in rows:
        require(day<cutoff and 2022<=year<=2026 and year<=day.year<=year+1 and h!=a,'Invalid advanced history identity/date')
        require(type(hg) is int and type(ag) is int and 0<=hg<=30 and 0<=ag<=30,'Invalid score')
        key=(lid,day,h,a);require(key not in seen,'Duplicate canonical fixture');seen.add(key)
        periods[lid][year].append(day)
    if isinstance(seasons,dict):
        require(set(periods)==set(seasons),'Missing or unexpected league in advanced history')
    for lid,ss in periods.items():
        wanted=seasons[lid] if isinstance(seasons,dict) else range(2022,2027) if seasons is None else seasons
        require(set(ss)==set(wanted),'Missing season in advanced history')
        p=[(min(ss[y]),max(ss[y])) for y in sorted(ss)]
        require(all(a[1]<b[0] for a,b in zip(p,p[1:])),'Overlapping season periods')

def adv_load(root,cutoff):
    from collections import defaultdict,Counter
    charts=watchlist_load(root,cutoff)
    allrows=[]; info={}
    with closing(draw_api_open(draw_api_path(root))) as con:
        con.execute('BEGIN')
        missing,total=draw_api_inventory(con,verbose=False)
        require(not missing,'Nine API-Football league-seasons are required')
        for ident in DRAW_API_LEAGUES:
            lid,country,name=ident
            observed=defaultdict(set); older=[]; excluded=Counter()
            for year in DRAW_API_YEARS:
                rr,skips,rawhash=draw_api_verify(con,ident,year)
                for _,_,fid,kick,phase,hid,hn,aid,an,hg,ag in rr:
                    observed[hid].add(hn);observed[aid].add(an)
                    # Explicitly exclude non-regular phases from older API history.
                    if re.sub(r'\s+-\s+\d+$','',phase)!='Regular Season':
                        excluded[phase.split(' - ')[0]]+=1;continue
                    older.append((date.fromisoformat(kick[:10]),year,lid,adv_api_key(hid),adv_api_key(aid),hg,ag))
            seasons,ev=charts[(country,name)]
            names={t for rs in seasons.values() for row in rs for t in row[1:3]}
            mapping,unlinked=adv_bridge(lid,observed,names)
            recent=[(day,int(s[:4]),lid,mapping[h],mapping[a],hg,ag) for s,rs in seasons.items() for day,h,a,hg,ag in rs]
            allrows.extend(older+recent)
            info[lid]=dict(league=country+' / '+name,api=len(older),charts=len(recent),excluded=dict(excluded),
                           links=len(names)-len(unlinked),unlinked=unlinked,mapping=mapping)
    adv_validate(allrows,cutoff)
    return allrows,info

def adv_logit(p):
    p=min(.999999,max(.000001,p));return log(p/(1-p))

def adv_sigmoid(x):
    # Clipping only ensures numeric stability, not promotion or probability inflation.
    return 1/(1+exp(-max(-35.,min(35.,x))))

class AdvDrawHistory:
    def __init__(self):
        from collections import defaultdict,deque
        self.base=DrawHistory()
        self.elo=defaultdict(lambda:1500.)
        self.h2h=defaultdict(lambda:deque(maxlen=6))
    def features(self,h,a):
        b=self.base;p=b.predict(h,a)
        if p is None:return None
        league=p['league']
        def shrunk(values,prior=8):
            return (sum(values)+prior*league)/(len(values)+prior)
        recent=(shrunk(b.form[h])+shrunk(b.form[a]))/2
        venue=(shrunk([hg==ag for hg,ag in b.home[h]])+shrunk([hg==ag for hg,ag in b.away[a]]))/2
        direct=shrunk(self.h2h.get(tuple(sorted((h,a))),()),5)
        gap=abs(self.elo[h]+50.-self.elo[a])/400.
        x=(adv_logit(p['raw']),adv_logit(league),p['lh']+p['la'],abs(p['lh']-p['la']),
           gap,recent,venue,direct)
        return league,p['raw'],watchlist_dc(p),x
    def add_day(self,rows):
        from collections import defaultdict
        changes=defaultdict(float)
        # Ratings for every match on the same date use the prior-day snapshot.
        for day,year,lid,h,a,hg,ag in rows:
            e=1/(1+10**((self.elo[a]-self.elo[h]-50)/400))
            y=1. if hg>ag else .5 if hg==ag else 0.
            delta=20*(y-e)
            changes[h]+=delta;changes[a]-=delta
        for team,delta in changes.items(): self.elo[team]+=delta
        for day,year,lid,h,a,hg,ag in sorted(rows):
            self.base.add(h,a,hg,ag);self.h2h[tuple(sorted((h,a)))].append(hg==ag)

def adv_walk(rows,cutoff,seasons=None):
    from collections import defaultdict,Counter
    from itertools import groupby
    adv_validate(rows,cutoff,seasons)
    hist=defaultdict(AdvDrawHistory); samples=[];targets=Counter()
    for day,g in groupby(sorted(rows),key=lambda x:x[0]):
        batch=list(g);by_league=defaultdict(list)
        for row in batch:
            _,year,lid,h,a,hg,ag=row
            by_league[lid].append(row)
            if year==2022:continue # warm-up only
            targets[lid,year]+=1
            out=hist[lid].features(h,a)
            if out is not None:
                league,v1,dc,x=out
                samples.append((day,year,lid,h,a,int(hg==ag),league,v1,dc,x))
        for lid,group in by_league.items():hist[lid].add_day(group)
    return samples,targets

def adv_fit(samples,train_seasons=None):
    # Fixed regularized logistic regression. Scaling and parameters learnt from
    # 2023/24 and 2024/25 only. No dependency on sklearn or evaluation outcomes.
    train_seasons=ADV_TRAIN if train_seasons is None else train_seasons
    train=[(r[-1],r[5]) for r in samples if r[1] in train_seasons]
    n=len(train); require(n>=400 and min(sum(y for x,y in train),sum(1-y for x,y in train))>=50,'Insufficient training evidence')
    k=len(ADV_FEATURES)
    means=tuple(sum(x[i] for x,y in train)/n for i in range(k))
    sds=tuple(max(1e-8,sqrt(sum((x[i]-means[i])**2 for x,y in train)/n)) for i in range(k))
    z=[(tuple((x[i]-means[i])/sds[i] for i in range(k)),y) for x,y in train]
    weights=[adv_logit(sum(y for x,y in train)/n)]+[0.]*k
    for _ in range(600):
        grad=[0.]*(k+1)
        for x,y in z:
            err=adv_sigmoid(weights[0]+sum(w*v for w,v in zip(weights[1:],x)))-y
            grad[0]+=err
            for i,value in enumerate(x,1):grad[i]+=err*value
        new=[w-.10*(g/n+(ADV_RIDGE*w if i else 0.)) for i,(w,g) in enumerate(zip(weights,grad))]
        if max(abs(a-b) for a,b in zip(weights,new))<1e-8:
            weights=new;break
        weights=new
    require(all(isfinite(x) for x in weights),'Non-finite fitted parameters')
    return means,sds,tuple(weights),n

def adv_predict(fit,x):
    means,sds,w,n=fit
    return adv_sigmoid(w[0]+sum(wi*(v-m)/s for wi,v,m,s in zip(w[1:],x,means,sds)))

def run_advanced_draw(root):
    cutoff=utc().date()
    rows,info=adv_load(root,cutoff)
    samples,targets=adv_walk(rows,cutoff)
    fitted=adv_fit(samples)
    print('ADVANCED DRAW RESEARCH | chronological, isolated | cutoff exclusive:',cutoff)
    print('Sources: API-Football (2022/23–2024/25); football-charts.com (2025/26–2026/27).')
    print('Fixed architecture: eight features, ridge',ADV_RIDGE,'| warm-up 2022/23; train 2023/24 & 2024/25; frozen model evaluated 2025/26 & 2026/27.')
    print('League prior, V1 and fixed DC are compared on the same eligible fixtures.')
    print('Previously examined seasons: exploratory transfer comparison, NOT independent prospective proof.')
    print('Source SHA256:',sha256(Path(__file__).read_bytes()).hexdigest())
    for lid,m in info.items():
        print(m['league'],'| older regular FT',m['api'],'| Charts league FT',m['charts'],'| mapped clubs',m['links'],'| non-regular excluded',m['excluded'])
        print('  Separate chart-only identities:',m['unlinked'])
    print('Charts source has league-stage labels only; finer phase comparability is unverified.')
    print('Scored training matches:',fitted[3],'| coefficients:',tuple(round(w,6) for w in fitted[2]))
    print('Feature order:',ADV_FEATURES)
    evaluation=[r for r in samples if r[1] in ADV_EVAL]
    def format_rows(rr):return [(r[5],r[6],r[7],r[8],adv_predict(fitted,r[-1])) for r in rr]
    names=('league prior','venue V1 raw','DC blend raw','advanced logistic')
    def output(label,rr,denom):
        print('\n'+label,'| scored',len(rr),'/',denom)
        for i,name in enumerate(names,1):
            m=watchlist_score(rr,i)
            if m is None: print(name,'| N/A');continue
            print(f'{name:20} | P {m["mean"]:.2%} | actual {m["actual"]:.2%} | Brier {m["brier"]:.6f} | log loss {m["loss"]:.6f} | ECE {m["ece"]:.6f}')
        a=watchlist_score(rr,4);b=watchlist_score(rr,2)
        if a and b:print(f'Paired advanced minus V1: Brier {a["brier"]-b["brier"]:+.6f} | log loss {a["loss"]-b["loss"]:+.6f}')
    for year in ADV_EVAL:
        for ident in DRAW_API_LEAGUES:
            lid,country,name=ident
            rr=format_rows([r for r in evaluation if r[1]==year and r[2]==lid])
            output(f'{country} / {name} {year}/{year+1}',rr,targets[lid,year])
        output(f'POOLED {year}/{year+1}',format_rows([r for r in evaluation if r[1]==year]),sum(targets[lid,year] for lid,_,_ in DRAW_API_LEAGUES))
    pooled=format_rows(evaluation)
    output('ALL EVALUATION',pooled,sum(n for (lid,y),n in targets.items() if y in ADV_EVAL))
    print('\nFIXED THRESHOLD DIAGNOSTICS | descriptive only, no selection approval')
    for i in (2,4):
        for t in WATCHLIST_THRESHOLDS:
            n,h,rate,low=watchlist_threshold(pooled,i,t)
            print(names[i-1],f'{t:.0%}',f'{n}/{len(pooled)}','correct',h,
                  'hit rate',f'{rate:.2%}' if rate is not None else 'N/A','nominal lower bound',f'{low:.2%}' if low is not None else 'N/A')
        n,h,rate,low=watchlist_threshold(pooled,i,DRAW_TARGET)
        print(names[i-1],'| 85% evidence check:', 'PASS (descriptive only)' if n>=DRAW_MIN_SELECTED and low is not None and low>=DRAW_TARGET else 'NOT VALIDATED')
    print('READ ONLY. No production alias, model, database, predictions, odds or booking changes.')
    return 0

def advanced_draw_self_test():
    from collections import Counter
    # Scoped aliases, unknown as distinct, and missing evidence is a hard stop.
    m,u=adv_bridge(233,{16431:{'Coca-Cola','Future FC'},7520:{'Masr'}},{'Modern Sport','ZED','New Club'})
    assert m=={'Modern Sport':'api:16431','ZED':'api:7520','New Club':'charts:New Club'} and u==['New Club']
    try:adv_bridge(233,{16431:{'Wrong Club'}},{'Modern Sport'})
    except ValueError:pass
    else:raise AssertionError('Unverified bridge accepted')
    cutoff=date(2026,12,17)
    rows=[]
    teams=('A','B','C','D')
    for year in range(2022,2027):
        for i in range(240 if year<2026 else 64):
            day=date(year,8,1)+timedelta(days=i//2)
            h=teams[i%4];a=teams[(i+1+i//4%3)%4]
            rows.append((day,year,233,h,a,i%3,(i//3)%3))
    samples,targets=adv_walk(rows,cutoff)
    fitted=adv_fit(samples)
    assert fitted[3]>=400
    assert all(0<adv_predict(fitted,r[-1])<1 for r in samples)
    # Change every same-day evaluation score; earlier training and that day's probabilities stay identical.
    day=date(2025,8,1)
    changed=[r[:-2]+(5,0) if r[0]==day else r for r in rows]
    s2,t2=adv_walk(changed,cutoff)
    assert fitted==adv_fit(s2)
    assert [(r[:5],r[6:]) for r in samples if r[0]==day]==[(r[:5],r[6:]) for r in s2 if r[0]==day]
    assert fitted==adv_fit([r[:-5]+(1-r[5],)+r[6:] if r[1] in ADV_EVAL else r for r in samples])
    try:adv_walk(rows+[rows[0]],cutoff)
    except ValueError:pass
    else:raise AssertionError('Duplicate history accepted')
    print('Advanced draw tests passed: scoped identity evidence, unmatched isolation, chronological features, same-day score isolation, frozen training, probabilities and duplicate rejection.')


# Shadow dashboard and first-observation paper journal. All research paths isolated.
INTEL_VERSION='draw_intelligence_v1'
INTEL_MODELS=('league prior','venue V1 raw','DC blend raw','advanced logistic')
INTEL_SCHEMA="""CREATE TABLE IF NOT EXISTS draw_intel_paper(
event_id TEXT PRIMARY KEY,payload TEXT NOT NULL,payload_sha256 TEXT NOT NULL)"""

def intel_path(root): return root/'data'/'league_research'/'draw_intelligence_paper.db'

def intel_pack(obj): return json.dumps(obj,ensure_ascii=True,sort_keys=True,separators=(',',':'),allow_nan=False)

def intel_hash(obj): return sha256(intel_pack(obj).encode()).hexdigest()

# Draw-research-only provider crosswalk. The exact D1 identifiers were observed
# in the user's fixture audit and the tournament ID is corroborated by Sporty:
# https://sporty.com/football/league/morocco-botola/sr%3Atournament%3A937/overview
# The D2 ID (19496) is intentionally not admitted. Historical league/club keys
# and the production resolver are unchanged.
INTEL_FIXTURE_SCOPE={
 ('Egypt','Premier League'):(233,'305','808'),
 ('Algeria','Ligue 1'):(186,'304','841'),
 ('Morocco','Botola Pro D1'):(200,'303','937'),
}
INTEL_CHART_ALIASES={
 233:{
 'El Gouna FC':'El Gouna','Smouha SC':'Smouha','Pyramids FC':'Pyramids',
 'Zamalek SC':'Zamalek','Zed FC':'ZED','AL Ahly SC (EGY)':'Al Ahly',
 },
 186:{
 'CS Constantine':'Constantine','MC Oran':'Oran','JS Saoura':'Saoura',
 'CR Temouchent':'Temouchent','Js El Biar':'El Biar','US Biskra':'Biskra',
 'USM Khenchela':'Khenchela','MB Rouissat':'Rouisset',
 },
 200:{
 "Difaa Hassani d'el-Jadida":'Difaa El Jadidi','Ittihad Tanger':'IR Tanger',
 'Hassania Union Sport Agadir':'Hassania Agadir','CODM Meknes':'COD Meknes',
 'Kawkab Athletic Club of Marrakech':'Kawkab Marrakech',
 },
}
# These are not mere spelling changes. The reported 2026 club mergers
# require separate evidence of historical continuity; don't bypass LR's holds.
# https://apanews.net/egypt-restructure-football-with-club-mergers/
INTEL_MERGER_HOLD={233:{'Al Sharqiya Enppi','Suez Petrojet'}}

def intel_scope(country,cat,tour,tid):
    entry=INTEL_FIXTURE_SCOPE.get((country,tour))
    if entry is None:return None
    lid,ec,et=entry
    return lid if (cat,tid)==('sr:category:'+ec,'sr:tournament:'+et) else None

def intel_team(lr,lid,raw,names):
    target=next((country,name) for key,country,name in DRAW_API_LEAGUES if key==lid)
    if raw in INTEL_MERGER_HOLD.get(lid,set()) or raw in lr.ALIAS_HOLD.get(target,set()):
        return None
    aliases=INTEL_CHART_ALIASES.get(lid,{})
    if raw in aliases:
        candidate=aliases[raw]
        legacy=lr.ALIAS_PROPOSALS.get(target,{}).get(raw)
        if (legacy is not None and legacy!=candidate) or (candidate!=raw and raw in names):
            return None
        return candidate if candidate in names else None
    return lr.proposed_name(target,raw,{key:1 for key in names})

def intel_market(con,eid,raw,now,age):
    try:
        p=market_prices(con,eid,'home_win',now,age)
        if p is None or p!=raw_prices(json.loads(raw),'home_win'):return None
        m=[x for x in json.loads(raw)['markets'] if str(x.get('id'))=='1' and not x.get('specifier')][0]
        if {o['desc']:str(o['id']) for o in m['outcomes']}!={'Home':'1','Draw':'2','Away':'3'}:return None
        inv={k:1/v for k,v in p.items()}
        return dict(prices=p,raw_draw=inv['Draw'],devig_draw=inv['Draw']/sum(inv.values()))
    except (ValueError,KeyError,TypeError,IndexError,OverflowError):return None

# Draw scoreline research extension. The diagonal distribution is derived
# from the existing venue rates and fixed DC correction; its total is scaled
# to the unchanged DC blend. No exact-score fitting or probability inflation.
INTEL_SCORELINE_VERSION='dc_conditional_split_v1'
INTEL_SCORELINES=('0–0','1–1','2–2','3–3','4–4 or higher','Not a draw')

def intel_scoreline_category(hg,ag):
    require(type(hg) is int and type(ag) is int and 0<=hg<=30 and 0<=ag<=30,'Invalid scoreline result')
    return min(hg,4) if hg==ag else 5

def intel_scoreline_split(lh,la,draw):
    require(all(type(v) in (int,float) and isfinite(v) and .05<=v<=6 for v in (lh,la)),'Invalid venue goal rates')
    require(type(draw) in (int,float) and isfinite(draw) and 0<draw<1,'Invalid DC draw total')
    rho=WATCHLIST_RHO
    term=exp(-lh-la);weights=[term*(1-lh*la*rho)]
    for k in range(1,31):
        term*=lh*la/(k*k)
        weights.append(term*(1-rho) if k==1 else term)
    parts=weights[:4]+[sum(weights[4:])]
    total=sum(parts);require(total>0 and all(v>0 for v in parts),'Invalid diagonal weights')
    probs=[draw*v/total for v in parts]+[1-draw]
    require(abs(sum(probs)-1)<1e-12 and abs(sum(probs[:5])-draw)<1e-12,'Scoreline decomposition mismatch')
    return dict(version=INTEL_SCORELINE_VERSION,home_mean=lh,away_mean=la,probs=probs)

def intel_scoreline_validate(split,draw):
    require(isinstance(split,dict) and set(split)=={'version','home_mean','away_mean','probs'}
            and split['version']==INTEL_SCORELINE_VERSION,'Invalid scoreline version')
    actual=split['probs'];expected=intel_scoreline_split(split['home_mean'],split['away_mean'],draw)['probs']
    require(isinstance(actual,list) and len(actual)==6 and all(type(v) in (int,float) and isfinite(v) and 0<v<1 for v in actual)
            and all(abs(a-b)<1e-12 for a,b in zip(actual,expected)),'Scoreline forecast inconsistent with DC total')
    return split

def intel_scoreline_metrics(rows):
    # rows = (outcome index, complete 6-category probability vector); score
    # probabilities, not guessed exact scores. No odds or conditional-only sample.
    if not rows:return None
    n=len(rows);observed=[0]*6;means=[0.]*6;brier=loss=0.
    for y,p in rows:
        require(type(y) is int and 0<=y<6 and len(p)==6 and all(isfinite(v) and 0<v<1 for v in p)
                and abs(sum(p)-1)<1e-10,'Invalid scoreline scoring sample')
        observed[y]+=1
        for i,v in enumerate(p):
            means[i]+=v
            brier+=(v-int(i==y))**2
        loss-=log(p[y])
    return dict(n=n,observed=observed,means=[v/n for v in means],brier=brier/n,loss=loss/n)

# Fixed challenger: multilabel outcomes are mutually exclusive here, so
# calibrate the complete six-category V1 distribution with a softmax offset.
# The coefficients are learned on 2023/24 and 2024/25 only. Ridge shrinks all
# category corrections (including rare 3–3 and 4–4+) toward zero / V1.
INTEL_CAL_V2_VERSION='scoreline_offset_ridge_v2'
INTEL_CAL_V2_LEAGUES=(186,200,233)
INTEL_CAL_V2_RIDGE=(.035,.10,.10,.10,.075,.075,.075,.075)
INTEL_CAL_V2_ITERATIONS=180

def intel_cal_v2_features(base,lid,h,a,rates):
    require(lid in INTEL_CAL_V2_LEAGUES,'Unrecognised scoreline league')
    hv,av=base.home[h],base.away[a]
    require(min(len(hv),len(av))>=5,'Insufficient venue history for calibration')
    # Recent outcome rates are shrunk to a fixed 30% prior (8 matches).
    # The paired venue rates combine a team's failure to score and opponent's
    # clean-sheet frequency. Goal means already reflect scoring/conceding strength.
    def zeros(records,index):return (sum(x[index]==0 for x in records)+8*.30)/(len(records)+8)
    home_zero=(zeros(hv,0)+zeros(av,1))/2
    away_zero=(zeros(av,0)+zeros(hv,1))/2
    return (1.,*(float(lid==k) for k in INTEL_CAL_V2_LEAGUES),
            home_zero-.30,away_zero-.30,(rates['lh']+rates['la']-2.5)/4,
            abs(rates['lh']-rates['la'])/4)

def intel_cal_v2_softmax(probs,adjustments):
    require(len(probs)==len(adjustments)==6 and all(isfinite(p) and 0<p<1 for p in probs)
            and abs(sum(probs)-1)<1e-10 and all(isfinite(a) and abs(a)<=50 for a in adjustments),'Invalid calibration input')
    z=[log(p)+a for p,a in zip(probs,adjustments)];m=max(z)
    q=[exp(t-m) for t in z];total=sum(q)
    out=[v/total for v in q]
    require(all(0<p<1 for p in out) and abs(sum(out)-1)<1e-12,'Invalid calibrated scoreline distribution')
    return out

def intel_cal_v2_fit(training):
    # Rows have day, season, league, ordered clubs, label, V1 probabilities,
    # and prior-day features. Evaluation records must never enter here.
    require(all(r[1] in ADV_TRAIN for r in training),'Calibration training season violation')
    n=len(training);counts=[sum(r[5]==i for r in training) for i in range(6)]
    if n<400 or sum(counts[:5])<50 or counts[5]<50 or any(sum(r[2]==lid for r in training)<80 for lid in INTEL_CAL_V2_LEAGUES):
        return None
    width=len(INTEL_CAL_V2_RIDGE)
    require(all(len(r[7])==width and all(isfinite(v) for v in r[7]) for r in training),'Invalid scoreline features')
    w=[[0.]*width for _ in range(6)]
    cache=[(r[5],[log(p) for p in r[6]],r[7]) for r in training]
    # Fixed full-batch gradient iterations; no evaluation-based early stopping,
    # hyperparameter search, or category threshold selection.
    for _ in range(INTEL_CAL_V2_ITERATIONS):
        grad=[[0.]*width for _ in range(6)]
        for y,lp,x in cache:
            scores=[base+sum(a*b for a,b in zip(wi,x)) for base,wi in zip(lp,w)]
            peak=max(scores);q=[exp(t-peak) for t in scores];total=sum(q)
            for j in range(6):
                err=q[j]/total-(j==y)
                for k,v in enumerate(x):grad[j][k]+=err*v
        for j in range(6):
            for k,ridge in enumerate(INTEL_CAL_V2_RIDGE):
                w[j][k]-=.25*(grad[j][k]/n+ridge*w[j][k])
    require(all(isfinite(v) for wi in w for v in wi),'Non-finite scoreline coefficients')
    training_sha=intel_hash([(r[0].isoformat(),*r[1:]) for r in training])
    return dict(version=INTEL_CAL_V2_VERSION,n=n,counts=counts,training_sha=training_sha,weights=w)

def intel_cal_v2_predict(fit,split,x):
    require(fit['version']==INTEL_CAL_V2_VERSION and len(x)==len(INTEL_CAL_V2_RIDGE),'Invalid calibration fit or features')
    adjustments=[sum(a*b for a,b in zip(w,x)) for w in fit['weights']]
    probs=intel_cal_v2_softmax(split['probs'],adjustments)
    return dict(version=INTEL_CAL_V2_VERSION,probs=probs,adjustments=adjustments,fit_sha=intel_hash(fit),
                training_sha=fit['training_sha'],training_n=fit['n'])

def intel_cal_v2_validate(cal,split):
    require(isinstance(cal,dict) and set(cal)=={'version','probs','adjustments','fit_sha','training_sha','training_n'}
            and cal['version']==INTEL_CAL_V2_VERSION,'Invalid calibrated scoreline evidence')
    require(type(cal['training_n']) is int and cal['training_n']>=400
            and all(isinstance(cal[k],str) and re.fullmatch(r'[0-9a-f]{64}',cal[k]) for k in ('fit_sha','training_sha')),'Invalid calibration provenance')
    require(isinstance(cal['adjustments'],list) and all(type(v) in (int,float) for v in cal['adjustments']),'Invalid calibration adjustments')
    expected=intel_cal_v2_softmax(split['probs'],cal['adjustments']);actual=cal['probs']
    require(isinstance(actual,list) and len(actual)==6 and all(type(p) in (int,float) and isfinite(p) and 0<p<1 for p in actual)
            and all(abs(a-b)<1e-12 for a,b in zip(actual,expected)),'Calibrated forecast inconsistent with V1 and frozen correction')
    return cal

def intel_cal_v2_comparison(entries):
    e=v3.e
    out='<div class="scroll"><table><thead><tr><th>Model</th><th>Matched fixtures</th><th>Multiclass Brier ↓</th><th>Log loss ↓</th></tr></thead><tbody>'
    for name,m in entries:
        cells=(name,m['n'] if m else 0,f'{m["brier"]:.5f}' if m else 'N/A',f'{m["loss"]:.5f}' if m else 'N/A')
        out+='<tr>'+''.join('<td>'+e(v)+'</td>' for v in cells)+'</tr>'
    return out+'</tbody></table></div>'

def intel_cal_v2_panel(data,paper):
    e=v3.e;stats=data.get('scoreline_eval',{});fit=stats.get('fit')
    out='<section class="panel"><h2>Scoreline Calibration V2</h2><p class="muted">Independent challenger. Fixed ridge-regularized six-category calibration of V1 uses league effects, prior venue scoring and defensive clean-sheet patterns, and model goal balance. Fitted only on 2023/24 and 2024/25; evaluation uses 2025/26 and ongoing 2026/27. No automatic model promotion or booking. Earlier evaluation data has already been examined, so this comparison is exploratory.</p>'
    if not fit:return out+'<p>Insufficient earlier training evidence for V2. V1 forecasts remain available.</p></section>'
    n=fit['n'];m=stats['model'];v2=stats['challenger'];baseline=stats['baseline']
    out+='<p class="muted">'+e(f'Training sample: {n} · 3–3 outcomes: {fit["counts"][3]} · 4–4+ outcomes: {fit["counts"][4]} · coefficient SHA256: {intel_hash(fit)[:16]}…')+'</p>'
    out+=intel_cal_v2_comparison([('League-frequency baseline',baseline),('Scoreline V1',m),('Calibrated V2',v2)])
    if v2:
        out+='<div class="scroll"><table><thead><tr><th>Outcome category</th><th>Actual count</th><th>Actual rate</th><th>V1 mean</th><th>V2 mean</th><th>League baseline mean</th></tr></thead><tbody>'
        for i,label in enumerate(INTEL_SCORELINES):
            cells=(label,v2['observed'][i],f'{v2["observed"][i]/v2["n"]:.2%}',f'{m["means"][i]:.2%}',f'{v2["means"][i]:.2%}',f'{baseline["means"][i]:.2%}')
            out+='<tr>'+''.join('<td>'+e(v)+'</td>' for v in cells)+'</tr>'
        out+='</tbody></table></div>'
    items=[r for r in data['items'] if 'scoreline_v2' in r]
    out+='<h3>Upcoming calibrated forecasts</h3><p class="muted">Unconditional probabilities. V2 adjusts both the scoreline mix and the total draw probability; V1 remains unchanged. New first observations may store both versions side by side.</p>'
    if items:
        out+='<div class="scroll"><table><thead><tr><th>Fixture</th><th>Kickoff UTC</th><th>0–0</th><th>1–1</th><th>2–2</th><th>3–3</th><th>4–4+</th><th>V2 total draw</th><th>V1 total draw</th><th>Journal</th></tr></thead><tbody>'
        for r in items:
            sc=r['scoreline_v2'];prior=paper.get(r['event_id'])
            state='New research' if prior is None else ('V2 first forecast recorded' if 'scoreline_v2' in prior else 'Earlier record, no V2 backfill')
            cells=[*(f'{p:.2%}' for p in sc['probs'][:5]),f'{sum(sc["probs"][:5]):.2%}',f'{r["probs"][2]:.2%}',state]
            out+='<tr><td><strong>'+e(r['home']+' vs '+r['away'])+'</strong><br><small>'+e(r['league'])+'</small></td><td>'+pro_time(r['kickoff'])+'</td>'+''.join('<td>'+e(v)+'</td>' for v in cells)+'</tr>'
        out+='</tbody></table></div>'
    else:out+='<p>No eligible fresh V2 forecasts.</p>'
    return out+'</section>'


def intel_scoreline_walk(rows,cutoff,calibrate=False,eval_seasons=None):
    from collections import defaultdict
    from itertools import groupby
    eval_seasons=ADV_EVAL if eval_seasons is None else eval_seasons
    require(not calibrate or eval_seasons==ADV_EVAL,'Alternate scoreline evaluation supports V1 only')
    hist=defaultdict(DrawHistory);freq=defaultdict(lambda:[0]*6)
    model=[];baseline=[];train=[];eval_rows=[];targets=0
    # Exactly the same prior-calendar-day eligibility gates as advanced draw.
    for day,g in groupby(sorted(rows),key=lambda r:r[0]):
        require(day<cutoff,'Scoreline history cutoff violation')
        batch=list(g)
        for _,year,lid,h,a,hg,ag in batch:
            if year not in eval_seasons and not (calibrate and year in ADV_TRAIN):continue
            if year in eval_seasons:targets+=1
            p=hist[lid].predict(h,a)
            if p is None:continue
            pred=intel_scoreline_split(p['lh'],p['la'],watchlist_dc(p))
            y=intel_scoreline_category(hg,ag)
            if calibrate:
                x=intel_cal_v2_features(hist[lid],lid,h,a,p)
                record=(day,year,lid,h,a,y,pred['probs'],x)
                (train if year in ADV_TRAIN else eval_rows).append(record)
            if year in eval_seasons:
                prior=[(c+1)/(sum(freq[lid])+6) for c in freq[lid]]
                model.append((y,pred['probs']));baseline.append((y,prior))
        for _,year,lid,h,a,hg,ag in batch:
            hist[lid].add(h,a,hg,ag)
            freq[lid][intel_scoreline_category(hg,ag)]+=1
    fit=intel_cal_v2_fit(train) if calibrate else None
    challenger=[]
    if fit:
        for r in eval_rows:
            q=intel_cal_v2_predict(fit,{'probs':r[6]},r[7])
            challenger.append((r[5],q['probs']))
        require(len(challenger)==len(model),'Calibrated scoreline evaluation sample mismatch')
    return dict(targets=targets,model=intel_scoreline_metrics(model),baseline=intel_scoreline_metrics(baseline),
                fit=fit,challenger=intel_scoreline_metrics(challenger))

def intel_scoreline_table(model,baseline=None):
    e=v3.e
    if not model:return '<p>No eligible scoreline grades yet. Performance N/A.</p>'
    n=model['n']
    out='<div class="scroll"><table><thead><tr><th>Outcome category</th><th>Actual count</th><th>Actual rate</th><th>Mean forecast</th>'
    if baseline:out+='<th>League-frequency baseline</th>'
    out+='</tr></thead><tbody>'
    for i,label in enumerate(INTEL_SCORELINES):
        cells=[label,model['observed'][i],f'{model["observed"][i]/n:.2%}',f'{model["means"][i]:.2%}']
        if baseline:cells.append(f'{baseline["means"][i]:.2%}')
        out+='<tr>'+''.join('<td>'+e(v)+'</td>' for v in cells)+'</tr>'
    out+='</tbody></table></div><p class="muted">'+e(f'Scored N={n} | multiclass Brier {model["brier"]:.5f} | log loss {model["loss"]:.5f}') 
    if baseline:out+=e(f' | matched league baseline Brier {baseline["brier"]:.5f} | log loss {baseline["loss"]:.5f}')
    return out+'</p>'

def intel_scoreline_panel(data,paper):
    e=v3.e
    out='<section class="panel"><h2>Scoreline intelligence</h2><p class="muted">Unconditional probabilities of exact full-time draw scores. A fixed Dixon-Coles diagonal shape is scaled to the existing DC blend total; all five draw categories sum to that total before rounding. Goal means are historical scoring-rate estimates, not shot-based xG. These estimates are exploratory, not independently calibrated for exact scores.</p>'
    items=[r for r in data['items'] if 'scoreline' in r]
    if items:
        out+='<div class="scroll"><table><thead><tr><th>Fixture</th><th>Kickoff UTC</th><th>Goal means H / A</th><th>0–0</th><th>1–1</th><th>2–2</th><th>3–3</th><th>4–4+</th><th>Total draw</th><th>Journal</th></tr></thead><tbody>'
        for r in items:
            sc=r['scoreline'];prior=paper.get(r['event_id'])
            status='New research' if not prior else ('First split recorded' if 'scoreline' in prior else 'Earlier draw-only record')
            # The table shows CURRENT estimates; stored scores are only shown in
            # prospective results, avoiding any claim that old records were backfilled.
            cells=[f'{sc["home_mean"]:.2f} / {sc["away_mean"]:.2f}',*(f'{p:.2%}' for p in sc['probs'][:5]),f'{r["probs"][2]:.2%}',status]
            out+='<tr><td><strong>'+e(r['home']+' vs '+r['away'])+'</strong><br><small>'+e(r['league'])+'</small></td><td>'+pro_time(r['kickoff'])+'</td>'+''.join('<td>'+e(v)+'</td>' for v in cells)+'</tr>'
        out+='</tbody></table></div><p class="muted">4–4+ includes every draw of 4–4 or higher. Remaining probability is a non-draw. Previously recorded draw-only forecasts are not backfilled; future first observations include the scoreline split.</p>'
    else:out+='<p>No fresh scoreline forecasts. Collect fixtures and refresh analysis.</p>'
    stats=data.get('scoreline_eval')
    if stats:
        out+='<h3>Historical scoreline evaluation</h3><p class="muted">Chronological 2025/26 and ongoing 2026/27 evaluation; same eligibility gates and earlier-day history. League-frequency baseline uses add-one smoothing across six categories. Previously examined dates, not a fresh holdout.</p>'
        out+=intel_scoreline_table(stats['model'],stats['baseline'])
    return out+'</section>'


def intel_snapshot(c,now):
    from collections import defaultdict,Counter
    from itertools import groupby
    from src import fixture_identity as identity
    import league_research as lr
    rows,info=adv_load(c.root,now.date())
    samples,targets=adv_walk(rows,now.date());fitted=adv_fit(samples)
    evaluation=[(r[5],r[6],r[7],r[8],adv_predict(fitted,r[-1])) for r in samples if r[1] in ADV_EVAL]
    scoreline_eval=intel_scoreline_walk(rows,now.date(),calibrate=True)
    require((scoreline_eval['model']['n'] if scoreline_eval['model'] else 0)==len(evaluation),'Scoreline evaluation sample mismatch')
    metrics=[watchlist_score(evaluation,i) for i in range(1,5)]
    thresholds=[watchlist_threshold(evaluation,i,DRAW_TARGET) for i in range(1,5)]
    hist=defaultdict(AdvDrawHistory)
    for (_,lid),g in groupby(sorted(rows,key=lambda r:(r[0],r[2],r[3:])),key=lambda r:(r[0],r[2])):
        hist[lid].add_day(list(g))
    # Exact Charts names or reviewed, competition-scoped provisional aliases.
    mapping={lid:m['mapping'] for lid,m in info.items()}
    age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'))
    require(1<=age<=1440,'Invalid snapshot age')
    evidence=intel_hash([(r[0].isoformat(),*r[1:]) for r in sorted(rows)])
    source_hash=sha256(Path(__file__).read_bytes()).hexdigest()
    counts=Counter();items=[];held=[];seen=set();canonical=set()
    with closing(v3.ro(c.db)) as con:
        con.execute('BEGIN')
        sql="""SELECT event_id,home_team,away_team,kickoff_utc,raw_json,updated_at FROM fixtures
        WHERE status='not start' AND julianday(kickoff_utc)>julianday(?)
        AND julianday(updated_at) BETWEEN julianday(?,?) AND julianday(?) ORDER BY event_id"""
        for eid,h,a,k,raw,up in con.execute(sql,(now.isoformat(),now.isoformat(),f'-{age} minutes',now.isoformat())):
            country,cat,tour,tid=identity.fixture_identity(raw);target=(country,tour)
            def hold(reason):
                counts[reason]+=1;held.append((h,a,k,country+' / '+tour,cat+' / '+tid,reason))
            if target not in INTEL_FIXTURE_SCOPE:
                if country=='Morocco':
                    if (cat,tour,tid)==('sr:category:303','Botola Pro D2','sr:tournament:19496'):
                        hold('Excluded: second division (no D2 research history)')
                    else:hold('Competition/provider identity review')
                continue
            counts['fresh target fixtures']+=1
            lid=intel_scope(country,cat,tour,tid)
            if lid is None:
                hold('Competition/provider identity review');continue
            if not eid or eid in seen:raise ValueError('Duplicate or invalid fixture ID')
            seen.add(eid)
            if not now<ts(k) or not now-timedelta(minutes=age)<=ts(up)<=now:
                hold('Timestamp review');continue
            names=mapping[lid]
            if any(n in INTEL_MERGER_HOLD.get(lid,set()) for n in (h,a)):
                hold('Club merger / history continuity review');continue
            ch,ca=(intel_team(lr,lid,n,names) for n in (h,a))
            if not ch or not ca:
                hold('Team identity review: '+', '.join(n for n,r in ((h,ch),(a,ca)) if not r));continue
            if names[ch]==names[ca]:
                hold('Team identity collision');continue
            hc,ac=names[ch],names[ca]
            key=(lid,hc,ac,ts(k))
            require(key not in canonical,'Duplicate canonical upcoming fixture');canonical.add(key)
            pred=hist[lid].features(hc,ac)
            if pred is None:
                hold('Insufficient team or venue history');continue
            league,v1,dc,x=pred; probs=(league,v1,dc,adv_predict(fitted,x))
            market=intel_market(con,eid,raw,now,age)
            base=hist[lid].base
            rates=base.predict(hc,ac)
            require(rates is not None,'Scoreline history gate mismatch')
            scoreline=intel_scoreline_split(rates['lh'],rates['la'],dc)
            form=lambda t:sum(base.form[t])/len(base.form[t])
            items.append(dict(event_id=eid,lid=lid,league=country+' / '+tour,category_id=cat,tournament_id=tid,
                  home=h,away=a,chart_home=ch,chart_away=ca,canonical_home=hc,canonical_away=ac,
                  kickoff=ts(k).isoformat(),updated=ts(up).isoformat(),predicted=now.isoformat(),
                  history_cutoff=now.date().isoformat(),max_age=age,history_sha=evidence,source_sha=source_hash,
                  version=INTEL_VERSION,identity_status='provisional',raw_sha=sha256(raw.encode()).hexdigest(),raw=raw,
                  probs=list(probs),market=market,form=[form(hc),form(ac)],history_n=[len(base.form[hc]),len(base.form[ac])],scoreline=scoreline))
            fit=scoreline_eval['fit']
            if fit:items[-1]['scoreline_v2']=intel_cal_v2_predict(fit,scoreline,intel_cal_v2_features(base,lid,hc,ac,rates))
            counts['modelled']+=1
    league_stats={}
    for lid,m in info.items():
        rr=[r for r in rows if r[2]==lid]
        league_stats[lid]=dict(name=m['league'],n=len(rr),draw=sum(r[-2]==r[-1] for r in rr)/len(rr),
              goals=sum(r[-2]+r[-1] for r in rr)/len(rr),latest=max(r[0] for r in rr).isoformat(),links=m['links'])
    return dict(now=now,items=sorted(items,key=lambda x:(x['kickoff'],x['event_id'])),held=held,counts=dict(counts),
                metrics=metrics,thresholds=thresholds,scored=len(evaluation),
                targets=sum(n for (lid,y),n in targets.items() if y in ADV_EVAL),train=fitted[3],
                league_stats=league_stats,rows=rows,history_sha=evidence,source_sha=source_hash,scoreline_eval=scoreline_eval)

def intel_validate(row):
    require(isinstance(row,dict) and row.get('version')==INTEL_VERSION and row.get('identity_status')=='provisional','Invalid paper version/identity')
    for key in ('event_id','home','away','canonical_home','canonical_away','chart_home','chart_away','league','category_id','tournament_id'):
        require(isinstance(row.get(key),str) and bool(row[key]),'Missing paper identity')
    require(row['canonical_home']!=row['canonical_away'] and row['lid'] in ADV_LINKS,'Invalid canonical fixture')
    start=ts(row['kickoff']);pred=ts(row['predicted']);updated=ts(row['updated'])
    require(type(row['max_age']) is int and 1<=row['max_age']<=1440,'Invalid paper freshness limit')
    require(updated<=pred<start and pred-updated<=timedelta(minutes=row['max_age']) and pred.date().isoformat()==row['history_cutoff'],'Invalid paper timing')
    require(all(isinstance(row.get(k),str) and bool(re.fullmatch(r'[0-9a-f]{64}',row[k])) for k in ('history_sha','source_sha','raw_sha')),'Invalid provenance hash')
    require(sha256(row['raw'].encode()).hexdigest()==row['raw_sha'],'Fixture evidence hash mismatch')
    require(len(row['probs'])==4 and all(type(p) in (int,float) and isfinite(p) and 0<p<1 for p in row['probs']),'Invalid paper probabilities')
    if 'scoreline' in row:intel_scoreline_validate(row['scoreline'],row['probs'][2])
    if 'scoreline_v2' in row:
        require('scoreline' in row,'Calibrated record missing V1 comparison')
        intel_cal_v2_validate(row['scoreline_v2'],row['scoreline'])
    if row['market'] is not None:
        m=row['market'];p=m['prices']
        require(set(p)=={'Home','Draw','Away'} and all(valid_price(x) for x in p.values()),'Invalid paper market')
        require(abs(m['raw_draw']-1/p['Draw'])<1e-12 and abs(m['devig_draw']-(1/p['Draw'])/sum(1/v for v in p.values()))<1e-12,'Incorrect implied probability')
    return row

def intel_read(root):
    path=intel_path(root)
    if not path.is_file():return {}
    with closing(v3.ro(path)) as con:
        require(con.execute('PRAGMA integrity_check').fetchone()[0]=='ok','Paper journal integrity failure')
        rows={}
        for eid,payload,digest in con.execute('SELECT event_id,payload,payload_sha256 FROM draw_intel_paper ORDER BY event_id'):
            require(sha256(payload.encode()).hexdigest()==digest,'Stored paper record hash mismatch')
            row=intel_validate(json.loads(payload));require(row['event_id']==eid,'Paper fixture ID mismatch')
            rows[eid]=row
        return rows

def intel_record(root,data,now):
    existing=intel_read(root);new=[]
    require(data['now'].date()==now.date() and timedelta(0)<=now-data['now']<=TTL,'Snapshot expired; refresh')
    for row in data['items']:
        intel_validate(row)
        require(ts(row['kickoff'])>now and now-ts(row['updated'])<=timedelta(minutes=row['max_age']),'Snapshot no longer prematch/fresh')
        require(row['history_sha']==data['history_sha'] and row['source_sha']==data['source_sha'],'Paper evidence mismatch')
        if row['event_id'] not in existing:new.append(row)
    if not new:return 0
    path=intel_path(root);path.parent.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(path,timeout=20)) as con:
        con.execute(INTEL_SCHEMA)
        with con:
            for row in new:
                payload=intel_pack(row)
                con.execute('INSERT INTO draw_intel_paper VALUES(?,?,?)',(row['event_id'],payload,sha256(payload.encode()).hexdigest()))
    return len(new)

def intel_result_candidates(data,paper):
    # Date/teams are NOT verified event-ID or kickoff proof. Show candidates only.
    from collections import defaultdict
    idx=defaultdict(list)
    for day,year,lid,h,a,hg,ag in data['rows']:
        idx[(lid,day.isoformat(),h,a)].append((hg,ag))
    result={}
    for eid,r in paper.items():
        if ts(r['kickoff'])>=data['now']:continue
        matches=idx.get((r['lid'],ts(r['kickoff']).date().isoformat(),r['canonical_home'],r['canonical_away']),[])
        if len(matches)==1:result[eid]=matches[0]
    return result

# Append-only manual result evidence, isolated from the forecast payloads.
INTEL_GRADE_SCHEMA="""CREATE TABLE IF NOT EXISTS draw_intel_grades(
event_id TEXT PRIMARY KEY REFERENCES draw_intel_paper(event_id),
payload TEXT NOT NULL,payload_sha256 TEXT NOT NULL)"""
INTEL_GRADE_DELAY=timedelta(hours=2)
INTEL_GRADE_VERSION='draw_intelligence_manual_result_v1'

def intel_grade_url(value):
    require(isinstance(value,str) and 1<=len(value)<=1500 and value==value.strip()
            and not any(ch.isspace() or ord(ch)<32 or ord(ch)==127 for ch in value),'Enter a match-specific HTTPS result URL')
    try:
        u=urlsplit(value)
        require(u.scheme=='https' and u.hostname and not u.username and not u.password
                and '.' in u.hostname and u.path not in ('','/') and u.port in (None,443),
                'Enter a match-specific HTTPS result URL (no credentials)')
    except (ValueError,AttributeError):
        raise ValueError('Enter a match-specific HTTPS result URL (no credentials)') from None
    return value

def intel_grade_validate(g,row,now):
    require(isinstance(g,dict) and set(g)=={'version','event_id','paper_sha','graded_at','source_url','home_goals','away_goals','attestation'},'Invalid grade fields')
    require(g['version']==INTEL_GRADE_VERSION and g['event_id']==row['event_id']
            and g['paper_sha']==intel_hash(row),'Grade does not match immutable forecast')
    require(g['attestation']=='official_final_90min_identity_checked','Missing manual source attestation')
    require(ts(row['kickoff'])+INTEL_GRADE_DELAY<=ts(g['graded_at'])<=now,'Grade timing invalid')
    require(all(type(g[k]) is int and 0<=g[k]<=30 for k in ('home_goals','away_goals')),'Invalid full-time score')
    intel_grade_url(g['source_url'])
    return g

def intel_grade_read(root,paper,now):
    path=intel_path(root)
    if not path.is_file():return {}
    with closing(v3.ro(path)) as con:
        require(con.execute('PRAGMA integrity_check').fetchone()[0]=='ok','Paper journal integrity failure')
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='draw_intel_grades'").fetchone() is None:
            return {}
        grades={}
        for eid,payload,digest in con.execute('SELECT event_id,payload,payload_sha256 FROM draw_intel_grades ORDER BY event_id'):
            require(eid in paper and sha256(payload.encode()).hexdigest()==digest,'Missing forecast or grade hash mismatch')
            grades[eid]=intel_grade_validate(json.loads(payload),paper[eid],now)
        return grades

def intel_grade_record(root,fields,now):
    require(set(fields)=={'token','event_id','paper_sha','home_goals','away_goals','source_url','confirm'}
            and fields['confirm']=='yes','Confirm the verified final score and exact fixture identity')
    require(all(re.fullmatch(r'(0|[1-9][0-9]?)',fields[k]) for k in ('home_goals','away_goals')),'Enter both full-time goal counts')
    path=intel_path(root);require(path.is_file(),'Paper journal missing')
    # Fail closed if a previous forecast or grade already fails its evidence checks.
    intel_grade_read(root,intel_read(root),now)
    with closing(sqlite3.connect(path,timeout=20)) as con:
        con.execute('PRAGMA foreign_keys=ON')
        con.execute('BEGIN IMMEDIATE')
        with con:
            stored=con.execute('SELECT payload,payload_sha256 FROM draw_intel_paper WHERE event_id=?',(fields['event_id'],)).fetchone()
            require(stored is not None,'Unknown recorded fixture')
            payload,digest=stored
            require(sha256(payload.encode()).hexdigest()==digest,'Forecast hash mismatch')
            row=intel_validate(json.loads(payload))
            require(fields['event_id']==row['event_id'] and secrets.compare_digest(fields['paper_sha'],intel_hash(row)),'Recorded forecast changed; refresh results page')
            g=dict(version=INTEL_GRADE_VERSION,event_id=row['event_id'],paper_sha=intel_hash(row),graded_at=now.isoformat(),
                   source_url=fields['source_url'],home_goals=int(fields['home_goals']),away_goals=int(fields['away_goals']),
                   attestation='official_final_90min_identity_checked')
            intel_grade_validate(g,row,now)
            con.execute(INTEL_GRADE_SCHEMA)
            require(not con.execute('SELECT 1 FROM draw_intel_grades WHERE event_id=?',(row['event_id'],)).fetchone(),'Result already recorded; grades are immutable')
            out=intel_pack(g)
            con.execute('INSERT INTO draw_intel_grades VALUES(?,?,?)',(row['event_id'],out,sha256(out.encode()).hexdigest()))
    return g

def intel_grade_metrics(paper,grades):
    full=[]; matched=[]; scorelines=[]; v1_matched=[];v2_matched=[]
    for eid,g in sorted(grades.items()):
        row=paper[eid]; y=int(g['home_goals']==g['away_goals'])
        rr=(y,*row['probs']);full.append(rr)
        if 'scoreline' in row:
            cat=intel_scoreline_category(g['home_goals'],g['away_goals'])
            scorelines.append((cat,row['scoreline']['probs']))
            if 'scoreline_v2' in row:
                v1_matched.append((cat,row['scoreline']['probs']))
                v2_matched.append((cat,row['scoreline_v2']['probs']))
        if row['market'] is not None:matched.append((*rr,row['market']['devig_draw']))
    def score(rows,labels):
        return [(name,watchlist_score(rows,i),watchlist_threshold(rows,i,DRAW_TARGET)) for i,name in enumerate(labels,1)]
    return dict(n=len(full),draws=sum(r[0] for r in full),matched=len(matched),
                models=score(full,INTEL_MODELS),market_models=score(matched,(*INTEL_MODELS,'Market (de-vig)')),scorelines=intel_scoreline_metrics(scorelines),v1_matched=intel_scoreline_metrics(v1_matched),v2_matched=intel_scoreline_metrics(v2_matched))

def intel_results_page(c,now=None,message='',error=None):
    now=now or utc();e=v3.e
    head='<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Draw Intelligence results</title><style>'+v3.CSS+'''</style><style>
    .grade-queue{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,340px),1fr));gap:14px}
    .grade-entry{border:1px solid var(--line);border-radius:10px;padding:16px;min-width:0}
    .grade-entry h3{margin:0 0 6px;font-size:15px}
    .grade-entry form{display:grid;gap:10px;margin-top:12px}
    .grade-score{display:grid;grid-template-columns:1fr 1fr;gap:10px}
    .grade-entry label{display:block;font-size:12px}.grade-entry input[type=number],.grade-entry input[type=url]{width:100%;display:block;margin-top:4px}
    .grade-source{overflow-wrap:anywhere;font-size:11px;max-width:420px}
    </style></head><body><aside></aside><main class="main"><header><div><h1>Draw results &amp; performance</h1><p class="muted">Prospective journal · 90-minute full-time scores</p></div><a class="btn secondary" href="/draw-intelligence">Back to forecasts</a></header>'''
    end='</main></body></html>'
    if error:return head+'<section class="panel"><h2>Result not recorded</h2><p>'+e(error)+'</p><a href="/draw-intelligence-results">Return to results</a></section>'+end
    paper=intel_read(c.root);grades=intel_grade_read(c.root,paper,now)
    m=intel_grade_metrics(paper,grades)
    due=[r for eid,r in paper.items() if eid not in grades and ts(r['kickoff'])+INTEL_GRADE_DELAY<=now]
    pct=lambda x:'N/A' if x is None else f'{x:.1%}'
    body=pro_tiles([('Paper observations',len(paper)),('Source-attested grades',m['n']),('Awaiting result review',len(due)),('Observed draw rate',pct(m['draws']/m['n'] if m['n'] else None))])
    if message:body+='<section class="panel"><p>'+e(message)+'</p></section>'
    body+='<section class="panel"><h2>Results to review</h2><p class="muted">Check an official final-score page for the same competition, ordered teams and recorded kickoff. Enter the regulation-time score only when the fixture is finished. Do not grade postponed, abandoned, rescheduled or identity-disputed events. The dashboard stores your attestation and URL; it does not independently fetch or verify the source. Review every completed match, not only draws.</p>'
    if not due:body+='<p>No recorded matches are ready for result review. A fixture becomes reviewable two hours after its recorded kickoff; elapsed time is not confirmation that it finished.</p>'
    else:
        body+='<div class="grade-queue">'
        for r in sorted(due,key=lambda x:(x['kickoff'],x['event_id'])):
            body+='<article class="grade-entry"><h3>'+e(r['home']+' vs '+r['away'])+'</h3><p class="muted">'+e(r['league'])+' · '+pro_time(r['kickoff'])+'<br>Recorded event: '+e(r['event_id'])+'</p>'
            body+='<form method="post" action="/draw-intelligence-grade"><input type="hidden" name="token" value="'+e(c.token)+'"><input type="hidden" name="event_id" value="'+e(r['event_id'])+'"><input type="hidden" name="paper_sha" value="'+e(intel_hash(r))+'">'
            body+='<div class="grade-score"><label>Home goals<input type="number" name="home_goals" min="0" max="30" step="1" required></label><label>Away goals<input type="number" name="away_goals" min="0" max="30" step="1" required></label></div><label>Official match result URL<input type="url" name="source_url" placeholder="https://..." maxlength="1500" required></label><label><input type="checkbox" name="confirm" value="yes" required> I verified the exact fixture and final 90-minute score. I understand this grade is permanent.</label><button type="submit">Record result</button></form></article>'
        body+='</div>'
    body+='</section>'
    def metrics_table(title,entries,caption):
        out='<section class="panel"><h2>'+e(title)+'</h2><p class="muted">'+e(caption)+'</p><div class="scroll"><table><thead><tr><th>Model</th><th>Graded N</th><th>Mean draw probability</th><th>Actual draw rate</th><th>Brier ↓</th><th>Log loss ↓</th><th>ECE ↓</th><th>85% selected / correct</th><th>Selected hit rate</th></tr></thead><tbody>'
        for name,q,t in entries:
            cells=(name,q['n'] if q else 0,pct(q['mean'] if q else None),pct(q['actual'] if q else None),*(f'{q[k]:.4f}' if q else 'N/A' for k in ('brier','loss','ece')),f'{t[0]} / {t[1]}' if t else '0 / 0',pct(t[2] if t else None))
            out+='<tr>'+''.join('<td>'+e(v)+'</td>' for v in cells)+'</tr>'
        return out+'</tbody></table></div></section>'
    body+=metrics_table('Prospective model comparison',m['models'],f'{m["n"]} of {len(paper)} recorded fixtures manually graded. All four models use the same original observations and outcomes. Small or incomplete samples are descriptive only.')
    body+=metrics_table('Matched bookmaker comparison',m['market_models'],f'{m["matched"]} graded fixtures with a stored complete de-vig market. All rows use that identical subset, never refreshed odds.')
    body+='<section class="panel"><h2>Prospective scoreline performance</h2><p class="muted">Only first observations containing a saved scoreline split are included. Earlier draw-only forecasts are never retroactively converted.</p>'+intel_scoreline_table(m['scorelines'])+'</section>'
    body+='<section class="panel"><h2>Prospective calibrated scoreline comparison</h2><p class="muted">Same fixtures only: first observations with both V1 and V2, using manually source-attested final scores. Earlier records are excluded, never backfilled.</p>'+intel_cal_v2_comparison([('Scoreline V1 (matched)',m['v1_matched']),('Calibrated V2 (matched)',m['v2_matched'])])+intel_scoreline_table(m['v2_matched'])+'</section>'
    body+='<section class="panel"><h2>Recorded results</h2>'
    if grades:
        body+='<div class="scroll"><table><thead><tr><th>Fixture</th><th>Score</th><th>Outcome</th><th>Frozen category probability</th><th>Recorded result at</th><th>Source (manually attested)</th></tr></thead><tbody>'
        for eid,g in sorted(grades.items(),key=lambda x:x[1]['graded_at'],reverse=True):
            r=paper[eid]
            category=intel_scoreline_category(g['home_goals'],g['away_goals'])
            frozen=f'{r["scoreline"]["probs"][category]:.2%}' if 'scoreline' in r else 'Not recorded'
            body+='<tr><td>'+e(r['home']+' vs '+r['away'])+'<br><small>'+e(r['league'])+' · '+e(eid)+'</small></td><td>'+e(f'{g["home_goals"]}–{g["away_goals"]}')+'</td><td>'+('Draw' if g['home_goals']==g['away_goals'] else 'Not draw')+'</td><td>'+e(frozen)+'</td><td>'+pro_time(g['graded_at'])+'</td><td class="grade-source">'+e(g['source_url'])+'</td></tr>'
        body+='</tbody></table></div>'
    else:body+='<p>No source-attested results yet. Performance is N/A.</p>'
    return head+body+'</section>'+end


def intel_page(c,data=None,error=None,message=''):
    e=v3.e
    head='<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Draw Intelligence</title><style>'+v3.CSS+'</style></head><body><aside></aside><main class="main"><header><div><h1>Draw Intelligence</h1><p class="muted">African leagues · independent paper research</p></div><div><a class="btn secondary" href="/draw-intelligence-ethiopia">Ethiopian research</a> <a class="btn secondary" href="/draw-intelligence">Refresh analysis</a></div></header>'
    end='</main></body></html>'
    if error:return head+'<section class="panel"><h2>Analysis unavailable</h2><p>'+e(error)+'</p><p>Verify the research archives and collect fixtures first.</p></section>'+end
    paper=intel_read(c.root); candidates=intel_result_candidates(data,paper); grades=intel_grade_read(c.root,paper,data['now'])
    fmt=lambda x:'N/A' if x is None else f'{x:.1%}'
    body=pro_tiles([('Historical scored fixtures',str(data['scored'])),('Upcoming modelled',str(len(data['items']))),('Paper observations',str(len(paper))),('85% qualified','0')])
    if message:body+='<section class="panel"><p>'+e(message)+'</p></section>'
    body+='<section class="panel"><h2>85% target not validated</h2><p>Research only. No model is approved for high-confidence draw selection. No booking controls. Historical evaluation is retrospective; prospective grades are tracked separately.</p></section>'
    body+='<section class="panel"><h2>League intelligence</h2><div class="scroll"><table><thead><tr><th>Competition</th><th>Historical matches</th><th>Draw rate</th><th>Goals per match</th><th>Latest historical date</th><th>Mapped clubs</th></tr></thead><tbody>'
    for lid,m in data['league_stats'].items():
        body+='<tr>'+''.join('<td>'+e(x)+'</td>' for x in (m['name'],m['n'],fmt(m['draw']),f'{m["goals"]:.2f}',m['latest'],m['links']))+'</tr>'
    body+='</tbody></table></div><p class="muted">API-Football earlier regular-season results plus Football Charts league-stage results. Finer phase comparability and cross-source identity remain provisional.</p></section>'
    body+='<section class="panel"><h2>Chronological model comparison</h2><p class="muted">'+e(f'{data["train"]} training matches · {data["scored"]}/{data["targets"]} evaluation matches · 2025/26 and ongoing 2026/27')+'</p><div class="scroll"><table><thead><tr><th>Model</th><th>Brier ↓</th><th>Log loss ↓</th><th>Mean probability</th><th>Actual draw rate</th><th>85% selected</th></tr></thead><tbody>'
    for name,m,t in zip(INTEL_MODELS,data['metrics'],data['thresholds']):
        cells=(name,f'{m["brier"]:.6f}' if m else 'N/A',f'{m["loss"]:.6f}' if m else 'N/A',fmt(m['mean'] if m else None),fmt(m['actual'] if m else None),t[0] if t else 0)
        body+='<tr>'+''.join('<td>'+e(x)+'</td>' for x in cells)+'</tr>'
    body+='</tbody></table></div></section>'
    body+='<section class="panel"><h2>Upcoming research forecasts</h2><p class="muted">All estimates are provisional; fresh prematch data only. The bookmaker comparison uses a complete, active stored 1X2 market and removes the margin proportionally.</p>'
    if not data['items']:body+='<p>No eligible fresh modelled fixtures. Collect fixtures and odds in Control centre, then refresh.</p>'
    else:
        body+='<div class="scroll"><table><thead><tr><th>Fixture</th><th>Kickoff UTC</th><th>League prior</th><th>Venue V1</th><th>DC blend</th><th>Advanced</th><th>Market (de-vig)</th><th>Recent team draws H / A</th><th>Evidence</th></tr></thead><tbody>'
        for r in data['items']:
            prior=paper.get(r['event_id'])
            status='Paper recorded' if prior else 'Provisional research'
            if prior and any(prior[key]!=r[key] for key in ('kickoff','canonical_home','canonical_away','category_id','tournament_id')):status='Recorded identity changed — review'
            body+='<tr><td><strong>'+e(r['home']+' vs '+r['away'])+'</strong><br><small>'+e(r['league'])+'</small></td><td>'+pro_time(r['kickoff'])+'</td>'+''.join('<td>'+e(fmt(p))+'</td>' for p in r['probs'])+'<td>'+e(fmt(r['market']['devig_draw']) if r['market'] else 'N/A')+'</td><td>'+e(' / '.join(fmt(p) for p in r['form']))+'</td><td>'+e(status)+'</td></tr>'
        body+='</tbody></table></div><form method="post" action="/draw-intelligence-record"><input type="hidden" name="token" value="'+e(c.token)+'"><label><input type="checkbox" name="confirm" value="yes" required> Record all eligible first paper observations (research only).</label> <button>Record paper forecasts</button></form>'
    body+='</section>'+intel_scoreline_panel(data,paper)+intel_cal_v2_panel(data,paper)+eth_auto_panel(c,data['now'])+'<section class="panel"><h2>Identity and evidence review</h2>'
    if data['held']:
        body+='<div class="scroll"><table><thead><tr><th>Fixture</th><th>Competition</th><th>Provider IDs</th><th>Why held</th></tr></thead><tbody>'
        for h,a,k,league,pid,reason in data['held']:
            body+='<tr>'+''.join('<td>'+e(x)+'</td>' for x in (h+' vs '+a,league,pid,reason))+'</tr>'
        body+='</tbody></table></div>'
    else:body+='<p>No fresh target fixtures requiring review in the current snapshot.</p>'
    body+='<p class="muted">Morocco Botola Pro D1 is in scope; D2 remains excluded. Reviewed spelling aliases are provisional and never bypass the history gates. Merged clubs and unresolved names remain held.</p></section>'
    body+='<section class="panel"><h2>Prospective paper journal</h2>'+pro_tiles([('Scheduled / pending',sum(ts(r['kickoff'])>data['now'] for r in paper.values())),('Past kickoff, awaiting review',sum(ts(r['kickoff'])<=data['now'] and eid not in grades for eid,r in paper.items())),('Source-attested grades',len(grades)),('Observed draw rate',fmt(sum(g['home_goals']==g['away_goals'] for g in grades.values())/len(grades) if grades else None))])
    body+='<p class="muted">First observations are immutable. Archive date/team matches below are candidates, not verified event identities or grades. Confirm finished scores against official sources on the results page.</p><p><a class="btn secondary" href="/draw-intelligence-results">Review results &amp; performance</a></p>'
    if paper:
        body+='<div class="scroll"><table><thead><tr><th>Fixture</th><th>Kickoff</th><th>Recorded at</th><th>V1 / DC / Advanced</th><th>Status</th></tr></thead><tbody>'
        for eid,r in sorted(paper.items(),key=lambda x:x[1]['kickoff'],reverse=True)[:100]:
            status='Scheduled' if ts(r['kickoff'])>data['now'] else 'Awaiting verified result'
            if eid in candidates:status='Archive candidate '+':'.join(map(str,candidates[eid]))+' — verify identity'
            if eid in grades:
                g=grades[eid];status=f'Source-attested {g["home_goals"]}–{g["away_goals"]}'
            body+='<tr><td>'+e(r['home']+' vs '+r['away'])+'</td><td>'+pro_time(r['kickoff'])+'</td><td>'+pro_time(r['predicted'])+'</td><td>'+e(' / '.join(fmt(p) for p in r['probs'][1:]))+'</td><td>'+e(status)+'</td></tr>'
        body+='</tbody></table></div>'
    body+='</section>'
    return head+body+end

def intel_self_test():
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    from http.client import HTTPConnection
    from urllib.parse import urlencode
    import threading
    import league_research as lr
    assert intel_scope('Morocco','sr:category:303','Botola Pro D1','sr:tournament:937')==200
    assert intel_scope('Morocco','sr:category:303','Botola Pro D2','sr:tournament:19496') is None
    assert intel_scope('Morocco','sr:category:303','Botola Pro D1','sr:tournament:19496') is None
    assert intel_scope('Morocco','sr:category:304','Botola Pro D1','sr:tournament:937') is None
    assert intel_scope('Egypt','sr:category:305','Premier League','sr:tournament:808')==233
    assert intel_scope('Algeria','sr:category:304','Ligue 1','sr:tournament:841')==186
    for lid,aliases in INTEL_CHART_ALIASES.items():
        for raw_name,canonical_name in aliases.items():
            assert intel_team(lr,lid,raw_name,{canonical_name:'canonical'})==canonical_name
            assert intel_team(lr,lid,raw_name,{canonical_name:'canonical',raw_name:'other'}) is None
            assert intel_team(lr,lid,raw_name,{}) is None
    assert intel_team(lr,233,'Al Sharqiya Enppi',{'Enppi':'api:1037','Al Sharqiya Enppi':'different'}) is None
    assert intel_team(lr,233,'Suez Petrojet',{'Petrojet':'api:1041','Suez Petrojet':'different'}) is None
    # Existing four paper fixtures' name resolution is unchanged.
    for lid,raw_name,chart_name in [(186,'Olympique Akbou','Olympique Akbou'),(186,'ES Setif','ES Setif'),
        (233,'Abo Qair Semads','Abu Qir Semad'),(233,'Wadi Degla SC','Wadi Degla'),
        (233,'Ghazl El Mahallah','Ghazl El Mahallah'),(233,'Al Mokawloon Al Arab','Arab Contractors'),
        (233,'National Bank of Egypt SC','National Bank Egypt'),(233,'El Qanah FC','Al Qanah')]:
        assert intel_team(lr,lid,raw_name,{chart_name:'canonical'})==chart_name
    assert intel_team(lr,200,'MC Oran',{'Oran':'wrong scope'}) is None
    now=utc()
    with TemporaryDirectory() as tmp:
        root=Path(tmp);(root/'data').mkdir();c=v3.Centre(root)
        c.db.write_bytes(b'unchanged')
        raw='{}';h='a'*64
        row=dict(event_id='test',lid=233,league='Egypt / Premier League',category_id='sr:category:305',tournament_id='sr:tournament:808',
                 home='Home <club>',away='Away',chart_home='Home',chart_away='Away',canonical_home='api:1',canonical_away='api:2',
                 kickoff=(now+timedelta(days=1)).isoformat(),updated=now.isoformat(),predicted=now.isoformat(),history_cutoff=now.date().isoformat(),
                 max_age=30,history_sha=h,source_sha=h,version=INTEL_VERSION,identity_status='provisional',raw_sha=sha256(raw.encode()).hexdigest(),
                 raw=raw,probs=[.3,.32,.34,.31],market=None,form=[.3,.2],history_n=[20,20])
        data=dict(now=now,items=[row],held=[('A','B',row['kickoff'],'Morocco / Botola Pro','unverified','Competition/provider identity review')],
                  counts={},metrics=[None]*4,thresholds=[None]*4,scored=0,targets=0,train=0,league_stats={},rows=[],history_sha=h,source_sha=h)
        assert not intel_read(root) and not intel_path(root).exists()
        html=intel_page(c,data)
        assert 'Home &lt;club&gt;' in html and '85% target not validated' in html and 'Morocco' in html
        styled=professional_layout(html,'/draw-intelligence','','dark')
        assert 'pro dark pro-intelligence' in styled and 'href="/draw-intelligence" class="active"' in styled
        assert not intel_path(root).exists()
        server=ThreadingHTTPServer(('127.0.0.1',0),BaseHTTPRequestHandler);server.RequestHandlerClass=handler(c,server.server_port)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            def post(fields,origin=None):
                headers={'Content-Type':'application/x-www-form-urlencoded'}
                if origin:headers['Origin']=origin
                with closing(HTTPConnection('127.0.0.1',server.server_port,timeout=10)) as conn:
                    conn.request('POST','/draw-intelligence-record',urlencode(fields),headers)
                    res=conn.getresponse();body=res.read().decode();return res.status,body
            with patch(__name__+'.intel_snapshot',return_value=data):
                with closing(HTTPConnection('127.0.0.1',server.server_port,timeout=5)) as conn:
                    conn.request('GET','/draw-intelligence?theme=dark');res=conn.getresponse()
                    assert res.status==200 and 'pro dark pro-intelligence' in res.read().decode()
                assert not intel_path(root).exists()
                assert post({'token':c.token,'confirm':'yes'},'http://evil.example')[0]==403
                assert post({'token':'bad','confirm':'yes'})[0]==409
                assert not intel_path(root).exists()
                status,body=post({'token':c.token,'confirm':'yes'})
                assert status==200 and 'Recorded 1' in body
                status,body=post({'token':c.token,'confirm':'yes'})
                assert status==200 and 'Recorded 0' in body and len(intel_read(root))==1
                # A live split for an earlier draw-only record is never backfilled.
                split=dict(row,scoreline=intel_scoreline_split(1.2,.9,row['probs'][2]))
                assert intel_record(root,dict(data,items=[split]),now)==0
                assert 'scoreline' not in intel_read(root)['test']
                scored_page=intel_page(c,dict(data,items=[split]))
                assert '3–3' in scored_page and 'Earlier draw-only record' in scored_page
                new=dict(split,event_id='test2')
                assert intel_record(root,dict(data,items=[new]),now)==1
                assert intel_read(root)['test2']['scoreline']==split['scoreline']
        finally:server.shutdown();server.server_close();thread.join()
        assert c.db.read_bytes()==b'unchanged'
        try:intel_record(root,data,now+timedelta(hours=1))
        except ValueError:pass
        else:raise AssertionError('Expired snapshot accepted')
        with closing(sqlite3.connect(intel_path(root))) as db:
            with db:db.execute("UPDATE draw_intel_paper SET payload='{}'")
        try:intel_read(root)
        except ValueError:pass
        else:raise AssertionError('Tampered paper record accepted')
    print('Draw Intelligence tests passed: scoped D1/D2 separation, reviewed aliases, merger holds, original fixture mapping parity, sidebar, escaped HTML, actual GET/POST, origin/token/confirmation, immutable first paper records, staleness, tamper rejection and unchanged production DB.')


def intel_grade_self_test():
    from tempfile import TemporaryDirectory
    from http.client import HTTPConnection
    from urllib.parse import urlencode
    from unittest.mock import patch
    import threading
    now=datetime(2026,12,19,12,tzinfo=UTC)
    predicted=now-timedelta(days=2);kickoff=now-timedelta(hours=20)
    def row(eid,k,market):
        raw='{}';h='a'*64
        return dict(event_id=eid,lid=233,league='Egypt / Premier League',category_id='sr:category:305',tournament_id='sr:tournament:808',
            home='Home <club>',away='Away',chart_home='Home',chart_away='Away',canonical_home='api:1',canonical_away='api:2',
            kickoff=k.isoformat(),updated=predicted.isoformat(),predicted=predicted.isoformat(),history_cutoff=predicted.date().isoformat(),
            max_age=30,history_sha=h,source_sha=h,version=INTEL_VERSION,identity_status='provisional',raw_sha=sha256(raw.encode()).hexdigest(),
            raw=raw,probs=[.3,.32,.34,.31],market=market,form=[.3,.2],history_n=[20,20])
    market=dict(prices={'Home':2.5,'Draw':3.,'Away':3.},raw_draw=1/3,devig_draw=(1/3)/(1/2.5+2/3))
    first=row('past1',kickoff,market);second=row('past2',kickoff,None)
    second['scoreline']=intel_scoreline_split(1.2,.9,second['probs'][2])
    # Synthetic fit only for testing storage/validation and matched grading.
    fixture_fit=dict(version=INTEL_CAL_V2_VERSION,n=400,training_sha='b'*64,weights=[[0.]*8 for _ in range(6)])
    second['scoreline_v2']=intel_cal_v2_predict(fixture_fit,second['scoreline'],(1.,0.,0.,1.,0.,0.,0.,0.))
    future=row('future',now+timedelta(hours=4),None);early=row('early',now-timedelta(minutes=30),None)
    rows=[first,second,future,early];hs='a'*64
    with TemporaryDirectory() as tmp:
        root=Path(tmp);(root/'data').mkdir();c=v3.Centre(root);c.db.write_bytes(b'unchanged')
        assert intel_record(root,dict(now=predicted,items=rows,history_sha=hs,source_sha=hs),predicted)==4
        paper=intel_read(root)
        def source(row,home='1',away='1'):
            return dict(token=c.token,event_id=row['event_id'],paper_sha=intel_hash(row),home_goals=home,away_goals=away,source_url='https://example.org/results/'+row['event_id'],confirm='yes')
        def rejected(fields):
            try:intel_grade_record(root,fields,now)
            except ValueError:return
            raise AssertionError('Invalid grade accepted')
        original=intel_path(root).read_bytes()
        assert not intel_grade_read(root,paper,now)
        html=intel_results_page(c,now)
        assert 'Home &lt;club&gt;' in html and html.count('action="/draw-intelligence-grade"')==2
        assert 'No source-attested results' in html and 'Matched bookmaker comparison' in html
        rejected(source(future));rejected(source(early));rejected(dict(source(first),paper_sha='bad'))
        rejected(dict(source(first),confirm='no'));rejected(dict(source(first),home_goals='-1'))
        rejected(dict(source(first),home_goals='31'));rejected(dict(source(first),source_url='javascript:alert(1)'))
        rejected(dict(source(first),source_url='https://user:secret@example.org/result'))
        rejected(dict(source(first),source_url='https://example.org/'))
        assert intel_path(root).read_bytes()==original
        # Exercise actual HTTP forms and origin checks under a controlled clock.
        server=ThreadingHTTPServer(('127.0.0.1',0),BaseHTTPRequestHandler);server.RequestHandlerClass=handler(c,server.server_port)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        def req(method,path,fields=None,origin=None):
            headers={'Content-Type':'application/x-www-form-urlencoded'}
            if origin:headers['Origin']=origin
            with closing(HTTPConnection('127.0.0.1',server.server_port,timeout=10)) as conn:
                conn.request(method,path,urlencode(fields) if fields else None,headers);res=conn.getresponse()
                return res.status,res.read().decode()
        try:
            with patch(__name__+'.utc',return_value=now):
                assert req('GET','/draw-intelligence-results?theme=dark')[0]==200
                assert req('POST','/draw-intelligence-grade',source(first),'http://evil.example')[0]==403
                assert req('POST','/draw-intelligence-grade',dict(source(first),token='bad'))[0]==409
                assert req('POST','/draw-intelligence-grade',source(future))[0]==409
                assert intel_path(root).read_bytes()==original
                status,body=req('POST','/draw-intelligence-grade',source(first))
                assert status==200 and 'Result recorded' in body and 'Source-attested grades' in body
                assert req('POST','/draw-intelligence-grade',source(first))[0]==409
                assert req('POST','/draw-intelligence-grade',source(second,'2','0'))[0]==200
        finally:server.shutdown();server.server_close();thread.join()
        assert intel_read(root)==paper
        grades=intel_grade_read(root,paper,now);m=intel_grade_metrics(paper,grades)
        assert m['n']==2 and m['draws']==1 and m['matched']==1
        assert m['scorelines']['n']==1 and m['scorelines']['observed']==[0,0,0,0,0,1]
        assert m['v1_matched']['n']==m['v2_matched']['n']==1
        assert all(abs(m['v1_matched'][k]-m['v2_matched'][k])<1e-12 for k in ('brier','loss'))
        assert all(q['n']==2 and t[:2]==(0,0) for name,q,t in m['models'])
        assert all(q['n']==1 for name,q,t in m['market_models'])
        assert abs(m['models'][0][1]['brier']-((1-.3)**2+.3**2)/2)<1e-12
        assert c.db.read_bytes()==b'unchanged'
        page_data=dict(now=now,items=[],held=[],metrics=[None]*4,thresholds=[None]*4,
                       scored=0,targets=0,train=0,league_stats={},rows=[])
        html=intel_page(c,page_data)
        assert 'Review results &amp; performance' in html and 'Source-attested 1–1' in html and 'Source-attested 2–0' in html
        assert 'Observed draw rate' in html and '50.0%' in html
        # Both hash corruption and a grade bound to the wrong original reject.
        bad=dict(grades['past1'],paper_sha='f'*64)
        try:intel_grade_validate(bad,paper['past1'],now)
        except ValueError:pass
        else:raise AssertionError('Grade with wrong forecast accepted')
        with closing(sqlite3.connect(intel_path(root))) as con:
            with con:con.execute("UPDATE draw_intel_grades SET payload='{}' WHERE event_id='past1'")
        try:intel_grade_read(root,paper,now)
        except ValueError:pass
        else:raise AssertionError('Tampered grade accepted')
    print('Draw result tests passed: old journal compatibility, GET read-only, exact paper hash, final-score attestation, early/future rejection, score/URL validation, HTTP token and origin, duplicate grade rejection, matched metrics, original forecasts and production unchanged, tamper rejection.')


def intel_scoreline_self_test():
    # Closed-form diagonal formula and exact reconciliation, including rare tails.
    for lh,la,d in ((.05,.05,.6),(1.2,.9,.32),(2.,2.,.27),(6.,6.,.12)):
        sc=intel_scoreline_split(lh,la,d);p=sc['probs']
        assert len(p)==6 and min(p)>0 and abs(sum(p)-1)<1e-12 and abs(sum(p[:5])-d)<1e-12
        assert abs(p[3]/p[2]-lh*la/9)<1e-12 # DC adjustment stops after 1–1
        assert abs(p[1]/p[0]-lh*la*(1-WATCHLIST_RHO)/(1-lh*la*WATCHLIST_RHO))<1e-12
        assert intel_scoreline_validate(sc,d)==sc
        try:intel_scoreline_validate(dict(sc,probs=p[:3]+[p[3]+.01]+p[4:]),d)
        except ValueError:pass
        else:raise AssertionError('Changed 3–3 probability accepted')
    assert [intel_scoreline_category(i,i) for i in range(6)]==[0,1,2,3,4,4]
    assert intel_scoreline_category(3,2)==5
    p=intel_scoreline_split(1.2,.9,.32)['probs'];m=intel_scoreline_metrics([(3,p),(5,p)])
    assert m['observed']==[0,0,0,1,0,1] and abs(m['loss']+(log(p[3])+log(p[5]))/2)<1e-12
    assert intel_scoreline_metrics([]) is None
    cutoff=date(2026,12,17);rows=[];teams=('A','B','C','D')
    for year in range(2022,2027):
        for i in range(240 if year<2026 else 64):
            day=date(year,8,1)+timedelta(days=i//2)
            rows.append((day,year,233,teams[i%4],teams[(i+1+i//4%3)%4],i%4,(i//3)%4))
    samples,targets=adv_walk(rows,cutoff);stats=intel_scoreline_walk(rows,cutoff)
    assert stats['model']['n']==stats['baseline']['n']==sum(r[1] in ADV_EVAL for r in samples)
    assert stats['targets']==sum(n for (lid,y),n in targets.items() if y in ADV_EVAL)
    # Modifying the only evaluation day's outcome can change observed counts
    # but cannot change the probabilities generated for it.
    evalday=date(2025,8,1)
    one=[r for r in rows if r[0]<=evalday]
    changed=[r[:-2]+(3,3) if r[0]==evalday else r for r in one]
    a=intel_scoreline_walk(one,cutoff);b=intel_scoreline_walk(changed,cutoff)
    assert a['model']['means']==b['model']['means'] and a['baseline']['means']==b['baseline']['means']
    try:intel_scoreline_walk(one+[(cutoff,2026,233,'A','B',1,1)],cutoff)
    except ValueError:pass
    else:raise AssertionError('Future scoreline history accepted')
    html=intel_scoreline_table(stats['model'],stats['baseline'])
    assert '3–3' in html and '4–4 or higher' in html and 'multiclass Brier' in html
    print('Scoreline intelligence tests passed: 0–0 through 3–3 and higher tail, exact DC reconciliation, same-day isolation, common historical sample, rare outcome scoring and tamper rejection.')


def intel_cal_v2_self_test():
    cutoff=date(2026,12,17);rows=[];teams=('A','B','C','D')
    for lid in INTEL_CAL_V2_LEAGUES:
        for year in range(2022,2027):
            n=100 if year<2025 else 12
            for i in range(n):
                day=date(year,8,1)+timedelta(days=i//2)
                h=teams[i%4];a=teams[(i+1+i//4%3)%4]
                rows.append((day,year,lid,h,a,i%4,(i//3)%4))
    old=intel_scoreline_walk(rows,cutoff)
    v2=intel_scoreline_walk(rows,cutoff,calibrate=True)
    assert v2['fit'] is not None and v2['fit']['n']>=400
    assert v2['model']==old['model'] and v2['baseline']==old['baseline']
    assert v2['challenger']['n']==v2['model']['n'] and v2['challenger']['observed']==old['model']['observed']
    # All evaluation labels can change without changing fitted parameters.
    changed=[r[:-2]+(3,3) if r[1] in ADV_EVAL else r for r in rows]
    changed_v2=intel_scoreline_walk(changed,cutoff,calibrate=True)
    assert changed_v2['fit']==v2['fit']
    # The first evaluation day has identical forecasts even when its scores
    # change; later dates may properly learn from completed earlier days.
    day=date(2025,8,1)
    short=[r for r in rows if r[0]<=day]
    altered=[r[:-2]+(3,3) if r[0]==day else r for r in short]
    one=intel_scoreline_walk(short,cutoff,calibrate=True)
    two=intel_scoreline_walk(altered,cutoff,calibrate=True)
    assert one['fit']==two['fit']==v2['fit']
    assert one['challenger']['means']==two['challenger']['means']
    # Store a mathematically consistent correction and reject any changes.
    sc=intel_scoreline_split(1.2,.9,.32)
    x=(1.,1.,0.,0.,.1,-.05,0.,.1)
    cal=intel_cal_v2_predict(v2['fit'],sc,x)
    assert intel_cal_v2_validate(cal,sc)==cal and abs(sum(cal['probs'])-1)<1e-12 and min(cal['probs'])>0
    try:intel_cal_v2_validate(dict(cal,probs=cal['probs'][:3]+[cal['probs'][3]+.01]+cal['probs'][4:]),sc)
    except ValueError:pass
    else:raise AssertionError('Calibrated probability mutation accepted')
    try:intel_cal_v2_fit([(day,2025,186,'A','B',3,sc['probs'],x)])
    except ValueError:pass
    else:raise AssertionError('Evaluation label entered calibration fit')
    assert intel_cal_v2_fit([]) is None
    html=intel_cal_v2_panel(dict(scoreline_eval=v2,items=[]),{})
    assert 'Calibrated V2' in html and '3–3 outcomes' in html and 'League-frequency baseline' in html
    print('Scoreline Calibration V2 tests passed: frozen earlier-season fit, evaluation-label isolation, unchanged V1 and baseline, same-day isolation, matched outcome counts, positive normalized rare score probabilities, calibration tamper rejection, training gate and comparison UI.')


# Read-only statistics coverage probe. A completed fixture is never used to predict itself.
DRAW_STAT_FIELDS=('Shots on Goal','Total Shots','expected_goals','Corner Kicks','Goalkeeper Saves','Red Cards')

def draw_stats_samples(con):
    missing,_=draw_api_inventory(con,verbose=False)
    require(not missing,'Complete the nine historical league-seasons before auditing statistics')
    samples=[]
    for ident in DRAW_API_LEAGUES:
        for season in DRAW_API_YEARS:
            rows=draw_api_verify(con,ident,season)[0]
            regular=sorted((r for r in rows if re.sub(r'\s+-\s+\d+$','',r[4])=='Regular Season'),
                           key=lambda r:(r[3],r[2]))
            require(regular,'No regular-season sample for '+ident[1]+' '+str(season))
            # Predefined date-ordered median, not selected using score or statistics.
            samples.append((ident,season,regular[len(regular)//2]))
    require(len(samples)==9 and len({r[2] for _,_,r in samples})==9,'Unexpected statistics sample identity')
    return samples

def draw_stats_value(value,field):
    if value is None: return False
    if type(value) not in (int,float,str): return False
    try: n=float(value)
    except (TypeError,ValueError,OverflowError): return False
    if not isfinite(n) or n<0: return False
    return field=='expected_goals' or n.is_integer()

def draw_stats_parse(raw,row):
    d=json.loads(raw)
    require(isinstance(d,dict) and d.get('get')=='fixtures/statistics','Unexpected statistics endpoint response')
    require(d.get('errors') in ([],{}),'Statistics API returned an error (check plan, quota and access)')
    params=d.get('parameters')
    require(isinstance(params,dict) and str(params.get('fixture'))==str(row[2]),'Statistics request identity mismatch')
    page=d.get('paging')
    require(isinstance(page,dict) and page.get('current')==1 and page.get('total')==1,'Unexpected statistics pagination')
    response=d.get('response')
    require(isinstance(response,list) and type(d.get('results')) is int and d['results']==len(response) and len(response)<=2,'Inconsistent statistics response')
    normalize=lambda x:re.sub(r'[\s_]+','_',x.strip().casefold())
    known={normalize(field):field for field in DRAW_STAT_FIELDS}
    teams={}
    for item in response:
        require(isinstance(item,dict) and isinstance(item.get('team'),dict),'Invalid statistics team evidence')
        tid=item['team'].get('id')
        require(type(tid) is int and tid in (row[5],row[7]) and tid not in teams,'Statistics team identity mismatch or duplicate')
        values=item.get('statistics')
        require(isinstance(values,list),'Invalid statistics fields')
        stats={}
        for rec in values:
            require(isinstance(rec,dict) and isinstance(rec.get('type'),str) and 'value' in rec,'Invalid statistics entry')
            field=known.get(normalize(rec['type']))
            if field is None: continue
            require(field not in stats,'Duplicate statistics field')
            stats[field]=draw_stats_value(rec['value'],field)
        teams[tid]=stats
    # A number (including a genuine zero) is available only when both known teams have it.
    return {field:all(teams.get(tid,{}).get(field,False) for tid in (row[5],row[7])) for field in DRAW_STAT_FIELDS}

def draw_statistics_audit(root,client_factory=None,prompt=None):
    from getpass import getpass
    path=draw_api_path(root)
    require(path.is_file(),'No verified historical archive; run --draw-history-download first')
    with closing(draw_api_open(path)) as con:
        con.execute('BEGIN')
        samples=draw_stats_samples(con)
    print('DRAW STATISTICS COVERAGE AUDIT | 9 fixed historical regular-season fixtures | Data by API-Football')
    print('One date-ordered midpoint per league-season. A sample is not evidence of complete coverage.')
    print('Up to nine API requests. No database or model writes. API key is not stored.')
    key=(prompt or getpass)('API-Football key (hidden): ').strip()
    require(bool(key) and not any(x.isspace() for x in key),'Empty or invalid API key')
    client=(client_factory or DrawApiClient)(key)
    key=None
    coverage={ident[1]:[0,{field:0 for field in DRAW_STAT_FIELDS}] for ident in DRAW_API_LEAGUES}
    try:
        for ident,season,row in samples:
            print('Checking',ident[1],ident[2],f'{season}/{season+1}',row[3][:10],'fixture',row[2],flush=True)
            raw=client.get_raw(DRAW_API_URL+'/statistics',{'fixture':row[2]})
            result=draw_stats_parse(raw,row)
            count,fields=coverage[ident[1]]; coverage[ident[1]][0]=count+1
            for field,available in result.items(): fields[field]+=int(available)
            print('  '+' | '.join(f'{field}: '+('YES' if ok else 'MISSING') for field,ok in result.items()),flush=True)
    finally:
        client.close()
    print('\nCOUNTRY | SAMPLED | '+' | '.join(DRAW_STAT_FIELDS))
    for country,(count,fields) in coverage.items():
        print(f'{country} | {count} | '+' | '.join(f'{fields[field]}/{count}' for field in DRAW_STAT_FIELDS))
    print('YES requires a valid number for BOTH archived team IDs. Genuine zero counts as available.')
    print('Missing is not zero. Use only lagged prior-match statistics for forecasting.')
    print('READ ONLY. Sample audit only; no statistics cache, no production changes, no new model.')
    return 0

def draw_statistics_self_test():
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    from contextlib import redirect_stdout
    from io import StringIO
    ident=DRAW_API_LEAGUES[0]; now=datetime(2026,12,17,12,tzinfo=UTC)
    def evidence(row):
        return dict(get='fixtures/statistics',parameters=dict(fixture=str(row[2])),errors=[],results=2,
                    paging=dict(current=1,total=1),response=[
                    dict(team=dict(id=team),statistics=[{'type':'Shots on Goal','value':0},
                    {'type':'Total Shots','value':9},{'type':'expected_goals','value':'0.85'},
                    {'type':'Corner Kicks','value':None},{'type':'Red Cards','value':False}]) for team in (row[5],row[7])])
    blob=lambda x:json.dumps(x).encode()
    row=(ident[0],2022,1,'2022-08-01T18:00:00+00:00','Regular Season - 1',10,'Home',11,'Away',0,0)
    valid=draw_stats_parse(blob(evidence(row)),row)
    assert valid==dict(zip(DRAW_STAT_FIELDS,(True,True,True,False,False,False)))
    absent=evidence(row); absent.update(results=0,response=[])
    assert not any(draw_stats_parse(blob(absent),row).values())
    partial=evidence(row); partial.update(results=1,response=partial['response'][:1])
    assert not any(draw_stats_parse(blob(partial),row).values())
    for mutate in (lambda d:d.update(errors={'plan':'denied'}),
                   lambda d:d.update(parameters={'fixture':999}),
                   lambda d:d.update(paging={'current':1,'total':2}),
                   lambda d:d['response'][1]['team'].update(id=10),
                   lambda d:d['response'][1]['statistics'].append({'type':'Shots on Goal','value':1})):
        bad=evidence(row); mutate(bad)
        try: draw_stats_parse(blob(bad),row)
        except ValueError: pass
        else: raise AssertionError('Bad statistics evidence accepted')
    assert not draw_stats_value(-1,'Total Shots') and not draw_stats_value('NaN','expected_goals')
    assert not draw_stats_value(1.2,'Shots on Goal') and draw_stats_value(0,'expected_goals')
    with TemporaryDirectory() as tmp, patch(__name__+'.utc',return_value=now):
        root=Path(tmp); path=draw_api_path(root); fixture_rows={}
        with closing(draw_api_open(path,True)) as con:
            for ident in DRAW_API_LEAGUES:
                for season in DRAW_API_YEARS:
                    fixtures=[]
                    for i in range(3):
                        dt=datetime(season,8,i+1,18,tzinfo=UTC); fid=ident[0]*100000+season*10+i
                        fixtures.append(dict(fixture=dict(id=fid,date=dt.isoformat(),timestamp=int(dt.timestamp()),status={'short':'FT'}),
                            league=dict(id=ident[0],country=ident[1],name=ident[2],season=season,round=f'Regular Season - {i+1}'),
                            teams=dict(home={'id':10,'name':'Home'},away={'id':11,'name':'Away'}),
                            goals={'home':0,'away':0},score={'fulltime':{'home':0,'away':0}}))
                    raw=blob(dict(get='fixtures',parameters=draw_api_params(ident[0],season),errors=[],results=3,paging={'current':1,'total':1},response=fixtures))
                    draw_api_save(con,ident,season,raw,now)
                    middle=draw_api_verify(con,ident,season)[0][1]
                    fixture_rows[middle[2]]=middle
        before=sha256(path.read_bytes()).hexdigest(); calls=[]
        class MockClient:
            def __init__(self,key): assert key=='test_key'
            def get_raw(self,url,params):
                assert url==DRAW_API_URL+'/statistics' and set(params)=={'fixture'}
                fid=params['fixture']; assert fid in fixture_rows and fid not in calls
                calls.append(fid);return blob(evidence(fixture_rows[fid]))
            def close(self): pass
        with redirect_stdout(StringIO()) as buf:
            assert draw_statistics_audit(root,MockClient,lambda _: 'test_key')==0
        assert len(calls)==9 and 'test_key' not in buf.getvalue() and '3/3' in buf.getvalue()
        assert sha256(path.read_bytes()).hexdigest()==before
    print('Draw statistics audit tests passed: fixed nine-fixture sample, team and request identity, absent/partial response, zero vs missing, duplicate and invalid evidence, plan error, read-only archive and mocked API only.')


# Candidate league backtest: separate archive, no live scope or production promotion.
DRAW_AFRICA_CANDIDATES=((845,'Gambia','GFA League'),(363,'Ethiopia','Premier League'),(276,'Kenya','FKF Premier League'))
DRAW_AFRICA_EXPECTED={845:(240,240,240),363:(240,240,308),276:(306,306,306)}
DRAW_AFRICA_WARM=(2022,)
DRAW_AFRICA_TRAIN=(2023,)
DRAW_AFRICA_EVAL=(2024,)
# Ethiopia 2022/23 is quarantined after the complete repeat-pair audit:
# inconsistent opponent identities (not just home/away ordering).
DRAW_AFRICA_SEASONS={845:(2022,2023,2024),363:(2023,2024),276:(2022,2023,2024)}
DRAW_AFRICA_GAMBIA_2022_HOLDS=(
    (990878,'2023-01-20T16:00:00+00:00','Regular Season - 3','Greater Tomorrow','Brikama United',1,3),
    (1022255,'2023-04-24T16:30:00+00:00','Regular Season - 17','Greater Tomorrow','Brikama United',1,1),
)

def draw_africa_path(root):
    return root/'data'/'league_research'/'draw_africa_candidates.db'

def draw_africa_regular(raw,lid,year):
    # Source regular-season counts are the staged API counts, not proof of completeness.
    regular=[r for r in raw if re.sub(r'\s+-\s+\d+$','',r[4])=='Regular Season']
    require(len(regular)==DRAW_AFRICA_EXPECTED[lid][year-2022],
            f'Unexpected staged regular-season count for {lid}/{year}: {len(regular)}')
    held=[]
    def norm(name): return re.sub(r'[^a-z0-9]+',' ',name.casefold()).strip()
    if lid==363 and year==2022:
        # See https://soccer.et/club/fasil-kenema/?season=2022-23
        # e.g. 29 Oct: Fasil vs Bahir Dar, not Mebrat Hayl as in API archive.
        # Retain source evidence but exclude the entire season, even from warm-up.
        return [],len(raw)-len(regular),regular
    if lid==845 and year==2022:
        # RSSSF and the API disagree on the April home designation. Hold both
        # affected fixtures from warm-up rather than guessing or changing raw data.
        # https://www.rsssf.org/tablesg/gamb2023.html
        wanted={r[0]:r for r in DRAW_AFRICA_GAMBIA_2022_HOLDS}
        held=[r for r in regular if r[2] in wanted]
        require(len(held)==2 and all((r[2],r[3],r[4],r[6],r[8],r[9],r[10])==wanted[r[2]] for r in held)
                and len({(r[5],r[7]) for r in held})==1,
                'Review Gambia 2022 known ambiguous home/away pair')
    if lid==363 and year==2024:
        # RSSSF Ethiopia 2024/25 and SuperSport 29 Sep 2024: excluded
        # Wolkite City never played its first two matches; awards subsequently annulled.
        def wolkite(name): return bool(re.fullmatch(r'wolkite(?: (?:city|fc|ketema|kenema|katama|kitama|city fc|ketema fc|kenema fc))?',norm(name)))
        held=[r for r in regular if wolkite(r[6]) or wolkite(r[8])]
        require(len(held)==2 and len({r[5] if wolkite(r[6]) else r[7] for r in held})==1
                and {r[3][:10] for r in held}=={'2024-09-21','2024-09-25'},
                'Review Ethiopia 2024 Wolkite records: '+str([(r[2],r[3],r[6],r[8],r[-2:]) for r in held]))
    if lid==845 and year==2024:
        # RSSSF Gambia 2024/25 identifies these two matches as subsequently awarded.
        # Conservative hold regardless of whether the provider retained played or awarded score.
        first=[r for r in regular if r[3][:10]=='2024-12-13' and 'rhino' in norm(r[6]).split() and 'bst galaxy' in norm(r[8])]
        second=[r for r in regular if r[3][:10]=='2025-01-06' and 'fortune' in norm(r[6]).split() and 'rhino' in norm(r[8]).split()]
        require(len(first)==len(second)==1,'Review Gambia 2024 awarded fixture identities (13 Dec and 6 Jan)')
        held=first+second
    held_ids={r[2] for r in held}
    clean=[r for r in regular if r[2] not in held_ids]
    return clean,len(raw)-len(regular),held

def draw_africa_load(root,cutoff):
    from collections import Counter
    path=draw_africa_path(root)
    require(path.is_file(),'Candidate history DB not found; stage the nine league-seasons first')
    rows=[];details=[]
    with closing(draw_api_open(path)) as con:
        con.execute('BEGIN')
        missing,_=draw_api_inventory(con,False,DRAW_AFRICA_CANDIDATES)
        require(not missing,'Candidate archive missing one or more league-seasons')
        for ident in DRAW_AFRICA_CANDIDATES:
            lid,country,name=ident
            for year in DRAW_API_YEARS:
                raw,skips,digest=draw_api_verify(con,ident,year,DRAW_AFRICA_CANDIDATES)
                eligible,phase_held,review=draw_africa_regular(raw,lid,year)
                if lid==363 and year==2022:
                    require(not eligible and len(review)==DRAW_AFRICA_EXPECTED[lid][0],'Ethiopia quarantine incomplete')
                    details.append((ident,year,len(raw),0,phase_held,review,digest))
                    continue
                pairs=Counter((r[5],r[7]) for r in eligible)
                require(all(n==1 for n in pairs.values()),f'Duplicate season home/away pairing: {country} {year}')
                # Double-round-robin sanity: exactly one fixture for each ordered pair,
                # minus documented held games. Identity stays on provider club IDs.
                teams={x for r in eligible for x in (r[5],r[7])}
                expected= len(teams)*(len(teams)-1)
                require(len(eligible)==expected-(2 if lid==845 and year in (2022,2024) else 0),
                    f'Review incomplete/unexpected round-robin: {country} {year}, {len(eligible)} of {expected}')
                rows.extend((date.fromisoformat(r[3][:10]),year,lid,adv_api_key(r[5]),adv_api_key(r[7]),r[-2],r[-1]) for r in eligible)
                details.append((ident,year,len(raw),len(eligible),phase_held,review,digest))
    adv_validate(rows,cutoff,DRAW_AFRICA_SEASONS)
    return rows,details

def draw_africa_compare(rows,cutoff):
    samples,targets=adv_walk(rows,cutoff,DRAW_AFRICA_SEASONS)
    fitted=adv_fit(samples,DRAW_AFRICA_TRAIN)
    evaluation=[r for r in samples if r[1] in DRAW_AFRICA_EVAL]
    reports={}
    for lid in [x[0] for x in DRAW_AFRICA_CANDIDATES]+[None]:
        rr=[r for r in evaluation if lid is None or r[2]==lid]
        scored=[(r[5],r[6],r[7],r[8],adv_predict(fitted,r[-1])) for r in rr]
        sub=[r for r in rows if lid is None or r[2]==lid]
        sc=intel_scoreline_walk(sub,cutoff,eval_seasons=DRAW_AFRICA_EVAL)
        require(sc['targets']==sum(n for (k,y),n in targets.items() if y in DRAW_AFRICA_EVAL and (lid is None or k==lid)),
                'Candidate evaluation target mismatch')
        require((sc['model']['n'] if sc['model'] else 0)==len(scored),'Candidate common sample mismatch')
        reports[lid]=(scored,sc)
    return fitted,reports

def run_draw_africa_backtest(root):
    cutoff=utc().date()
    rows,details=draw_africa_load(root,cutoff)
    print('AFRICAN DRAW CANDIDATES | historical research only | Data by API-Football')
    print('2022/23 warm-up where reliable | 2023/24 training | 2024/25 frozen-parameter chronological evaluation.')
    print('Ethiopia 2022/23 fully held: opponent discrepancies; cold start in 2023/24.')
    print('Gambia 2022/23 two orientation-ambiguous matches held. No source edits.')
    print('Provider home/away labels are nominal; Ethiopia used shared venues. Venue and Elo features are exploratory, not verified physical home advantage.')
    print('Prior-day results only. League prior, venue V1, fixed DC blend and advanced logistic on identical matches.')
    print('No scoreline V2 refit, no future fixtures, no production model changes.')
    for ident,year,n,kept,phase,held,digest in details:
        relevant=[r for r in rows if r[1]==year and r[2]==ident[0]]
        rates=(f'draws {sum(r[-2]==r[-1] for r in relevant)/kept:.1%} | goals {sum(r[-2]+r[-1] for r in relevant)/kept:.2f}' if kept else 'draws N/A | goals N/A')
        print(f'{ident[1]} {year}/{year+1} | staged {n} | retained {kept} | phase excluded {phase} | evidence holds {len(held)} | {rates}')
        if ident[0]==363 and year==2022:
            print('  HELD FULL SEASON | opponent assignment discrepancies | original raw evidence retained')
        else:
            for r in held:print('  HELD:',r[2],r[3][:10],r[6],'vs',r[8])
    print('Retained source matches:',len(rows),'| known holds are not a guarantee of complete provider accuracy.')
    fitted,reports=draw_africa_compare(rows,cutoff)
    print('Scored training:',fitted[3])
    for lid,country,name in (*DRAW_AFRICA_CANDIDATES,(None,'POOLED','')):
        scored,sc=reports[lid];print('\n'+country+' '+name,'| evaluated:',len(scored),'/',sc['targets'])
        print('MODEL | MEAN P | ACTUAL DRAW RATE | BRIER | LOG LOSS')
        for i,label in enumerate(INTEL_MODELS,1):
            m=watchlist_score(scored,i)
            if m is not None:print(f'{label:20} | {m["mean"]:.2%} | {m["actual"]:.2%} | {m["brier"]:.6f} | {m["loss"]:.6f}')
        if sc['model']:
            m,b=sc['model'],sc['baseline']
            print('Scoreline V1 vs league frequencies | Brier',f'{m["brier"]:.6f}',f'{b["brier"]:.6f}','| loss',f'{m["loss"]:.6f}',f'{b["loss"]:.6f}')
            print('Actual scoreline counts (0-0,1-1,2-2,3-3,4-4+,not draw):',m['observed'])
        for i in (3,4):
            for threshold in (.35,.40,.45,.50,.85):
                n,h,rate,low=watchlist_threshold(scored,i,threshold)
                print(INTEL_MODELS[i-1],f'{threshold:.0%}','| selected',n,'| draws',h,
                      '| hit rate',f'{rate:.1%}' if rate is not None else 'N/A',
                      '| nominal Wilson lower',f'{low:.1%}' if low is not None else 'N/A')
    print('\nREAD ONLY. Historical exploratory evaluation; not prospective validation or evidence of profitability. Recent results and current fixture identities still required.')

def draw_africa_self_test():
    from unittest.mock import patch
    from tempfile import TemporaryDirectory
    from collections import defaultdict
    from contextlib import redirect_stdout
    from io import StringIO
    # Separate path; check absent-file failure without creating a DB.
    with TemporaryDirectory() as tmp:
        root=Path(tmp)
        try:draw_africa_load(root,date(2026,12,18))
        except ValueError:pass
        else:raise AssertionError('Missing candidate archive accepted')
        assert not draw_africa_path(root).exists()
    # Fixed documented holds and phase exclusion on miniature synthetic archive slices.
    def r(lid,fid,ds,hid,h,aid,a,phase='Regular Season - 1'):
        return (lid,2024,fid,ds+'T12:00:00+00:00',phase,hid,h,aid,a,0,3)
    a=r(363,1,'2024-09-21',1,'Wolkite City FC',2,'Defence')
    b=r(363,2,'2024-09-25',1,'Wolkite City FC',3,'CBE')
    c=r(363,3,'2024-09-28',2,'Defence',3,'CBE')
    play=r(363,4,'2025-06-01',3,'CBE',2,'Defence','Playoff')
    g1=r(845,5,'2024-12-13',4,'Team Rhino FC',5,'BST Galaxy')
    g2=r(845,6,'2025-01-06',6,'Fortune FC',4,'Team Rhino FC')
    g3=r(845,7,'2025-01-10',5,'BST Galaxy',6,'Fortune FC')
    with patch(__name__+'.DRAW_AFRICA_EXPECTED',{363:(0,0,3),845:(0,0,3)}):
        assert draw_africa_regular([a,b,c,play],363,2024)==([c],1,[a,b])
        assert draw_africa_regular([g1,g2,g3],845,2024)==([g3],0,[g1,g2])
        try:draw_africa_regular([a,c,play],363,2024)
        except ValueError:pass
        else:raise AssertionError('Missing reviewed hold accepted')
    # Exercise raw evidence, scope, full season gates and read-only storage together.
    def blob(value): return json.dumps(value).encode("utf-8")
    from itertools import permutations
    now=datetime(2026,12,18,12,tzinfo=UTC)
    with TemporaryDirectory() as tmp, patch(__name__+'.utc',return_value=now):
        root=Path(tmp); path=draw_africa_path(root)
        with patch(__name__+'.DRAW_API_LEAGUES',DRAW_AFRICA_CANDIDATES), closing(draw_api_open(path,True)) as con:
            for ident in DRAW_AFRICA_CANDIDATES:
                lid,country,name=ident
                for year in DRAW_API_YEARS:
                    names=(['Greater Tomorrow','Brikama United','Fortune FC','Other'] if year==2022 else ['Team Rhino FC','BST Galaxy','Fortune FC','Other']) if lid==845 else ['Defence','CBE','Third','Fourth']
                    fixtures=[]
                    def add(day,h,a,phase='Regular Season - 1',exact=None):
                        dt=datetime.combine(day,datetime.min.time(),tzinfo=UTC) if exact is None else datetime.fromisoformat(exact[1])
                        fid=lid*100000+year*100+len(fixtures) if exact is None else exact[0]
                        if exact is not None:phase=exact[2]
                        hg,ag=(0,0) if exact is None else exact[-2:]
                        fixtures.append(dict(fixture=dict(id=fid,date=dt.isoformat(),timestamp=int(dt.timestamp()),status={'short':'FT'}),
                            league=dict(id=lid,country=country,name=name,season=year,round=phase),
                            teams=dict(home={'id':h+1,'name':names[h] if h<4 else 'Wolkite City FC'},
                                       away={'id':a+1,'name':names[a] if a<4 else 'Wolkite City FC'}),
                            goals={'home':hg,'away':ag},score={'fulltime':{'home':hg,'away':ag}}))
                    for i,(h,a) in enumerate(permutations(range(4),2)):
                        day=date(year+1,2,1)+timedelta(days=i)
                        if lid==845 and year==2022 and (h,a) in ((0,1),(1,0)):
                            add(day,0,1,exact=DRAW_AFRICA_GAMBIA_2022_HOLDS[h])
                            continue
                        if lid==845 and year==2024 and (h,a)==(0,1):day=date(2024,12,13)
                        if lid==845 and year==2024 and (h,a)==(2,0):day=date(2025,1,6)
                        add(day,h,a)
                    if lid==363 and year==2024:
                        add(date(2024,9,21),4,0);add(date(2024,9,25),4,1)
                    if lid==276 and year==2024:add(date(2025,6,1),0,1,'Relegation Round')
                    raw=blob(dict(get='fixtures',parameters=draw_api_params(lid,year),errors=[],results=len(fixtures),paging={'current':1,'total':1},response=fixtures))
                    draw_api_save(con,ident,year,raw,now)
        original=sha256(path.read_bytes()).hexdigest()
        with patch(__name__+'.DRAW_AFRICA_EXPECTED',{845:(12,12,12),363:(12,12,14),276:(12,12,12)}):
            loaded,details=draw_africa_load(root,now.date())
        assert len(loaded)==92 and len(details)==9
        assert not any(r[1]==2022 and r[2]==363 for r in loaded)
        assert sum(x[4] for x in details)==1 and sum(len(x[5]) for x in details)==18
        assert next(x for x in details if x[0][0]==845 and x[1]==2022)[3]==10
        assert next(x for x in details if x[0][0]==363 and x[1]==2022)[3]==0
        assert sha256(path.read_bytes()).hexdigest()==original and not draw_api_path(root).exists()
    # Test the actual comparison with date-isolated three-season data.
    rows=[]
    for lid,_,_ in DRAW_AFRICA_CANDIDATES:
        for year in DRAW_AFRICA_SEASONS[lid]:
            for i in range(240):
                day=date(year,8,1)+timedelta(days=i//2)
                h='api:'+str(i%4+1);a='api:'+str((i+1+i//4%3)%4+1)
                rows.append((day,year,lid,h,a,i%3,(i//3)%3))
    cutoff=date(2026,12,18)
    fit,reports=draw_africa_compare(rows,cutoff)
    assert fit[3]>=400 and reports[None][1]['targets']==720
    assert all(sc['model']['n']==len(rr) for rr,sc in reports.values())
    changed=[r[:-2]+(5,0) if r[1]==2024 else r for r in rows]
    fit2,_=draw_africa_compare(changed,cutoff)
    assert fit==fit2
    day=date(2024,8,1)
    before,_=adv_walk(rows,cutoff,DRAW_AFRICA_SEASONS)
    after,_=adv_walk([r[:-2]+(0,4) if r[0]==day else r for r in rows],cutoff,DRAW_AFRICA_SEASONS)
    assert [(r[:5],r[6:]) for r in before if r[0]==day]==[(r[:5],r[6:]) for r in after if r[0]==day]
    assert DRAW_API_LEAGUES!=DRAW_AFRICA_CANDIDATES and ADV_TRAIN==(2023,2024) and ADV_EVAL==(2025,2026)
    print('Africa candidates tests passed: separate read-only nine-season archive, raw evidence, Gambia pair hold, Ethiopia season quarantine and cold start, known evidence holds, season phase exclusion, frozen earlier fit, same-day isolation, common binary and scoreline evaluation, original configuration preserved.')


# RSSSF snapshots supplied by the user; exact reviewed byte fingerprints.
# Match-result facts used for private research. Source acknowledgement preserved.
DRAW_RSSSF_SOURCES={
    845:('Gambia','GFA League First Division 2025/26','gambia_2025_26.html',
         'd2711fd61d8b471bbda93040c18ef2224e2f1c790a60f027128a84b890cbaa2d',
         'https://rsssf.org/tablesg/gamb2026.html','Karel Stokkermans / RSSSF',30,8),
    276:('Kenya','Kenya Premier League 2025/26','kenya_2025_26.html',
         '8b6a76059ea8175411ec7572a2dfbad0ca9d4f6c17cecc61763204c237759121',
         'https://www.rsssf.org/tablesk/kenya2026.html','Hans Schoeggl and Karel Stokkermans / RSSSF',34,9),
}
# Match-list labels to final-table labels within each exact snapshot only;
# these are NOT mappings to API-Football or SportyBet.
DRAW_RSSSF_TABLE_NAMES={
845:{
 'Medina United':'Medina United Football Academy','Fortune':'Fortune (Farato)',
 'Gambia Ports Authority':'Gambia Ports Authority','Bombada':'Bombada (Brikama)',
 'Brikama United':'Brikama United','Real Banjul':'Real Banjul','BST Galaxy':'BST Galaxy (Jarra)',
 'Hart Academy':'Hart Academy FC (Soma)','Team Rhino':'Team Rhino (Manjai)',
 'Falcons':'Falcons FC (Abuko)','Gambian Dutch Lions':'The Gambian Dutch Lions (Faraba)',
 'Greater Tomorrow':'Greater Tomorrow Football Academy','Hawks':'Hawks',
 'TMT':'Today Makes Tomorrow FC','Samger':'Samger (Kanifing)','Steve Biko':'Steve Biko (Bakau)'},
276:{
 'Gor Mahia':'Gor Mahia (Nairobi)','AFC Leopards':'AFC Leopards (Nairobi)',
 'Kenya Police':'Kenya Police FC (Nairobi)','Nairobi United':'Nairobi United',
 'Shabana':'Shabana FC (Kisii)','Kakamega Homeboyz':'Kakamega Homeboyz (Kakamega)',
 'KCB':'Kenya Commercial Bank (Nairobi)','Muranga SEA':'Muranga Sports Excellence Academy',
 'Tusker':'Tusker FC (Nairobi)','APS Bomet':'APS Bomet FC','Mara Sugar':'Mara Sugar FC (Narok)',
 'Bandari':'Bandari FC (Mombasa)','Ulinzi Stars':'Ulinzi Stars (Nakuru)',
 'Mathare United':'Mathare United (Nairobi)','Posta Rangers':'Posta Rangers (Nairobi)',
 'Kariobangi Sharks':'Kariobangi Sharks (Nairobi)','Bidco United':'Bidco United (Thika)',
 'Sofapaka':'Sofapaka (Nairobi)'}
}
DRAW_RSSSF_SPECIAL={
 # Exact known disrupted fixtures, including two linked records for one fixture.
 # Standings result is retained only for reconciliation, not for model training or grading.
 ('2025-12-21','Nairobi United','Gor Mahia','1-1'):'abandoned, score stood',
 ('2026-01-25','Ulinzi Stars','Muranga SEA','awd'):'awarded, score 0-2',
 ('2026-03-28','APS Bomet','Nairobi United','abd'):'interrupted first part',
 ('2026-03-29','APS Bomet','Nairobi United','0-0'):'resumed second half',
}
DRAW_RSSSF_MONTHS={m:i for i,m in enumerate(('Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'),1)}

def draw_rsssf_pre(raw):
    from html.parser import HTMLParser
    class Parser(HTMLParser):
        def __init__(self):
            super().__init__();self.active=None;self.blocks=[];self.title='';self.heading=''
        def handle_starttag(self,tag,attrs):
            if tag=='pre':
                require(self.active is None,'Nested PRE')
                self.active='pre';self.blocks.append('')
            elif tag=='title':self.active='title'
            elif tag=='h4' and not self.blocks:self.active='heading'
        def handle_endtag(self,tag):
            if self.active==tag or tag=='h4' and self.active=='heading':self.active=None
        def handle_data(self,data):
            if self.active=='pre':self.blocks[-1]+=data
            elif self.active=='title':self.title+=data
            elif self.active=='heading':self.heading+=data
    p=Parser();p.feed(raw.decode('latin-1'));p.close()
    require(p.blocks and bool(p.title) and p.active is None,'Invalid RSSSF document structure')
    return p.title.strip(),p.heading.strip(),p.blocks[0]

def draw_rsssf_date(value):
    m=re.fullmatch(r'\[([A-Z][a-z]{2}) (\d{1,2})\]',value)
    require(m and m[1] in DRAW_RSSSF_MONTHS,'Unknown RSSSF date: '+value)
    month=DRAW_RSSSF_MONTHS[m[1]]
    # These two exact seasons start in September/December 2025 and end June 2026.
    require(month in (9,10,11,12,1,2,3,4,5,6),'Outside reviewed season month')
    return date(2025 if month>=9 else 2026,month,int(m[2]))

def draw_rsssf_parse(raw,lid,cutoff):
    from collections import Counter,defaultdict
    country,heading,name,digest,url,author,nrounds,perround=DRAW_RSSSF_SOURCES[lid]
    require(sha256(raw).hexdigest()==digest,'RSSSF snapshot fingerprint mismatch: '+name)
    require('you are free to copy' in raw.decode('latin-1').lower(),'Attribution/copy notice missing')
    title,label,block=draw_rsssf_pre(raw)
    require(title==country+' 2025/26' and label==heading,'Wrong RSSSF league/season document')
    lines=block.strip().splitlines()
    require(lines[0].strip()=='Final Table:','Missing leading standings')
    # Validate standings both before and after the round listing.
    def table(part):
        out={}
        for line in part:
            line=line.strip()
            if not line or re.fullmatch(r'[- ]+',line):continue
            m=re.fullmatch(r'(\d+)\.\s*(.+?)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)-\s*(\d+)\s+(\d+)(?:\s+.*)?',line)
            require(m is not None,'Invalid standings line: '+line)
            require(int(m[1])==len(out)+1 and m[2] not in out,'Invalid standings rank/team identity')
            out[m[2]]=tuple(int(m[i]) for i in range(3,10))
        return out
    first=next(i for i,l in enumerate(lines) if l.strip()=='Round 1')
    last=next(i for i in range(first+1,len(lines)) if lines[i].strip()=='Final Table:')
    end=next((i for i in range(last+1,len(lines)) if lines[i].strip().startswith('NB:')),len(lines))
    standings=table(lines[1:first])
    require(standings==table(lines[last+1:end]),'Leading/final standings differ')
    aliases=DRAW_RSSSF_TABLE_NAMES[lid]
    require(set(aliases.values())==set(standings) and len(aliases)==len(standings)==2*perround,'Table/team label mismatch')
    active=True;rd=0;day=None;official=[];held=[];interruptions=[];rounds=Counter();seen_special=set()
    for line in lines[first:last]:
        line=line.strip()
        if not line:continue
        if line=='Halfway Table:':
            require(lid==845 and rd==15 and active,'Unexpected midseason table');active=False;continue
        m=re.fullmatch(r'Round (\d+)(?: (\[[A-Z][a-z]{2} \d{1,2}\]))?',line)
        if m:
            require(int(m[1])==rd+1 and int(m[1])<=nrounds,'Non-consecutive regular round')
            rd=int(m[1]);day=draw_rsssf_date(m[2]) if m[2] else None;active=True;continue
        if not active:continue # reviewed Gambia halfway standings, not fixtures
        if line.startswith('['):
            day=draw_rsssf_date(line);continue
        m=re.fullmatch(r'(.+?)\s+(\d+-\d+|awd|abd)\s+(.+?)(?:\s+\[(.*?)\])?',line)
        require(m and day is not None and day<cutoff,'Unparsed match/date: '+line)
        h,score,a,note=m.groups()
        require(h in aliases and a in aliases and h!=a,'Unrecognised RSSSF match label')
        key=(day.isoformat(),h,a,score)
        if note or score in ('awd','abd'):
            require(lid==276 and key in DRAW_RSSSF_SPECIAL and key not in seen_special and note,'Unexpected annotated result: '+line)
            seen_special.add(key);held.append((day,rd,h,a,DRAW_RSSSF_SPECIAL[key]))
            if score=='abd':
                interruptions.append((rd,h,a));continue
            if score=='awd':score='0-2'
            if DRAW_RSSSF_SPECIAL[key]=='resumed second half':
                require((rd,h,a) in interruptions,'Resumed match has no reviewed first part')
            include=False
        else:include=True
        hg,ag=map(int,score.split('-'))
        require(0<=hg<=30 and 0<=ag<=30,'Invalid score')
        official.append((day,rd,h,a,hg,ag,include));rounds[rd]+=1
    require(rd==nrounds and all(rounds[i]==perround for i in range(1,nrounds+1)),'Incomplete league rounds')
    require(seen_special==(set(DRAW_RSSSF_SPECIAL) if lid==276 else set()),'Missing reviewed interrupted/awarded result')
    pairs=Counter((h,a) for _,_,h,a,_,_,_ in official)
    require(set(pairs)=={(h,a) for h in aliases for a in aliases if h!=a} and all(v==1 for v in pairs.values()),
            'Incomplete or duplicate season pairing')
    identities={(d,h,a) for d,_,h,a,*_ in official}
    require(len(identities)==len(official),'Duplicate date/team match')
    byround=Counter((r,t) for _,r,h,a,*_ in official for t in (h,a))
    require(len(byround)==len(aliases)*nrounds and all(n==1 for n in byround.values()),'Round/team pairing mismatch')
    actual=defaultdict(lambda:[0]*7)
    for d,r,h,a,hg,ag,_ in official:
        for team,gf,ga in ((h,hg,ag),(a,ag,hg)):
            v=actual[team];v[0]+=1;v[1]+=gf>ga;v[2]+=gf==ga;v[3]+=gf<ga
            v[4]+=gf;v[5]+=ga;v[6]+=3 if gf>ga else 1 if gf==ga else 0
    for team,table_name in aliases.items():
        require(tuple(actual[team])==standings[table_name],
                'RSSSF standings mismatch for '+team+': '+str((actual[team],standings[table_name])))
    # No guessed kickoff times; calendar-date-only history, eligible only next day.
    rows=sorted((d,2025,lid,'rsssf:'+h,'rsssf:'+a,hg,ag) for d,_,h,a,hg,ag,include in official if include)
    return dict(rows=rows,official=len(official),holds=held,teams=tuple(sorted(aliases)),url=url,author=author,
                digest=digest,first=min(d for d,*_ in official),last=max(d for d,*_ in official))

def draw_rsssf_load(root,cutoff):
    out={}
    for lid,s in DRAW_RSSSF_SOURCES.items():
        path=root/'data'/'league_research'/'rsssf'/s[2]
        require(path.is_file(),'Missing saved source: '+str(path))
        out[lid]=draw_rsssf_parse(path.read_bytes(),lid,cutoff)
    return out

def run_draw_rsssf_audit(root):
    from collections import defaultdict
    cutoff=utc().date();out=draw_rsssf_load(root,cutoff)
    print('RSSSF 2025/26 | read-only source and club-identity audit | NOT a backtest')
    for lid,v in out.items():
        rows=v['rows'];n=len(rows);print('\n'+DRAW_RSSSF_SOURCES[lid][0],
            '| official games',v['official'],'| normal model-eligible score records',n,
            '| held fixtures',v['official']-n,'| dates',v['first'],'to',v['last'])
        print('  Draw rate:',f'{sum(r[-2]==r[-1] for r in rows)/n:.2%}',
            '| Goals:',f'{sum(r[-2]+r[-1] for r in rows)/n:.2f}',
            '| scorelines 0-0,1-1,2-2,3-3:',[sum(r[-2:]==(i,i) for r in rows) for i in range(4)])
        print('  Source:',v['url'],'| Attribution:',v['author'],'| SHA256:',v['digest'])
        for hold in v['holds']:print('  HELD:',*hold)
        print('  Exact source labels:',', '.join(v['teams']))
    # All source files and archived API records are verified independently. Do not
    # treat name similarity as approved cross-provider identity.
    with closing(draw_api_open(draw_africa_path(root))) as con:
        con.execute('BEGIN')
        missing,_=draw_api_inventory(con,False,DRAW_AFRICA_CANDIDATES)
        require(not missing,'Missing older archive')
        for ident in DRAW_AFRICA_CANDIDATES:
            lid,country,name=ident
            if lid not in out:continue
            observed=defaultdict(lambda:defaultdict(set))
            for year in DRAW_API_YEARS:
                raw,_,_=draw_api_verify(con,ident,year,DRAW_AFRICA_CANDIDATES)
                rr,_,_=draw_africa_regular(raw,lid,year)
                for r in rr:
                    observed[r[5]][r[6]].add(year);observed[r[7]][r[8]].add(year)
            print('\n'+country+' | older API-Football club IDs, names and seasons (review only)')
            for tid,labels in sorted(observed.items(),key=lambda pair:sorted(pair[1])[0].casefold()):
                print(tid,'|','; '.join(f'{name} [{",".join(map(str,sorted(years)))}]' for name,years in sorted(labels.items())))
    print('\nRound counts, full ordered-pair schedule and final standings reconcile internally.')
    print('Cross-provider club links still require review. No writes, API requests, live integration or model promotion.')

def draw_rsssf_self_test():
    # Date interpretation, attribution and pinned raw evidence rejection.
    assert draw_rsssf_date('[Dec 18]')==date(2025,12,18)
    assert draw_rsssf_date('[Jan 3]')==date(2026,1,3)
    for bad in (b'<html></html>',b'changed'):
        try:draw_rsssf_parse(bad,845,date(2026,12,18))
        except ValueError:pass
        else:raise AssertionError('Unpinned source accepted')
    title,head,block=draw_rsssf_pre(b'<title>Example</title><h4><a name="first">First Division</a></h4><pre>Result</pre><pre>Cup</pre>')
    assert (title,head,block)==('Example','First Division','Result')
    print('RSSSF tests passed: explicit season dates, first competition scope, and changed source rejection.')


# Exact pairings reviewed against the user's API archive inventory and
# the RSSSF source labels / standings. Provisional research links, not event IDs.
# Reference standings:
# https://gambiaff.org/male-league/
# https://www.fkfleagues.co.ke/standings/fkf-pl-2025-26
DRAW_RSSSF_LINKS={
845:{
 'BST Galaxy':(22706,'BST Galaxy'),'Bombada':(22707,'Bombada'),
 'Brikama United':(6413,'Brikama United'),'Falcons':(16186,'Falcons'),
 'Fortune':(16801,'Fortune'),'Gambian Dutch Lions':(25419,'Dutch Lions'),
 'Greater Tomorrow':(20811,'Greater Tomorrow'),'Hart Academy':(25420,'Hart Acedemy'),
 'Hawks':(8087,'Hawks'),'Real Banjul':(16804,'Real de Banjul'),
 'Samger':(18107,'Samger'),'Steve Biko':(18108,'Steve Biko'),
 'TMT':(22708,'TMT'),'Team Rhino':(18109,'Team Rhino')},
276:{
 'AFC Leopards':(2472,'AFC Leopards'),'Bandari':(2460,'Bandari'),
 'Bidco United':(2493,'Bidco United'),'Gor Mahia':(2467,'GOR Mahia'),
 'KCB':(2476,'KCB'),'Kakamega Homeboyz':(2462,'Homeboyz'),
 'Kariobangi Sharks':(2468,'Kariobangi Sharks'),'Kenya Police':(2485,'Kenya Police'),
 'Mara Sugar':(19483,'Mara Sugar'),'Mathare United':(2463,'Mathare United'),
 'Muranga SEA':(19486,"Murang'a SEAL"),'Posta Rangers':(2459,'Posta Rangers FC'),
 'Shabana':(19489,'Shabana'),'Sofapaka':(2470,'Sofapaka'),
 'Tusker':(2475,'Tusker'),'Ulinzi Stars':(2474,'Ulinzi Stars')},
}
DRAW_RSSSF_NEW={
    845:('Gambia Ports Authority','Medina United'),
    276:('APS Bomet','Nairobi United'),
}
DRAW_RSSSF_BACKTEST_SEASONS={845:(2022,2023,2024,2025),363:(2023,2024),276:(2022,2023,2024,2025)}

def draw_rsssf_observed(root):
    from collections import defaultdict
    observed={}
    with closing(draw_api_open(draw_africa_path(root))) as con:
        con.execute('BEGIN')
        missing,_=draw_api_inventory(con,False,DRAW_AFRICA_CANDIDATES)
        require(not missing,'Missing older API archive')
        for ident in DRAW_AFRICA_CANDIDATES:
            lid=ident[0]
            if lid not in DRAW_RSSSF_LINKS:continue
            names=defaultdict(lambda:defaultdict(set))
            for year in DRAW_API_YEARS:
                raw,_,_=draw_api_verify(con,ident,year,DRAW_AFRICA_CANDIDATES)
                rr,_,_=draw_africa_regular(raw,lid,year)
                for r in rr:
                    names[r[5]][r[6]].add(year);names[r[7]][r[8]].add(year)
            observed[lid]=names
    return observed

def draw_rsssf_link(old,data,observed):
    recent=[];info={}
    for lid,v in data.items():
        links=DRAW_RSSSF_LINKS[lid];new=set(DRAW_RSSSF_NEW[lid])
        require(set(links).isdisjoint(new) and set(links)|new==set(v['teams']),
                'RSSSF club coverage mismatch')
        require(len({tid for tid,name in links.values()})==len(links),'Cross-provider ID collision')
        mapping={};older_keys={t for r in old if r[2]==lid for t in r[3:5]}
        for label,(tid,name) in links.items():
            require(bool(observed[lid].get(tid,{}).get(name)) and adv_api_key(tid) in older_keys,
                    'Reviewed provider name/ID missing: '+label+' / '+name+' / '+str(tid))
            mapping['rsssf:'+label]=adv_api_key(tid)
        for label in new:
            key='rsssf:'+label
            require(key not in older_keys,'New club unexpectedly linked to older data')
            mapping[key]=key
        # Exact scoped mapping; never fuzzy-merge clubs, even in the same city.
        require(len(set(mapping.values()))==len(mapping),'RSSSF mapping collision')
        recent.extend((day,year,k,mapping[h],mapping[a],hg,ag)
                      for day,year,k,h,a,hg,ag in v['rows'])
        stale=[label for label,(tid,name) in links.items() if 2024 not in
               {s for ss in observed[lid][tid].values() for s in ss}]
        info[lid]=dict(linked=len(links),new=tuple(sorted(new)),gap=tuple(sorted(stale)))
    return sorted(recent),info

def draw_rsssf_compare(old,recent,cutoff):
    require(all(r[1] in (2022,2023,2024) for r in old) and all(r[1]==2025 and r[2] in (845,276) for r in recent),
            'Unexpected RSSSF model evaluation scope')
    prior_samples,_=adv_walk(old,cutoff,DRAW_AFRICA_SEASONS)
    fitted=adv_fit(prior_samples,DRAW_AFRICA_TRAIN)
    rows=old+recent
    samples,targets=adv_walk(rows,cutoff,DRAW_RSSSF_BACKTEST_SEASONS)
    require(adv_fit(samples,DRAW_AFRICA_TRAIN)==fitted,'Frozen fit changed after new-season extension')
    require([r for r in samples if r[1]<=2024]==prior_samples,'Earlier predictions changed after extending history')
    evaluation=[r for r in samples if r[1]==2025]
    reports={}
    for lid in (845,276,None):
        rr=[r for r in evaluation if lid is None or r[2]==lid]
        scored=[(r[5],r[6],r[7],r[8],adv_predict(fitted,r[-1])) for r in rr]
        sub=[r for r in rows if lid is None or r[2]==lid]
        sc=intel_scoreline_walk(sub,cutoff,eval_seasons=(2025,))
        require(sc['targets']==sum(n for (k,y),n in targets.items() if y==2025 and (lid is None or k==lid)),
                'RSSSF evaluation target mismatch')
        require(sc['targets']==sum(1 for r in recent if lid is None or r[2]==lid),'RSSSF missing evaluation fixture')
        require((sc['model']['n'] if sc['model'] else 0)==len(scored),'RSSSF common sample mismatch')
        reports[lid]=(scored,sc)
    return fitted,reports

def run_draw_rsssf_backtest(root):
    cutoff=utc().date();data=draw_rsssf_load(root,cutoff)
    old,details=draw_africa_load(root,cutoff)
    recent,info=draw_rsssf_link(old,data,draw_rsssf_observed(root))
    print('RSSSF 2025/26 | chronological African draw transfer test | PRIVATE RESEARCH')
    print('Same 2023/24 frozen fit as previous test; 2024/25 results are prior history only.')
    print('Models: unchanged league prior, venue V1, fixed DC blend, advanced logistic and scoreline V1.')
    print('No tuning on 2025/26 evaluation outcomes. Earlier-day history only. Retrospective, not independent prospective proof.')
    print('All links are provisional, exact scoped labels/IDs. New clubs start with no older top-flight records.')
    for lid,v in data.items():
        m=info[lid];print(DRAW_RSSSF_SOURCES[lid][0],
            '| linked',m['linked'],'| new',', '.join(m['new']),'| prior season gap',', '.join(m['gap']) or 'none',
            '| available',len(v['rows']),'| held',v['official']-len(v['rows']))
        print('  Source:',v['url'],'| Attribution:',v['author'],'| SHA256:',v['digest'])
    print('Returning clubs may have stale historical form; venue labels are nominal, not verified ground assignments.')
    fitted,reports=draw_rsssf_compare(old,recent,cutoff)
    print('Retained older matches:',len(old),'| new-season score records:',len(recent),'| frozen training sample:',fitted[3])
    for lid,country in ((845,'Gambia'),(276,'Kenya'),(None,'POOLED')):
        scored,sc=reports[lid]
        print('\n'+country,'| evaluated',len(scored),'/',sc['targets'],'| unmodelled',sc['targets']-len(scored))
        print('MODEL | MEAN P | ACTUAL DRAW RATE | BRIER | LOG LOSS')
        for i,label in enumerate(INTEL_MODELS,1):
            m=watchlist_score(scored,i)
            if m is not None:print(f'{label:20} | {m["mean"]:.2%} | {m["actual"]:.2%} | {m["brier"]:.6f} | {m["loss"]:.6f}')
        if sc['model']:
            m,b=sc['model'],sc['baseline']
            print('Scoreline V1 vs league frequencies | Brier',f'{m["brier"]:.6f}',f'{b["brier"]:.6f}',
                '| loss',f'{m["loss"]:.6f}',f'{b["loss"]:.6f}')
            print('Actual scoreline counts (0-0,1-1,2-2,3-3,4-4+,not draw):',m['observed'])
        for i in (3,4):
            for threshold in (.35,.40,.45,.50,.85):
                n,h,rate,low=watchlist_threshold(scored,i,threshold)
                print(INTEL_MODELS[i-1],f'{threshold:.0%}','| selected',n,'| draws',h,
                      '| hit rate',f'{rate:.1%}' if rate is not None else 'N/A',
                      '| nominal Wilson lower',f'{low:.1%}' if low is not None else 'N/A')
    print('\nREAD ONLY. No API calls, journal writes, booking, profitability claim or production promotion.')
    print('2026/27 results, current bookmaker competition/club identities and prospective graded samples remain separate requirements.')

def draw_rsssf_backtest_self_test():
    from itertools import permutations
    from copy import deepcopy
    cutoff=date(2026,12,18)
    observed={lid:{tid:{name:{2022,2023,2024}} for tid,name in links.values()} for lid,links in DRAW_RSSSF_LINKS.items()}
    old=[]
    for lid in DRAW_RSSSF_BACKTEST_SEASONS:
        ids=[adv_api_key(tid) for tid,name in DRAW_RSSSF_LINKS[lid].values()] if lid in DRAW_RSSSF_LINKS else ['api:'+str(i) for i in range(500,516)]
        for year in DRAW_AFRICA_SEASONS[lid]:
            for i,(h,a) in enumerate(permutations(ids,2)):
                old.append((date(year,8,1)+timedelta(days=i//3),year,lid,h,a,i%3,(i//3)%3))
    data={}
    for lid,links in DRAW_RSSSF_LINKS.items():
        labels=tuple(sorted(set(links)|set(DRAW_RSSSF_NEW[lid])))
        rs=[]
        for i,(h,a) in enumerate(permutations(labels,2)):
            rs.append((date(2025,9,1)+timedelta(days=i//3),2025,lid,'rsssf:'+h,'rsssf:'+a,i%3,(i//3)%3))
        data[lid]={'teams':labels,'rows':rs}
    recent,info=draw_rsssf_link(old,data,observed)
    assert len(recent)==546 and info[845]['linked']==14 and info[276]['linked']==16
    assert any('rsssf:Nairobi United' in r[3:5] for r in recent)
    wrong=deepcopy(observed);wrong[845][25420]={'wrong name':{2024}}
    try:draw_rsssf_link(old,data,wrong)
    except ValueError:pass
    else:raise AssertionError('Unverified API club identity accepted')
    fitted,reports=draw_rsssf_compare(old,recent,cutoff)
    changed=[r[:-2]+(6,0) for r in recent]
    fitted2,reports2=draw_rsssf_compare(old,changed,cutoff)
    assert fitted==fitted2 and reports[None][1]['targets']==546
    assert all(len(rr)==sc['model']['n'] for rr,sc in reports.values())
    print('RSSSF transfer tests passed: exact scoped aliases, cold-start identities, missing evidence rejection, prior predictions and fitted coefficients unchanged, common sample and evaluation-label isolation.')


# Ethiopian snapshots supplied by the user; no source mutation or model promotion.
DRAW_ETH_RSSSF={
2025:('ethiopia_2025_26.html','57b059305551577426c4b9347a53410b46a8a7031a013f056b762382bdb42e88','https://www.rsssf.org/tablese/ethi2026.html',38,10),
2026:('ethiopia_2026_27.html','472b31dff3d749655bbe1ae1f42af6fac28d1fae750359b7ab4d1c2eb844ec59','https://rsssf.org/tablese/ethi2027.html',6,9),
}
DRAW_ETH_TABLE_NAMES={
 'Adama City':'Adama City','Arba Minch City':'Arba Minch City','Awassa City':'Awassa City',
 'Bahir Dar City':'Bahir Dar City','Banks':'Commercial Banks of Ethiopia','Defence':'Defence',
 'Dire Dawa City':'Dire Dawa City','EEPCO':'EEPCO','Ethiopia Medhin':'Ethiopia Medhin FC',
 'Ethiopian Coffee':'Ethiopian Coffee','Fasil City':'Fasil City','Gamo Chencha':'Gamo Chencha',
 'Hadiya Hossana':'Hadiya Hossana','Halaba City':'Halaba City','Mekelle 70':'Mekelle 70 Enderta',
 'Midre Genet Shire':'Midre Genet Shire','Negele Arsii':'Negele Arsii','Saint George':'Saint George',
 'Sheger City':'Sheger City','Sidama Coffee':'Sidama Coffee','Welayta Dicha':'Welayta Dicha',
 'Welwalo A. Univ.':'Welwalo Adigrat University'}
DRAW_ETH_SPECIAL={
 ('2025-10-24',2,'Mekelle 70','Defence','awd'):('0-3','awarded'),
 ('2025-10-30',3,'Dire Dawa City','Mekelle 70','awd'):('3-0','awarded'),
 ('2025-11-03',4,'Mekelle 70','Awassa City','awd'):('0-3','awarded'),
 ('2026-05-29',34,'Banks','EEPCO','abd'):(None,'interrupted'),
 ('2026-05-30',34,'Banks','EEPCO','2-1'):('2-1','resumed'),
 ('2026-06-21',36,'Midre Genet Shire','Saint George','abd'):(None,'interrupted'),
 ('2026-06-22',36,'Midre Genet Shire','Saint George','0-0'):('0-0','resumed'),
}

def draw_eth_date(value,year):
    # Explicit, reviewed typo in the pinned 2026/27 source, surrounded by Oct 21 and Oct 24.
    if year==2026 and value=='[Ot 22]':value='[Oct 22]'
    if value=='[tba]':return None
    m=re.fullmatch(r'\[([A-Z][a-z]{2}) (\d{1,2})\]',value)
    require(m and m[1] in DRAW_RSSSF_MONTHS,'Unknown Ethiopia source date: '+value)
    month=DRAW_RSSSF_MONTHS[m[1]]
    require(month in (10,11,12,1,2,3,4,5,6,7),'Unexpected Ethiopia season month')
    return date(year if month>=10 else year+1,month,int(m[2]))

def draw_eth_parse(raw,year,cutoff):
    from collections import Counter,defaultdict
    name,digest,url,nrounds,perround=DRAW_ETH_RSSSF[year]
    require(sha256(raw).hexdigest()==digest,'Ethiopia RSSSF snapshot fingerprint mismatch: '+name)
    require('you are free to copy' in raw.decode('latin-1').lower(),'Source attribution/copy notice missing')
    title,heading,block=draw_rsssf_pre(raw)
    require(title==f'Ethiopia {year}/{str(year+1)[-2:]}' and heading=='Ethiopia Premier League','Wrong Ethiopian source')
    lines=block.strip().splitlines()
    table_label='Final Table:' if year==2025 else 'Table:'
    require(lines[0].strip()==table_label,'Missing leading Ethiopian standings')
    def table(lines):
        out={}
        for line in lines:
            line=line.strip()
            if not line or re.fullmatch(r'[- ]+',line):continue
            if line.startswith('[*] Suhul Shire were renamed Midre Genet Shire'):continue
            m=re.fullmatch(r'(\d+)\.\s*(.+?)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)-\s*(\d+)\s+(\d+)(?:\s+.*)?',line)
            require(m and int(m[1])==len(out)+1 and m[2] not in out,'Invalid Ethiopian standings row: '+line)
            out[m[2]]=tuple(int(m[i]) for i in range(3,10))
        return out
    first=next(i for i,l in enumerate(lines) if l.strip()=='Round 1')
    last=next(i for i,l in enumerate(lines[first+1:],first+1) if l.strip()==table_label)
    end=next((i for i in range(last+1,len(lines)) if lines[i].strip().startswith('Promoted:')),len(lines))
    standings=table(lines[1:first])
    require(standings==table(lines[last+1:end]),'Ethiopian leading and trailing standings differ')
    aliases={k:v for k,v in DRAW_ETH_TABLE_NAMES.items() if v in standings}
    require(set(aliases.values())==set(standings) and len(aliases)==len(standings)==2*perround,'Ethiopian table identity mismatch')
    active=True;rd=0;day=None;official=[];scheduled=[];holds=[];seen_special=set();interrupted=set()
    for line in lines[first:last]:
        line=line.strip()
        if not line:continue
        if line=='Inter-Group Stage':
            require(year==2025 and rd==9,'Unexpected competition phase label');continue
        if line=='Halfway Table:':
            require(year==2025 and rd==19 and active,'Unexpected halfway table');active=False;continue
        m=re.fullmatch(r'Round (\d+)',line)
        if m:
            require(int(m[1])==rd+1 and int(m[1])<=nrounds,'Unexpected Ethiopia round')
            rd=int(m[1]);day=None;active=True;continue
        if not active:continue
        if line.startswith('['):day=draw_eth_date(line,year);continue
        m=re.fullmatch(r'(.+?)\s+(\d+-\d+|awd|abd|-)\s+(.+?)(?:\s+\[(.*?)\])?',line)
        require(m is not None,'Unparsed Ethiopian fixture: '+line)
        h,score,a,note=m.groups()
        require(h in aliases and a in aliases and h!=a,'Unrecognised team label')
        if score=='-':
            require(year==2026 and not note,'Unexpected missing result')
            scheduled.append((rd,h,a));continue
        require(day is not None and day<cutoff,'Result without eligible date')
        include=True
        if note or score in ('awd','abd'):
            key=(day.isoformat(),rd,h,a,score)
            require(year==2025 and key in DRAW_ETH_SPECIAL and key not in seen_special and note,'Unexpected annotated Ethiopian result')
            seen_special.add(key);score,reason=DRAW_ETH_SPECIAL[key];holds.append((day,rd,h,a,reason))
            if reason=='interrupted':
                interrupted.add((rd,h,a));continue
            if reason=='resumed':require((rd,h,a) in interrupted,'Missing interrupted fixture evidence')
            include=False
        hg,ag=map(int,score.split('-'))
        require(0<=hg<=30 and 0<=ag<=30,'Invalid Ethiopian score')
        official.append((day,rd,h,a,hg,ag,include));scheduled.append((rd,h,a))
    require(rd==nrounds and seen_special==(set(DRAW_ETH_SPECIAL) if year==2025 else set()),'Missing reviewed Ethiopia source evidence')
    require(len(scheduled)==perround*nrounds,'Incomplete listed round schedule')
    byround=Counter((r,t) for r,h,a in scheduled for t in (h,a))
    pairs=Counter((h,a) for _,h,a in scheduled)
    require(len(byround)==len(aliases)*nrounds and all(n==1 for n in byround.values()),'Duplicate/missing team in round')
    require(all(n==1 for n in pairs.values()),'Duplicate ordered pair')
    if year==2025:require(set(pairs)=={(h,a) for h in aliases for a in aliases if h!=a},'Incomplete full-season pairing')
    else:require(len({tuple(sorted((h,a))) for _,h,a in scheduled})==len(scheduled),'Repeated first-half opponent')
    require(len({(d,h,a) for d,_,h,a,*_ in official})==len(official),'Duplicate completed fixture date/team')
    actual=defaultdict(lambda:[0]*7)
    for day,rd,h,a,hg,ag,include in official:
        for team,gf,ga in ((h,hg,ag),(a,ag,hg)):
            v=actual[team];v[0]+=1;v[1]+=gf>ga;v[2]+=gf==ga;v[3]+=gf<ga;v[4]+=gf;v[5]+=ga;v[6]+=3 if gf>ga else 1 if gf==ga else 0
    for team,label in aliases.items():
        if year==2026 and team=='Saint George':
            # Exact known table goals discrepancy. All five listed match scores
            # were corroborated by https://medasports.com/en/teams/saint-george/
            # and the Oct 22 date by https://soccer.et/table/group-1/.
            require(tuple(actual[team])==(5,1,3,1,6,6,6) and standings[label]==(5,1,3,1,5,5,6),
                    'Unexpected Saint George table discrepancy')
            verified={(date(2026,10,10),'Saint George','Negele Arsii',1,1),
                      (date(2026,10,17),'Saint George','Ethiopian Coffee',1,2),
                      (date(2026,10,22),'Saint George','Adama City',1,1),
                      (date(2026,10,26),'Saint George','Sheger City',2,2),
                      (date(2026,11,1),'EEPCO','Saint George',0,1)}
            require({(day,h,a,hg,ag) for day,rd,h,a,hg,ag,inc in official if team in (h,a)}==verified,
                    'Known Saint George match evidence differs')
        else:
            require(tuple(actual[team])==standings[label],'Ethiopia source standings mismatch: '+team+' '+str((actual[team],standings[label])))
    rows=sorted((d,year,363,'ethrsssf:'+h,'ethrsssf:'+a,hg,ag) for d,_,h,a,hg,ag,include in official if include)
    return dict(rows=rows,teams=tuple(sorted(aliases)),official=len(official),listed=len(scheduled),holds=holds,
                newest=max(d for d,*_ in official),oldest=min(d for d,*_ in official),digest=digest,url=url)

def draw_eth_load(root,cutoff):
    out={}
    for year,s in DRAW_ETH_RSSSF.items():
        path=root/'data'/'league_research'/'rsssf'/s[0]
        require(path.is_file(),'Missing Ethiopian source: '+str(path))
        out[year]=draw_eth_parse(path.read_bytes(),year,cutoff)
    return out

class NeutralDrawHistory:
    """Same league prior and shrinkage as V1, roles pooled; no venue advantage."""
    def __init__(self):
        from collections import defaultdict,deque
        self.records=defaultdict(lambda:deque(maxlen=20))
        self.n=self.goals=self.draws=0
    def add(self,h,a,hg,ag):
        self.n+=1;self.goals+=hg+ag;self.draws+=hg==ag
        self.records[h].append((hg,ag));self.records[a].append((ag,hg))
    def predict(self,h,a):
        hh,aa=self.records.get(h,()),self.records.get(a,())
        if h==a or self.n<50 or min(len(hh),len(aa))<10:return None
        base=self.goals/(2*self.n)
        if base<=0:return None
        prior=8
        def rate(rs,k):return (sum(r[k] for r in rs)+prior*base)/(len(rs)+prior)
        lh=max(.05,min(6,rate(hh,0)*rate(aa,1)/base))
        la=max(.05,min(6,rate(aa,0)*rate(hh,1)/base))
        league=(self.draws+1)/(self.n+2)
        term=total=1.
        for k in range(1,31):term*=lh*la/(k*k);total+=term
        observed=((sum(x==y for x,y in hh)+prior*league)/(len(hh)+prior)+
                  (sum(x==y for x,y in aa)+prior*league)/(len(aa)+prior))/2
        return dict(raw=.75*exp(-lh-la)*total+.25*observed,league=league,lh=lh,la=la)

def draw_eth_compare(data,cutoff):
    from collections import defaultdict
    from itertools import groupby
    # Source-only transfer, not a replacement for existing API-linked model.
    # First 2025/26 matches warm up both models; 2026/27 is a small later slice.
    rows=sorted(r for v in data.values() for r in v['rows'])
    adv_validate(rows,cutoff,(2025,2026))
    history=DrawHistory();neutral=NeutralDrawHistory();reports=defaultdict(list)
    for day,g in groupby(rows,key=lambda r:r[0]):
        batch=list(g)
        for d,year,lid,h,a,hg,ag in batch:
            p=history.predict(h,a);q=neutral.predict(h,a)
            if p is None or q is None:continue
            require(abs(p['league']-q['league'])<1e-12,'Neutral/model prior mismatch')
            reports[year].append((int(hg==ag),p['league'],p['raw'],watchlist_dc(p),q['raw'],watchlist_dc(q)))
        for d,year,lid,h,a,hg,ag in batch:
            history.add(h,a,hg,ag);neutral.add(h,a,hg,ag)
    return reports

def run_draw_eth_audit(root):
    cutoff=utc().date();data=draw_eth_load(root,cutoff)
    print('ETHIOPIA RSSSF | source-only venue-neutral comparison | Karel Stokkermans / RSSSF')
    print('Exact snapshots, league-only scores; no API-linked history, no forecast publication.')
    print('2025/26 cold start; 2026/27 partial snapshot, not a complete or current season.')
    for year,v in data.items():
        rows=v['rows'];n=len(rows)
        print(f'{year}/{year+1} | listed {v["listed"]} | standings results {v["official"]} | model-eligible {n} | held completed {v["official"]-n} | no result {v["listed"]-v["official"]}')
        print('  Dates:',v['oldest'],'to',v['newest'],'| draws',f'{sum(r[-2]==r[-1] for r in rows)/n:.2%}',
              '| goals',f'{sum(r[-2]+r[-1] for r in rows)/n:.2f}')
        print('  Source:',v['url'],'| SHA256:',v['digest'])
        for r in v['holds']:print('  HELD:',*r)
        print('  Labels:',', '.join(v['teams']))
    print('2026/27 reviewed date typo [Ot 22] interpreted as 22 Oct; archive last updated 14 Nov 2026.')
    print('2026/27 Saint George table has 5-5 GF/GA but five independently cross-checked score records total 6-6; original snapshot retained.')
    print('  Match cross-check: https://medasports.com/en/teams/saint-george/ ; https://soccer.et/table/group-1/')
    reports=draw_eth_compare(data,cutoff)
    models=('league prior','venue V1 raw','DC blend raw','neutral V1','neutral DC blend')
    for year in data:
        rr=reports.get(year,[]);print(f'\n{year}/{year+1} | common sample {len(rr)} / {len(data[year]["rows"])}')
        print('MODEL | MEAN P | ACTUAL DRAW RATE | BRIER | LOG LOSS')
        for i,label in enumerate(models,1):
            m=watchlist_score(rr,i)
            if m:print(f'{label:20} | {m["mean"]:.2%} | {m["actual"]:.2%} | {m["brier"]:.6f} | {m["loss"]:.6f}')
        for i in (3,5):
            for t in (.35,.40,.45,.50,.85):
                n,h,rate,low=watchlist_threshold(rr,i,t)
                print(models[i-1],f'{t:.0%}','| N',n,'| draws',h,'| rate',f'{rate:.1%}' if rate is not None else 'N/A',
                      '| nominal Wilson lower',f'{low:.1%}' if low is not None else 'N/A')
    print('\nRead-only older source club identity inventory (no automatic linking):')
    from collections import defaultdict
    ident=next(x for x in DRAW_AFRICA_CANDIDATES if x[0]==363)
    observed=defaultdict(lambda:defaultdict(set))
    with closing(draw_api_open(draw_africa_path(root))) as con:
        con.execute('BEGIN')
        missing,_=draw_api_inventory(con,False,DRAW_AFRICA_CANDIDATES)
        require(not missing,'Missing older archive')
        for year in (2023,2024):
            rr,_,_=draw_africa_regular(draw_api_verify(con,ident,year,DRAW_AFRICA_CANDIDATES)[0],363,year)
            for r in rr:
                observed[r[5]][r[6]].add(year);observed[r[7]][r[8]].add(year)
    for tid,names in sorted(observed.items(),key=lambda p:sorted(p[1])[0].casefold()):
        print(tid,'|','; '.join(f'{n} [{",".join(map(str,sorted(ys)))}]' for n,ys in sorted(names.items())))
    print('READ ONLY. No writes, provider requests, bookings or promotion. Current score and fixture date discrepancies remain unresolved.')

def draw_eth_self_test():
    from itertools import permutations
    assert draw_eth_date('[Ot 22]',2026)==date(2026,10,22)
    assert draw_eth_date('[Jul 5]',2025)==date(2026,7,5)
    assert draw_eth_date('[tba]',2026) is None
    try:draw_eth_parse(b'updated',2025,date(2026,12,18))
    except ValueError:pass
    else:raise AssertionError('Altered Ethiopia snapshot accepted')
    neutral=NeutralDrawHistory()
    for i in range(60):neutral.add('a','b',i%3,(i//3)%2)
    p=neutral.predict('a','b');q=neutral.predict('b','a')
    assert abs(p['raw']-q['raw'])<1e-12 and abs(p['lh']-q['la'])<1e-12 and abs(p['la']-q['lh'])<1e-12
    data={}
    for year in (2025,2026):
        data[year]={'rows':[(date(year,10,1)+timedelta(days=i//2),year,363,h,a,i%3,(i//3)%3)
                            for i,(h,a) in enumerate(permutations([str(j) for j in range(14)],2))]}
    cutoff=date(2027,3,1)
    r=draw_eth_compare(data,cutoff)
    changed={2025:data[2025],2026:{'rows':[x[:-2]+(6,0) for x in data[2026]['rows']]}}
    assert r[2025]==draw_eth_compare(changed,cutoff)[2025]
    print('Ethiopia source tests passed: pinned evidence, date and neutral symmetry, earlier-season isolation, common chronological evaluation.')


# Reviewed, immutable 18 December snapshots. No live provider requests.
ETH_CURRENT_DAY=date(2026,12,18)
ETH_CURRENT_FILES=(
 ('soccerethiopia_2026_27.html','c96cdf706f71f4038628063ab26d61cdd9e35ece2d83c69c5956d47fe8fb2b65'),
 ('medasports_2026_27.html','071f494945ebe48f91ae082a6f4a4328feb2e93264f78482654cdd919ab4d418'))
# Provisional local, league-scoped labels only; never link to older API IDs.
ETH_CURRENT_SOCCER={
 'Adama Ketema':'Adama City','Bahir Dar Ketema':'Bahir Dar City','Ethio Electric':'EEPCO',
 'Ethiopia Bunna':'Ethiopian Coffee','Ethiopia Medin':'Ethiopia Medhin','Ethiopia Nigd Bank':'Banks',
 'Fasil Kenema':'Fasil City','Gamo Chencha':'Gamo Chencha','Hadiya Hossana':'Hadiya Hossana',
 'Halaba Ketema':'Halaba City','Hawassa Ketema':'Awassa City','Kidus Giorgis':'Saint George',
 'Mechal':'Defence','Negelle Arsi':'Negele Arsii','Sheger Ketema':'Sheger City','Sidama Bunna':'Sidama Coffee',
 'Welwalo Adigrat University':'Welwalo A. Univ.','Wolaitta Dicha':'Welayta Dicha'}
ETH_CURRENT_MEDA=dict(zip(
 ('Sidama Coffee','Ethio Electric','Ethiopian Insurance','Wolaitta Dicha','Hawassa City','Saint George',
  'Sheger City','Bahir Dar Kenema','Mechal','Halaba City','Gamo Chencha','Ethiopian Coffee','Adama City',
  'Fasil Kenema','Ethiopia Nigd Bank','Hadiya Hossana','Negele Arsi','Welwalo Adigrat'),
 ('Sidama Coffee','EEPCO','Ethiopia Medhin','Welayta Dicha','Awassa City','Saint George',
  'Sheger City','Bahir Dar City','Defence','Halaba City','Gamo Chencha','Ethiopian Coffee','Adama City',
  'Fasil City','Banks','Hadiya Hossana','Negele Arsii','Welwalo A. Univ.')))
ETH_CURRENT_BOOK={
 'Ethiopian Medhin':'Ethiopia Medhin','Wolaita Dicha SC':'Welayta Dicha','Sidama Bunna SC':'Sidama Coffee',
 'Ethio Electric':'EEPCO','Hawassa Kenema SC':'Awassa City','Saint George SC':'Saint George',
 'Sheger Ketema':'Sheger City','Bahir Dar Kenema FC':'Bahir Dar City','Defense Force SC':'Defence',
 'Halaba Ketema':'Halaba City','Adama City FC':'Adama City','Fasil Kenema SC':'Fasil City',
 'Ethiopia Nigd Bank':'Banks','Hadiya Hossana FC':'Hadiya Hossana','Negelle Arsi':'Negele Arsii',
 'Welwalo Adigrat':'Welwalo A. Univ.'}
ETH_CURRENT_SCOPE=('Ethiopia','sr:category:914','Premier League','sr:tournament:33656')

def eth_current_text(raw,source):
    name,digest=ETH_CURRENT_FILES[source]
    require(sha256(raw).hexdigest()==digest,'Unreviewed source snapshot: '+name)
    return raw.decode('utf-8')

def eth_current_soccer(raw,captured=None):
    s=eth_current_text(raw,0) if captured is None else raw.decode("utf-8")
    require('<title>CBE Ethiopian Premier League 2026/27 | Soccer Ethiopia</title>' in s,'Wrong Soccer Ethiopia competition')
    cards=re.findall(r'<div class="anwp-fl-game competition__match [^"]*game-status-([01])"([^>]*)>(.*?)<a class="anwp-link-cover anwp-link-without-effects" href="([^"]+)"[^>]*></a>',s,re.S)
    require(len(cards)==108 if captured is None else 39<=len(cards)<=306,'Unexpected Soccer Ethiopia fixture count')
    if captured is not None:require(s.count('class="anwp-fl-game competition__match ')==len(cards),'Unrecognized Soccer Ethiopia fixture status or markup')
    out={};ids=set()
    for status,attrs,body,url in cards:
        ids0=re.findall(r'data-anwp-match="(\d+)"',attrs); kick=re.findall(r'data-fl-game-kickoff="([^"]*)"',attrs)
        names=re.findall(r'<img\b[^>]*\balt="([^"]+)"',body)
        require(len(ids0)==len(kick)==1 and ids0[0] not in ids and len(names)==2
                and all(t in ETH_CURRENT_SOCCER for t in names)
                and url.startswith('https://soccer.et/match/'),'Unresolved Soccer Ethiopia fixture identity')
        ids.add(ids0[0]);pair=tuple(ETH_CURRENT_SOCCER[t] for t in names)
        require(pair[0]!=pair[1] and pair not in out,'Duplicate Soccer Ethiopia pairing')
        scores=[]
        for role in ('home','away'):
            found=re.findall(r'<div class="match-list-item__scores-'+role+r' [^"]*">\s*([0-9]+|-)\s*</div>',body)
            require(len(found)==1,'Missing Soccer Ethiopia score')
            scores.append(found[0])
        raw_k=kick[0]
        # Reviewed undated postponed row; never considered a fixture time.
        k=None if raw_k in ('','-001-11-30T00:00:00+02:34') else ts(raw_k)
        if captured is not None and k is not None:
            require(date(2026,10,1)<=k.date()<=date(2027,8,1),'Out-of-season Soccer Ethiopia fixture')
        if status=='1':
            require(k is not None and (k.date()<ETH_CURRENT_DAY if captured is None else k+timedelta(hours=2)<=captured) and all(x.isdigit() and int(x)<=30 for x in scores),'Invalid Soccer Ethiopia completed score')
            result=(k.date(),int(scores[0]),int(scores[1]))
        else:
            require(scores==['-','-'],'Nonfinal match has a score')
            result=None
        out[pair]=dict(id=ids0[0],kickoff=k,result=result,url=url)
    require(sum(v['result'] is not None for v in out.values())==76 if captured is None else sum(v['result'] is not None for v in out.values())>=39,'Unexpected Soccer Ethiopia final count')
    return out

def eth_current_meda(raw,captured=None):
    s=eth_current_text(raw,1) if captured is None else raw.decode("utf-8")
    start='<h2>Ethiopian Premier League</h2>'; end='<h2>English Premier League</h2>'
    require(s.count(start)==s.count(end)==1,'Meda competition boundary missing')
    scoped=s.split(start,1)[1].split(end,1)[0]
    cards=re.findall(r'<a class="mcard"([^>]*)>(.*?)</a>',scoped,re.S)
    require(len(cards)==20 if captured is None else 2<=len(cards)<=306,'Unexpected Meda Ethiopian fixture count')
    out={}
    for attrs,body in cards:
        names=re.findall(r'<span class="tname">([^<]+)</span>',body)
        scores=re.findall(r'<span class="sc">([^<]*)</span>',body)
        day=re.findall(r'<div class="top"><span>([^<]+)</span></div>',body)
        foot=re.findall(r'<div class="foot">([^<]*)</div>',body)
        kick=re.findall(r'data-kickoff="([^"]+)"',attrs)
        require(len(names)==len(scores)==2 and len(day)==len(foot)==1 and all(t in ETH_CURRENT_MEDA for t in names),'Unresolved Meda fixture')
        pair=tuple(ETH_CURRENT_MEDA[n] for n in names)
        require(pair[0]!=pair[1] and pair not in out,'Duplicate Meda pairing')
        result=None;k=None
        if foot[0]=='FT':
            require(not kick and all(x.isdigit() and int(x)<=30 for x in scores),'Invalid Meda final score')
            result=(date.fromisoformat(day[0]),int(scores[0]),int(scores[1]))
            require(result[0]<ETH_CURRENT_DAY if captured is None else date(2026,10,1)<=result[0]<=captured.date(),'Future/out-of-season Meda result')
        else:
            require(scores==['',''] and len(kick)<=1,'Invalid Meda scheduled score')
            if kick:
                k=ts(kick[0]);require(k.date()==date.fromisoformat(day[0]),'Meda date mismatch')
                if captured is not None:require(date(2026,10,1)<=k.date()<=date(2027,8,1),'Out-of-season Meda fixture')
            else:require(day[0]=='Date to be confirmed','Unrecognised Meda date')
        out[pair]=dict(kickoff=k,result=result)
    require(sum(v['result'] is not None for v in out.values())==10 if captured is None else any(v['result'] is not None for v in out.values()),'Unexpected Meda final count')
    return out

def eth_current_reconcile(base,soccer,meda):
    prior={(r[3].removeprefix('ethrsssf:'),r[4].removeprefix('ethrsssf:')):(r[0],r[-2],r[-1]) for r in base[2026]['rows']}
    require(len(prior)==39 and all(soccer.get(p,{}).get('result')==v for p,v in prior.items()),'RSSSF overlap does not reconcile')
    strict=list(base[2026]['rows']);extended=list(strict);confirmed=[];single=[];holds=[];schedule=[]
    def row(p,v):return (v[0],2026,363,'ethrsssf:'+p[0],'ethrsssf:'+p[1],v[1],v[2])
    for pair,s in soccer.items():
        if pair in prior:continue
        sr=s['result'];m=meda.get(pair);mr=m['result'] if m else None
        if sr is not None:
            if m and mr!=sr:
                holds.append((pair,'Completed score/status disagreement',str(sr),str(mr)));continue
            extended.append(row(pair,sr))
            if mr==sr:strict.append(row(pair,sr));confirmed.append(pair)
            else:single.append(pair)
        elif mr is not None:
            holds.append((pair,'One source reports FT, other has no final score',str(sr),str(mr)))
        elif m and s['kickoff'] and m['kickoff']:
            if s['kickoff']==m['kickoff']:schedule.append((pair,s['kickoff']))
            else:holds.append((pair,'Kickoff disagreement',s['kickoff'].isoformat(),m['kickoff'].isoformat()))
    require(len(strict)==47 and len(extended)==75 and len(confirmed)==8 and len(single)==28 and len(holds)==4 and len(schedule)==7,'Unexpected reconciled evidence inventory')
    def scenario(rr):return {2025:base[2025],2026:{**base[2026],'rows':sorted(rr)}}
    reports={}
    for key,rr in (('agreement',strict),('extended',extended)):
        sc=scenario(rr);metrics=draw_eth_compare(sc,ETH_CURRENT_DAY)[2026]
        reports[key]=dict(rows=rr,metrics=metrics)
    return dict(base=base,soccer=soccer,meda=meda,confirmed=confirmed,single=single,holds=holds,
                schedule=sorted(schedule,key=lambda x:x[1]),reports=reports)

def eth_current_load(root):
    base=draw_eth_load(root,ETH_CURRENT_DAY)
    folder=root/'data'/'league_research'/'ethiopia'
    raws=[(folder/name).read_bytes() for name,_ in ETH_CURRENT_FILES]
    return eth_current_reconcile(base,eth_current_soccer(raws[0]),eth_current_meda(raws[1]))

def eth_current_fixture_review(data,db,now):
    # Pinned snapshots are not a live feed. Permit a research preview only
    # on the reviewed snapshot date, with a fresh exact local book event.
    if now.date()!=ETH_CURRENT_DAY:return [],[('Snapshot','Source review date has passed; fresh independently reviewed evidence is required.')]
    from src.fixture_identity import fixture_identity
    from collections import Counter
    history={key:NeutralDrawHistory() for key in data['reports']}
    for key,his in history.items():
        rr=sorted(data['base'][2025]['rows']+data['reports'][key]['rows'])
        for d,y,lid,h,a,hg,ag in rr:
            require(d<now.date(),'History cutoff violation');his.add(h,a,hg,ag)
    scheduled=dict(data['schedule']);eligible=[];held=[];seen=set()
    age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'));require(1<=age<=1440,'Invalid fixture age')
    with closing(v3.ro(db)) as con:
        rows=con.execute("""SELECT event_id,home_team,away_team,kickoff_utc,raw_json,updated_at FROM fixtures
            WHERE status='not start' AND julianday(kickoff_utc)>julianday(?)
            AND julianday(updated_at) BETWEEN julianday(?,?) AND julianday(?)""",(now.isoformat(),now.isoformat(),f'-{age} minutes',now.isoformat())).fetchall()
    for eid,h,a,k,raw,u in rows:
        scope=fixture_identity(raw)
        if scope[0]!='Ethiopia':continue
        label=h+' vs '+a
        if scope!=ETH_CURRENT_SCOPE:held.append((label,'Wrong competition'));continue
        if not (now<ts(k) and now-timedelta(minutes=age)<=ts(u)<=now):held.append((label,'Stale or past'));continue
        pair=tuple(ETH_CURRENT_BOOK.get(n) for n in (h,a))
        if None in pair:held.append((label,'Club identity not mapped'));continue
        if scheduled.get(pair)!=ts(k):held.append((label,'No exact dual-source kickoff agreement'));continue
        require(eid and eid not in seen,'Repeated Ethiopian local event ID');seen.add(eid)
        preds={key:hist.predict(*('ethrsssf:'+p for p in pair)) for key,hist in history.items()}
        if any(p is None for p in preds.values()):held.append((label,'Insufficient club history'));continue
        p=preds['agreement'];q=preds['extended']
        eligible.append(dict(pair=pair,label=label,kickoff=ts(k),prior=p['league'],strict=watchlist_dc(p),extended=watchlist_dc(q)))
    cc=Counter(x['pair'] for x in eligible)
    for x in eligible:
        if cc[x['pair']]>1:held.append((x['label'],'Duplicate canonical local fixture'))
    return [r for r in sorted(eligible,key=lambda r:r['kickoff']) if cc[r['pair']]==1],held

def eth_current_panel(root,db,now):
    e=v3.e;out='<section class="panel"><h2>Ethiopia · source reconciliation</h2>'
    paths=[root/'data'/'league_research'/'ethiopia'/n for n,_ in ETH_CURRENT_FILES]
    if not all(p.is_file() for p in paths):
        return out+'<p class="muted">Research candidate. Reviewed December source snapshots not installed.</p></section>'
    try:
        d=eth_current_load(root)
        forecasts,held=eth_current_fixture_review(d,db,now)
    except (ValueError,OSError,sqlite3.Error,KeyError,TypeError,RuntimeError) as exc:
        return out+'<p>Source audit stopped: '+e(str(exc))+'</p></section>'
    out+='<p class="muted">Snapshot reviewed 18 Dec 2026. RSSSF, Soccer Ethiopia and Meda Sports; provisional club labels, no older API links. Agreement is not official verification. No automatic recording or booking.</p>'
    out+=pro_tiles([('2025/26 usable',375),('2026/27 agreement',47),('Extended provisional',75),('Score/status conflicts',2)])
    out+='<p>39 RSSSF results reconcile; 8 new results agree across the December sources; 28 additional single-source results are used only for sensitivity analysis.</p>'
    out+='<div class="scroll"><table><thead><tr><th>History scenario</th><th>Scored / total</th><th>Draw rate (all)</th><th>League Brier</th><th>Neutral DC Brier</th><th>85% selected</th></tr></thead><tbody>'
    for name,x in d['reports'].items():
        rr=x['rows'];m=x['metrics'];cells=(name,f'{len(m)}/{len(rr)}',f'{sum(r[-2]==r[-1] for r in rr)/len(rr):.1%}',f'{watchlist_score(m,1)["brier"]:.6f}',f'{watchlist_score(m,5)["brier"]:.6f}',watchlist_threshold(m,5,.85)[0])
        out+='<tr>'+''.join('<td>'+e(v)+'</td>' for v in cells)+'</tr>'
    out+='</tbody></table></div><p class="muted">Different sample sizes; retrospective research, not prospective validation. Holds: below.</p>'
    for pair,reason,a,b in d['holds']:
        out+='<p>'+e(' vs '.join(pair)+' — '+reason+' | '+a+' / '+b)+'</p>'
    out+='<h3>Matched pre-match research preview</h3><p class="muted">Only on the reviewed snapshot date and with fresh local fixtures and exact two-source kickoff agreements. The agreement-only history is incomplete; the extended model is a sensitivity estimate. Neither is validated for selection.</p>'
    if forecasts:
        out+='<div class="scroll"><table><thead><tr><th>Fixture</th><th>Kickoff UTC</th><th>League prior</th><th>Neutral DC (agreement)</th><th>Neutral DC (extended)</th></tr></thead><tbody>'
        for r in forecasts:
            out+='<tr>'+''.join('<td>'+e(v)+'</td>' for v in (r['label'],r['kickoff'].isoformat(),*(f'{r[k]:.1%}' for k in ('prior','strict','extended'))))+'</tr>'
        out+='</tbody></table></div>'
    else:out+='<p>No eligible fresh matched fixtures.</p>'
    for name,reason in held:out+='<p>'+e(name+' — '+reason)+'</p>'
    return out+'</section>'

def run_eth_current(root):
    data=eth_current_load(root);print('ETHIOPIA CURRENT-SOURCE AUDIT | 18 Dec 2026 reviewed snapshots | read only')
    print('39 earlier results agree; 8 new cross-source agreements; 28 single-source results; 2 result holds and 2 kickoff holds.')
    for key,x in data['reports'].items():
        rr=x['rows'];m=x['metrics'];print(key,'| season FT',len(rr),'| scored',len(m),'| draws',f'{sum(r[-2]==r[-1] for r in rr)/len(rr):.2%}','| goals',f'{sum(r[-2]+r[-1] for r in rr)/len(rr):.2f}')
        for label,i in (('league prior',1),('venue DC',3),('neutral DC',5)):
            a=watchlist_score(m,i);print(label,'| Brier',f'{a["brier"]:.6f}','| loss',f'{a["loss"]:.6f}','| 85% selected',watchlist_threshold(m,i,.85)[0])
    for pair,reason,a,b in data['holds']:print('HELD:',*pair,reason,a,'/',b)
    for pair,k in data['schedule']:print('SCHEDULE AGREEMENT:',*pair,k.isoformat())
    print('Provisional source aliases; no API-history merges. No provider requests, production updates, paper journal changes or booking.')
    return 0

def eth_current_self_test():
    # Full real-file parsing tested separately on the exact user snapshots.
    for f in (eth_current_soccer,eth_current_meda):
        try:f(b'<html>unexpected</html>')
        except ValueError:pass
        else:raise AssertionError('Changed source accepted')
    assert set(ETH_CURRENT_SOCCER.values())==set(ETH_CURRENT_MEDA.values()) and len(ETH_CURRENT_SOCCER)==len(ETH_CURRENT_MEDA)==18
    assert len(set(ETH_CURRENT_BOOK.values()))==len(ETH_CURRENT_BOOK)
    # Old snapshot must never display an actionable upcoming preview, even with no DB.
    assert not eth_current_fixture_review({},Path('nonexistent.db'),datetime(2026,12,19,tzinfo=UTC))[0]
    print('Ethiopia current-source tests passed: changed-source rejection, exact scoped mappings and snapshot-date gate.')
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    root=ROOT
    # Real snapshots are optional for offline self-test; when installed, validate
    # both real evidence sets and exercise the exact local event match gate.
    paths=[root/'data'/'league_research'/'ethiopia'/n for n,_ in ETH_CURRENT_FILES]
    rss=[root/'data'/'league_research'/'rsssf'/s[0] for s in DRAW_ETH_RSSSF.values()]
    if all(p.is_file() for p in paths+rss):
        data=eth_current_load(root)
        assert len(data['confirmed'])==8 and len(data['single'])==28 and len(data['holds'])==4
        assert len(data['reports']['agreement']['rows'])==47 and len(data['reports']['extended']['rows'])==75
        assert all(watchlist_threshold(x['metrics'],5,.85)[0]==0 for x in data['reports'].values())
        with TemporaryDirectory() as tmp:
            db=Path(tmp)/'fixture_test.db'
            now=datetime(2026,12,18,20,tzinfo=UTC)
            raw=json.dumps({'sport':{'id':'sr:sport:1','category':{'name':'Ethiopia','id':'sr:category:914','tournament':{'name':'Premier League','id':'sr:tournament:33656'}}}})
            k=dict(data['schedule'])[('Sidama Coffee','EEPCO')].isoformat()
            def fixture(eid,h,a,kick,updated=now.isoformat(),r=raw,status='not start'):
                return (eid,h,a,kick,r,updated,status)
            valid=fixture('ok','Sidama Bunna SC','Ethio Electric',k)
            with closing(sqlite3.connect(db)) as con:
                con.execute('CREATE TABLE fixtures(event_id TEXT, home_team TEXT, away_team TEXT, kickoff_utc TEXT, raw_json TEXT, updated_at TEXT, status TEXT)')
                con.executemany('INSERT INTO fixtures VALUES (?,?,?,?,?,?,?)',[
                    valid,
                    fixture('conflict','Ethiopia Nigd Bank','Hadiya Hossana FC','2026-12-21T12:30:00+00:00'),
                    fixture('stale','Hawassa Kenema SC','Saint George SC','2026-12-19T15:00:00+00:00',(now-timedelta(days=1)).isoformat()),
                    fixture('wrong','Adama City FC','Fasil Kenema SC','2026-12-20T15:00:00+00:00',r=raw.replace('sr:tournament:33656','other')),
                    fixture('alias','Unknown <club>','Ethio Electric',k),
                    fixture('past','Sidama Bunna SC','Ethio Electric','2026-12-18T12:00:00+00:00'),
                    fixture('live','Sidama Bunna SC','Ethio Electric',k,status='in progress')])
                con.commit()
            with patch.dict(os.environ,{'FIXTURE_SNAPSHOT_MAX_AGE_MINUTES':'30'}):
                before=db.read_bytes()
                items,holds=eth_current_fixture_review(data,db,now)
                assert len(items)==1 and items[0]['label']=='Sidama Bunna SC vs Ethio Electric'
                assert len(holds)==3 and {reason for _,reason in holds}=={'Wrong competition','Club identity not mapped','No exact dual-source kickoff agreement'}
                assert all(0<=items[0][n]<=1 for n in ('prior','strict','extended'))
                panel=eth_current_panel(root,db,now)
                assert 'Sidama Bunna SC vs Ethio Electric' in panel and 'Unknown &lt;club&gt;' in panel and '<form' not in panel
                assert db.read_bytes()==before
                with closing(sqlite3.connect(db)) as con:
                    con.execute('INSERT INTO fixtures VALUES (?,?,?,?,?,?,?)',('duplicate',*valid[1:]));con.commit()
                items,holds=eth_current_fixture_review(data,db,now)
                assert not items and sum(reason=='Duplicate canonical local fixture' for _,reason in holds)==2
        print('Ethiopia uploaded-evidence tests passed: source inventories, two result and two schedule holds, real matched preview, duplicate/stale/past/live/scope exclusion, escaped HTML and read-only DB.')



# Ethiopia automation: independent source archive + paper-only journal.
# Source coverage is 2026/27 only; refreshes never edit the original databases.
import threading
ETH_AUTO_URLS=('https://soccer.et/competition/cbe-ethiopian-premier-league-2026-27/',
               'https://medasports.com/en/fixtures/')
ETH_AUTO_VERSION='eth-neutral-paper-v1'
ETH_AUTO_INTERVAL=timedelta(hours=3)
ETH_AUTO_MAX_AGE=timedelta(hours=4)
ETH_AUTO_RETRY=timedelta(minutes=10)
ETH_AUTO_MATCH_MIN=timedelta(hours=2)
ETH_AUTO_LOCK=threading.Lock()
ETH_AUTO_NAMES=set(ETH_CURRENT_SOCCER.values())
ETH_AUTO_CATEGORIES=('0–0','1–1','2–2','3–3','4–4+','Non-draw')

def eth_auto_path(root):
    return root/'data'/'league_research'/'ethiopia_automation.db'

def eth_auto_base(root):
    base=draw_eth_load(root,ETH_CURRENT_DAY)
    folder=root/'data'/'league_research'/'ethiopia'
    seed=[f((folder/name).read_bytes()) for f,(name,_) in zip((eth_current_soccer,eth_current_meda),ETH_CURRENT_FILES)]
    eth_current_reconcile(base,*seed)
    return base,seed

def eth_auto_schema(con):
    con.execute('''CREATE TABLE IF NOT EXISTS eth_source(
       source INTEGER NOT NULL, sha TEXT NOT NULL, compressed BLOB NOT NULL,
       normalized TEXT NOT NULL, normalized_sha TEXT NOT NULL, PRIMARY KEY(source,sha))''')
    con.execute('''CREATE TABLE IF NOT EXISTS eth_cycles(
       id INTEGER PRIMARY KEY, captured TEXT NOT NULL UNIQUE, soccer_sha TEXT NOT NULL, meda_sha TEXT NOT NULL,
       digest TEXT NOT NULL)''')
    con.execute("CREATE TABLE IF NOT EXISTS eth_status(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.execute('''CREATE TABLE IF NOT EXISTS eth_paper(
       event_id TEXT PRIMARY KEY, pair_key TEXT NOT NULL UNIQUE, payload TEXT NOT NULL, digest TEXT NOT NULL)''')
    con.execute('''CREATE TABLE IF NOT EXISTS eth_grade(
       event_id TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)''')

def eth_auto_open(root,write=False):
    p=eth_auto_path(root)
    if not write:return v3.ro(p)
    p.parent.mkdir(parents=True,exist_ok=True)
    con=sqlite3.connect(p,timeout=15)
    try:
        with con:eth_auto_schema(con)
    except Exception:
        con.close();raise
    return con

def eth_auto_status(con):
    return dict(con.execute('SELECT key,value FROM eth_status'))

def eth_auto_set(con,key,value):
    con.execute('INSERT INTO eth_status VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,value))

def eth_auto_encode(rows):
    out=[]
    for pair,r in sorted(rows.items()):
        k=r['kickoff'];v=r['result']
        out.append([*pair,r.get('id'),k.isoformat() if k else None,
                    [v[0].isoformat(),v[1],v[2]] if v else None])
    return out

def eth_auto_decode(items,source):
    require(isinstance(items,list) and 1<=len(items)<=306,'Invalid source observation list')
    out={};seen=set()
    for x in items:
        require(isinstance(x,list) and len(x)==5,'Invalid observation');h,a,i,k,v=x
        pair=(h,a);require(h in ETH_AUTO_NAMES and a in ETH_AUTO_NAMES and h!=a and pair not in out,'Invalid/duplicate club identity')
        require((source==0 and isinstance(i,str) and i.isdigit() and i not in seen) or (source==1 and i is None),'Invalid source event ID')
        if i:seen.add(i)
        if k is not None:require(isinstance(k,str) and ts(k).isoformat()==k and date(2026,10,1)<=ts(k).date()<=date(2027,8,1),'Invalid source kickoff')
        if v is not None:
            require(isinstance(v,list) and len(v)==3 and all(type(n) is int and 0<=n<=30 for n in v[1:]),'Invalid source score')
            day=date.fromisoformat(v[0]);require(date(2026,10,1)<=day<=date(2027,8,1),'Invalid score date')
            if source==0:require(k is not None and ts(k).date()==day,'Soccer result kickoff mismatch')
            else:require(k is None,'Unexpected Meda final kickoff')
        out[pair]=dict(id=i,kickoff=ts(k) if k else None,result=(date.fromisoformat(v[0]),*v[1:]) if v else None)
    return out

def eth_auto_fetch():
    # Ordinary bounded HTTPS public-page GETs only; no credentials or bypasses.
    import requests
    raws=[]
    for url in ETH_AUTO_URLS:
        try:
            with requests.get(url,timeout=(12,25),stream=True,allow_redirects=False,
                    headers={'User-Agent':'FootballResearchLocal/1.0 (personal research; periodic results check)','Accept':'text/html'}) as response:
                require(response.status_code==200,'Source HTTP '+str(response.status_code)+' — '+urlsplit(url).netloc)
                require('text/html' in response.headers.get('Content-Type','').lower(),'Source did not return HTML')
                parts=[];n=0
                for chunk in response.iter_content(65536):
                    n+=len(chunk);require(n<=3_000_000,'Source response too large')
                    parts.append(chunk)
                raws.append(b''.join(parts))
        except requests.RequestException as exc:
            raise RuntimeError('Unable to retrieve '+urlsplit(url).netloc+' ('+type(exc).__name__+')') from None
    return raws

def eth_auto_parse(raws,captured):
    require(len(raws)==2 and all(isinstance(raw,bytes) and 0<len(raw)<=3_000_000 for raw in raws),'Invalid source payload')
    require(ETH_CURRENT_DAY<=captured.date()<=date(2027,7,31),'2026/27 source season expired; new season review required')
    parsed=[eth_current_soccer(raws[0],captured),eth_current_meda(raws[1],captured)]
    enc=[eth_auto_encode(x) for x in parsed]
    for i,x in enumerate(enc):eth_auto_decode(x,i)
    # Actual cross-source overlap required; a wrong or partial league cannot
    # become an active feed solely because its heading happens to match.
    overlap=sum(p in parsed[1] and r['result'] is not None and r['result']==parsed[1][p]['result'] for p,r in parsed[0].items())
    require(overlap>=2,'Insufficient completed cross-source overlap')
    return enc

def eth_auto_store(con,raws,enc,captured):
    import zlib
    shas=[]
    for source,(raw,items) in enumerate(zip(raws,enc)):
        digest=sha256(raw).hexdigest();body=intel_pack(items);normsha=intel_hash(items);shas.append(digest)
        con.execute('INSERT OR IGNORE INTO eth_source VALUES (?,?,?,?,?)',
                    (source,digest,zlib.compress(raw),body,normsha))
        got=con.execute('SELECT normalized_sha,normalized FROM eth_source WHERE source=? AND sha=?',(source,digest)).fetchone()
        require(got==(normsha,body),'Archived source normalization has changed')
    payload=[captured.isoformat(),*shas]
    last=con.execute('SELECT captured FROM eth_cycles ORDER BY id DESC LIMIT 1').fetchone()
    require(not last or ts(last[0])<captured,'Source capture is not chronological')
    con.execute('INSERT INTO eth_cycles(captured,soccer_sha,meda_sha,digest) VALUES (?,?,?,?)',(*payload,intel_hash(payload)))

def eth_auto_source(con,source,digest,check_raw=False,captured=None):
    row=con.execute('SELECT normalized,normalized_sha FROM eth_source WHERE source=? AND sha=?',(source,digest)).fetchone()
    require(row is not None,'Missing archived source evidence')
    items=json.loads(row[0]);require(intel_hash(items)==row[1],'Archived normalized evidence changed')
    if check_raw:
        import zlib
        blob=con.execute('SELECT compressed FROM eth_source WHERE source=? AND sha=?',(source,digest)).fetchone()[0]
        try:raw=zlib.decompress(blob)
        except zlib.error:raise ValueError('Archived raw source decompression failed') from None
        require(len(raw)<=3_000_000 and sha256(raw).hexdigest()==digest,'Archived raw source hash mismatch')
        if captured is not None:
            parser=(eth_current_soccer,eth_current_meda)[source]
            require(eth_auto_encode(parser(raw,captured))==items,'Archived normalized rows differ from the raw evidence')
    return eth_auto_decode(items,source)

def eth_auto_history(root,con,now,base_seed=None):
    base,seed=base_seed if base_seed is not None else eth_auto_base(root)
    from collections import defaultdict
    observations=[defaultdict(list),defaultdict(list)]
    def append(source,rows,proof):
        for pair,r in rows.items():
            value=(r,proof)
            old=observations[source][pair]
            # Retain first evidence of unchanged observation rather than
            # duplicate every refresh; a state reversal is a new observation.
            if not old or old[-1][0]!=r:old.append(value)
    for i,s in enumerate(seed):
        # Reviewed source snapshots have a known review DAY, not a fake time.
        append(i,s,dict(sha=ETH_CURRENT_FILES[i][1],captured=None))
    latest=None;latest_rows=None;cache={}
    if con is not None:
        for captured,sd,md,digest in con.execute('SELECT captured,soccer_sha,meda_sha,digest FROM eth_cycles ORDER BY id'):
            require(intel_hash([captured,sd,md])==digest,'Source cycle integrity mismatch')
            when=ts(captured);require(when<=now and (latest is None or latest['captured']<when),'Invalid source capture chronology')
            rr=[]
            for source,s in enumerate((sd,md)):
                if (source,s) not in cache:cache[source,s]=eth_auto_source(con,source,s)
                rr.append(cache[source,s]);append(source,rr[-1],dict(sha=s,captured=captured))
            latest=dict(captured=when,hashes=[sd,md]);latest_rows=rr
        if latest:
            for i,digest in enumerate(latest['hashes']):eth_auto_source(con,i,digest,True,latest['captured'])
    prior={(r[3].removeprefix('ethrsssf:'),r[4].removeprefix('ethrsssf:')):(r[0],r[-2],r[-1]) for r in base[2026]['rows']}
    all_pairs=set(prior)|set(observations[0])|set(observations[1]);confirmed={};single={};holds=[]
    def desc(v):return v[0].strftime('%d %b %Y')+' · '+str(v[1])+'–'+str(v[2]) if v else 'No final score'
    for pair in sorted(all_pairs):
        src=[observations[i].get(pair,[]) for i in (0,1)]
        results=[{o[0]['result'] for o in h if o[0]['result'] is not None} for h in src]
        # Any changed final score, date, or explicit reversal of final status
        # is quarantined; historical evidence is never overwritten.
        last=[h[-1][0]['result'] if h else None for h in src]
        all_known=results[0]|results[1]|({prior[pair]} if pair in prior else set())
        stable_id=len({o[0]['id'] for o in src[0]})<=1
        reversed_score=any(rs and l is None for rs,l in zip(results,last))
        if len(all_known)>1 or reversed_score or not stable_id:
            holds.append((pair,'Conflicting result, date, source ID or final status',' / '.join(desc(x) for x in sorted(all_known))));continue
        if pair in prior:
            confirmed[pair]=dict(result=prior[pair],proof=None);continue
        if last[0] is not None and last[0]==last[1]:
            confirmed[pair]=dict(result=last[0],proof=[src[0][-1][1],src[1][-1][1]],
                                 id=src[0][-1][0]['id'],kickoff=src[0][-1][0]['kickoff'])
        elif last[0] is not None and not src[1]:
            single[pair]=last[0]
        elif any(last):
            holds.append((pair,'Final score not corroborated',desc(last[0])+' / '+desc(last[1])))
    # Model never learns from results on the forecast calendar date.
    def row(pair,v):return (v[0],2026,363,'ethrsssf:'+pair[0],'ethrsssf:'+pair[1],v[1],v[2])
    strict=sorted(row(p,v['result']) for p,v in confirmed.items() if v['result'][0]<now.date())
    extended=sorted(strict+[row(p,v) for p,v in single.items() if v[0]<now.date()])
    schedule={}
    if latest_rows:
        a,b=latest_rows
        for pair,s in a.items():
            m=b.get(pair)
            if s['result'] or not m or m['result']:continue
            if s['kickoff'] and m['kickoff'] and s['kickoff']==m['kickoff'] and pair not in confirmed and pair not in single:
                if not any(p==pair for p,_,_ in holds):schedule[pair]=dict(kickoff=s['kickoff'],id=s['id'])
            elif s['kickoff'] and m['kickoff'] and s['kickoff']>now:
                holds.append((pair,'Kickoff disagreement',s['kickoff'].strftime('%d %b %H:%M UTC')+' / '+m['kickoff'].strftime('%d %b %H:%M UTC')))
    return dict(base=base,strict=strict,extended=extended,confirmed=confirmed,single=single,
                holds=holds,schedule=schedule,latest=latest)

def eth_auto_team(history,team):
    rs=list(history.records.get(team,()))
    if not rs:return dict(n=0,draw=None,gf=None,ga=None,cs=None)
    n=len(rs)
    return dict(n=n,draw=sum(h==a for h,a in rs)/n,gf=sum(h for h,a in rs)/n,
                ga=sum(a for h,a in rs)/n,cs=sum(a==0 for h,a in rs)/n)

def eth_auto_forecasts(state,db,now):
    from src.fixture_identity import fixture_identity
    from collections import Counter
    latest=state['latest']
    if not latest or not timedelta(0)<=now-latest['captured']<=ETH_AUTO_MAX_AGE:
        return [],[('Local fixtures','No recent successful source refresh')]
    age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'));require(1<=age<=1440,'Invalid fixture snapshot age')
    history={}
    for name in ('strict','extended'):
        rr=sorted(state['base'][2025]['rows']+state[name]);adv_validate(rr,now.date(),(2025,2026))
        model=NeutralDrawHistory()
        for day,y,lid,h,a,hg,ag in rr:model.add(h,a,hg,ag)
        history[name]=model
    with closing(v3.ro(db)) as con:
        rows=con.execute("""SELECT event_id,home_team,away_team,kickoff_utc,raw_json,updated_at FROM fixtures
        WHERE status='not start' AND julianday(kickoff_utc)>julianday(?)
        AND julianday(updated_at) BETWEEN julianday(?,?) AND julianday(?)""",(now.isoformat(),now.isoformat(),f'-{age} minutes',now.isoformat())).fetchall()
    held=[];out=[]
    hist_hash=intel_hash([[r[0].isoformat(),*r[1:]] for r in sorted(state['base'][2025]['rows']+state['strict'])])
    ext_hash=intel_hash([[r[0].isoformat(),*r[1:]] for r in sorted(state['base'][2025]['rows']+state['extended'])])
    for eid,h,a,k,raw,u in rows:
        scope=fixture_identity(raw)
        if scope[0]!='Ethiopia':continue
        label=h+' vs '+a
        if scope!=ETH_CURRENT_SCOPE:held.append((label,'Competition outside reviewed scope'));continue
        kick=ts(k);updated=ts(u)
        if not now<kick or not now-timedelta(minutes=age)<=updated<=now:continue
        pair=tuple(ETH_CURRENT_BOOK.get(n) for n in (h,a))
        if None in pair:held.append((label,'Unreviewed club label'));continue
        s=state['schedule'].get(pair)
        if not s or kick!=s['kickoff']:held.append((label,'No exact current kickoff agreement'));continue
        clubs=tuple('ethrsssf:'+p for p in pair)
        pp=history['strict'].predict(*clubs);qq=history['extended'].predict(*clubs)
        if pp is None or qq is None:held.append((label,'Insufficient earlier club history'));continue
        require(isinstance(eid,str) and bool(eid),'Invalid local event ID')
        strict=watchlist_dc(pp);extended=watchlist_dc(qq)
        record=dict(version=ETH_AUTO_VERSION,event_id=eid,home=h,away=a,pair=list(pair),
                  soccer_id=s['id'],kickoff=kick.isoformat(),snapshot=updated.isoformat(),
                  observed=now.isoformat(),source_capture=latest['captured'].isoformat(),source_hashes=latest['hashes'],
                  history_sha=hist_hash,extended_history_sha=ext_hash,fixture_sha=sha256(raw.encode()).hexdigest(),
                  prior=pp['league'],strict=strict,extended=extended,
                  scoreline=intel_scoreline_split(pp['lh'],pp['la'],strict),
                  scoreline_extended=intel_scoreline_split(qq['lh'],qq['la'],extended),
                  team=[eth_auto_team(history['strict'],t) for t in clubs])
        eth_auto_validate_paper(record);out.append(record)
    pairs=Counter(tuple(r['pair']) for r in out);ids=Counter(r['event_id'] for r in out)
    clean=[]
    for r in out:
        if pairs[tuple(r['pair'])]>1 or ids[r['event_id']]>1:held.append((r['home']+' vs '+r['away'],'Duplicate local match identity'))
        else:clean.append(r)
    return sorted(clean,key=lambda r:r['kickoff']),held

def eth_auto_validate_paper(r):
    require(r['version']==ETH_AUTO_VERSION and isinstance(r['event_id'],str) and bool(r['event_id'])
        and len(r['pair'])==2 and tuple(ETH_CURRENT_BOOK.get(t) for t in (r['home'],r['away']))==tuple(r['pair'])
        and r['pair'][0]!=r['pair'][1] and r['soccer_id'].isdigit(),'Invalid Ethiopia paper identity')
    when=ts(r['observed']);require(ts(r['snapshot'])<=when<ts(r['kickoff']) and timedelta(0)<=when-ts(r['source_capture'])<=ETH_AUTO_MAX_AGE,'Invalid paper chronology')
    require(all(type(r[k]) in (int,float) and isfinite(r[k]) and 0<r[k]<1 for k in ('prior','strict','extended')),'Invalid paper probabilities')
    require(len(r['source_hashes'])==2 and all(re.fullmatch('[0-9a-f]{64}',x) for x in r['source_hashes']+[r['history_sha'],r['extended_history_sha'],r['fixture_sha']]),'Invalid paper evidence hashes')
    intel_scoreline_validate(r['scoreline'],r['strict']);intel_scoreline_validate(r['scoreline_extended'],r['extended'])
    require(len(r['team'])==2 and all(10<=t['n']<=20 and 0<=t['draw']<=1 and 0<=t['cs']<=1 and 0<=t['gf']<=30 and 0<=t['ga']<=30 for t in r['team']),'Invalid team history')

def eth_auto_paper(con,now):
    if con is None:return {}
    out={};pairs=set()
    for eid,pair,body,digest in con.execute('SELECT event_id,pair_key,payload,digest FROM eth_paper'):
        r=json.loads(body);require(intel_hash(r)==digest and eid==r['event_id'] and pair==intel_pack(r['pair']) and pair not in pairs,'Paper journal integrity mismatch')
        eth_auto_validate_paper(r);require(ts(r['observed'])<=now,'Future paper observation')
        out[eid]=r;pairs.add(pair)
    return out

def eth_auto_grade_candidate(state,r,now):
    if now<ts(r['kickoff'])+ETH_AUTO_MATCH_MIN:return None
    v=state['confirmed'].get(tuple(r['pair']))
    if not v or not v.get('proof') or v.get('id')!=r['soccer_id'] or v.get('kickoff')!=ts(r['kickoff']):return None
    d,h,a=v['result']
    require(d==ts(r['kickoff']).date(),'Ethiopia grade day mismatch')
    proofs=v['proof']
    if not all(p['captured'] and ts(r['kickoff'])+ETH_AUTO_MATCH_MIN<=ts(p['captured'])<=now for p in proofs):return None
    return dict(event_id=r['event_id'],paper_sha=intel_hash(r),home_goals=h,away_goals=a,proof=proofs,date=d.isoformat())

def eth_auto_grades(con,paper,now):
    if con is None:return {}
    out={}
    for eid,body,digest in con.execute('SELECT event_id,payload,digest FROM eth_grade'):
        g=json.loads(body);require(intel_hash(g)==digest and eid==g['event_id'] and eid in paper and g['paper_sha']==intel_hash(paper[eid]),'Grade journal integrity mismatch')
        require(ts(paper[eid]['kickoff'])+ETH_AUTO_MATCH_MIN<=ts(g['graded'])<=now and all(type(g[k]) is int and 0<=g[k]<=30 for k in ('home_goals','away_goals')),'Invalid grade')
        require(len(g['proof'])==2 and all(p['captured'] and ts(paper[eid]['kickoff'])+ETH_AUTO_MATCH_MIN<=ts(p['captured'])<=ts(g['graded']) and re.fullmatch('[0-9a-f]{64}',p['sha']) for p in g['proof']),'Invalid grade evidence')
        out[eid]=g
    return out

def eth_auto_journal(con,state,db,now):
    try:forecasts,held=eth_auto_forecasts(state,db,now)
    except (sqlite3.Error,OSError):forecasts=[] # source-only grades need no bookmaker query
    paper=eth_auto_paper(con,now);grades=eth_auto_grades(con,paper,now)
    pairs={tuple(r['pair']) for r in paper.values()}
    recorded=graded=0
    for r in forecasts:
        if r['event_id'] in paper or tuple(r['pair']) in pairs:continue
        con.execute('INSERT INTO eth_paper VALUES (?,?,?,?)',(r['event_id'],intel_pack(r['pair']),intel_pack(r),intel_hash(r)))
        paper[r['event_id']]=r;pairs.add(tuple(r['pair']));recorded+=1
    for eid,r in paper.items():
        if eid in grades:continue
        g=eth_auto_grade_candidate(state,r,now)
        if not g:continue
        # Both precise raw snapshots must still exist and match their hashes.
        for i,p in enumerate(g['proof']):eth_auto_source(con,i,p['sha'],True,ts(p['captured']))
        g['graded']=now.isoformat()
        con.execute('INSERT INTO eth_grade VALUES (?,?,?)',(eid,intel_pack(g),intel_hash(g)));graded+=1
    return recorded,graded

def eth_auto_cycle(root,db,force=False,fetch=None,clock=None):
    clock=utc if clock is None else clock;fetch=eth_auto_fetch if fetch is None else fetch
    require(ETH_AUTO_LOCK.acquire(blocking=False),'Ethiopia update already running')
    try:
        base_seed=eth_auto_base(root)
        now=clock()
        with closing(eth_auto_open(root,True)) as con:
            status=eth_auto_status(con)
            attempt=ts(status['attempt']) if status.get('attempt') else None
            success=ts(status['success']) if status.get('success') else None
            due=(not success or now-success>=ETH_AUTO_INTERVAL or force or bool(status.get('error')))
            due=due and (not attempt or now-attempt>=ETH_AUTO_RETRY)
            updated=False
            if due:
                with con:eth_auto_set(con,'attempt',now.isoformat())
                try:
                    raw=fetch();captured=clock();require(captured>=now,'Clock moved backwards')
                    enc=eth_auto_parse(raw,captured)
                    # Require all 39 original rows in the retained archive;
                    # the seed carries prior evidence even if the new feed rolls.
                    with con:
                        eth_auto_store(con,raw,enc,captured)
                        eth_auto_history(root,con,captured,base_seed)
                        eth_auto_set(con,'success',captured.isoformat());eth_auto_set(con,'error','')
                    updated=True
                except (OSError,RuntimeError,ValueError,sqlite3.Error,TypeError,KeyError) as exc:
                    with con:eth_auto_set(con,'error',str(exc)[:600])
                    return dict(updated=False,recorded=0,graded=0,error=str(exc)[:600])
            now=clock();status=eth_auto_status(con)
            # No new paper predictions or grades from a failed refresh.
            if status.get('error'):return dict(updated=False,recorded=0,graded=0,error=status['error'])
            con.execute('BEGIN IMMEDIATE')
            try:
                state=eth_auto_history(root,con,now,base_seed)
                if state['latest'] and now-state['latest']['captured']<=ETH_AUTO_MAX_AGE:
                    recorded,graded=eth_auto_journal(con,state,db,now)
                else:recorded=graded=0
                con.commit()
            except Exception:
                con.rollback();raise
            return dict(updated=updated,recorded=recorded,graded=graded,error='')
    finally:ETH_AUTO_LOCK.release()

def eth_auto_worker(root,db,stop):
    # Runs only while the user has the local --serve process open.
    # Web-page refresh every three hours; paper-only processing every five minutes.
    while not stop.is_set():
        try:
            r=eth_auto_cycle(root,db)
            if r['updated'] or r['recorded'] or r['graded'] or r['error']:
                print('Ethiopia automation:',r,flush=True)
        except Exception as exc:print('Ethiopia automation paused:',type(exc).__name__,str(exc)[:240],flush=True)
        stop.wait(300)

def eth_auto_perf(state,paper,grades,now):
    active=[];review=[]
    for eid,g in grades.items():
        r=paper[eid];candidate=eth_auto_grade_candidate(state,r,now)
        if not candidate or any(candidate[k]!=g[k] for k in ('home_goals','away_goals','date')):
            review.append(eid);continue
        active.append((r,g))
    n=len(active)
    metrics={}
    if n:
        binary=[(int(g['home_goals']==g['away_goals']),r['prior'],r['strict'],r['extended']) for r,g in active]
        for i,name in enumerate(('prior','strict','extended'),1):metrics[name]=watchlist_score(binary,i)
        for name,key in (('scoreline','scoreline'),('scoreline_extended','scoreline_extended')):
            metrics[name]=intel_scoreline_metrics([(intel_scoreline_category(g['home_goals'],g['away_goals']),r[key]['probs']) for r,g in active])
    return dict(n=n,draws=sum(g['home_goals']==g['away_goals'] for r,g in active),review=review,metrics=metrics)

def eth_auto_panel(c,now,message=''):
    e=v3.e
    out='<section class="panel"><h2>Ethiopia · Draw &amp; scoreline intelligence</h2>'
    out+='<p class="muted">'+('Automatic cycle disabled by environment setting. Use Refresh below. ' if os.environ.get('ETHIOPIA_AUTO_REFRESH','1')=='0' else '')+'Automatic source refresh every three hours while this server is running. First paper observations are separate and immutable. No booking or stake placement. 2026/27 only; 85% target remains unvalidated.</p>'
    out+='<form method="post" action="/draw-intelligence-ethiopia-cycle"><input type="hidden" name="token" value="'+e(c.token)+'"><button type="submit">Refresh Ethiopian sources &amp; paper results</button></form>'
    if message:out+='<p>'+e(message)+'</p>'
    try:
        with closing(eth_auto_open(c.root,False)) if eth_auto_path(c.root).is_file() else nullcontext() as con:
            if con is not None:con.execute('BEGIN')
            state=eth_auto_history(c.root,con,now)
            status=eth_auto_status(con) if con is not None else {}
            paper=eth_auto_paper(con,now);grades=eth_auto_grades(con,paper,now)
            if status.get('error'):forecast=[];held=[('Source refresh',status['error'])]
            else:
                try:forecast,held=eth_auto_forecasts(state,c.db,now)
                except (sqlite3.Error,OSError) as exc:forecast=[];held=[('Local fixture database','Preview unavailable: '+str(exc))]
    except (ValueError,RuntimeError,sqlite3.Error,OSError,TypeError,KeyError) as exc:
        return out+'<p>Research paused: '+e(str(exc))+'</p></section>'
    fmt=lambda v:'N/A' if v is None else f'{v:.1%}'
    def table(headers,rows):
        return '<div class="scroll"><table><thead><tr>'+''.join('<th>'+e(x)+'</th>' for x in headers)+'</tr></thead><tbody>'+''.join('<tr>'+''.join('<td>'+e(x)+'</td>' for x in row)+'</tr>' for row in rows)+'</tbody></table></div>'
    def localtime(x):return ts(x).strftime('%d %b %Y, %H:%M UTC')
    latest=state['latest'];perf=eth_auto_perf(state,paper,grades,now)
    out+=pro_tiles([('Corroborated season results',len(state['strict'])),('Extended provisional results',len(state['extended'])),('Fresh modelled fixtures',len(forecast)),('Paper observations',len(paper))])
    out+='<p>Last successful source retrieval: '+e(localtime(latest['captured'].isoformat()) if latest else 'Waiting for first automatic update')+'</p>'
    if status.get('error'):out+='<p>Refresh paused: '+e(status['error'])+'. The archive is retained; new automatic observations are withheld.</p>'
    out+='<h3>Chronological retrospective comparison</h3><p class="muted">Source agreement is not official attestation. Same-day results excluded; the single-source extension is sensitivity research only. Different samples, not a fresh holdout.</p>'
    rr=[]
    for key in ('strict','extended'):
        rows=state[key]
        if not rows:continue
        m=draw_eth_compare({2025:state['base'][2025],2026:{'rows':rows}},now.date()).get(2026,[])
        def metric(i):return f'{watchlist_score(m,i)["brier"]:.6f}' if m else 'N/A'
        rr.append((key,f'{len(m)}/{len(rows)}',fmt(sum(r[-2]==r[-1] for r in rows)/len(rows)),metric(1),metric(5),watchlist_threshold(m,5,.85)[0] if m else 0))
    out+=table(('History scenario','Scored / total','Draw rate','League Brier ↓','Neutral DC Brier ↓','85% selected'),rr)
    out+='<h3>Upcoming draw probabilities</h3><p class="muted">Exact two-source schedule and fresh local fixture required. All estimates are experimental. Paper recording occurs automatically when eligible. The preview can change; the recorded first probabilities below never change.</p>'
    if forecast:
        out+=table(('Fixture','Kickoff','League prior','Neutral DC','Extended DC','Paper status'),
          [(r['home']+' vs '+r['away'],localtime(r['kickoff']),fmt(r['prior']),fmt(r['strict']),fmt(r['extended']),
            'First observation recorded' if r['event_id'] in paper else 'Awaiting next automatic cycle') for r in forecast])
        out+='<h3>Exact draw scorelines</h3><p class="muted">Unconditional probabilities; draw categories sum to the agreement-history neutral DC estimate. Goal means are historical rates, not shot-based xG.</p>'
        out+=table(('Fixture','Goal means H / A',*ETH_AUTO_CATEGORIES[:-1],'Total draw'),
            [(r['home']+' vs '+r['away'],f'{r["scoreline"]["home_mean"]:.2f} / {r["scoreline"]["away_mean"]:.2f}',
              *(f'{p:.2%}' for p in r['scoreline']['probs'][:5]),f'{r["strict"]:.2%}') for r in forecast])
        out+='<h3>Team intelligence</h3><p class="muted">Last 20 eligible corroborated results (or available sample), pooled venues.</p>'
        seen={}
        for r in forecast:
            for name,t in zip((r['home'],r['away']),r['team']):seen[name]=t
        out+=table(('Club','Matches','Draw rate','Goals scored / match','Goals conceded / match','Clean sheets'),
            [(name,t['n'],fmt(t['draw']),f'{t["gf"]:.2f}',f'{t["ga"]:.2f}',fmt(t['cs'])) for name,t in sorted(seen.items())])
    else:out+='<p>No eligible fresh fixtures. Collect fixtures and odds through Control centre and wait for the next paper cycle.</p>'
    out+='<h3>Evidence review</h3>'
    if state['holds'] or held:
        out+=table(('Fixture','Reason','Evidence'),[(' vs '.join(p),reason,details) for p,reason,details in state['holds']]+[(x,y,'') for x,y in held])
    else:out+='<p>No evidence conflicts in the reviewed scope.</p>'
    out+='<h3>Ethiopian prospective paper journal</h3>'
    out+=pro_tiles([('Pending / awaiting result',len(paper)-len(grades)),('Corroborated grades',perf['n']),('Grade conflicts held',len(perf['review'])),('Observed draw rate',fmt(perf['draws']/perf['n'] if perf['n'] else None))])
    if perf['n']:
        m=perf['metrics']
        out+=table(('Model','Graded matches','Brier ↓','Log loss ↓'),
          [(name,perf['n'],f'{m[k]["brier"]:.6f}',f'{m[k]["loss"]:.6f}') for name,k in (('League prior','prior'),('Neutral DC','strict'),('Extended DC','extended'),('Exact-score categories (neutral)','scoreline'),('Exact-score categories (extended)','scoreline_extended'))])
    else:out+='<p>Performance is N/A until two sources corroborate finished matches. No retrospective paper backfill.</p>'
    if paper:
        out+=table(('Fixture','Kickoff','First recorded','Neutral DC','Extended DC','Recorded 0–0 / 1–1 / 2–2 / 3–3 / 4–4+','Result / status'),
          [(r['home']+' vs '+r['away'],localtime(r['kickoff']),localtime(r['observed']),fmt(r['strict']),fmt(r['extended']),' / '.join(f'{p:.2%}' for p in r['scoreline']['probs'][:5]),
            'Held for review' if eid in perf['review'] else f'{grades[eid]["home_goals"]}–{grades[eid]["away_goals"]} (source agreement)' if eid in grades else 'Scheduled' if ts(r['kickoff'])>now else 'Awaiting two-source final score')
           for eid,r in sorted(paper.items(),key=lambda x:x[1]['kickoff'],reverse=True)[:100]])
    return out+'</section>'

def eth_auto_page(c,message=''):
    return '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Ethiopian Draw Intelligence</title><style>'+v3.CSS+'</style></head><body><aside></aside><main class="main"><header><div><h1>Ethiopian Draw Intelligence</h1><p>Independent paper research</p></div><a class="btn secondary" href="/draw-intelligence">Back to Draw Intelligence</a></header>'+eth_auto_panel(c,utc(),message)+'</main></body></html>'


def eth_auto_self_test():
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    from http.client import HTTPConnection
    from urllib.parse import urlencode
    # No real network calls; real-format archived sources used where available.
    assert ETH_AUTO_INTERVAL==timedelta(hours=3) and ETH_AUTO_MAX_AGE>ETH_AUTO_INTERVAL
    paths=[ROOT/'data'/'league_research'/'ethiopia'/n for n,_ in ETH_CURRENT_FILES]
    rss=[ROOT/'data'/'league_research'/'rsssf'/s[0] for s in DRAW_ETH_RSSSF.values()]
    if not all(p.is_file() for p in paths+rss):
        print('Ethiopia automatic tests: real-source optional integration skipped (install the four reviewed HTML archives).')
        return
    raws=[p.read_bytes() for p in paths]
    now=datetime(2026,12,18,20,tzinfo=UTC)
    parsed=eth_auto_parse(raws,now)
    assert len(parsed[0])==108 and len(parsed[1])==20
    for bad in ((b'<html>blocked</html>',raws[1]),(raws[0],b'<html>wrong competition</html>')):
        try:eth_auto_parse(bad,now)
        except ValueError:pass
        else:raise AssertionError('Invalid refresh accepted')
    # Change just the one specific future fixture into a dual-source final.
    def completed(home_score,away_score):
        s=raws[0].decode();m=raws[1].decode()
        pat=r'<div class="anwp-fl-game competition__match [^"]*game-status-0"[^>]*data-anwp-match="104028"[^>]*>.*?<a class="anwp-link-cover anwp-link-without-effects"[^>]*></a>'
        def soc(x):
            a=x.group().replace('game-status-0','game-status-1').replace('number-status-0','number-status-1')
            for role,score in (('home',home_score),('away',away_score)):
                a,n=re.subn(r'(<div class="match-list-item__scores-'+role+r' [^"]*">)\s*-\s*(</div>)',rf'\g<1>{score}\g<2>',a);assert n==1
            return a
        s,n=re.subn(pat,soc,s,count=1,flags=re.S);assert n==1
        mp=r'<a class="mcard" data-kickoff="2026-12-19T15:00:00\+03:00"[^>]*sidama-coffee-vs-ethio-electric-2026-12-19/".*?</a>'
        def med(x):
            a=re.sub(r' data-kickoff="[^"]+"','',x.group(),count=1)
            a=a.replace('<span class="sc"></span>',f'<span class="sc">{home_score}</span>',1).replace('<span class="sc"></span>',f'<span class="sc">{away_score}</span>',1).replace('<div class="foot">15:00 EAT</div>','<div class="foot">FT</div>')
            return a
        m,n=re.subn(mp,med,m,count=1,flags=re.S);assert n==1
        return [s.encode(),m.encode()]
    result=completed(1,1)
    try:eth_auto_parse(result,now)
    except ValueError:pass
    else:raise AssertionError('Premature final accepted')
    after=datetime(2026,12,19,17,tzinfo=UTC)
    eth_auto_parse(result,after)
    with TemporaryDirectory() as tmp:
        root=Path(tmp);c=v3.Centre(root);db=c.db
        for source in paths+rss:
            p=root/'data'/'league_research'/source.parent.name/source.name
            p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(source.read_bytes())
        raw=json.dumps({'sport':{'id':'sr:sport:1','category':{'name':'Ethiopia','id':'sr:category:914','tournament':{'name':'Premier League','id':'sr:tournament:33656'}}}})
        k='2026-12-19T12:00:00+00:00';updated=now.isoformat()
        with closing(sqlite3.connect(db)) as con:
            con.execute('CREATE TABLE fixtures(event_id TEXT,home_team TEXT,away_team TEXT,kickoff_utc TEXT,raw_json TEXT,updated_at TEXT,status TEXT)')
            con.execute('INSERT INTO fixtures VALUES (?,?,?,?,?,?,?)',('event-1','Sidama Bunna SC','Ethio Electric',k,raw,updated,'not start'));con.commit()
        before=db.read_bytes()
        # GET must not create state or fetch external sources.
        with patch(__name__+'.eth_auto_fetch',side_effect=AssertionError('GET attempted provider call')):
            page=eth_auto_page(c)
            assert 'Ethiopian Draw Intelligence' in page and not eth_auto_path(root).exists()
        # Mock retrieval; new first observation and no repeat.
        r=eth_auto_cycle(root,db,True,lambda:raws,lambda:now)
        assert r==dict(updated=True,recorded=1,graded=0,error=''),r
        r=eth_auto_cycle(root,db,True,lambda:(_ for _ in ()).throw(AssertionError('Refresh cooldown bypassed')),lambda:now+timedelta(minutes=1))
        assert not r['updated'] and not r['recorded']
        with closing(eth_auto_open(root)) as con:
            state=eth_auto_history(root,con,now+timedelta(minutes=1));paper=eth_auto_paper(con,now+timedelta(minutes=1))
            assert len(paper)==1 and len(state['strict'])==47 and len(state['extended'])==75,(state['strict'],state['extended'])
            original=intel_hash(paper['event-1'])
            p=paper['event-1'];assert abs(sum(p['scoreline']['probs'][:5])-p['strict'])<1e-12
            assert not eth_auto_grades(con,paper,now+timedelta(minutes=1))
            assert not eth_auto_grade_candidate(state,p,now+timedelta(minutes=1))
        html=eth_auto_panel(c,now+timedelta(minutes=1))
        assert all(x in html for x in ('0–0','1–1','2–2','3–3','Team intelligence','First observation recorded')) and 'datetime.date(' not in html
        # Valid final is paired by original event and exact date/kickoff,
        # and paper grade becomes immutable. Current-day scores cannot train.
        r=eth_auto_cycle(root,db,True,lambda:result,lambda:after)
        assert r['updated'] and r['graded']==1 and not r['recorded'],r
        with closing(eth_auto_open(root)) as con:
            state=eth_auto_history(root,con,after);paper=eth_auto_paper(con,after);grades=eth_auto_grades(con,paper,after)
            assert intel_hash(paper['event-1'])==original and grades['event-1']['home_goals']==grades['event-1']['away_goals']==1
            assert len(state['strict'])==47 and eth_auto_perf(state,paper,grades,after)['n']==1
            grade_hash=intel_hash(grades['event-1'])
        # A later changed official-looking score is a conflict, not a replacement grade.
        corrected=completed(2,1)
        later=after+timedelta(hours=4)
        r=eth_auto_cycle(root,db,True,lambda:corrected,lambda:later)
        assert r['updated'] and not r['graded'],r
        with closing(eth_auto_open(root)) as con:
            state=eth_auto_history(root,con,later);paper=eth_auto_paper(con,later);grades=eth_auto_grades(con,paper,later)
            assert intel_hash(grades['event-1'])==grade_hash and eth_auto_perf(state,paper,grades,later)['review']==['event-1']
            n=con.execute('SELECT count(*) FROM eth_cycles').fetchone()[0]
        # Bad response must roll back the source update and preserve archive.
        r=eth_auto_cycle(root,db,True,lambda:[b'bad',raws[1]],lambda:later+timedelta(hours=4))
        assert r['error'] and not r['updated']
        with closing(eth_auto_open(root)) as con:
            assert con.execute('SELECT count(*) FROM eth_cycles').fetchone()[0]==n
            assert intel_hash(eth_auto_paper(con,later+timedelta(hours=4))['event-1'])==original
            assert intel_hash(eth_auto_grades(con,paper,later+timedelta(hours=4))['event-1'])==grade_hash
        assert db.read_bytes()==before
        # Actual HTTP GET/POST token and Origin gates with mock cycle.
        server=ThreadingHTTPServer(('127.0.0.1',0),BaseHTTPRequestHandler);server.RequestHandlerClass=handler(c,server.server_port)
        t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
        def req(method,path,fields=None,origin=None):
            headers={}
            if fields is not None:headers['Content-Type']='application/x-www-form-urlencoded'
            if origin:headers['Origin']=origin
            with closing(HTTPConnection('127.0.0.1',server.server_port,timeout=10)) as h:
                h.request(method,path,body=urlencode(fields) if fields is not None else None,headers=headers)
                q=h.getresponse();return q.status,q.read().decode()
        try:
            with patch(__name__+'.utc',return_value=later+timedelta(hours=4)),patch(__name__+'.eth_auto_cycle',return_value=dict(updated=True,recorded=0,graded=0,error='')) as cyc:
                assert req('GET','/draw-intelligence-ethiopia')[0]==200 and not cyc.called
                path='/draw-intelligence-ethiopia-cycle'
                assert req('POST',path,{'token':c.token},'http://evil.example')[0]==403
                assert req('POST',path,{'token':'bad'})[0]==409 and not cyc.called
                assert req('POST',path,{'token':c.token})[0]==200 and cyc.call_count==1
        finally:server.shutdown();server.server_close();t.join()
        assert db.read_bytes()==before
    print('Ethiopia automation tests passed: public-source schema validation, source hashes and rollback, cooldown, first paper observations, exact-score reconciliation, same-day cutoff, automatic two-source final grading, changed-result quarantine, read-only production and actual HTTP token/origin gates.')


# Daily decimal odds around 2.00: original Hybrid V2 estimates, paper only.
DAILY_TWO_VERSION='daily-two-hybrid-v2-2'
DAILY_TWO_LEGACY_VERSION='daily-two-hybrid-v2-1'
DAILY_TWO_TZ=timezone(timedelta(hours=1))
DAILY_TWO_MIN=2.00
DAILY_TWO_MAX=2.15
DAILY_TWO_FLOOR=.70
DAILY_TWO_MAX_LEGS=3

def daily_two_day(now):return now.astimezone(DAILY_TWO_TZ).date()

def daily_two_target(now,day='today'):
    today=daily_two_day(now)
    if day in ('today','tomorrow'):return today+timedelta(days=int(day=='tomorrow'))
    require(isinstance(day,str),'Invalid target day')
    target=date.fromisoformat(day)
    require(target.isoformat()==day and target in (today,today+timedelta(days=1)),'Choose today or tomorrow in Nigeria')
    return target

def daily_two_mode(now,target):
    return 'tomorrow' if target==daily_two_day(now)+timedelta(days=1) else 'today'

def daily_two_path(root):return root/'data'/'league_research'/'daily_two_odds_paper.db'

def daily_two_schema(con):
    con.execute('CREATE TABLE IF NOT EXISTS daily_slips(day TEXT PRIMARY KEY,payload TEXT NOT NULL,digest TEXT NOT NULL)')
    con.execute('CREATE TABLE IF NOT EXISTS daily_grades(day TEXT NOT NULL,event_id TEXT NOT NULL,payload TEXT NOT NULL,digest TEXT NOT NULL,PRIMARY KEY(day,event_id))')

def daily_two_open(root,write=False):
    path=daily_two_path(root)
    if not write:return v3.ro(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(path,timeout=20)
    try:
        with db:daily_two_schema(db)
    except Exception:db.close();raise
    return db

def daily_two_pool(db,d,now,day='today'):
    from src.fixture_identity import fixture_identity
    age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'))
    require(1<=age<=1440,'Invalid snapshot age')
    lo=max(DAILY_TWO_FLOOR,float(d.core.MIN_PROB));hi=float(d.core.MAX_PROB)
    over=max(DAILY_TWO_FLOOR,float(d.config.MIN_SELECTION_PROBABILITY))
    limit=min(DAILY_TWO_MAX_LEGS,int(d.config.MAX_ACCA_LEGS))
    require(0<lo<=hi<=1 and 0<over<=1 and limit>=1,'Invalid original selection configuration')
    target=daily_two_target(now,day);pool=[];modelled=set();rejected=0;seen=set();coverage={}
    with closing(v3.ro(db)) as con:
        con.execute('BEGIN')
        for r in d.model._analyse_at(con,now,age):
            p=r.get('probabilities')
            eid=r['event_id']
            require(isinstance(eid,str) and eid and eid not in seen,'Invalid or duplicate modelled event')
            seen.add(eid)
            f=con.execute('SELECT competition,home_team,away_team,kickoff_utc,raw_json,updated_at,status FROM fixtures WHERE event_id=?',(eid,)).fetchone()
            if not f:continue
            comp,h,a,k,raw,u,st=f;k=ts(k);updated=ts(u)
            if st!='not start' or k<=now or daily_two_day(k)!=target or not now-timedelta(minutes=age)<=updated<=now:continue
            key=d.identity(raw);scope=fixture_identity(raw)
            # Report every fresh fixture from the original model's unfiltered
            # all-competition scan, including unsupported or missing histories.
            group=(scope[0] or 'Unknown country',scope[2] or comp or 'Unknown competition')
            totals=coverage.setdefault(group,dict(fresh=0,modelled=0,candidates=0))
            totals['fresh']+=1
            if r.get('status')!='modelled' or not p or not key or not all(scope):continue
            # Exact stored fixture and active provider-market identity, no live
            # network or booking. Unknown or changed payloads remain excluded.
            try:
                event=json.loads(raw);x=d.normalize.normalize(event)
                require(x['event_id']==eid and x['home']==h and x['away']==a and x['competition']==comp
                        and ts(x['kickoff'])==k and x['is_prematch'] and x['status']=='not start','Fixture fingerprint mismatch')
                teams=[d.model.canonical_history_team(key,d.model.resolve_team(t)) for t in (h,a)]
                require(all(isinstance(t,str) and t.strip() for t in teams) and teams[0]!=teams[1],'Invalid canonical teams')
            except (ValueError,TypeError,KeyError,AttributeError,OverflowError):rejected+=1;continue
            modelled.add(eid);totals['modelled']+=1
            for kind in ('over15','home_win','away_win'):
                prob=p.get(kind)
                if type(prob) not in (int,float) or not isfinite(prob) or not 0<prob<1:continue
                if (kind=='over15' and prob<over) or (kind!='over15' and not lo<=prob<=hi):continue
                try:
                    prices=market_prices(con,eid,kind,now,age)
                    if prices is None or prices!=raw_prices(event,kind):continue
                except (ValueError,TypeError,KeyError,OverflowError):continue
                selection=LABELS[kind][1];odds=prices[selection]
                if odds>DAILY_TWO_MAX+1e-9 or prob<1/odds:continue
                # Only a screening heuristic, not validated betting value.
                # Distinct scopes and canonical teams limit obvious correlation.
                pool.append(dict(event_id=eid,home=h,away=a,competition=comp,competition_key=key,
                    scope=list(scope),teams=[t.casefold() for t in teams],kickoff=k.isoformat(),
                    updated=updated.isoformat(),market=kind,selection=selection,probability=float(prob),
                    odds=odds,prices=prices,market_prior=(1/odds)/sum(1/v for v in prices.values()),
                    raw_sha=sha256(raw.encode()).hexdigest()))
                totals['candidates']+=1
    return dict(pool=pool,modelled=len(modelled),rejected=rejected,coverage=coverage,limit=limit,
                thresholds=dict(over=over,win_low=lo,win_high=hi))

def daily_two_compatible(rows):
    return (len({r['event_id'] for r in rows})==len(rows) and
            len({tuple(r['scope']) for r in rows})==len(rows) and
            len({t for r in rows for t in r['teams']})==2*len(rows))

def daily_two_choose(pool,limit=3):
    # All eligible candidates participate; no global top-120 cutoff.
    # Exact branch-and-bound search of at most three selections.
    # Prune only infeasible odds, shared identities, or probability upper
    # bounds strictly below the best complete selection (preserve tie rules).
    ordered=sorted(pool,key=lambda r:(-r['probability'],r['event_id'],r['market']))
    size=len(ordered);best=None;best_rank=None
    low=[float('inf')]*(size+1);high=[0.0]*(size+1)
    for i in range(size-1,-1,-1):
        low[i]=min(low[i+1],ordered[i]['odds'])
        high[i]=max(high[i+1],ordered[i]['odds'])
    def visit(start,seq,odds,joint,remaining):
        nonlocal best,best_rank
        if not remaining:
            if not DAILY_TWO_MIN-1e-9<=odds<=DAILY_TWO_MAX+1e-9:return
            rank=(-joint,len(seq),abs(odds-2),tuple((r['event_id'],r['market']) for r in seq))
            if best_rank is None or rank<best_rank:best_rank=rank;best=list(seq)
            return
        if size-start<remaining:return
        if odds*low[start]**remaining>DAILY_TWO_MAX+1e-9 or odds*high[start]**remaining<DAILY_TWO_MIN-1e-9:return
        for i in range(start,size-remaining+1):
            r=ordered[i]
            if best_rank is not None and joint*r['probability']**remaining < -best_rank[0]-1e-14:break
            new_odds=odds*r['odds']
            if new_odds>DAILY_TWO_MAX+1e-9:continue
            new_seq=seq+[r]
            if not daily_two_compatible(new_seq):continue
            visit(i+1,new_seq,new_odds,joint*r['probability'],remaining-1)
    for n in range(1,min(limit,DAILY_TWO_MAX_LEGS,size)+1):
        visit(0,[],1.0,1.0,n)
    return best or [],size

def daily_two_preview(c,now,d=None,day='today'):
    d=dependencies() if d is None else d
    require(d.model.MODEL_VERSION=='hybrid_v2','Original model version changed')
    target=daily_two_target(now,day)
    scan=daily_two_pool(c.db,d,now,target.isoformat())
    legs,n=daily_two_choose(scan['pool'],scan['limit'])
    payload=dict(day=target.isoformat(),version=DAILY_TWO_VERSION,legs=legs,
                 thresholds=scan['thresholds'],model=d.model.MODEL_VERSION)
    return dict(**scan,legs=legs,searched=n,day=payload['day'],digest=intel_hash(payload),payload=payload)

def daily_two_validate(s,now):
    require(s['version'] in (DAILY_TWO_VERSION,DAILY_TWO_LEGACY_VERSION) and s['model']=='hybrid_v2','Unknown daily slip version')
    stamp=ts(s['recorded']);day=date.fromisoformat(s['day'])
    valid_days=(daily_two_day(stamp),) if s['version']==DAILY_TWO_LEGACY_VERSION else (daily_two_day(stamp),daily_two_day(stamp)+timedelta(days=1))
    require(stamp<=now and day in valid_days,'Invalid slip observation day')
    legs=s['legs'];require(1<=len(legs)<=DAILY_TWO_MAX_LEGS and daily_two_compatible(legs),'Invalid daily slip identities')
    require(DAILY_TWO_MIN-1e-9<=prod(r['odds'] for r in legs)<=DAILY_TWO_MAX+1e-9,'Combined odds outside target band')
    t=s['thresholds'];require(DAILY_TWO_FLOOR<=t['over']<=1 and DAILY_TWO_FLOOR<=t['win_low']<=t['win_high']<=1,'Invalid model gates')
    for r in legs:
        kind=r['market'];require(kind in LABELS and r['selection']==LABELS[kind][1],'Invalid selection')
        require(stamp<ts(r['kickoff']) and daily_two_day(ts(r['kickoff']))==day and ts(r['updated'])<=stamp,'Invalid fixture timing')
        require(isinstance(r['event_id'],str) and bool(r['event_id']) and len(r['scope'])==4 and all(r['scope']) and len(r['teams'])==2 and r['teams'][0]!=r['teams'][1],'Invalid fixture identity')
        require(re.fullmatch('[0-9a-f]{64}',r['raw_sha']) and set(r['prices'])==set(LABELS[kind][1:]) and all(valid_price(x) for x in r['prices'].values()),'Invalid market evidence')
        require(r['odds']==r['prices'][r['selection']] and 0<r['probability']<1 and r['probability']>=1/r['odds'],'Invalid recorded probability or price')
        require(r['probability']>=t['over'] if kind=='over15' else t['win_low']<=r['probability']<=t['win_high'],'Prediction outside original policy')
        require(abs(r['market_prior']-(1/r['odds'])/sum(1/x for x in r['prices'].values()))<1e-12,'Market probability mismatch')
    return s

def daily_two_read(con,now):
    if con is None:return {},{}
    slips={};grades={}
    for day,body,digest in con.execute('SELECT day,payload,digest FROM daily_slips'):
        s=json.loads(body);require(intel_hash(s)==digest and s['day']==day,'Daily slip hash mismatch')
        slips[day]=daily_two_validate(s,now)
    for day,eid,body,digest in con.execute('SELECT day,event_id,payload,digest FROM daily_grades'):
        g=json.loads(body);require(intel_hash(g)==digest and day in slips and g['day']==day and g['event_id']==eid,'Daily result integrity mismatch')
        s=slips[day];legs=[r for r in s['legs'] if r['event_id']==eid]
        require(len(legs)==1 and g['slip_sha']==intel_hash(s),'Grade does not match frozen slip')
        r=legs[0];require(ts(r['kickoff'])+timedelta(hours=2)<=ts(g['graded'])<=now,'Premature or future grade')
        require(all(type(g[k]) is int and 0<=g[k]<=30 for k in ('hg','ag')) and g['attestation']=='manual_exact_90min_final','Invalid grade evidence')
        intel_grade_url(g['url']);grades[day,eid]=g
    return slips,grades

def daily_two_record(c,fields,now,d=None):
    require(set(fields) in ({'token','digest','confirm'},{'token','day','digest','confirm'}) and fields['confirm']=='yes','Confirm the exact paper slip')
    day=fields.get('day',daily_two_day(now).isoformat())
    require(day==daily_two_target(now,day).isoformat(),'Use the exact target date shown in the preview')
    p=daily_two_preview(c,now,d,day)
    require(p['legs'] and secrets.compare_digest(p['digest'],fields['digest']),'Preview changed or expired. Refresh the daily page.')
    # Keep first observation immutable; never automatically replace selections.
    s=dict(p['payload'],recorded=now.isoformat());daily_two_validate(s,now)
    with closing(daily_two_open(c.root,True)) as con:
        con.execute('BEGIN IMMEDIATE')
        with con:
            slips,_=daily_two_read(con,now)
            require(s['day'] not in slips,'First paper slip for this fixture date is already recorded')
            con.execute('INSERT INTO daily_slips VALUES (?,?,?)',(s['day'],intel_pack(s),intel_hash(s)))
    return s

def daily_two_grade(c,fields,now):
    require(set(fields)=={'token','day','event_id','slip_sha','hg','ag','url','confirm'} and fields['confirm']=='yes','Confirm exact fixture and full-time score')
    require(all(re.fullmatch(r'0|[1-9][0-9]?',fields[k]) for k in ('hg','ag')),'Enter valid full-time goals')
    hg,ag=int(fields['hg']),int(fields['ag']);require(0<=hg<=30 and 0<=ag<=30,'Invalid full-time score')
    url=intel_grade_url(fields['url'])
    require(daily_two_path(c.root).is_file(),'No recorded paper slip')
    with closing(daily_two_open(c.root,True)) as con:
        con.execute('BEGIN IMMEDIATE')
        with con:
            slips,grades=daily_two_read(con,now)
            day=fields['day'];eid=fields['event_id'];s=slips.get(day)
            require(s and secrets.compare_digest(intel_hash(s),fields['slip_sha']),'Slip changed or not found')
            legs=[r for r in s['legs'] if r['event_id']==eid]
            require(len(legs)==1 and (day,eid) not in grades,'Fixture missing or already graded')
            require(now>=ts(legs[0]['kickoff'])+timedelta(hours=2),'Wait until the fixture can have finished')
            g=dict(day=day,event_id=eid,slip_sha=intel_hash(s),graded=now.isoformat(),hg=hg,ag=ag,url=url,attestation='manual_exact_90min_final')
            con.execute('INSERT INTO daily_grades VALUES (?,?,?,?)',(day,eid,intel_pack(g),intel_hash(g)))

def daily_two_outcome(r,g):
    if g is None:return None
    h,a=g['hg'],g['ag']
    return (h+a>=2 if r['market']=='over15' else h>a if r['market']=='home_win' else a>h)

def daily_two_settlement(s,grades):
    outcomes=[daily_two_outcome(r,grades.get((s['day'],r['event_id']))) for r in s['legs']]
    # Report a slip only once all leg results have been attested.
    return None if any(x is None for x in outcomes) else all(outcomes)

def daily_two_page(c,now=None,message='',error=False,d=None,day='today'):
    e=v3.e;now=now or utc();target=daily_two_target(now,day);mode=daily_two_mode(now,target)
    label='Tomorrow' if mode=='tomorrow' else 'Today'
    page='<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Daily 2 Odds</title><style>'+v3.CSS+'</style></head><body><aside></aside><main class="main"><header><div><h1>Daily 2 Odds</h1><p class="muted">Original Hybrid V2 · over 1.5 and straight wins · paper research</p></div><a class="btn secondary" href="/daily-two?day='+mode+'">Refresh analysis</a></header>'
    if message:page+='<section class="panel"><p>'+e(message)+'</p></section>'
    page+='<section class="panel"><form method="get" action="/daily-two"><label for="daily-day">Fixture date (Nigeria)</label> <select id="daily-day" name="day">'+''.join('<option value="'+m+'"'+(' selected' if m==mode else '')+'>'+e(title+' · '+daily_two_target(now,m).strftime('%a, %d %b %Y'))+'</option>' for m,title in (('today','Today'),('tomorrow','Tomorrow')))+'</select> <button>Show forecasts</button></form><p><strong>League scope: all supported leagues</strong> · No English Premier League restriction. Fresh fixtures without sufficient supported, mapped history remain excluded. Expanded and draw-only research is not automatically treated as an established win or goal model.</p></section>'
    page+='<section class="panel"><h2>'+e(label+' · '+target.strftime('%d %b %Y'))+'</h2><p>Target combined decimal odds 2.00–2.15. Up to three fixtures from different competitions and distinct teams. Original probability gates plus a 70% floor and model-versus-price screen. No forced picks or guaranteed wins. First paper slip is frozen after recording.</p>'
    try:
        path=daily_two_path(c.root)
        with closing(daily_two_open(c.root)) if path.is_file() else nullcontext() as con:
            if con is not None:con.execute('BEGIN')
            slips,grades=daily_two_read(con,now)
        s=slips.get(target.isoformat())
        p=None if s else daily_two_preview(c,now,d,target.isoformat())
        legs=s['legs'] if s else p['legs'];searched=p['searched'] if p else None
    except (ValueError,KeyError,RuntimeError,TypeError,sqlite3.Error,OSError,ImportError,AttributeError) as exc:
        return page+'<p>Analysis unavailable: '+e(str(exc))+'</p></section></main></body></html>'
    if p:
        page+='<p class="muted">'+e(f'{sum(v["fresh"] for v in p["coverage"].values())} fresh fixtures · {p["modelled"]} modelled · {len(p["coverage"])} competitions scanned · {len(p["pool"])} screened market candidates · {searched} considered across all screened leagues.')+'</p>'
    if not legs:
        page+='<h3>No qualifying daily slip</h3><p>Collect fresh fixtures for the selected date through Control centre, then refresh. If no combination satisfies the rules, skip the day.</p>'
    else:
        odds=prod(r['odds'] for r in legs);heuristic=prod(r['probability'] for r in legs)
        page+=pro_tiles([('Selections',len(legs)),('Combined snapshot odds',f'{odds:.2f}'),('Model product (independence assumption)',f'{heuristic:.1%}'),('Status','Recorded' if s else 'Provisional')])
        page+='<p class="muted">The product is a ranking estimate, not a validated joint probability. Different competitions reduce obvious dependency but do not establish independence. Current odds can change.</p>'
        page+='<div class="scroll"><table><thead><tr><th>Fixture / competition</th><th>Kickoff (Nigeria)</th><th>Market</th><th>Model probability</th><th>Odds</th></tr></thead><tbody>'
        for r in legs:
            market='Over 1.5 goals' if r['market']=='over15' else ('Home win' if r['market']=='home_win' else 'Away win')
            cells=(r['home']+' vs '+r['away']+' · '+r['scope'][0]+' / '+r['scope'][2],ts(r['kickoff']).astimezone(DAILY_TWO_TZ).strftime('%d %b %H:%M WAT'),market,f'{r["probability"]:.1%}',f'{r["odds"]:.2f}')
            page+='<tr>'+''.join('<td>'+e(x)+'</td>' for x in cells)+'</tr>'
        page+='</tbody></table></div>'
        if not s:page+='<form method="post" action="/daily-two-record"><input type="hidden" name="token" value="'+e(c.token)+'"><input type="hidden" name="digest" value="'+e(p['digest'])+'"><input type="hidden" name="day" value="'+e(p['day'])+'"><label><input type="checkbox" name="confirm" value="yes" required> Record this exact first paper forecast.</label> <button>Record '+label.lower()+'’s paper slip</button></form>'
        else:page+='<p>First recorded: '+e(ts(s['recorded']).astimezone(DAILY_TWO_TZ).strftime('%d %b %Y %H:%M WAT'))+'. Recorded odds are historical, not live prices.</p>'
    page+='</section>'
    if p:
        page+='<section class="panel"><h2>League coverage · '+e(label)+'</h2><p class="muted">All fresh fixtures from the stored collection, including unsupported leagues. Modelled requires usable history and verified market/fixture identity; screened counts individual candidate markets before combination search. Zero candidates does not imply the league is permanently excluded.</p>'
        if p['coverage']:
            page+='<div class="scroll"><table><thead><tr><th>Country / league</th><th>Fresh fixtures</th><th>Modelled</th><th>Screened markets</th></tr></thead><tbody>'
            for (country,league),v in sorted(p['coverage'].items()):
                page+='<tr>'+''.join('<td>'+e(x)+'</td>' for x in (country+' / '+league,v['fresh'],v['modelled'],v['candidates']))+'</tr>'
            page+='</tbody></table></div>'
        else:page+='<p>No fresh fixtures found for this date.</p>'
        page+='</section>'
    page+='<section class="panel"><h2>Prospective daily performance</h2>'
    settled=[daily_two_settlement(x,grades) for x in slips.values()]
    n=sum(x is not None for x in settled);won=sum(x is True for x in settled)
    page+=pro_tiles([('Recorded days',len(settled)),('Fully graded slips',n),('Successful slips',won),('Observed all-leg hit rate',f'{won/n:.1%}' if n else 'N/A')])
    page+='<p class="muted">Results require manual match-specific HTTPS source attestation and 90-minute scores. Pending, postponed or void fixtures are not guessed. No historical backfill or profitability claims.</p>'
    for day,s in sorted(slips.items(),reverse=True)[:30]:
        status=daily_two_settlement(s,grades)
        page+='<details><summary>'+e(day+' · '+f'{prod(r["odds"] for r in s["legs"]):.2f}'+' · '+('Awaiting all results' if status is None else 'All legs correct' if status else 'Not all legs correct'))+'</summary>'
        for r in s['legs']:
            g=grades.get((day,r['event_id']))
            y=daily_two_outcome(r,g)
            page+='<p><strong>'+e(r['home']+' vs '+r['away'])+'</strong> · '+e(r['selection'])+' · '+e('Awaiting result' if y is None else f'{g["hg"]}–{g["ag"]} · '+('Correct' if y else 'Incorrect'))+'</p>'
            if g is None and now>=ts(r['kickoff'])+timedelta(hours=2):
                page+='<form method="post" action="/daily-two-grade">'+''.join('<input type="hidden" name="'+k+'" value="'+e(v)+'">' for k,v in (('token',c.token),('day',day),('event_id',r['event_id']),('slip_sha',intel_hash(s))))+'<label>Home goals <input type="number" name="hg" min="0" max="30" required></label> <label>Away goals <input type="number" name="ag" min="0" max="30" required></label> <label>Match result HTTPS URL <input type="url" name="url" required></label> <label><input type="checkbox" name="confirm" value="yes" required> I checked the exact fixture, full-time final score and identity.</label> <button>Record result</button></form>'
        page+='</details>'
    page+='</section><p class="muted">Paper only. No share code, automated betting or changes to the original prediction engines.</p></main></body></html>'
    return page


def daily_two_self_test():
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    from src.fixture_identity import fixture_history_competition,canonical_history_team
    from http.client import HTTPConnection
    from urllib.parse import urlencode
    import threading
    now=datetime(2026,12,18,9,tzinfo=UTC)
    with TemporaryDirectory() as tmp:
        root=Path(tmp);(root/'data').mkdir();c=v3.Centre(root)
        markets={'over15':('18','total=1.5','Over/Under',[('12','Over 1.5',1.41),('13','Under 1.5',3.5)]),
                 'home_win':('1','','1X2',[('1','Home',1.43),('2','Draw',4.0),('3','Away',7.0)])}
        def event(eid,country,cid,league,lid,h,a,kind,offset=2,stale=False,banned=False,mismatch=False):
            mid,spec,desc,outcomes=markets[kind];start=(now+timedelta(hours=offset)).isoformat()
            updated=(now-timedelta(hours=25) if stale else now).isoformat()
            raw=dict(eventId=eid,home=h,away=a,competition=league,kickoff=start,
                sport={'id':'sr:sport:1','category':{'name':country,'id':cid,'tournament':{'name':league,'id':lid}}},
                markets=[dict(id=mid,specifier=spec,desc=desc,status='0',banned=banned,
                    outcomes=[dict(id=i,desc=l,odds=p,isActive='1') for i,l,p in outcomes])])
            db.execute('INSERT INTO fixtures VALUES(?,?,?,?,?,?,?,?)',(eid,league,h,a,start,json.dumps(raw),updated,'not start'))
            db.executemany('INSERT INTO odds VALUES(?,?,?,?,?)',[(eid,desc,l,p+(.01 if mismatch else 0),updated) for _,l,p in outcomes])
        with closing(sqlite3.connect(c.db)) as db:
            db.executescript('CREATE TABLE fixtures(event_id TEXT PRIMARY KEY,competition,home_team,away_team,kickoff_utc,raw_json,updated_at,status);CREATE TABLE odds(event_id,market,selection,odds,captured_at);')
            event('1','England','c1','Premier League','l1','Alpha','Beta','over15')
            event('2','Germany','c2','Bundesliga','l2','Gamma','Delta','home_win')
            event('3','England','c1','Premier League','l1','Epsilon','Zeta','over15')
            event('4','Spain','c3','LaLiga','l3','Eta','Theta','home_win',stale=True)
            event('5','Spain','c3','LaLiga','l3','Iota','Kappa','home_win',offset=27)
            event('6','Spain','c3','LaLiga','l3','Lambda','Mu','home_win',banned=True)
            event('7','Spain','c3','LaLiga','l3','Nu','Xi','home_win',mismatch=True)
            event('8','Italy','c4','Serie A','l4','Omicron','Pi','over15',offset=25)
            event('9','Ethiopia','c5','Premier League','l5','Rho','Sigma','home_win',offset=26)
            # 23:00 UTC is the next date in Nigeria, despite same UTC date.
            event('10','France','c6','Ligue 1','l6','Tau','Upsilon','over15',offset=14)
            db.commit()
        before=c.db.read_bytes()
        def norm(x):return dict(event_id=x['eventId'],home=x['home'],away=x['away'],competition=x['competition'],kickoff=x['kickoff'],is_prematch=True,status='not start')
        def analyse(con,t,age):
            return [dict(event_id=eid,status='no history' if eid=='9' else 'modelled',probabilities=None if eid=='9' else {'over15':.85 if eid in ('1','8') else .81,'home_win':.80 if eid=='2' else .90}) for eid in map(str,range(1,11))]
        d=SimpleNamespace(model=SimpleNamespace(MODEL_VERSION='hybrid_v2',_analyse_at=analyse,canonical_history_team=canonical_history_team,resolve_team=lambda t:t),identity=fixture_history_competition,normalize=SimpleNamespace(normalize=norm),core=SimpleNamespace(MIN_PROB=.70,MAX_PROB=.92),config=SimpleNamespace(MIN_SELECTION_PROBABILITY=.70,MAX_ACCA_LEGS=10))
        def raises(fn):
            try:fn()
            except ValueError:return
            raise AssertionError('Expected rejection')
        with patch.dict(os.environ,{'FIXTURE_SNAPSHOT_MAX_AGE_MINUTES':'30'}):
            p=daily_two_preview(c,now,d)
            assert {r['event_id'] for r in p['pool']}=={'1','2','3'}
            assert [r['event_id'] for r in p['legs']]==['1','2']
            assert round(prod(r['odds'] for r in p['legs']),4)==2.0163
            assert not daily_two_choose([r for r in p['pool'] if r['scope'][0]=='England'])[0]
            assert not daily_two_choose([p['legs'][0],dict(p['legs'][1],teams=p['legs'][0]['teams'])])[0]
            assert not daily_two_choose(p['pool'],1)[0]
            # No global probability cap can hide a qualifying other league.
            crowd=[dict(p['legs'][0],event_id='crowd'+str(i),teams=['A'+str(i),'B'+str(i)]) for i in range(121)]
            best,n=daily_two_choose(crowd+[p['legs'][1]])
            assert n==122 and any(r['event_id']=='2' for r in best)
            # Compare exact pruned search against brute force on random pools.
            import random
            from itertools import combinations
            rng=random.Random(1234)
            for _ in range(30):
                sample=[dict(p['legs'][0],event_id=str(i),scope=['C',str(i%4),'L',str(i%4)],teams=['A'+str(i),'B'+str(i)],odds=rng.choice([1.15,1.24,1.30,1.41,1.43,1.60,2.02]),probability=rng.choice([.70,.76,.81,.85,.91])) for i in range(15)]
                ordered=sorted(sample,key=lambda r:(-r['probability'],r['event_id'],r['market']))
                feasible=[seq for k in (1,2,3) for seq in combinations(ordered,k) if DAILY_TWO_MIN-1e-9<=prod(r['odds'] for r in seq)<=DAILY_TWO_MAX+1e-9 and daily_two_compatible(seq)]
                rank=lambda seq:(-prod(r['probability'] for r in seq),len(seq),abs(prod(r['odds'] for r in seq)-2),tuple((r['event_id'],r['market']) for r in seq))
                assert daily_two_choose(sample)[0]==(list(min(feasible,key=rank)) if feasible else [])
            tomorrow=daily_two_preview(c,now,d,'tomorrow')
            assert tomorrow['day']=='2026-12-19' and {r['event_id'] for r in tomorrow['pool']}=={'5','8','10'}
            assert {r['event_id'] for r in tomorrow['legs']}=={'5','8'}
            assert tomorrow['coverage'][('Ethiopia','Premier League')]==dict(fresh=1,modelled=0,candidates=0)
            assert daily_two_target(now,'tomorrow')==date(2026,12,19)
            assert daily_two_target(now+timedelta(hours=14),'today')==date(2026,12,19)
            raises(lambda:daily_two_target(now,'2026-12-20'))
            assert 'Record tomorrow' in daily_two_page(c,now,d=d,day='tomorrow')
            assert 'Record today' in daily_two_page(c,now,d=d)
            assert not daily_two_path(root).exists()
            f={'token':c.token,'digest':p['digest'],'confirm':'yes','day':p['day']}
            tf=dict(f,day=tomorrow['day'],digest=tomorrow['digest'])
            raises(lambda:daily_two_record(c,dict(f,digest='bad'),now,d))
            server=ThreadingHTTPServer(('127.0.0.1',0),BaseHTTPRequestHandler);server.RequestHandlerClass=handler(c,server.server_port)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            def req(method,path,fields=None,origin=None):
                conn=HTTPConnection('127.0.0.1',server.server_port,timeout=15)
                headers={'Content-Type':'application/x-www-form-urlencoded'}
                if origin:headers['Origin']=origin
                try:
                    conn.request(method,path,None if fields is None else urlencode(fields),headers)
                    response=conn.getresponse();return response.status,response.read().decode()
                finally:conn.close()
            try:
                with patch(__name__+'.dependencies',return_value=d),patch(__name__+'.utc',return_value=now):
                    status,body=req('GET','/daily-two')
                    assert status==200 and 'Record today' in body and 'href="/daily-two" class="active"' in body
                    status,body=req('GET','/daily-two?day=tomorrow')
                    assert status==200 and 'Record tomorrow' in body and 'Italy / Serie A' in body and 'Ethiopia / Premier League' in body
                    assert req('GET','/daily-two?day=yesterday')[0]==400
                    assert req('POST','/daily-two-record',dict(f,day=tomorrow['day']))[0]==409
                    assert req('POST','/daily-two-record',dict(f,token='bad'))[0]==409
                    assert req('POST','/daily-two-record',f,'http://evil.example')[0]==403
                    assert not daily_two_path(root).exists()
                    assert req('POST','/daily-two-record',f)[0]==200
                    assert req('POST','/daily-two-record',f)[0]==409
                    status,body=req('POST','/daily-two-record',tf)
                    assert status==200 and 'Tomorrow · 19 Dec 2026' in body
                    assert req('POST','/daily-two-record',tf)[0]==409
            finally:server.shutdown();server.server_close();thread.join()
            with closing(daily_two_open(root)) as con:slips,grades=daily_two_read(con,now)
            s=slips[p['day']];assert not grades and s['legs']==p['legs'] and len(slips)==2
            assert slips[tomorrow['day']]['legs']==tomorrow['legs']
            legacy=dict(s,version=DAILY_TWO_LEGACY_VERSION)
            daily_two_validate(legacy,now)
            raises(lambda:daily_two_validate(dict(slips[tomorrow['day']],version=DAILY_TWO_LEGACY_VERSION),now))
            with closing(daily_two_open(root)) as con:
                after,_=daily_two_read(con,now+timedelta(hours=14))
                assert after[tomorrow['day']]==slips[tomorrow['day']]
            assert 'Status' in daily_two_page(c,now+timedelta(hours=14),d=d)
            result={'token':c.token,'day':s['day'],'event_id':'1','slip_sha':intel_hash(s),'hg':'1','ag':'1','url':'https://example.com/match/1','confirm':'yes'}
            raises(lambda:daily_two_grade(c,result,now))
            later=now+timedelta(hours=5)
            daily_two_grade(c,result,later)
            raises(lambda:daily_two_grade(c,result,later))
            with closing(daily_two_open(root)) as con:slips,grades=daily_two_read(con,later)
            assert daily_two_settlement(s,grades) is None
            daily_two_grade(c,dict(result,event_id='2',hg='2',ag='0',url='https://example.com/match/2'),later)
            with closing(daily_two_open(root)) as con:slips,grades=daily_two_read(con,later)
            assert daily_two_settlement(s,grades) is True and '100.0%' in daily_two_page(c,later,d=d)
            assert not daily_two_outcome(s['legs'][1],dict(hg=1,ag=1))
            assert c.db.read_bytes()==before
    print('Daily 2 Odds tests passed: today and tomorrow WAT, all-league coverage, exact all-candidate search, previous-record compatibility, date-bound immutable slips, active fresh odds, result checks, HTTP token/origin, read-only original database.')


# Match Results: source-reported scores, not retrospective predictions.
RESULTS_DIVS={'E0':('England','Premier League'),'E1':('England','Championship'),'E2':('England','League One'),'E3':('England','League Two'),'EC':('England','National League'),
 'D1':('Germany','Bundesliga'),'D2':('Germany','2. Bundesliga'),'SP1':('Spain','Primera Division'),'SP2':('Spain','Segunda Division'),
 'I1':('Italy','Serie A'),'I2':('Italy','Serie B'),'F1':('France','Ligue 1'),'F2':('France','Ligue 2'),'N1':('Netherlands','Eredivisie'),
 'P1':('Portugal','Primeira Liga'),'B1':('Belgium','Jupiler Pro League'),'T1':('Turkey','Super Lig'),'G1':('Greece','Super League'),'SC0':('Scotland','Premiership')}
RESULTS_BASE='https://football-data.co.uk/mmz4281'
RESULTS_CAP=20_000_000
RESULTS_REFRESH=timedelta(hours=3)
RESULTS_LOCK=threading.Lock()
RESULTS_PAGE_SIZE=100

def results_path(root):return root/'data'/'league_research'/'match_results_cache.db'

def results_season(day):
    y=day.year if day.month>=7 else day.year-1
    return f'{y%100:02d}{(y+1)%100:02d}',date(y,7,1),date(y+1,7,1)

def results_open(root,write=False):
    path=results_path(root)
    if not write:return v3.ro(path)
    path.parent.mkdir(parents=True,exist_ok=True);con=sqlite3.connect(path,timeout=20)
    try:
        with con:
            con.execute('CREATE TABLE IF NOT EXISTS archives(sha TEXT PRIMARY KEY,season TEXT NOT NULL,raw BLOB NOT NULL)')
            con.execute('CREATE TABLE IF NOT EXISTS captures(id INTEGER PRIMARY KEY,captured TEXT NOT NULL,season TEXT NOT NULL,sha TEXT NOT NULL,error TEXT NOT NULL)')
    except Exception:con.close();raise
    return con

def results_fetch(season):
    import requests
    require(re.fullmatch(r'\d{4}',season),'Invalid archive season')
    url=RESULTS_BASE+'/'+season+'/data.zip';chunks=[];size=0
    with requests.get(url,timeout=(15,45),stream=True,allow_redirects=False) as res:
        require(res.status_code==200,'Football-Data archive HTTP '+str(res.status_code))
        for c in res.iter_content(65536):
            size+=len(c);require(size<=RESULTS_CAP,'Result archive too large');chunks.append(c)
    return b''.join(chunks)

def results_csv_date(value):
    for fmt in ('%d/%m/%Y','%d/%m/%y'):
        try:return datetime.strptime(value.strip(),fmt).date()
        except (ValueError,AttributeError):pass
    raise ValueError('Invalid source date')

def results_archive_rows(raw,season,captured):
    import csv,io,zipfile
    from pathlib import PurePosixPath
    require(isinstance(raw,bytes) and len(raw)<=RESULTS_CAP,'Invalid result archive size')
    code,start,end=results_season(date(2000+int(season[:2]),7,1))
    require(code==season,'Invalid archive season')
    output=[];missing=[];required={'Div','Date','HomeTeam','AwayTeam','FTHG','FTAG','FTR'}
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        for div,(country,league) in RESULTS_DIVS.items():
            members=[x for x in z.infolist() if not x.is_dir() and PurePosixPath(x.filename).name.upper()==div+'.CSV']
            if not members:missing.append(div);continue
            require(len(members)==1 and members[0].file_size<=RESULTS_CAP,'Duplicate or oversized archive member '+div)
            data=z.read(members[0])
            try:decoded=data.decode('utf-8-sig')
            except UnicodeDecodeError:decoded=data.decode('cp1252')
            reader=csv.DictReader(io.StringIO(decoded,newline=''))
            require(required.issubset(reader.fieldnames or []),'Missing result fields '+div)
            seen=set()
            for row in reader:
                h,a,hg,ag,outcome=[str(row.get(k) or '').strip() for k in ('HomeTeam','AwayTeam','FTHG','FTAG','FTR')]
                if not hg and not ag and not outcome:continue
                require(h and a and h!=a and row.get('Div','').strip()==div and re.fullmatch(r'[0-9]{1,2}',hg) and re.fullmatch(r'[0-9]{1,2}',ag),'Invalid/partial score '+div)
                d=results_csv_date(row.get('Date'));hg,ag=int(hg),int(ag)
                require(start<=d<end and max(hg,ag)<=30 and outcome==('H' if hg>ag else 'A' if hg<ag else 'D'),'Score/date conflict '+div)
                require(d<=daily_two_day(captured),'Future-dated completed result '+div)
                key=(d,h,a);require(key not in seen,'Duplicate source pairing '+div);seen.add(key)
                output.append((d,country,league,h,a,hg,ag,'Football-Data.co.uk archive'))
    require(output,'No completed scores in downloaded result archive')
    return output,missing

def results_refresh(root,force=False,fetch=None,clock=None):
    if not RESULTS_LOCK.acquire(blocking=False):return 'Result refresh already running.'
    clock=clock or utc;fetch=fetch or results_fetch
    try:
        now=clock();season=results_season(daily_two_day(now))[0]
        with closing(results_open(root,True)) as con:
            prev=con.execute('SELECT captured,error FROM captures WHERE season=? ORDER BY id DESC LIMIT 1',(season,)).fetchone()
            if prev:
                age=now-ts(prev[0]);require(age>=timedelta(0),'Future result cache timestamp')
                if age<timedelta(minutes=10) or not force and age<RESULTS_REFRESH:return 'Refresh cooldown; latest saved scores retained.'
            try:
                raw=fetch(season);captured=clock();require(captured>=now,'Source capture time reversed')
                rows,missing=results_archive_rows(raw,season,captured)
                digest=sha256(raw).hexdigest()
                with con:
                    con.execute('INSERT OR IGNORE INTO archives VALUES(?,?,?)',(digest,season,raw))
                    con.execute('INSERT INTO captures(captured,season,sha,error) VALUES(?,?,?,?)',(captured.isoformat(),season,digest,''))
                return f'Source score archive refreshed: {len(rows)} completed score records; {len(missing)} division files unavailable.'
            except Exception as exc:
                with con:con.execute('INSERT INTO captures(captured,season,sha,error) VALUES(?,?,?,?)',(clock().isoformat(),season,'',str(exc)[:400]))
                return 'Refresh failed; previous saved scores retained: '+str(exc)[:400]
    finally:RESULTS_LOCK.release()

def results_worker(root,stop):
    while not stop.is_set():
        try:print('Match results:',results_refresh(root),flush=True)
        except Exception as exc:print('Match results cache unavailable:',str(exc)[:200],flush=True)
        stop.wait(600)

def results_cached(root,now):
    if not results_path(root).is_file():return [],['No automatic result archive saved yet.'],None
    rows=[];notes=[];latest=None
    with closing(results_open(root)) as con:
        con.execute('BEGIN')
        last=con.execute('SELECT captured,error FROM captures ORDER BY id DESC LIMIT 1').fetchone()
        if last and last[1]:notes.append('Last refresh failed: '+last[1])
        for season, in con.execute('SELECT DISTINCT season FROM captures WHERE error=\'\''):
            captured,h,raw,stored=con.execute('SELECT c.captured,c.sha,a.raw,a.season FROM captures c JOIN archives a ON c.sha=a.sha WHERE c.season=? AND c.error=\'\' ORDER BY c.id DESC LIMIT 1',(season,)).fetchone()
            cap=ts(captured);require(cap<=now and stored==season and sha256(raw).hexdigest()==h,'Result archive integrity mismatch')
            batch,missing=results_archive_rows(raw,season,cap);rows.extend(batch)
            latest=max(latest or cap,cap)
            if missing:notes.append('Archive '+season+' absent division files: '+', '.join(missing))
    return rows,notes,latest

def results_date_range(now,form):
    today=daily_two_day(now);period=form.get('period','week')
    if period=='today':start=end=today
    elif period=='yesterday':start=end=today-timedelta(days=1)
    elif period=='week':start=today-timedelta(days=today.weekday());end=today
    elif period=='last_week':end=today-timedelta(days=today.weekday()+1);start=end-timedelta(days=6)
    elif period in ('7','14','30'):start=today-timedelta(days=int(period)-1);end=today
    elif period=='custom':
        start=date.fromisoformat(form['from']);end=date.fromisoformat(form['to'])
    else:raise ValueError('Invalid date range')
    require(start<=end<=today and (end-start).days<=365,'Choose a past or current range of up to 366 days')
    return start,end,period

def results_primary_identity():
    from src.fixture_identity import COUNTRY_LEAGUES
    return {league:country.title() for country,leagues in COUNTRY_LEAGUES.items() for league in set(leagues.values())}

def results_rows(c,now):
    from src.fixture_identity import canonical_history_team
    from src.team_aliases import resolve_team
    from collections import defaultdict
    primary=results_primary_identity();data=[];notes=[];latest=None
    def canon(league,t):return canonical_history_team(league,resolve_team(t))
    with closing(v3.ro(c.db)) as con:
        con.execute('BEGIN')
        columns={r[1] for r in con.execute('PRAGMA table_info(team_matches)')}
        source_column='source' if 'source' in columns else "'source unspecified'"
        for comp,h,a,hg,ag,k,source in con.execute('SELECT competition,home_team,away_team,home_goals,away_goals,kickoff_utc,'+source_column+' FROM team_matches'):
            try:
                day=date.fromisoformat(k[:10]);require(day<=daily_two_day(now) and type(hg) is int and type(ag) is int and 0<=hg<=30 and 0<=ag<=30 and h and a and h!=a,'Invalid score')
                # Historic archive dates are source dates, not invented kickoffs.
                data.append((day,primary.get(comp,'Other'),comp,h,a,hg,ag,'Stored history: '+str(source)))
            except (ValueError,TypeError,AttributeError):continue
    try:
        archived,warnings,latest=results_cached(c.root,now);data.extend(archived);notes.extend(warnings)
    except (ValueError,sqlite3.Error,OSError,TypeError,RuntimeError) as exc:notes.append('Current archive unavailable: '+str(exc))
    # Read verified staged league snapshots as additional source-reported scores.
    path=c.root/'data'/'league_research'/'remaining_leagues.db'
    if path.is_file():
        try:
            import league_research as lr
            with closing(lr.db_open(path)) as con:
                con.execute('BEGIN');expanded=lr.latest(con)
            for (country,league),seasons in expanded.items():
                # Do not guess cross-provider aliases in primary countries;
                # keep original history as the source for those competitions.
                if country.casefold() in {v.casefold() for v in primary.values()}:
                    if any(league.casefold()==k.casefold() for k,v in primary.items() if v.casefold()==country.casefold()):continue
                    from src.fixture_identity import COUNTRY_LEAGUES
                    if league.casefold() in COUNTRY_LEAGUES.get(country.casefold(),{}):continue
                for _,(snap,rs) in seasons.items():
                    if ts(snap[6])>now:continue
                    for mid,day,k,h,a,hg,ag in rs:
                        d=date.fromisoformat(day)
                        if d<=daily_two_day(now):data.append((d,country,league,h,a,hg,ag,'Football Charts staged research'))
        except (ValueError,sqlite3.Error,OSError,ImportError,KeyError,TypeError,RuntimeError) as exc:notes.append('Expanded results unavailable: '+str(exc))
    try:
        if eth_auto_path(c.root).is_file():
            with closing(eth_auto_open(c.root)) as con:
                con.execute('BEGIN');state=eth_auto_history(c.root,con,now)
            for (h,a),v in state['confirmed'].items():
                d,hg,ag=v['result']
                if d<=daily_two_day(now):data.append((d,'Ethiopia','Premier League',h,a,hg,ag,'Ethiopia corroborated / reviewed archive'))
            for d,_,_,h,a,hg,ag in state['base'][2025]['rows'] if 2025 in state['base'] else []:
                data.append((d,'Ethiopia','Premier League',h.removeprefix('ethrsssf:'),a.removeprefix('ethrsssf:'),hg,ag,'RSSSF reviewed archive'))
    except (ValueError,sqlite3.Error,OSError,KeyError,TypeError,RuntimeError) as exc:notes.append('Ethiopia results unavailable: '+str(exc))
    # Read available reviewed RSSSF snapshots independently of API history.
    for lid,source in DRAW_RSSSF_SOURCES.items():
        path=c.root/'data'/'league_research'/'rsssf'/source[2]
        if not path.is_file():continue
        try:
            recent=draw_rsssf_parse(path.read_bytes(),lid,now.date())
            for d,_,_,h,a,hg,ag in recent['rows']:
                data.append((d,source[0],'GFA League' if lid==845 else 'FKF Premier League',h.removeprefix('rsssf:'),a.removeprefix('rsssf:'),hg,ag,'RSSSF reviewed archive'))
        except (ValueError,TypeError,KeyError,OSError,RuntimeError) as exc:notes.append(source[0]+' RSSSF unavailable: '+str(exc))
    # An exact competition/date/team pair is only a candidate cross-source
    # identity. Conflicting scores are withheld; no grade is created here.
    grouped=defaultdict(list)
    for d,country,league,h,a,hg,ag,source in data:
        if not (type(hg) is int and type(ag) is int and 0<=hg<=30 and 0<=ag<=30):continue
        if country==primary.get(league):h,a=canon(league,h),canon(league,a)
        if not h or not a or h==a:continue
        grouped[(d,country,league,h,a)].append((hg,ag,source))
    out=[]
    for (d,country,league,h,a),rs in grouped.items():
        scores={(hg,ag) for hg,ag,_ in rs}
        out.append(dict(day=d,country=country,league=league,home=h,away=a,score=next(iter(scores)) if len(scores)==1 else None,
                        scores=sorted(scores),sources=sorted({x[2] for x in rs})))
    return sorted(out,key=lambda r:(r['day'],r['country'],r['league'],r['home']),reverse=True),notes,latest

def results_journals(c,now):
    items=[];slips={};grades={};notes=[];primary=results_primary_identity()
    def add(eid,day,country,league,h,a,kind,market,prob,status,score=None):
        items.append(dict(eid=eid,day=day,country=country,league=league,home=h,away=a,kind=kind,market=market,prob=prob,status=status,score=score))
    try:
        _,raw=v3.v2.read_db(c.db)
        for co in v3.v2.cohorts(raw,now):
            if co['stamp'] is None or co['status'].startswith('Review:'):continue
            r=co['first'];league=r['competition_key']
            for market in ('over15','home_win','away_win','draw'):
                q=co['markets'][market]
                outcome=q['result'] if co['status']=='Recorded grades (not independently verified)' else None
                add(co['eid'],daily_two_day(co['stamp']),primary.get(league,'Other'),league,r['canonical_home'],r['canonical_away'],'Original paper',market,q['predicted_prob'],
                    'Recorded '+outcome if outcome else 'Awaiting verified result')
    except (ValueError,sqlite3.Error,OSError,KeyError,TypeError,RuntimeError) as exc:notes.append('Original journal unavailable: '+str(exc))
    try:
        if daily_two_path(c.root).is_file():
            with closing(daily_two_open(c.root)) as con:con.execute('BEGIN');slips,grades=daily_two_read(con,now)
            for day,s in slips.items():
                for r in s['legs']:
                    g=grades.get((day,r['event_id']));y=daily_two_outcome(r,g)
                    add(r['event_id'],date.fromisoformat(day),r['scope'][0],r['competition_key'],r['home'],r['away'],'Daily 2 Odds',r['market'],r['probability'],
                        'Awaiting verified result' if y is None else 'Correct (attested)' if y else 'Incorrect (attested)',None if g is None else (g['hg'],g['ag']))
    except (ValueError,sqlite3.Error,OSError,KeyError,TypeError,RuntimeError) as exc:notes.append('Daily 2 Odds journal unavailable: '+str(exc));slips={};grades={}
    try:
        paper=intel_read(c.root);gg=intel_grade_read(c.root,paper,now)
        for eid,r in paper.items():
            country,league=r['league'].split(' / ',1);g=gg.get(eid)
            add(eid,daily_two_day(ts(r['kickoff'])),country,league,r['home'],r['away'],'Draw Intelligence','draw',r['probs'][2],
                'Awaiting verified result' if g is None else 'Draw observed (attested)' if g['home_goals']==g['away_goals'] else 'Non-draw observed (attested)',None if g is None else (g['home_goals'],g['away_goals']))
    except (ValueError,sqlite3.Error,OSError,KeyError,TypeError,RuntimeError) as exc:notes.append('Draw journal unavailable: '+str(exc))
    try:
        if eth_auto_path(c.root).is_file():
            with closing(eth_auto_open(c.root)) as con:
                con.execute('BEGIN');paper=eth_auto_paper(con,now);gg=eth_auto_grades(con,paper,now);state=eth_auto_history(c.root,con,now)
            for eid,r in paper.items():
                g=gg.get(eid);candidate=eth_auto_grade_candidate(state,r,now) if g else None
                valid=g and candidate and all(candidate[k]==g[k] for k in ('home_goals','away_goals','date'))
                add(eid,daily_two_day(ts(r['kickoff'])),'Ethiopia','Premier League',r['home'],r['away'],'Ethiopia paper','draw',r['strict'],
                    ('Draw observed (corroborated)' if g['home_goals']==g['away_goals'] else 'Non-draw observed (corroborated)') if valid else 'Result conflict held' if g else 'Awaiting verified result',
                    (g['home_goals'],g['away_goals']) if valid else None)
    except (ValueError,sqlite3.Error,OSError,KeyError,TypeError,RuntimeError) as exc:notes.append('Ethiopia journal unavailable: '+str(exc))
    return items,slips,grades,notes

def results_slip_metrics(slips,grades,lo,hi):
    ss=[s for d,s in slips.items() if lo<=date.fromisoformat(d)<=hi]
    outcomes=[daily_two_settlement(s,grades) for s in ss];n=sum(y is not None for y in outcomes);wins=sum(y is True for y in outcomes)
    return len(ss),n,wins,f'{wins/n:.1%}' if n else 'N/A'

def results_page(c,form=None,now=None,message=''):
    from urllib.parse import urlencode
    e=v3.e;now=now or utc();form=form or {};start,end,period=results_date_range(now,form)
    countries=form.get('country','');league=form.get('league','')
    require(len(countries)<=100 and len(league)<=120,'Invalid league filter')
    page=int(form.get('page','1'));require(1<=page<=100000,'Invalid page')
    out='<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Match Results</title><style>'+v3.CSS+'</style></head><body><aside></aside><main class="main"><header><div><h1>Match Results</h1><p class="muted">Completed score archive · prospective paper performance</p></div></header>'
    if message:out+='<section class="panel"><p>'+e(message)+'</p></section>'
    rows,notes,last=results_rows(c,now);paper,slips,grades,jnotes=results_journals(c,now);notes+=jnotes
    # Include exact attested score records even when the historical archive
    # has not reached that fixture. Keep forecast evidence separate.
    from src.fixture_identity import canonical_history_team
    from src.team_aliases import resolve_team
    primary=results_primary_identity()
    def key(d,country,league,h,a):
        if country==primary.get(league):
            h,a=(canonical_history_team(league,resolve_team(t)) for t in (h,a))
        return d,country,league,h,a
    bykey={(r['day'],r['country'],r['league'],r['home'],r['away']):r for r in rows}
    pindex={}
    for r in paper:
        k=key(r['day'],r['country'],r['league'],r['home'],r['away'])
        pindex.setdefault(k,[]).append(r)
        if r['score'] is None:continue
        if k not in bykey:
            d,ct,lg,h,a=k;bykey[k]=dict(day=d,country=ct,league=lg,home=h,away=a,score=r['score'],scores=[r['score']],sources=[r['kind']+' grade evidence'])
        else:
            row=bykey[k];row['scores']=sorted(set(row['scores']+[r['score']]))
            row['score']=row['scores'][0] if len(row['scores'])==1 else None
            row['sources']=sorted(set(row['sources']+[r['kind']+' grade evidence']))
    rows=sorted(bykey.values(),key=lambda r:(r['day'],r['country'],r['league'],r['home']),reverse=True)
    allcountries=sorted({r['country'] for r in rows}|{r['country'] for r in paper})
    allleagues=sorted({r['league'] for r in rows+paper if not countries or r['country']==countries})
    def opt(value,label,selected):return '<option value="'+e(value)+'"'+(' selected' if value==selected else '')+'>'+e(label)+'</option>'
    def table(headers,body):return '<div class="scroll"><table><thead><tr>'+''.join('<th>'+e(v)+'</th>' for v in headers)+'</tr></thead><tbody>'+''.join('<tr>'+''.join('<td>'+e(v)+'</td>' for v in r)+'</tr>' for r in body)+'</tbody></table></div>'
    labels=(('today','Today'),('yesterday','Yesterday'),('week','This week (Monday to today)'),('last_week','Last week'),('7','Last 7 days'),('14','Last 14 days'),('30','Last 30 days'),('custom','Custom dates'))
    out+='<section class="panel"><h2>Find previous results</h2><form method="get" action="/match-results"><label>Period <select name="period">'+''.join(opt(v,l,period) for v,l in labels)+'</select></label> <label>From <input type="date" name="from" value="'+start.isoformat()+'"></label> <label>To <input type="date" name="to" value="'+end.isoformat()+'"></label> <label>Country <select name="country">'+opt('','All countries',countries)+''.join(opt(v,v,countries) for v in allcountries)+'</select></label> <label>League <select name="league">'+opt('','All leagues',league)+''.join(opt(v,v,league) for v in allleagues)+'</select></label> <button>Show results</button></form><p class="muted">Custom dates apply when Custom dates is selected. Archive calendar dates are source dates; paper fixture dates and range presets use Nigeria time.</p></section>'
    out+='<section class="panel"><h2>Result sources</h2><form method="post" action="/match-results-refresh"><input type="hidden" name="token" value="'+e(c.token)+'"><button>Refresh current-season results</button></form><p>Football-Data.co.uk European current-season archive refreshes every three hours while the server runs'+(' (automatic refresh disabled)' if os.environ.get('MATCH_RESULTS_AUTO_REFRESH','1')=='0' else '')+'. Brazilian and expanded leagues use existing local archives; Ethiopian results use the separate reconciliation cycle. Archives may lag or omit matches; nothing is invented.</p><p>Last successful current-season archive retrieval: '+e(last.astimezone(DAILY_TWO_TZ).strftime('%d %b %Y %H:%M WAT') if last else 'Not yet retrieved')+'</p>'
    if notes:out+='<details><summary>Source notes / unavailable data ('+str(len(notes))+')</summary><ul>'+''.join('<li>'+e(x)+'</li>' for x in notes)+'</ul></details>'
    latest={}
    for r in rows:latest[(r['country'],r['league'])]=max(latest.get((r['country'],r['league']),date.min),r['day'])
    out+='<details><summary>Latest available score date by league</summary>'+table(('Country','League','Latest date'),[(ct,lg,d.isoformat()) for (ct,lg),d in sorted(latest.items())])+'</details></section>'
    def match(r):return start<=r['day']<=end and (not countries or r['country']==countries) and (not league or r['league']==league)
    chosen=[r for r in rows if match(r)];normal=[r for r in chosen if r['score'] is not None]
    over=sum(sum(r['score'])>=2 for r in normal);draws=sum(r['score'][0]==r['score'][1] for r in normal)
    out+='<section class="panel"><h2>Results · '+e(start.strftime('%d %b %Y')+' – '+end.strftime('%d %b %Y'))+'</h2>'+pro_tiles([('Available score records',len(normal)),('Score conflicts held',len(chosen)-len(normal)),('Over 1.5 outcomes',over),('Draw outcomes',draws)])
    out+='<p class="muted">Market columns describe actual outcomes, not bets or predicted wins. Archive scores are source-reported. Date/team matches are candidates, not automatic grades.</p>'
    body=[]
    for r in chosen[(page-1)*RESULTS_PAGE_SIZE:page*RESULTS_PAGE_SIZE]:
        score=r['score'];ps=pindex.get((r['day'],r['country'],r['league'],r['home'],r['away']),[])
        linked='; '.join(sorted({v['kind'] for v in ps}))+' · see paper journal' if ps else 'No linked paper record'
        if score is None:sc='Conflict: '+', '.join(f'{h}–{a}' for h,a in r['scores']);o=w=d='Held'
        else:
            h,a=score;sc=f'{h}–{a}';o='Yes' if h+a>=2 else 'No';w='Home' if h>a else 'Away' if h<a else 'Neither';d='Yes' if h==a else 'No'
        body.append((r['day'].strftime('%d %b %Y'),r['country']+' / '+r['league'],r['home']+' vs '+r['away'],sc,o,w,d,'; '.join(r['sources']),linked))
    out+=table(('Date','Country / league','Fixture','Final score','Over 1.5','Straight win','Draw','Source','Paper link candidate'),body) if body else '<p>No source-reported completed matches for this range and filter. Refresh the archive or select an earlier period.</p>'
    args=dict(period=period,**{'from':start.isoformat(),'to':end.isoformat()},country=countries,league=league)
    pages=max(1,(len(chosen)+RESULTS_PAGE_SIZE-1)//RESULTS_PAGE_SIZE)
    out+='<p>Page '+str(page)+' of '+str(pages)+' · '+str(len(chosen))+' available records</p>'
    if page>1:out+='<a class="btn secondary" href="/match-results?'+e(urlencode(dict(args,page=page-1)))+'">Previous</a> '
    if page<pages:out+='<a class="btn secondary" href="/match-results?'+e(urlencode(dict(args,page=page+1)))+'">Next</a>'
    out+='</section><section class="panel"><h2>Daily 2 Odds performance</h2><p>Fully graded all-leg slips only; calendar periods include all leagues, independent of the result filter. Pending slips are excluded from the hit-rate denominator.</p>'
    today=daily_two_day(now)
    out+=table(('Period','Recorded slips','Fully graded','All legs correct','Observed hit rate'),[(title,*results_slip_metrics(slips,grades,lo,hi)) for title,lo,hi in [('Today',today,today),('This week',today-timedelta(days=today.weekday()),today),('This month',today.replace(day=1),today),('Selected date range',start,end)]])
    out+='</section><section class="panel"><h2>Recorded forecasts in this range</h2><p>Only original pre-kickoff paper records. No retrospective predictions. Draw probabilities are not categorical draw picks; original market observations include all outcomes, not selected bets.</p><p><a href="/analytics">Original performance & calibration</a> · <a href="/daily-two">Daily 2 Odds grading</a> · <a href="/draw-intelligence-results">Draw grading</a> · <a href="/draw-intelligence-ethiopia">Ethiopia results</a></p>'
    ps=sorted((r for r in paper if match(r)),key=lambda r:(r['day'],r['kind'],r['eid']),reverse=True)
    out+='<p>'+str(len(ps))+' recorded market observations in range'+(' · showing latest 200' if len(ps)>200 else '')+'</p>'
    def candidate(r):
        row=bykey.get(key(r['day'],r['country'],r['league'],r['home'],r['away']))
        if row is None:return 'No matching score candidate'
        if row['score'] is None:return 'Score conflict held'
        h,a=row['score']
        outcome=h+a>=2 if r['market']=='over15' else h>a if r['market']=='home_win' else a>h if r['market']=='away_win' else h==a
        return f'{h}–{a} · '+('Market occurred' if outcome else 'Market did not occur')+' (candidate only)'
    out+=table(('Date','Fixture','Journal','Market','Predicted probability','Source result candidate','Recorded final score','Recorded outcome / status'),[(r['day'].strftime('%d %b %Y'),r['home']+' vs '+r['away'],r['kind'],r['market'],f'{r["prob"]:.1%}',candidate(r),f'{r["score"][0]}–{r["score"][1]}' if r['score'] is not None else '—',r['status']) for r in ps[:200]]) if ps else '<p>No recorded forecasts for this range.</p>'
    return out+'</section></main></body></html>'


def results_self_test():
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    from urllib.parse import urlencode
    from http.client import HTTPConnection
    import io,zipfile
    now=datetime(2026,12,18,19,tzinfo=UTC)
    header='Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR\n'
    def archive(extra=''):
        b=io.BytesIO()
        with zipfile.ZipFile(b,'w') as z:
            z.writestr('E0.csv',header+'E0,14/12/2026,Alpha,Beta,2,1,H\nE0,15/12/2026,Conflict,Other,1,0,H\n'+extra)
            z.writestr('SP1.csv',header+'SP1,17/12/2026,Uno,Dos,1,1,D\nSP1,18/12/2026,Tres,Cuatro,0,1,A\nSP1,19/12/2026,Tomorrow,Team,,,\n')
        return b.getvalue()
    raw=archive();rows,missing=results_archive_rows(raw,'2627',now)
    assert len(rows)==4 and 'D1' in missing
    try:results_archive_rows(archive('E0,19/12/2026,Future,Team,1,0,H\n'),'2627',now)
    except ValueError:pass
    else:raise AssertionError('Future result admitted')
    try:results_archive_rows(archive('E0,18/12/2026,Bad,Team,1,1,H\n'),'2627',now)
    except ValueError:pass
    else:raise AssertionError('Score conflict admitted')
    assert results_date_range(now,{})[:2]==(date(2026,12,14),date(2026,12,18))
    assert results_date_range(now,{'period':'last_week'})[:2]==(date(2026,12,7),date(2026,12,13))
    assert results_date_range(now,{'period':'custom','from':'2026-11-01','to':'2026-11-05'})[:2]==(date(2026,11,1),date(2026,11,5))
    with TemporaryDirectory() as t:
        root=Path(t);(root/'data').mkdir();c=v3.Centre(root)
        with closing(sqlite3.connect(c.db)) as db:
            db.execute('CREATE TABLE team_matches(event_id,competition,home_team,away_team,home_goals,away_goals,kickoff_utc,source)')
            db.executemany('INSERT INTO team_matches VALUES(?,?,?,?,?,?,?,?)',[
              ('1','Premier League','Alpha','Beta',2,1,'2026-12-14T00:00:00','football-data.co.uk'),
              ('2','Premier League','Conflict','Other',0,1,'2026-12-15T00:00:00','football-data.co.uk'),
              ('3','Campeonato Brasileiro Série A','A','B',0,0,'2026-12-13T00:00:00','football-data.org')]);db.commit()
        before=c.db.read_bytes()
        assert 'refreshed' in results_refresh(root,fetch=lambda s:raw,clock=lambda:now)
        assert 'cooldown' in results_refresh(root,fetch=lambda s:(_ for _ in ()).throw(AssertionError('unexpected fetch')),clock=lambda:now)
        later=now+timedelta(hours=4)
        assert 'failed' in results_refresh(root,fetch=lambda s:b'bad zip',clock=lambda:later)
        cached,notes,last=results_cached(root,later)
        assert len(cached)==4 and last==now and any('failed' in n for n in notes)
        found,notes,last=results_rows(c,later)
        assert len(found)==5 and sum(x['score'] is None for x in found)==1
        assert len(next(x for x in found if x['home']=='Alpha')['sources'])==2
        assert any(x['country']=='Brazil' and x['score']==(0,0) for x in found)
        demo=dict(day=date(2026,12,14),country='England',league='Premier League',home='Alpha',away='Beta',eid='x',kind='Daily 2 Odds',market='over15',prob=.8,status='Awaiting verified result',score=None)
        with patch(__name__+'.results_journals',return_value=([demo],{}, {},[])):
            html=results_page(c,now=later)
            assert '14 Dec 2026' in html and 'Alpha vs Beta' in html and 'Uno vs Dos' in html and 'Conflict:' in html
            assert 'Awaiting verified result' in html and 'No linked paper record' in html and 'N/A' in html and '2–1 · Market occurred (candidate only)' in html
            assert 'Uno vs Dos' not in results_page(c,{'country':'England'},later)
            assert 'A vs B' in results_page(c,{'period':'last_week'},later)
        slip={'day':'2026-12-14','legs':[{'event_id':'a','market':'over15'},{'event_id':'b','market':'home_win'}]}
        assert results_slip_metrics({'2026-12-14':slip},{},date(2026,12,14),date(2026,12,18))==(1,0,0,'N/A')
        gs={('2026-12-14','a'):dict(hg=1,ag=1),('2026-12-14','b'):dict(hg=2,ag=1)}
        assert results_slip_metrics({'2026-12-14':slip},gs,date(2026,12,14),date(2026,12,18))==(1,1,1,'100.0%')
        server=ThreadingHTTPServer(('127.0.0.1',0),BaseHTTPRequestHandler);server.RequestHandlerClass=handler(c,server.server_port)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        def req(method,path,fields=None,origin=None):
            conn=HTTPConnection('127.0.0.1',server.server_port,timeout=10)
            headers={'Content-Type':'application/x-www-form-urlencoded'}
            if origin:headers['Origin']=origin
            try:
                conn.request(method,path,None if fields is None else urlencode(fields),headers)
                resp=conn.getresponse();return resp.status,resp.read().decode()
            finally:conn.close()
        try:
            with patch(__name__+'.utc',return_value=later),patch(__name__+'.results_refresh',return_value='Refreshed synthetic archive') as refresh:
                status,body=req('GET','/match-results?period=week&country=Spain')
                assert status==200 and 'Uno vs Dos' in body and 'Alpha vs Beta' not in body and 'href="/match-results" class="active"' in body
                assert req('GET','/match-results?period=custom&from=2026-12-20&to=2026-12-21')[0]==409
                assert req('POST','/match-results-refresh',{'token':'bad'})[0]==409
                assert req('POST','/match-results-refresh',{'token':c.token},'http://evil.example')[0]==403
                assert not refresh.called
                assert req('POST','/match-results-refresh',{'token':c.token})[0]==200 and refresh.call_count==1
        finally:server.shutdown();server.server_close();thread.join()
        assert c.db.read_bytes()==before
    print('Match Results tests passed: previous date ranges, multi-league score parsing, future and conflict rejection, archive deduplication, retained cache on failed refresh, separate pending/graded paper metrics, league filters, actual HTTP origin/token checks and unchanged production DB.')


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__); g=p.add_mutually_exclusive_group(required=True); g.add_argument('--self-test',action='store_true'); g.add_argument('--serve',action='store_true'); g.add_argument('--draw-league-audit',action='store_true',help='Read-only local draw league intelligence'); g.add_argument('--draw-watchlist-backtest',action='store_true',help='Read-only North African draw model comparison'); g.add_argument('--draw-history-download',action='store_true',help='Download nine historical API-Football seasons to isolated archive'); g.add_argument('--draw-history-report',action='store_true',help='Read-only API-Football historical evidence report'); g.add_argument('--draw-advanced-backtest',action='store_true',help='Read-only advanced chronological draw model comparison'); g.add_argument('--draw-statistics-audit',action='store_true',help='Read-only nine-fixture API-Football statistics coverage audit'); g.add_argument('--draw-africa-backtest',action='store_true',help='Read-only Gambia Ethiopia Kenya historical comparison'); g.add_argument('--draw-rsssf-audit',action='store_true',help='Read-only RSSSF historical snapshot and club identity review'); g.add_argument('--draw-rsssf-backtest',action='store_true',help='Read-only unchanged-model 2025/26 RSSSF transfer test'); g.add_argument('--draw-ethiopia-cycle',action='store_true',help='Refresh Ethiopia sources and process isolated paper journal once'); g.add_argument('--draw-ethiopia-current',action='store_true',help='Read-only reconciliation of reviewed December Ethiopia sources'); g.add_argument('--draw-ethiopia-audit',action='store_true',help='Read-only Ethiopia neutral-venue source-only comparison'); p.add_argument('--port',type=int,default=8770); a=p.parse_args()
    if a.self_test: self_test(); private_self_test(); professional_self_test(); draw_self_test(); league_audit_self_test(); watchlist_self_test(); draw_api_self_test(); advanced_draw_self_test(); intel_self_test(); intel_grade_self_test(); intel_scoreline_self_test(); intel_cal_v2_self_test(); draw_statistics_self_test(); draw_africa_self_test(); draw_rsssf_self_test(); draw_rsssf_backtest_self_test(); draw_eth_self_test(); eth_current_self_test(); eth_auto_self_test(); daily_two_self_test(); results_self_test()
    elif a.draw_ethiopia_cycle:
        try:
            r=eth_auto_cycle(ROOT,ROOT/'data'/'real_football.db',force=True);print('Ethiopia paper-only cycle:',r)
            sys.exit(1 if r['error'] else 0)
        except (ValueError,RuntimeError,sqlite3.Error,OSError,ImportError,KeyError,TypeError) as exc:
            print('STOPPED:',str(exc));sys.exit(1)
    elif a.draw_ethiopia_current:
        try: sys.exit(run_eth_current(ROOT))
        except (ValueError,RuntimeError,sqlite3.Error,OSError,ImportError,KeyError,TypeError) as exc:
            print('STOPPED:',str(exc)); sys.exit(1)
    elif a.draw_ethiopia_audit:
        try: sys.exit(run_draw_eth_audit(ROOT))
        except (ValueError,RuntimeError,sqlite3.Error,OSError,ImportError,KeyError,TypeError) as exc:
            print('STOPPED:',str(exc)); sys.exit(1)
    elif a.draw_rsssf_backtest:
        try: sys.exit(run_draw_rsssf_backtest(ROOT))
        except (ValueError,RuntimeError,sqlite3.Error,OSError,ImportError,KeyError,TypeError) as exc:
            print('STOPPED:',str(exc)); sys.exit(1)
    elif a.draw_rsssf_audit:
        try: sys.exit(run_draw_rsssf_audit(ROOT))
        except (ValueError,RuntimeError,sqlite3.Error,OSError,ImportError,KeyError,TypeError) as exc:
            print('STOPPED:',str(exc)); sys.exit(1)
    elif a.draw_africa_backtest:
        try: sys.exit(run_draw_africa_backtest(ROOT))
        except (ValueError,RuntimeError,sqlite3.Error,OSError,ImportError,KeyError,TypeError) as exc:
            print('STOPPED:',str(exc)); sys.exit(1)
    elif a.draw_statistics_audit:
        try: sys.exit(draw_statistics_audit(ROOT))
        except (ValueError,RuntimeError,sqlite3.Error,OSError,ImportError,KeyError,TypeError) as exc:
            print('STOPPED:',str(exc)); sys.exit(1)
    elif a.draw_advanced_backtest:
        try: sys.exit(run_advanced_draw(ROOT))
        except (ValueError,RuntimeError,sqlite3.Error,OSError,ImportError,KeyError,TypeError) as exc:
            print("STOPPED:",str(exc)); sys.exit(1)
    elif a.draw_history_download or a.draw_history_report:
        try: sys.exit(draw_api_download(ROOT) if a.draw_history_download else draw_api_report(ROOT))
        except (ValueError,RuntimeError,sqlite3.Error,OSError,ImportError,KeyError,TypeError) as exc:
            print("STOPPED:",str(exc)); sys.exit(1)
    elif a.draw_watchlist_backtest:
        try: sys.exit(run_watchlist_backtest(ROOT))
        except (ValueError,RuntimeError,sqlite3.Error,OSError,ImportError,KeyError,TypeError) as exc:
            print("STOPPED:",str(exc)); sys.exit(1)
    elif a.draw_league_audit: sys.exit(run_draw_league_audit(ROOT))
    else:
        require(1024<=a.port<=65535,'Invalid port'); c=v3.Centre(ROOT)
        print('Dashboard source: '+str(Path(__file__).resolve())+'\nV3 dependency: '+str(Path(v3.__file__).resolve()),flush=True)
        c.startup_hashes=fingerprints(ROOT); dependencies(); require(c.startup_hashes==fingerprints(ROOT),'Source changed during startup')
        with ThreadingHTTPServer(('127.0.0.1',a.port),handler(c,a.port)) as s:
            print(f'Control Centre {REPAIR_VERSION}: http://127.0.0.1:{a.port}/ | Ctrl+C to stop',flush=True)
            eth_stop=threading.Event();eth_thread=None
            if os.environ.get('ETHIOPIA_AUTO_REFRESH','1')!='0':
                eth_thread=threading.Thread(target=eth_auto_worker,args=(c.root,c.db,eth_stop),daemon=True,name='ethiopia-paper-refresh')
                eth_thread.start()
            result_stop=threading.Event();result_thread=None
            if os.environ.get('MATCH_RESULTS_AUTO_REFRESH','1')!='0':
                result_thread=threading.Thread(target=results_worker,args=(c.root,result_stop),daemon=True,name='match-results-refresh')
                result_thread.start()
            try: s.serve_forever()
            except KeyboardInterrupt: pass
            finally:
                eth_stop.set();result_stop.set()
                if result_thread:result_thread.join(timeout=5)
                if eth_thread:eth_thread.join(timeout=5)
        c.wait()
