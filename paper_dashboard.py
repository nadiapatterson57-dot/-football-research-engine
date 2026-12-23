"""Local read-only paper-prediction dashboard. No network requests or grading."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from math import isfinite, log
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent
DB = ROOT / 'data' / 'real_football.db'
MARKETS = ('over15','home_win','draw','away_win','double_1x','double_x2')
LABELS = dict(zip(MARKETS, ('Over 1.5','Home win','Draw','Away win','Double chance 1X','Double chance X2')))
SELECTIONS = dict(zip(MARKETS, ('Over 1.5','Home','Draw','Away','1X','X2')))
FIELDS = ('event_id','model_version','market','selection','predicted_prob','market_probability','odds',
          'odds_captured_at','competition_key','canonical_home','canonical_away','kickoff_utc',
          'predicted_at_utc','history_cutoff','result','graded_at_utc','result_event_id',
          'model_sha256','identity_sha256','aliases_sha256','history_sha256')

def utc(x):
    try:
        if not isinstance(x,str) or len(x)<16: return None
        d=datetime.fromisoformat(x.replace('Z','+00:00'))
        return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)
    except (ValueError,TypeError): return None

def prob(x):
    return isinstance(x,(int,float)) and isfinite(x) and 0<=x<=1

def valid_price(r):
    o=r['odds']; t=utc(r['odds_captured_at']); p=utc(r['predicted_at_utc'])
    return isinstance(o,(int,float)) and isfinite(o) and o>1 and prob(r['market_probability']) and t is not None and p is not None and t<=p

def read_db(path):
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=10)) as con:
        con.row_factory=sqlite3.Row
        try:
            con.execute('PRAGMA query_only=ON')
            con.execute('BEGIN')
            tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            counts={t:con.execute('SELECT COUNT(*) FROM '+t).fetchone()[0] if t in tables else None for t in ('team_matches','predictions_log','paper_predictions')}
            if 'paper_predictions' not in tables: return counts, []
            cols={r[1] for r in con.execute('PRAGMA table_info(paper_predictions)')}
            missing=set(FIELDS)-cols
            if missing: raise ValueError('Missing paper_predictions columns: '+', '.join(sorted(missing)))
            rows=[dict(r) for r in con.execute('SELECT '+','.join(FIELDS)+' FROM paper_predictions ORDER BY event_id, model_version, market')]
            return counts,rows
        finally:
            con.close()

def validate_group(rs,now):
    if len(rs)!=6 or {r['market']:r['selection'] for r in rs}!=SELECTIONS: return 'Review: incomplete cohort'
    first=rs[0]
    shared=('competition_key','canonical_home','canonical_away','kickoff_utc','predicted_at_utc','history_cutoff','model_sha256','identity_sha256','aliases_sha256','history_sha256')
    if any(any(r[k]!=first[k] for k in shared) for r in rs): return 'Review: inconsistent cohort'
    st,pt=utc(first['kickoff_utc']),utc(first['predicted_at_utc'])
    if not st or not pt or not pt<st or pt>now or first['history_cutoff']!=pt.date().isoformat(): return 'Review: invalid timestamps'
    if not all(first[k] for k in ('competition_key','canonical_home','canonical_away')) or first['canonical_home']==first['canonical_away']: return 'Review: invalid identity'
    p={r['market']:r['predicted_prob'] for r in rs}
    if not all(prob(x) for x in p.values()) or abs(p['home_win']+p['draw']+p['away_win']-1)>1e-9: return 'Review: invalid probabilities'
    if all(r['result'] is None for r in rs):
        if any(r['graded_at_utc'] is not None or r['result_event_id'] is not None for r in rs): return 'Review: orphan grade metadata'
        return 'Scheduled future' if st>now else 'Awaiting result verification'
    if any(r['result'] not in ('win','loss') for r in rs): return 'Review: incomplete/invalid grades'
    grades=[utc(r['graded_at_utc']) for r in rs]
    if any(t is None or not st<t<=now for t in grades) or len({r['result_event_id'] for r in rs})!=1 or not first['result_event_id']: return 'Review: grade metadata'
    y={r['market']:int(r['result']=='win') for r in rs}
    if y['home_win']+y['draw']+y['away_win']!=1 or y['double_1x']!=y['home_win']+y['draw'] or y['double_x2']!=y['away_win']+y['draw']:
        return 'Review: inconsistent outcomes'
    return 'Recorded grades (not independently verified)'

def metrics(rows,field='predicted_prob'):
    n=len(rows)
    if not n: return (0,None,None,None)
    pairs=[(r[field],int(r['result']=='win')) for r in rows]
    eps=1e-15
    return (n,sum((p>=.5)==bool(y) for p,y in pairs)/n,sum((p-y)**2 for p,y in pairs)/n,
            -sum(log(min(1-eps,max(eps,p if y else 1-p))) for p,y in pairs)/n)

def analyze(counts,rows,now):
    groups=defaultdict(list)
    for r in rows: groups[r['event_id'],r['model_version']].append(r)
    status=Counter(); graded=[]; status_rows=Counter()
    for rs in groups.values():
        label=validate_group(rs,now); status[label]+=1; status_rows[label]+=len(rs)
        if label=='Recorded grades (not independently verified)': graded.extend(rs)
    market_rows=[]; league_rows=[]
    versions=sorted({r['model_version'] for r in rows})
    for version in versions:
        for market in MARKETS:
            allrows=[r for r in rows if r['model_version']==version and r['market']==market]
            gs=[r for r in graded if r['model_version']==version and r['market']==market]
            matched=[r for r in gs if valid_price(r)]
            market_rows.append((version,LABELS[market],len(allrows),sum(valid_price(r) for r in allrows),*metrics(gs),len(matched),metrics(matched)[2],metrics(matched,'market_probability')[2],metrics(matched)[3],metrics(matched,'market_probability')[3]))
        for league in sorted({r['competition_key'] for r in rows if r['model_version']==version}):
            for market in MARKETS:
                rs=[r for r in rows if r['model_version']==version and r['competition_key']==league and r['market']==market]
                gs=[r for r in graded if r['model_version']==version and r['competition_key']==league and r['market']==market]
                if rs: league_rows.append((version,league,LABELS[market],len(rs),*metrics(gs)))
    provenance=Counter((r['model_version'],r['model_sha256'],r['identity_sha256'],r['aliases_sha256'],r['history_sha256']) for r in rows)
    return dict(counts=counts,now=now.isoformat(),events=len({r['event_id'] for r in rows}),cohorts=len(groups),observations=len(rows),priced=sum(valid_price(r) for r in rows),status=status,status_rows=status_rows,graded=len(graded),markets=market_rows,leagues=league_rows,provenance=provenance)

def fmt(x):
    if x is None: return 'N/A'
    if isinstance(x,float): return f'{x:.5f}'
    return str(x)

def pct(x): return 'N/A' if x is None else f'{x:.2%}'

def sections(d):
    summary=[('Historical records',d['counts']['team_matches']),('Legacy logs',d['counts']['predictions_log']),('Paper observations',d['observations']),('Distinct fixtures',d['events']),('Fixture/model cohorts',d['cohorts']),('Observations with prices',d['priced']),('Eligible recorded grade observations',d['graded'])]
    status=[(s,n,d['status_rows'][s]) for s,n in sorted(d['status'].items())]
    markets=[(*r[:5],pct(r[5]),*r[6:]) for r in d['markets']]
    leagues=[(*r[:5],pct(r[5]),*r[6:]) for r in d['leagues']]
    provenance=[(*k,n) for k,n in sorted(d['provenance'].items())]
    return summary, [('Cohort status',('Status','Cohorts','Observations'),status),('Market performance',('Model','Market','Recorded','Priced','Graded','Accuracy @ .5','Brier','Log loss','Matched N','Matched model Brier','Bookmaker Brier','Matched model log loss','Bookmaker log loss'),markets),('Competition performance',('Model','Competition','Market','Recorded','Graded','Accuracy @ .5','Brier','Log loss'),leagues),('Prediction provenance',('Model','Model SHA256','Identity SHA256','Aliases SHA256','History SHA256','Observations'),provenance)]

NOTE='Read-only statistical monitoring. Recorded grades are checked for consistency, not independently verified against source evidence. No odds are fabricated. Binary accuracy uses a 0.5 threshold; six observations per fixture are dependent. Scores are not proof of profitability. N/A means no eligible sample.'

def summary(d):
    cards,tables=sections(d)
    print('PAPER PERFORMANCE DASHBOARD | UTC:',d['now'])
    for k,v in cards: print(k+':',fmt(v))
    for name,cols,rows in tables:
        if name in ('Competition performance','Prediction provenance'): continue
        print('\n'+name); print(' | '.join(cols))
        for r in rows: print(' | '.join(map(fmt,r)))
    print('\n'+NOTE)

def html(d):
    cards,tables=sections(d)
    e=lambda v:escape(fmt(v))
    parts=['<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Paper model monitoring</title><style>body{font:15px system-ui,sans-serif;background:#f5f7fa;color:#16263a;margin:0}main{max-width:1360px;margin:auto;padding:28px}h1{font-size:28px;margin:0 0 8px}h2{font-size:19px;margin:28px 0 12px}.sub{color:#536578}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(165px,1fr));gap:12px;margin:22px 0}.card{background:white;border:1px solid #dce3ec;border-radius:10px;padding:15px}.value{font-size:26px;font-weight:650;margin-top:8px}.scroll{overflow:auto;background:white;border:1px solid #dce3ec;border-radius:8px}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}th,td{text-align:left;padding:10px 12px;border-bottom:1px solid #e7ebf0;white-space:nowrap}th{background:#e9eff6;font-size:12px}a{color:#1c578a}.note{background:white;padding:16px;border-left:3px solid #637a94;line-height:1.5}details{margin-top:22px}summary{cursor:pointer;font-weight:600}td{max-width:420px;white-space:normal;overflow-wrap:anywhere}</style><main><h1>Paper prediction monitoring</h1><div class="sub">Hybrid football analysis &middot; Read-only &middot; UTC '+e(d['now'])+' &middot; <a href="/">Refresh</a></div><div class="cards">']
    for k,v in cards: parts.append('<div class="card"><div class="sub">'+e(k)+'</div><div class="value">'+e(v)+'</div></div>')
    parts.append('</div><p class="note">'+escape(NOTE)+'</p>')
    for name,cols,rows in tables:
        folded=name in ('Competition performance','Prediction provenance')
        parts.append(('<details><summary>'+e(name)+'</summary>' if folded else '<h2>'+e(name)+'</h2>')+'<div class="scroll"><table><thead><tr>'+''.join('<th>'+e(c)+'</th>' for c in cols)+'</tr></thead><tbody>')
        for r in rows: parts.append('<tr>'+''.join('<td>'+e(v)+'</td>' for v in r)+'</tr>')
        if not rows: parts.append(f'<tr><td colspan="{len(cols)}">No observations</td></tr>')
        parts.append('</tbody></table></div>'+('</details>' if folded else ''))
    parts.append('</main></html>')
    return ''.join(parts)

def load(path=DB): return analyze(*read_db(path),datetime.now(timezone.utc))

def serve(port):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ('/','/index.html'): self.send_error(404); return
            try: body=html(load()).encode('utf-8'); code=200
            except Exception as exc: body=('Dashboard unavailable: '+str(exc)).encode('utf-8'); code=500
            self.send_response(code); self.send_header('Content-Type','text/html; charset=utf-8' if code==200 else 'text/plain; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Security-Policy',"default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)
    with ThreadingHTTPServer(('127.0.0.1',port),Handler) as server:
        print(f'Local dashboard: http://127.0.0.1:{port}/ | Ctrl+C to stop',flush=True)
        try: server.serve_forever()
        except KeyboardInterrupt: print('\nDashboard stopped.')

def self_test():
    import paper_predictions as paper
    now=datetime(2026,12,14,12,tzinfo=timezone.utc)
    def make(eid,start,graded=False):
        ps=(.75,.4,.3,.3,.7,.6); ys=(1,1,0,0,1,0)
        rows=[]
        for m,p,y in zip(MARKETS,ps,ys):
            cap='2026-12-13T10:00:00+00:00' if m=='over15' else None
            r=dict.fromkeys(FIELDS); r.update(event_id=eid,model_version='hybrid_v2',market=m,selection=SELECTIONS[m],predicted_prob=p,market_probability=.7 if cap else None,odds=1.4 if cap else None,odds_captured_at=cap,competition_key='Test <League>',canonical_home='A',canonical_away='B',kickoff_utc=start,predicted_at_utc='2026-12-13T11:00:00+00:00',history_cutoff='2026-12-13',model_sha256='m',identity_sha256='i',aliases_sha256='a',history_sha256='h',result=('win' if y else 'loss') if graded else None,graded_at_utc='2026-12-14T11:00:00+00:00' if graded else None,result_event_id='verified-test' if graded else None)
            rows.append(r)
        return rows
    future=make('a','2026-12-14T15:00:00+00:00'); pending=make('b','2026-12-14T09:00:00+00:00'); graded=make('c','2026-12-14T09:00:00+00:00',True)
    d=analyze({'team_matches':0,'predictions_log':0,'paper_predictions':0},[],now)
    assert d['graded']==0 and d['events']==0
    with TemporaryDirectory() as tmp:
        db=Path(tmp)/'test.db'; con=sqlite3.connect(db); con.execute(paper.SCHEMA); con.execute('CREATE TABLE team_matches(id)'); con.execute('CREATE TABLE predictions_log(id)');
        extra={'competition':'Test','category_id':'cat','tournament_id':'tour','home_team':'A','away_team':'B','fixture_updated_at':'2026-12-13T10:00:00+00:00','fixture_sha256':'f','explanation':'test'}
        columns=tuple(k for k in paper.COLS if k!='id')+('result','graded_at_utc','result_event_id')
        for r in future+pending+graded:
            rr={**extra,**r}; con.execute('INSERT INTO paper_predictions ('+','.join(columns)+') VALUES ('+','.join('?' for _ in columns)+')',tuple(rr[k] for k in columns))
        con.commit(); con.close(); before=sha256(db.read_bytes()).digest(); d=analyze(*read_db(db),now)
        assert d['observations']==18 and d['events']==3 and d['priced']==3 and d['graded']==6
        assert d['status']['Scheduled future']==1 and d['status']['Awaiting result verification']==1
        o=d['markets'][0]; assert o[4]==1 and abs(o[6]-.0625)<1e-12 and abs(o[10]-.09)<1e-12
        assert 'Test &lt;League&gt;' in html(d) and 'Test <League>' not in html(d)
        assert sha256(db.read_bytes()).digest()==before
    bad=[dict(r) for r in graded]; bad[0]['result']=None
    assert validate_group(bad,now).startswith('Review:')
    assert metrics([])==(0,None,None,None)
    print('Synthetic tests passed: actual paper schema, future/pending/graded cohorts, mixed grade rejection, missing prices, matched scores, HTML escaping, read-only database hash preservation.')

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__); g=parser.add_mutually_exclusive_group(); g.add_argument('--self-test',action='store_true'); g.add_argument('--serve',action='store_true'); parser.add_argument('--port',type=int,default=8765); args=parser.parse_args()
    if args.self_test: self_test()
    elif args.serve: serve(args.port)
    else: summary(load())
