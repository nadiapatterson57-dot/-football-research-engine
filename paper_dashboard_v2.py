"""Professional local paper research dashboard. Read-only, no external assets.
Requires the existing paper_dashboard.py; does not replace it.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone, date
from hashlib import sha256
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlencode, urlsplit

sys.dont_write_bytecode = True
import paper_dashboard as base

ROOT = Path(__file__).resolve().parent
DB = ROOT / 'data' / 'real_football.db'
EXTRA = ('home_team','away_team','explanation','fixture_updated_at','category_id','tournament_id')
STATUS_GRADED = 'Recorded grades (not independently verified)'
PAGE_SIZE = 20

def e(x): return escape(str(x if x is not None else 'N/A'), quote=True)
def number(x): return 'N/A' if x is None else f'{x:,}'
def pc(x): return base.pct(x) if base.prob(x) else 'N/A'
def dec(x): return base.fmt(x)
def short_time(x):
    t=base.utc(x)
    return t.strftime('%d %b %Y, %H:%M UTC') if t else 'N/A'

def read_db(path):
    # One consistent SQLite read snapshot; do not import production model.
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=10)) as con:
        con.row_factory=sqlite3.Row
        con.execute('PRAGMA query_only=ON'); con.execute('BEGIN')
        tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        counts={t:con.execute('SELECT COUNT(*) FROM '+t).fetchone()[0] if t in tables else None for t in ('team_matches','predictions_log','paper_predictions')}
        if 'paper_predictions' not in tables: return counts,[]
        cols={r[1] for r in con.execute('PRAGMA table_info(paper_predictions)')}
        if not set(base.FIELDS)<=cols: raise ValueError('Unexpected paper_predictions schema')
        fields=(*base.FIELDS,*(c for c in EXTRA if c in cols))
        return counts,[dict(r) for r in con.execute('SELECT '+','.join(fields)+' FROM paper_predictions ORDER BY event_id,model_version,market')]

def cohorts(rows,now):
    groups=defaultdict(list)
    for r in rows: groups[r['event_id'],r['model_version']].append(r)
    out=[]
    for (eid,version),rs in groups.items():
        first=rs[0]; t=base.utc(first['kickoff_utc'])
        out.append(dict(eid=eid,version=version,rows=rs,first=first,stamp=t,day=t.date().isoformat() if t else '',status=base.validate_group(rs,now),markets={r['market']:r for r in rs}))
    return sorted(out,key=lambda c:(c['stamp'] or datetime.max.replace(tzinfo=timezone.utc),str(c['eid']),str(c['version'])))

def day_value(x):
    try: return date.fromisoformat(x).isoformat() if len(x)==10 else ''
    except (ValueError,TypeError): return ''

def filters(query):
    q=parse_qs(query,keep_blank_values=True,max_num_fields=20)
    get=lambda k:q.get(k,[''])[0][:160]
    try: page=max(1,min(100000,int(get('page') or '1')))
    except ValueError: page=1
    return dict(q=get('q').strip(),league=get('league'),model=get('model'),status=get('status'),start=day_value(get('start')),end=day_value(get('end')),market=get('market') if get('market') in base.MARKETS else 'over15',page=page)

def status_key(s):
    return 'review' if s.startswith('Review:') else {'Scheduled future':'future','Awaiting result verification':'pending',STATUS_GRADED:'graded'}.get(s,'review')

def select(cs,f):
    result=[]
    for c in cs:
        r=c['first']; hay=' '.join(str(v or '') for v in (c['eid'],r['canonical_home'],r['canonical_away'],r.get('home_team'),r.get('away_team'),r['competition_key'])).casefold()
        if f['q'].casefold() not in hay: continue
        if f['league'] and r['competition_key']!=f['league']: continue
        if f['model'] and c['version']!=f['model']: continue
        if f['status'] and status_key(c['status'])!=f['status']: continue
        if f['start'] and (not c['day'] or c['day']<f['start']): continue
        if f['end'] and (not c['day'] or c['day']>f['end']): continue
        result.append(c)
    return result

def href(f,**kw):
    d={**f,**kw}; return '/?'+urlencode({k:v for k,v in d.items() if v})

def options(items,chosen):
    return ''.join(f'<option value="{e(v)}"'+(' selected' if v==chosen else '')+f'>{e(label)}</option>' for v,label in items)

def table(headers,rows):
    return '<div class="table-wrap"><table><thead><tr>'+''.join('<th scope="col">'+e(h)+'</th>' for h in headers)+'</tr></thead><tbody>'+(''.join('<tr>'+''.join('<td>'+e(v)+'</td>' for v in r)+'</tr>' for r in rows) or f'<tr><td colspan="{len(headers)}" class="empty">No matching observations</td></tr>')+'</tbody></table></div>'

def panel(title,subtitle,body,ident=''):
    return f'<section class="panel" id="{e(ident)}"><div class="panel-head"><h2>{e(title)}</h2><p>{e(subtitle)}</p></div>{body}</section>'

def card(label,value,sub):
    return f'<article class="kpi"><span>{e(label)}</span><strong>{e(value)}</strong><small>{e(sub)}</small></article>'

def bar(label,n,total):
    w=100*n/total if total else 0
    return f'<div class="bar-row"><div><span>{e(label)}</span><b>{number(n)} / {number(total)}</b></div><div class="track"><i style="width:{w:.4f}%"></i></div></div>'

def status_html(s): return f'<span class="state {status_key(s)}">{e(s)}</span>'

def calibration(cs,market):
    bins=defaultdict(list)
    for c in cs:
        if c['status']!=STATUS_GRADED: continue
        r=c['markets'].get(market)
        if r and base.prob(r['predicted_prob']):
            p=r['predicted_prob']; bins[min(9,int(p*10))].append((p,int(r['result']=='win')))
    return [(i,len(v),sum(p for p,y in v)/len(v),sum(y for p,y in v)/len(v)) for i,v in sorted(bins.items())]

def calibration_chart(bins):
    if not bins: return '<div class="empty-state"><span class="empty-icon">↗</span><strong>Awaiting eligible graded results</strong><p>Calibration will compare recorded probabilities with observed outcomes. No simulated results are displayed.</p></div>'
    pts=''.join(f'<circle cx="{50+p*280:.2f}" cy="{220-y*190:.2f}" r="{4+min(n,100)/25:.1f}" fill="#087d70"><title>{n} observations; predicted {p:.1%}; observed {y:.1%}</title></circle>' for i,n,p,y in bins)
    grid=''.join(f'<line x1="50" x2="330" y1="{220-v*190}" y2="{220-v*190}" stroke="#dbe4eb"/><text x="44" y="{224-v*190}" text-anchor="end">{v:.0%}</text><text x="{50+280*v}" y="239" text-anchor="middle">{v:.0%}</text>' for v in (0,.25,.5,.75,1))
    return '<svg class="cal-chart" viewBox="0 0 360 270" role="img" aria-label="Calibration scatter plot">'+grid+'<line x1="50" y1="220" x2="330" y2="30" stroke="#8593a6" stroke-dasharray="5 5"/>'+pts+'<text x="190" y="262" text-anchor="middle">Mean predicted probability</text><text transform="translate(13 125) rotate(-90)" text-anchor="middle">Observed rate</text></svg>'+table(('Bin','N','Mean predicted','Observed'),[(f'{i*10}–{(i+1)*10}%',n,pc(p),pc(y)) for i,n,p,y in bins])

def fixture_details(c):
    r=c['first']; rows=[]
    for m in base.MARKETS:
        x=c['markets'].get(m)
        if not x: continue
        rows.append((base.LABELS[m],pc(x['predicted_prob']),pc(x['market_probability']) if base.valid_price(x) else 'N/A',f"{x['odds']:.2f}" if base.valid_price(x) else 'N/A',x['result'] or 'Unresolved',x.get('explanation') or 'N/A'))
    meta=[('Event ID',c['eid']),('Model',c['version']),('Canonical teams',f"{r['canonical_home']} / {r['canonical_away']}"),('Predicted at',short_time(r['predicted_at_utc'])),('History cutoff (exclusive)',r['history_cutoff']),('Result event ID',r['result_event_id']),('Graded at',short_time(r['graded_at_utc']))]
    return '<div class="detail-meta">'+''.join(f'<div><small>{e(k)}</small><div>{e(v)}</div></div>' for k,v in meta)+'</div>'+table(('Market','Model probability','Bookmaker probability','Recorded odds','Recorded outcome','Explanation'),rows)

def fixture_list(cs,f):
    pages=max(1,(len(cs)+PAGE_SIZE-1)//PAGE_SIZE); page=min(f['page'],pages); start=(page-1)*PAGE_SIZE
    items=[]
    for c in cs[start:start+PAGE_SIZE]:
        r=c['first']; p=c['markets'].get(f['market'],{}); home=r.get('home_team') or r['canonical_home']; away=r.get('away_team') or r['canonical_away']
        items.append(f'<details class="fixture"><summary><div><strong>{e(home)} <span class="versus">vs</span> {e(away)}</strong><small>{e(r["competition_key"])} · {e(short_time(r["kickoff_utc"]))}</small></div><div class="fixture-status">{status_html(c["status"])}</div><div class="fixture-prob"><small>{e(base.LABELS[f["market"]])}</small><b>{e(pc(p.get("predicted_prob")))}</b></div><span class="chevron">⌄</span></summary><div class="fixture-content">{fixture_details(c)}</div></details>')
    prev=f'<a class="btn secondary" href="{e(href(f,page=page-1))}#fixtures">Previous</a>' if page>1 else ''
    nxt=f'<a class="btn secondary" href="{e(href(f,page=page+1))}#fixtures">Next</a>' if page<pages else ''
    return (''.join(items) or '<div class="empty-state"><strong>No fixtures match these filters</strong><p>Clear filters to restore the full recorded cohort.</p></div>')+f'<div class="pagination"><span>{start+1 if cs else 0}–{min(start+PAGE_SIZE,len(cs))} of {len(cs)} cohorts</span><div>{prev}<span>Page {page} of {pages}</span>{nxt}</div></div>'

def evidence_status(root):
    # Local manifest metadata only; no claim that this is a completed workflow.
    folder=root/'data'/'history_batches'
    candidates=sorted((p for p in folder.iterdir() if p.is_dir() and re.fullmatch(r'\d{8}_\d{6}_\d{6}',p.name)),reverse=True) if folder.is_dir() else []
    if not candidates: return '<p class="muted">No saved historical batch found.</p>'
    p=candidates[0]
    try:
        if (p/'manifest.json').stat().st_size>20_000_000: raise ValueError('manifest too large')
        m=json.loads((p/'manifest.json').read_text(encoding='utf-8'))
        if m['batch_id']!=p.name or not isinstance(m['new_rows'],list) or not isinstance(m['new_canonical_names'],list): raise ValueError('invalid manifest')
        vals=[('Latest saved batch',p.name),('Download time',short_time(m['downloaded_at_utc'])),('History cutoff',m['cutoff']),('New rows at preview',len(m['new_rows'])),('Unfamiliar names at preview',len(m['new_canonical_names']))]
        return '<div class="detail-meta">'+''.join(f'<div><small>{e(k)}</small><div>{e(v)}</div></div>' for k,v in vals)+'</div><p class="muted">Manifest metadata only. Archive integrity, import status and workflow completion are not reverified here.</p>'
    except (OSError,ValueError,KeyError,TypeError): return '<p class="muted">Latest batch metadata unavailable or malformed. Run the historical auditor separately.</p>'

CSS='''
:root{--bg:#f3f6fa;--ink:#14253a;--muted:#5c6d80;--line:#e1e7ef;--nav:#102337;--accent:#087d70;--soft:#e8f5f2}*{box-sizing:border-box}html{scroll-behavior:smooth}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 "Segoe UI",system-ui,sans-serif}a{color:inherit}button,input,select{font:inherit}aside{width:228px;position:fixed;inset:0 auto 0 0;background:var(--nav);color:#d5e0ed;padding:28px 18px;display:flex;flex-direction:column;z-index:2}.brand{display:flex;gap:11px;align-items:center;color:white;font-size:17px;font-weight:700;line-height:1.2}.brand-icon{background:#0e8d7c;color:white;border-radius:12px;width:40px;height:40px;display:grid;place-items:center;font-size:23px}.brand small{display:block;color:#9eb4c6;font-size:11px;font-weight:500;margin-top:5px;letter-spacing:.05em}.nav-title{font-size:10px;text-transform:uppercase;letter-spacing:.14em;color:#8da5ba;margin:38px 10px 10px}.nav a{display:block;text-decoration:none;padding:11px 12px;margin:3px 0;border-radius:8px;font-weight:550}.nav a:hover,.nav a:focus{background:#23415a;color:white}.nav a:first-child{background:#23415a;color:white}.nav span{display:inline-block;width:24px;color:#7cd4c5}.side-foot{margin-top:auto;font-size:12px;color:#a9bdce;border-top:1px solid #345068;padding-top:16px}.side-foot b{display:block;color:#e0f0f4}.main{margin-left:228px;max-width:1800px;padding:30px 32px 50px}header{display:flex;justify-content:space-between;align-items:flex-start;gap:15px;margin-bottom:24px}.eyebrow{font-size:11px;color:var(--accent);text-transform:uppercase;font-weight:700;letter-spacing:.13em}h1{font-size:30px;letter-spacing:-.035em;line-height:1.15;margin:7px 0}h2{font-size:18px;letter-spacing:-.015em;margin:0}p{margin:6px 0}.muted,small,.panel-head p{color:var(--muted)}.top-actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap;justify-content:flex-end}.pill{border:1px solid #cfe5df;border-radius:50px;background:var(--soft);padding:6px 12px;font-weight:650;font-size:12px;color:#08665d;white-space:nowrap}.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;text-decoration:none;background:var(--accent);border:1px solid var(--accent);color:white;font-weight:650;border-radius:7px;padding:9px 14px;cursor:pointer;white-space:nowrap}.btn.secondary{background:white;border-color:var(--line);color:var(--ink)}.kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin-bottom:20px}.kpi,.panel,.filterbox{background:white;border:1px solid var(--line);border-radius:12px;box-shadow:0 2px 8px #172c4510}.kpi{padding:18px;min-height:116px}.kpi span{display:block;color:var(--muted);font-weight:600;font-size:12px}.kpi strong{display:block;font-size:29px;letter-spacing:-.04em;line-height:1.4;font-variant-numeric:tabular-nums}.kpi small{font-size:12px;display:block}.filterbox{padding:16px 18px;margin:0 0 20px}.filters{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;align-items:end}.filters label{display:flex;flex-direction:column;gap:5px;color:var(--muted);font-size:12px;font-weight:600;min-width:0}.filters input,.filters select{border:1px solid #d3dde8;border-radius:7px;padding:9px;background:white;color:var(--ink);width:100%;min-width:0;height:40px}.filters .actions{display:flex;gap:8px}.filter-title{display:flex;align-items:center;justify-content:space-between;margin-bottom:12px}.panel{padding:20px;margin-bottom:18px;scroll-margin-top:18px;min-width:0}.panel-head{margin-bottom:17px}.panel-head p{font-size:12px}.two{display:grid;grid-template-columns:1fr 1fr;gap:18px;align-items:start}.bar-row{margin:13px 0}.bar-row>div:first-child{display:flex;justify-content:space-between;gap:12px;font-size:13px;margin-bottom:5px}.bar-row b{font-size:12px;color:var(--muted);white-space:nowrap}.track{height:8px;background:#eaf0f5;border-radius:9px;overflow:hidden}.track i{display:block;height:100%;background:var(--accent);border-radius:9px}.state{display:inline-block;padding:4px 9px;border-radius:6px;font-size:11px;font-weight:650;background:#eef2f6;color:#475569}.state.future{background:#e7f2fb;color:#225c91}.state.pending,.state.review{background:#fff4e3;color:#88570d}.state.graded{background:var(--soft);color:#08665d}.fixture{border-top:1px solid var(--line)}.fixture summary{list-style:none;cursor:pointer;display:grid;grid-template-columns:minmax(0,1fr) 150px 95px 15px;gap:14px;align-items:center;padding:15px 2px}.fixture summary::-webkit-details-marker{display:none}.fixture summary:hover{background:#f7fafc}.fixture summary strong{font-size:14px}.fixture summary small{display:block;margin-top:3px;font-size:12px}.versus{font-weight:400;color:#8593a6}.fixture-prob{text-align:right;font-variant-numeric:tabular-nums}.fixture-prob b{font-size:18px}.chevron{color:var(--muted)}.fixture[open] .chevron{transform:rotate(180deg)}.fixture-content{padding:0 4px 16px}.detail-meta{display:grid;grid-template-columns:repeat(auto-fit,minmax(155px,1fr));gap:10px;margin-bottom:13px}.detail-meta>div{padding:10px;border-radius:6px;background:#f5f8fb;overflow-wrap:anywhere}.detail-meta small{display:block;font-size:11px}.table-wrap{overflow:auto;border:1px solid var(--line);border-radius:8px}table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:12px}th{text-align:left;background:#f1f5f9;color:#52657a;font-size:11px;white-space:nowrap}td,th{padding:11px 12px;border-bottom:1px solid var(--line);vertical-align:top}td{min-width:64px}td:first-child{white-space:nowrap}tr:last-child td{border-bottom:0}.empty,.empty-state{color:var(--muted);text-align:center}.empty-state{padding:38px 15px;background:#f7f9fc;border:1px dashed #d5dfe9;border-radius:9px}.empty-state strong{display:block;color:var(--ink);font-size:15px}.empty-icon{display:block;font-size:28px;color:#7a9baa}.pagination,.pagination>div{display:flex;align-items:center;gap:10px;flex-wrap:wrap}.pagination{justify-content:space-between;color:var(--muted);font-size:12px;margin-top:16px}.cal-chart{width:100%;max-width:420px;display:block;margin:auto}.cal-chart text{font-size:10px;fill:#536578}.note{border-left:3px solid #8ca5b9;padding:10px 14px;background:#eaf0f5;border-radius:4px;font-size:12px;color:#42586d;margin:18px 0}.hash{font-family:monospace;font-size:11px;overflow-wrap:anywhere;max-width:300px;display:inline-block}.fold{margin-top:12px}.fold>summary{cursor:pointer;font-weight:650;padding:8px 0}.footer{color:var(--muted);font-size:12px;margin-top:20px}a:focus-visible,summary:focus-visible,button:focus-visible,input:focus-visible,select:focus-visible{outline:2px solid #087d70;outline-offset:2px}@media(max-width:1150px){.main{padding:24px}.kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.filters{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:760px){aside{position:static;width:auto;padding:15px}.nav-title,.side-foot{display:none}.nav{display:flex;flex-wrap:wrap;margin-top:12px}.nav a{padding:7px 9px;font-size:12px}.main{margin-left:0;padding:16px}.two{grid-template-columns:1fr}header{flex-direction:column}.top-actions{justify-content:start}.fixture summary{grid-template-columns:minmax(0,1fr) 80px 14px;gap:8px}.fixture-status{grid-row:2;grid-column:1}.fixture-prob{grid-column:2;grid-row:1}.chevron{grid-column:3;grid-row:1}.panel{padding:14px}h1{font-size:25px}}@media(max-width:420px){.filters{grid-template-columns:1fr}.kpi{padding:12px}.kpi strong{font-size:23px}}
'''

def render(counts,rows,now,f,root=ROOT):
    allcs=cohorts(rows,now); cs=select(allcs,f); filtered=[r for c in cs for r in c['rows']]; d=base.analyze(counts,filtered,now)
    status=Counter(status_key(c['status']) for c in cs); total=len(cs); global_n=len(rows)
    models=sorted({str(c['version']) for c in allcs}); leagues=sorted({str(c['first']['competition_key']) for c in allcs})
    controls='<form method="get" action="/" class="filters">'+f'<label>Search teams or event ID<input name="q" value="{e(f["q"])}" placeholder="e.g. Napoli"></label>'
    for name,label,items in [('league','Competition',[('', 'All competitions')]+[(v,v) for v in leagues]),('model','Model',[('', 'All models')]+[(v,v) for v in models]),('status','Cohort status',[('','All statuses'),('future','Scheduled future'),('pending','Awaiting verification'),('graded','Recorded grades'),('review','Needs review')]),('market','Display / calibration market',list(base.LABELS.items()))]:
        controls+=f'<label>{e(label)}<select name="{name}">{options(items,f[name])}</select></label>'
    controls+=f'<label>Kickoff from (UTC)<input name="start" type="date" value="{e(f["start"])}"></label><label>Kickoff through (UTC)<input name="end" type="date" value="{e(f["end"])}"></label><div class="actions"><button class="btn" type="submit">Apply filters</button><a class="btn secondary" href="/">Reset</a></div></form>'
    status_body=''.join(bar(label,status[k],total) for k,label in [('future','Scheduled future'),('pending','Awaiting result verification'),('graded','Recorded grades'),('review','Needs review')])
    schedule=Counter(c['day'] for c in cs if c['stamp'] and c['stamp']>now and status_key(c['status'])=='future'); days=sorted(schedule.items()); top=days[:14]; max_n=max(schedule.values(),default=0)
    schedule_body=''.join(f'<div class="bar-row"><div><span>{e(date.fromisoformat(day).strftime("%a, %d %b"))}</span><b>{n}</b></div><div class="track"><i style="width:{100*n/max_n:.3f}%"></i></div></div>' for day,n in top) or '<div class="empty-state"><strong>No upcoming cohorts in this view</strong></div>'
    if len(days)>14: schedule_body+=f'<p class="muted">First 14 scheduled dates shown; {len(days)-14} later dates omitted.</p>'
    price_body=''.join(bar(base.LABELS[m],sum(base.valid_price(r) for r in filtered if r['market']==m),sum(r['market']==m for r in filtered)) for m in base.MARKETS)
    _,sections=base.sections(d); lookup={name:(cols,rr) for name,cols,rr in sections}
    # Keep matched-sample metrics from V1, do not compare unmatched samples.
    marketcols,marketrows=lookup['Market performance']; marketbody=table(marketcols,[tuple(dec(x) for x in r) for r in marketrows])
    leaguecols,leaguerows=lookup['Competition performance']; leaguebody=table(leaguecols,[tuple(dec(x) for x in r) for r in leaguerows])
    prov=''
    for k,n in sorted(d['provenance'].items(),key=lambda x:str(x[0])):
        version,*hashes=k
        prov+=f'<details class="fold"><summary>{e(version)} · {number(n)} observations · identity {e(str(hashes[1])[:12])}…</summary>'+''.join(f'<div><small>{e(label)} </small><code class="hash">{e(h)}</code></div>' for label,h in zip(('Model','Identity','Aliases','History'),hashes))+'</details>'
    calib=calibration_chart(calibration(cs,f['market']))
    kpis=''.join([card('Historical records',number(counts['team_matches']),'Entire database'),card('Paper observations',number(d['observations']),f'{number(global_n)} total recorded'),card('Fixture / model cohorts',number(total),f'{number(d["events"])} distinct fixtures in view'),card('Eligible graded observations',number(d['graded']),f'{status["graded"]} recorded-grade cohorts'),card('Priced observations',number(d['priced']),f'{d["priced"]/d["observations"]:.1%} of view' if d['observations'] else 'N/A'),card('Scheduled future',number(status['future']),'Cohorts in view'),card('Awaiting verification',number(status['pending']),'No automatic grades'),card('Legacy logs',number(counts['predictions_log']),'Preserved · entire database')])
    nav=''.join(f'<a href="#{key}"><span>{icon}</span>{label}</a>' for key,icon,label in [('overview','▦','Overview'),('fixtures','▤','Fixtures'),('performance','◫','Performance'),('calibration','↗','Calibration'),('competitions','≡','Competitions'),('provenance','◇','Evidence & provenance')])
    return '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Football Research | Paper Dashboard V2</title><style>'+CSS+'</style></head><body><aside><div class="brand"><div class="brand-icon">◉</div><div>Football Research<small>ANALYTICS / V2</small></div></div><div class="nav-title">Workspace</div><nav class="nav" aria-label="Dashboard sections">'+nav+'</nav><div class="side-foot"><b>Local research mode</b>Read-only · paper observations<br>Scheduling not managed here</div></aside><main class="main" id="overview"><header><div><div class="eyebrow">Model monitoring workspace</div><h1>Performance overview</h1><p class="muted">Snapshot: '+e(short_time(now.isoformat()))+' · Recorded paper predictions, not live odds</p></div><div class="top-actions"><span class="pill">● Read-only</span><a class="btn secondary" href="'+e(href(f))+'">↻ Refresh</a></div></header><div class="kpis">'+kpis+'</div><section class="filterbox"><div class="filter-title"><h2>Explore recorded data</h2><small>'+number(total)+' of '+number(len(allcs))+' cohorts</small></div>'+controls+'</section><div class="two">'+panel('Cohort status','Grouped by event and model version',status_body)+panel('Upcoming kickoff dates','UTC · recorded future cohorts, not a live fixture feed',schedule_body)+'</div>'+panel('Fixture explorer','Expand a fixture to inspect its original probabilities, prices and provenance. '+base.LABELS[f['market']]+' is displayed in the summary.',fixture_list(cs,f),'fixtures')+'<div class="two">'+panel('Market price coverage','Valid stored odds and de-vigged probabilities',price_body)+panel('Probability calibration',base.LABELS[f['market']]+' · eligible recorded grades only',calib,'calibration')+'</div>'+panel('Market performance','All metrics use eligible recorded grades; bookmaker comparisons use matched samples.',marketbody,'performance')+panel('Competition performance','Filtered cohorts · expand to see each league and market','<details class="fold"><summary>Show competition breakdown</summary>'+leaguebody+'</details>','competitions')+panel('Evidence & provenance','Source fingerprints are recorded with each observation.',prov or '<p class="muted">No matching provenance records.</p>','provenance')+panel('Historical update evidence','Latest saved local manifest; not a workflow success indicator.',evidence_status(root))+f'<p class="note">{e(base.NOTE)} All filters apply to recorded cohorts; historical and legacy counts remain database-wide. Dates are UTC. No automatic grading, booking or Telegram operations.</p><div class="footer">Paper Dashboard V2 · Localhost only · No external assets or requests</div></main></body></html>'

def serve(port,path):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            # Only the dashboard; no file access or write endpoints.
            try:
                parsed=urlsplit(self.path)
                if parsed.path not in ('/','/index.html'): self.send_error(404); return
                if len(self.path)>4096: self.send_error(414); return
                body=render(*read_db(path),datetime.now(timezone.utc),filters(parsed.query)).encode('utf-8'); code=200
            except Exception as exc:
                print('Dashboard error:',repr(exc),flush=True); body=b'Dashboard unavailable. See the local terminal for details.'; code=500
            self.send_response(code); self.send_header('Content-Type','text/html; charset=utf-8' if code==200 else 'text/plain; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff'); self.send_header('Content-Security-Policy',"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)
    with ThreadingHTTPServer(('127.0.0.1',port),Handler) as server:
        print(f'Professional dashboard: http://127.0.0.1:{port}/ | Ctrl+C to stop',flush=True)
        try: server.serve_forever()
        except KeyboardInterrupt: print('\nDashboard stopped.')

def self_test():
    import paper_predictions as paper
    now=datetime(2026,12,14,12,tzinfo=timezone.utc)
    def make(eid,start,graded=False):
        ps=(.75,.4,.3,.3,.7,.6); ys=(1,1,0,0,1,0); rows=[]
        for m,p,y in zip(base.MARKETS,ps,ys):
            cap='2026-12-13T10:00:00+00:00' if m=='over15' else None
            r=dict.fromkeys(paper.COLS); r.update(event_id=eid,model_version='hybrid_v2',market=m,selection=base.SELECTIONS[m],predicted_prob=p,market_probability=.7 if cap else None,odds=1.4 if cap else None,odds_captured_at=cap,competition='Test',competition_key='Test <League>',canonical_home='A <script>alert(1)</script>',canonical_away='B',home_team='A <script>alert(1)</script>',away_team='B',category_id='cat',tournament_id='tour',fixture_updated_at='2026-12-13T10:00:00+00:00',fixture_sha256='f',explanation='test <img>',kickoff_utc=start,predicted_at_utc='2026-12-13T11:00:00+00:00',history_cutoff='2026-12-13',model_sha256='m',identity_sha256='i',aliases_sha256='a',history_sha256='h',result=('win' if y else 'loss') if graded else None,graded_at_utc='2026-12-14T11:00:00+00:00' if graded else None,result_event_id='verified-test' if graded else None); rows.append(r)
        return rows
    with TemporaryDirectory() as tmp:
        root=Path(tmp); db=root/'test.db'; con=sqlite3.connect(db); con.execute(paper.SCHEMA); con.execute('CREATE TABLE team_matches(id)'); con.execute('CREATE TABLE predictions_log(id)')
        rs=make('a','2026-12-14T15:00:00+00:00')+make('b','2026-12-14T09:00:00+00:00')+make('c','2026-12-14T09:00:00+00:00',True)
        cols=paper.COLS+('result','graded_at_utc','result_event_id'); con.executemany('INSERT INTO paper_predictions('+','.join(cols)+') VALUES ('+','.join('?' for _ in cols)+')',[tuple(r[k] for k in cols) for r in rs]); con.commit(); con.close(); before=sha256(db.read_bytes()).digest()
        counts,rows=read_db(db); cs=cohorts(rows,now); assert len(cs)==3 and len(select(cs,filters('status=future')))==1 and len(select(cs,filters('q=script&league=Test+%3CLeague%3E')))==3
        assert not select(cs,filters('start=2026-12-15')); assert len(select(cs,filters('end=2026-12-14')))==3; assert not select(cs,filters('model=wrong'))
        b=calibration(cs,'over15'); assert b==[(7,1,.75,1.0)] and not calibration(select(cs,filters('status=future')),'over15')
        html=render(counts,rows,now,filters(''),root); assert '<script>alert(1)</script>' not in html and '&lt;script&gt;alert(1)&lt;/script&gt;' in html and 'test &lt;img&gt;' in html and '0.06250' in html
        assert 'Awaiting eligible graded results' in render(counts,rows,now,filters('status=future'),root)
        assert 'No fixtures match these filters' in render(counts,rows,now,filters('q=none'),root)
        assert 'Page 2 of 3' in fixture_list(cs*15,filters('page=2'))
        assert sha256(db.read_bytes()).digest()==before
    print('V2 tests passed: actual schema, full-cohort filters, UTC date range, pagination, fixture details, calibration, matched metrics, empty states, HTML escaping, read-only database hash.')

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__); g=parser.add_mutually_exclusive_group(); g.add_argument('--self-test',action='store_true'); g.add_argument('--serve',action='store_true'); parser.add_argument('--port',type=int,default=8766); args=parser.parse_args()
    if args.self_test: self_test()
    elif args.serve: serve(args.port,DB)
    else: base.summary(base.analyze(*read_db(DB),datetime.now(timezone.utc)))
