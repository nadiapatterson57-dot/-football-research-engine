"""Local paper-research control centre. No automatic scheduling, booking, imports or grading.
Requires existing paper_dashboard.py, paper_dashboard_v2.py and paper workflow scripts.
"""
import argparse
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlencode, urlsplit

sys.dont_write_bytecode = True
import paper_dashboard_v2 as v2
import daily_paper_workflow as daily

ROOT = Path(__file__).resolve().parent
BATCH_RE = re.compile(r'[0-9]{8}_[0-9]{6}_[0-9]{6}')
LOG_RE = re.compile(r'[0-9]{8}_[0-9]{6}_[0-9]{6}_[a-z_]+\.log')
ACTIONS = {
    'workflow': ('Run daily paper workflow', 'Refresh history preview, stop for review if needed, then collect and record. No automatic imports or grades.', ['daily_paper_workflow.py','--run']),
    'history': ('Preview historical update', 'Download and validate a new archive. Save evidence only; no historical import.', ['refresh_history_safe.py']),
    'collect': ('Collect fixtures and odds', 'Refresh stored fixture and odds snapshots using the existing collector.', ['-c',daily.COLLECT]),
    'preview': ('Preview paper predictions', 'Check fresh fixtures for new observations without recording them.', ['paper_predictions.py']),
    'record': ('Record paper predictions', 'Save first observations for fresh upcoming fixtures. Existing predictions remain unchanged.', ['paper_predictions.py','--record']),
    'audit': ('Audit result evidence', 'Check the selected historical batch and recorded fixture identities. No grades.', ['audit_paper_results.py','--batch']),
    'grade_preview': ('Preview grading', 'Show review candidates for the selected batch. No approvals or grades are written.', ['grade_paper_results.py','--batch']),
    'health': ('Check database integrity', 'Run SQLite integrity_check and count protected tables.', None),
    'backup': ('Create database backup', 'Create a timestamped SQLite backup and verify its integrity. No restore or deletion.', None),
}
BATCH_ACTIONS = {'audit','grade_preview'}


def utc(): return datetime.now(timezone.utc)
def stamp(): return utc().strftime('%Y%m%d_%H%M%S_%f')
def e(x): return escape(str(x), quote=True)


def batch_names(root):
    p=root/'data'/'history_batches'
    if not p.is_dir(): return []
    return sorted((d.name for d in p.iterdir() if d.is_dir() and BATCH_RE.fullmatch(d.name) and not d.is_symlink() and (d/'manifest.json').is_file() and (d/'source.zip').is_file()),reverse=True)


def command_for(root, action, batch):
    if action not in ACTIONS: raise ValueError('Unknown action')
    if action in BATCH_ACTIONS:
        if not BATCH_RE.fullmatch(batch) or batch not in batch_names(root): raise ValueError('Select an existing evidence batch')
        return [*ACTIONS[action][2],batch]
    if batch: raise ValueError('Unexpected batch parameter')
    args=ACTIONS[action][2]
    return list(args) if args is not None else None


def ro(path):
    c=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=15)
    c.execute('PRAGMA query_only=ON')
    return c


def integrity(path):
    with closing(ro(path)) as c:
        result=c.execute('PRAGMA integrity_check').fetchall()
        if result != [('ok',)]: raise RuntimeError('Database integrity check failed: '+repr(result[:10]))
        counts={t:c.execute('SELECT COUNT(*) FROM '+t).fetchone()[0] for t in ('team_matches','predictions_log','paper_predictions')}
    return counts


def backup_db(path):
    # Reserve a new filename; never overwrite a prior backup.
    out=path.with_name('real_football_control_backup_'+stamp()+'.db')
    with out.open('xb'): pass
    try:
        with closing(ro(path)) as src, closing(sqlite3.connect(out)) as dest:
            src.backup(dest)
        integrity(out)
    except BaseException:
        # Only remove the incomplete file created by this call.
        out.unlink(missing_ok=True)
        raise
    return out


class Centre:
    def __init__(self,root):
        self.root=root; self.db=root/'data'/'real_football.db'; self.logs=root/'data'/'control_logs'
        self.mutex=threading.Lock(); self.job=None; self.worker=None
        self.token=secrets.token_urlsafe(32)
    def snapshot(self):
        with self.mutex: return dict(self.job) if self.job else None
    def start(self,action,batch):
        args=command_for(self.root,action,batch)
        with self.mutex:
            if self.job and self.job['status']=='running': raise RuntimeError('An action is already running')
            if not self.db.is_file(): raise RuntimeError('Project database not found')
            if (self.root/'data'/'daily_paper_workflow.lock').exists(): raise RuntimeError('Existing daily workflow lock. Check the other terminal; do not delete an active lock.')
            self.logs.mkdir(parents=True,exist_ok=True)
            name=stamp()+'_'+action+'.log'
            # Open exclusively before accepting job.
            with (self.logs/name).open('x',encoding='utf-8') as f:
                f.write(f'Action: {action}\nStarted UTC: {utc().isoformat()}\n')
            self.job=dict(action=action,batch=batch,log=name,status='running',exit=None,started=utc().isoformat())
            self.worker=threading.Thread(target=self.execute,args=(action,args,name),daemon=False)
            try: self.worker.start()
            except BaseException:
                self.job.update(status='failed',exit=1); raise
            return name
    def execute(self,action,args,name):
        code=1
        try:
            with (self.logs/name).open('a',encoding='utf-8',buffering=1) as f:
                # The full workflow acquires this exact lock itself. Individual
                # control actions cooperate with it, without changing old scripts.
                guard=nullcontext() if action=='workflow' else daily.lock(self.root/'data'/'daily_paper_workflow.lock')
                try:
                    with guard:
                        if action=='health':
                            f.write('Integrity: ok\n'+repr(integrity(self.db))+'\n'); code=0
                        elif action=='backup':
                            out=backup_db(self.db); f.write('Verified backup: '+str(out)+'\n'); code=0
                        else:
                            env=dict(os.environ,PYTHONIOENCODING='utf-8',PYTHONUNBUFFERED='1',PYTHONDONTWRITEBYTECODE='1')
                            # No shell, editable command, user path, or approval parameters.
                            f.write('Command: '+repr([sys.executable,*args])+'\n'); f.flush()
                            code=subprocess.run([sys.executable,*args],cwd=self.root,env=env,stdout=f,stderr=subprocess.STDOUT,stdin=subprocess.DEVNULL,check=False).returncode
                except Exception as exc: f.write('STOPPED: '+str(exc)+'\n'); code=1
                f.write(f'Finished UTC: {utc().isoformat()} | Exit: {code}\n')
        finally:
            with self.mutex:
                self.job.update(status='complete' if code==0 else 'review required' if code==2 and action=='workflow' else 'failed',exit=code)
    def wait(self):
        if self.worker: self.worker.join()
    def log_names(self):
        return sorted((p.name for p in self.logs.iterdir() if p.is_file() and not p.is_symlink() and LOG_RE.fullmatch(p.name)),reverse=True)[:30] if self.logs.is_dir() else []
    def read_log(self,name):
        if not LOG_RE.fullmatch(name): raise ValueError('Invalid log name')
        p=self.logs/name
        if not p.is_file() or p.is_symlink(): raise ValueError('Log not found')
        with p.open('rb') as f:
            size=f.seek(0,2); f.seek(max(0,size-96000)); data=f.read(96000)
        return ('[Showing final 96 KB]\n' if size>96000 else '')+data.decode('utf-8','replace')


CSS='''
:root{color-scheme:light;--bg:#f1f5f9;--panel:#fff;--ink:#14253a;--muted:#5b7085;--line:#dce5ef;--accent:#087d70;--soft:#e9f5f2;--nav:#102337;--console:#102337;--consoletext:#d7e6f4}body.dark{color-scheme:dark;--bg:#101b29;--panel:#172638;--ink:#e1edf7;--muted:#a4b7c9;--line:#34475c;--accent:#39b9a6;--soft:#173b3c;--nav:#0b1623;--console:#0b1623}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 Segoe UI,system-ui,sans-serif}a{color:inherit}aside{position:fixed;inset:0 auto 0 0;width:228px;background:var(--nav);color:#d9e6f2;padding:28px 18px;display:flex;flex-direction:column}.brand{font-size:19px;font-weight:750;color:white;line-height:1.25}.brand small{display:block;font-size:11px;letter-spacing:.12em;color:#8ab5c4;margin-top:7px}.nav{margin-top:35px}.nav a{display:block;padding:11px 12px;border-radius:8px;text-decoration:none;margin:4px 0}.nav a:hover,.nav a:first-child{background:#23415a}.sidefoot{margin-top:auto;font-size:12px;color:#a7bfd0}.main{margin-left:228px;padding:30px;max-width:1700px}header{display:flex;justify-content:space-between;gap:18px;align-items:flex-start;flex-wrap:wrap;margin-bottom:22px}h1{font-size:30px;letter-spacing:-.035em;margin:4px 0}h2{font-size:19px;margin:0 0 12px}h3{font-size:16px;margin:0 0 7px}p{margin:5px 0}.eyebrow{font-size:11px;text-transform:uppercase;font-weight:700;letter-spacing:.14em;color:var(--accent)}.muted,small{color:var(--muted)}.btn,button{display:inline-block;background:var(--accent);color:white;border:1px solid var(--accent);border-radius:7px;padding:9px 13px;font:inherit;font-weight:650;text-decoration:none;cursor:pointer}.dark .btn:not(.secondary),.dark button{color:#071f21}.secondary{background:var(--panel);color:var(--ink);border-color:var(--line)}button:disabled{opacity:.45;cursor:not-allowed}.cards{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px}.panel,.card,.action{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:18px;box-shadow:0 2px 7px #1023370b}.card strong{font-size:29px;display:block;letter-spacing:-.035em}.card small{font-size:12px}.panel{margin:18px 0;scroll-margin-top:16px}.actions{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}.action{box-shadow:none;display:flex;flex-direction:column;min-width:0}.action p{font-size:13px;color:var(--muted);margin-bottom:13px}.action form{margin-top:auto}.action label{display:block;font-size:12px;margin:9px 0;cursor:pointer}.action select{width:100%;background:var(--panel);color:var(--ink);border:1px solid var(--line);padding:8px;border-radius:6px}.note{background:var(--soft);padding:13px;border-radius:8px;font-size:13px;margin-bottom:14px}.status{display:inline-block;border-radius:20px;background:var(--soft);color:var(--accent);padding:5px 10px;font-weight:700}.log{white-space:pre-wrap;overflow-wrap:anywhere;max-height:520px;overflow:auto;background:var(--console);color:var(--consoletext);padding:16px;border-radius:8px;font:12px/1.6 Consolas,monospace}.links{display:flex;flex-wrap:wrap;gap:8px}.filelist{max-height:280px;overflow:auto;margin:8px 0}.filelist div{padding:8px 0;border-bottom:1px solid var(--line);overflow-wrap:anywhere;font-size:12px}.top{display:flex;gap:8px;flex-wrap:wrap}.danger{border-left:3px solid #d59127;padding-left:10px}a:focus-visible,button:focus-visible,input:focus-visible,select:focus-visible{outline:2px solid var(--accent);outline-offset:3px}@media(max-width:1150px){.cards{grid-template-columns:repeat(2,minmax(0,1fr))}.actions{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:760px){aside{position:static;width:auto;padding:16px}.nav{display:flex;flex-wrap:wrap;margin-top:8px}.sidefoot{display:none}.main{margin:0;padding:16px}.actions{grid-template-columns:1fr}h1{font-size:25px}}
'''


def render(centre,theme,log_name='',notice=''):
    q='?theme='+theme; job=centre.snapshot(); busy=bool(job and job['status']=='running')
    try:
        counts,rows=v2.read_db(centre.db); cs=v2.cohorts(rows,utc()); priced=sum(v2.base.valid_price(r) for r in rows)
        stats=[('Historical records',counts['team_matches']),('Paper observations',counts['paper_predictions']),('Fixture/model cohorts',len(cs)),('Priced observations',priced)]
        cards=''.join(f'<div class="card"><small>{e(k)}</small><strong>{v2.number(n)}</strong></div>' for k,n in stats)
    except Exception as exc: cards='<p>Database overview unavailable: '+e(exc)+'</p>'
    batches=batch_names(centre.root); forms=[]
    for key,(label,desc,_) in ACTIONS.items():
        batchselect=''
        if key in BATCH_ACTIONS:
            batchselect='<label>Saved evidence batch<select name="batch" required>'+''.join('<option>'+e(b)+'</option>' for b in batches[:50])+'</select></label>'
        disable=' disabled' if busy or (key in BATCH_ACTIONS and not batches) else ''
        forms.append(f'<article class="action"><h3>{e(label)}</h3><p>{e(desc)}</p><form method="post" action="/action"><input type="hidden" name="token" value="{e(centre.token)}"><input type="hidden" name="theme" value="{theme}"><input type="hidden" name="action" value="{key}">{batchselect}<label><input type="checkbox" name="confirm" value="yes" required> Confirm this action</label><button type="submit"{disable}>{e(label)}</button></form></article>')
    logs=centre.log_names(); selected=log_name or (job['log'] if job else (logs[0] if logs else ''))
    output='No control-centre logs yet.'
    if selected:
        try: output=centre.read_log(selected)
        except ValueError as exc: output=str(exc)
    jobstatus=(e(ACTIONS[job['action']][0])+' · '+e(job['status'])+(' · exit '+str(job['exit']) if job['exit'] is not None else '')) if job else 'Ready · no action launched in this session'
    backups=sorted((p for p in (centre.root/'data').glob('real_football*.db') if p.is_file() and not p.is_symlink() and p!=centre.db),key=lambda p:p.name,reverse=True)[:30]
    backup_list=''.join(f'<div>{e(p.name)} <small> · {p.stat().st_size/1048576:.2f} MB</small></div>' for p in backups) or '<p class="muted">No backup files found.</p>'
    log_links=''.join(f'<a class="btn secondary" href="/?{e(urlencode(dict(theme=theme,log=n)))}#logs">{e(n)}</a>' for n in logs[:10])
    refresh='<meta http-equiv="refresh" content="4">' if busy else ''
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">{refresh}<title>Football Research | Control Centre V3</title><style>{CSS}</style></head><body class="{theme}"><aside><div class="brand">Football Research<small>CONTROL CENTRE / V3</small></div><nav class="nav"><a href="/{q}">Overview</a><a href="/analytics">Read-only analytics</a><a href="#operations">Operations</a><a href="#evidence">Result evidence</a><a href="#logs">System logs</a><a href="#backups">Backups</a></nav><div class="sidefoot">Local paper research<br>Manual execution only<br>No booking or Telegram</div></aside><main class="main"><header><div><div class="eyebrow">Operations workspace</div><h1>Control centre</h1><p class="muted">Manual paper workflow · {e(utc().strftime('%d %b %Y, %H:%M UTC'))}</p></div><div class="top"><a class="btn secondary" href="/?theme={'light' if theme=='dark' else 'dark'}">{'Light' if theme=='dark' else 'Dark'} mode</a><a class="btn secondary" href="/{q}">Refresh</a><a class="btn" href="/analytics">Open analytics</a></div></header><div class="cards">{cards}</div><section class="panel"><h2>Execution status</h2><span class="status">{jobstatus}</span><p class="muted">{'An action is running. Status refreshes every four seconds. Do not close the terminal or run other project write commands.' if busy else 'Only one control action can run at a time. Earlier successful stages can remain committed if a workflow stops.'}</p>{'<p class="danger">'+e(notice)+'</p>' if notice else ''}</section><section class="panel" id="operations"><h2>Operations</h2><div class="note">Each action needs explicit confirmation. No automatic history import, grade approval, restore, booking, or scheduling is exposed. Avoid running other project commands concurrently.</div><div class="actions">{''.join(forms)}</div></section><section class="panel" id="evidence"><h2>Historical evidence</h2>{v2.evidence_status(centre.root)}<p class="muted">Use the audit and grading preview controls above. Real completed-match identity and final scores still require human verification.</p></section><section class="panel" id="logs"><h2>System logs</h2><p class="muted">Local action output · {e(selected or 'None selected')}</p><pre class="log">{e(output)}</pre><div class="links">{log_links}</div></section><section class="panel" id="backups"><h2>Database backups</h2><p class="muted">Up to 30 existing files. File listing alone does not verify integrity. Use Create database backup above for a checked copy.</p><div class="filelist">{backup_list}</div></section><p class="muted">Control Centre V3 · Localhost only · Analytics remains read-only · No external web assets</p></main></body></html>'''


def analytics(centre,query):
    html=v2.render(*v2.read_db(centre.db),utc(),v2.filters(query),centre.root)
    # Route V2's existing filters, reset and pagination to this read-only view.
    return html.replace('action="/"','action="/analytics"').replace('href="/?','href="/analytics?').replace('href="/"','href="/analytics"').replace('<nav class="nav" aria-label="Dashboard sections">','<nav class="nav" aria-label="Dashboard sections"><a href="/">← Control centre</a>',1)


def handler_for(centre,port):
    allowed=f'127.0.0.1:{port}'; origin='http://'+allowed
    class Handler(BaseHTTPRequestHandler):
        def send_body(self,code,body,kind='text/html; charset=utf-8'):
            data=body.encode('utf-8'); self.send_response(code); self.send_header('Content-Type',kind); self.send_header('Content-Length',str(len(data))); self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff'); self.send_header('Referrer-Policy','same-origin'); self.send_header('X-Frame-Options','DENY'); self.send_header('Content-Security-Policy',"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"); self.end_headers(); self.wfile.write(data)
        def valid_host(self): return self.headers.get_all('Host')==[allowed]
        def origin_error(self):
            """Verify local POST context; callers must still check token and confirmation."""
            if not self.valid_host(): return 'Host does not match the local server'
            origins=self.headers.get_all('Origin',[])
            sites=self.headers.get_all('Sec-Fetch-Site',[])
            refs=self.headers.get_all('Referer',[])
            if len(origins)>1 or len(sites)>1 or len(refs)>1:
                return 'Duplicate security headers'
            if origins and origins not in ([origin], ['null']):
                return 'Origin is not the local dashboard'
            if sites and sites != ['same-origin']:
                return 'Browser reports a non-same-origin request'
            if refs:
                try:
                    ref=urlsplit(refs[0])
                    if ref.scheme!='http' or ref.netloc!=allowed:
                        return 'Referer is not the local dashboard'
                except ValueError:
                    return 'Invalid Referer'
            if origins == [origin]: return None
            # Chromium can omit or redact Origin on local form submissions.
            # Fetch Metadata is browser-controlled; a cross-site page cannot
            # set it to same-origin. For older browsers with absent Origin,
            # an exact same-origin Referer is also acceptable. Never accept
            # null or absent Origin alone. The per-process token is mandatory.
            if sites == ['same-origin']: return None
            if not origins and refs: return None
            return 'Origin missing or null without same-origin browser evidence'
        def reject_bad_origin(self):
            error=self.origin_error()
            if error:
                self.send_body(403,'Forbidden origin [V4 origin fix 2]: '+error+
                    '. Open http://'+allowed+'/ directly in your browser and reload.', 'text/plain')
                return True
            return False
        def do_GET(self):
            if not self.valid_host(): self.send_body(403,'Forbidden host','text/plain'); return
            if len(self.path)>4096: self.send_body(414,'Request too long','text/plain'); return
            try:
                p=urlsplit(self.path)
                if p.path=='/analytics': body=analytics(centre,p.query)
                elif p.path=='/':
                    q=parse_qs(p.query,max_num_fields=8); theme='dark' if q.get('theme')==['dark'] else 'light'
                    body=render(centre,theme,q.get('log',[''])[0])
                else: self.send_body(404,'Not found','text/plain'); return
                self.send_body(200,body)
            except Exception as exc: self.send_body(500,'Local dashboard error: '+e(exc))
        def do_POST(self):
            # Reject cross-origin browser requests, DNS rebinding and forged forms.
            if self.reject_bad_origin(): return
            if self.path!='/action': self.send_body(404,'Not found','text/plain'); return
            try:
                if self.headers.get_content_type()!='application/x-www-form-urlencoded' or self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length',[]))!=1: raise ValueError('Invalid form encoding')
                n=int(self.headers['Content-Length'])
                if not 1<=n<=4096: raise ValueError('Invalid form size')
                self.connection.settimeout(10)
                f=parse_qs(self.rfile.read(n).decode('utf-8'),keep_blank_values=True,strict_parsing=True,max_num_fields=6)
                if set(f)-{'token','theme','action','confirm','batch'} or any(len(v)!=1 for v in f.values()): raise ValueError('Invalid form fields')
                val=lambda k:f.get(k,[''])[0]
                if not secrets.compare_digest(val('token').encode(),centre.token.encode()) or val('confirm')!='yes': self.send_body(403,'Confirmation or token missing','text/plain'); return
                theme='dark' if val('theme')=='dark' else 'light'
                name=centre.start(val('action'),val('batch'))
                self.send_response(303); self.send_header('Location','/?'+urlencode(dict(theme=theme,log=name))+'#logs'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length','0'); self.end_headers()
            except (ValueError,RuntimeError,OSError) as exc: self.send_body(409,render(centre,'light',notice=str(exc)))
    return Handler


def serve(port,centre):
    with ThreadingHTTPServer(('127.0.0.1',port),handler_for(centre,port)) as server:
        print(f'Control Centre V3: http://127.0.0.1:{port}/ | Ctrl+C to stop',flush=True)
        try: server.serve_forever()
        except KeyboardInterrupt: print('\nStopping HTTP server. Any already-started action must finish safely.',flush=True)
    centre.wait()


def self_test():
    from hashlib import sha256
    from http.client import HTTPConnection
    import paper_predictions as paper
    with TemporaryDirectory() as tmp:
        root=Path(tmp); data=root/'data'; data.mkdir(); c=Centre(root)
        with closing(sqlite3.connect(c.db)) as db:
            db.executescript('CREATE TABLE team_matches(id); CREATE TABLE predictions_log(id); INSERT INTO team_matches VALUES(1);')
            db.execute(paper.SCHEMA)
            for market,sel,prob in zip(v2.base.MARKETS,v2.base.SELECTIONS.values(),(.75,.4,.3,.3,.7,.6)):
                r=dict.fromkeys(paper.COLS,'test'); r.update(event_id='e',model_version='hybrid_v2',market=market,selection=sel,predicted_prob=prob,market_probability=None,odds=None,odds_captured_at=None,competition_key='Test',home_team='A <script>',away_team='B',canonical_home='A <script>',canonical_away='B',kickoff_utc='2099-12-15T12:00:00+00:00',predicted_at_utc='2026-12-13T12:00:00+00:00',history_cutoff='2026-12-13')
                db.execute('INSERT INTO paper_predictions('+','.join(paper.COLS)+') VALUES('+','.join('?' for _ in paper.COLS)+')',tuple(r[k] for k in paper.COLS))
            db.commit()
        original=sha256(c.db.read_bytes()).digest()
        assert integrity(c.db)['team_matches']==1
        name=c.start('backup',''); c.wait(); assert c.snapshot()['status']=='complete' and 'Verified backup:' in c.read_log(name)
        assert sha256(c.db.read_bytes()).digest()==original
        assert len(list(data.glob('real_football_control_backup_*.db')))==1
        name=c.start('health',''); c.wait(); assert 'Integrity: ok' in c.read_log(name)
        for a,b in [('shell',''),('audit','../bad'),('record','20261214_123456_000000')]:
            try: command_for(root,a,b)
            except ValueError: pass
            else: raise AssertionError('Invalid action accepted')
        assert '--record' in command_for(root,'record','')
        assert all(not any(x in (args or []) for x in ('--apply','--apply-plan','--approvals')) for _,_,args in ACTIONS.values())
        with daily.lock(data/'daily_paper_workflow.lock'):
            try: c.start('health','')
            except RuntimeError: pass
            else: raise AssertionError('Existing lock ignored')
        c.job={'status':'running','action':'health','log':name,'exit':None}
        try: c.start('health','')
        except RuntimeError: pass
        else: raise AssertionError('Concurrent action accepted')
        c.job=None
        assert '&lt;script&gt;' in render(c,'dark',notice='<script>')
        (root/'daily_paper_workflow.py').write_text('print("REVIEW REQUIRED: synthetic")\nraise SystemExit(2)\n',encoding='utf-8')
        name=c.start('workflow',''); c.wait(); assert c.snapshot()['status']=='review required' and 'REVIEW REQUIRED: synthetic' in c.read_log(name)
        (root/'daily_paper_workflow.py').write_text('raise SystemExit(1)\n',encoding='utf-8')
        c.start('workflow',''); c.wait(); assert c.snapshot()['status']=='failed'
        assert 'A &lt;script&gt;' in analytics(c,'') and 'action="/analytics"' in analytics(c,'')
        assert 'No fixtures match these filters' in analytics(c,'q=doesnotexist')
        # Use real HTTP requests against a temporary local database, no provider calls.
        server=ThreadingHTTPServer(('127.0.0.1',0),BaseHTTPRequestHandler); port=server.server_port; server.RequestHandlerClass=handler_for(c,port)
        t=threading.Thread(target=server.serve_forever,daemon=True); t.start()
        def request(method,path,headers=None,body=None):
            with closing(HTTPConnection('127.0.0.1',port,timeout=5)) as h:
                h.request(method,path,body,headers or {}); r=h.getresponse(); return r.status,r.read()
        try:
            assert request('GET','/')[0]==200
            assert request('GET','/analytics?q=A')[0]==200
            assert request('GET','/',{'Host':'evil.example'})[0]==403
            payload=urlencode(dict(token=c.token,action='health',confirm='yes',theme='light'))
            headers={'Origin':f'http://127.0.0.1:{port}','Content-Type':'application/x-www-form-urlencoded'}
            assert request('POST','/action',dict(headers,Origin='http://evil.example'),payload)[0]==403
            assert request('POST','/action',dict(headers,Origin='null'),payload)[0]==403
            assert request('POST','/action',{'Content-Type':'application/x-www-form-urlencoded'},payload)[0]==403
            assert request('POST','/action',headers,payload.replace(c.token,'bad'))[0]==403
            assert request('POST','/action',headers,payload.replace('confirm=yes','confirm=no'))[0]==403
            assert request('POST','/action',headers,payload)[0]==303
            c.wait(); assert c.snapshot()['status']=='complete'
            same=dict(headers,Origin='null',**{'Sec-Fetch-Site':'same-origin'})
            absent={'Content-Type':'application/x-www-form-urlencoded','Sec-Fetch-Site':'same-origin'}
            refonly={'Content-Type':'application/x-www-form-urlencoded','Referer':f'http://127.0.0.1:{port}/'}
            for h in (same,absent,refonly):
                assert request('POST','/action',h,payload.replace(c.token,'bad'))[0]==403
                assert request('POST','/action',h,payload.replace('confirm=yes','confirm=no'))[0]==403
                assert request('POST','/action',h,payload)[0]==303
                c.wait(); assert c.snapshot()['status']=='complete'
            for h in (dict(same,**{'Sec-Fetch-Site':'cross-site'}),dict(same,Origin='http://evil.example'),dict(same,Referer='http://evil.example/'),dict(same,Host='evil.example'),dict(headers,**{'Sec-Fetch-Site':'same-site'}),dict(refonly,Origin='null')):
                assert request('POST','/action',h,payload)[0]==403
            assert request('GET','/action')[0]==404
            assert sha256(c.db.read_bytes()).digest()==original
        finally: server.shutdown(); server.server_close(); t.join(); c.wait()
    print('Origin fix 2: same-origin fallback, foreign origin, bad Host, bad Referer and token tests passed.')
    print('V3 tests passed: allowlist, confirmation, origin/host/token checks, exclusive action, workflow lock, actual HTTP, integrated analytics filters, subprocess review/failure status, backup integrity, escaped output and database hash preservation.')


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__); g=p.add_mutually_exclusive_group(required=True); g.add_argument('--self-test',action='store_true'); g.add_argument('--serve',action='store_true'); p.add_argument('--port',type=int,default=8767); a=p.parse_args()
    if a.self_test: self_test()
    else:
        if not 1024<=a.port<=65535: p.error('Port must be 1024..65535')
        serve(a.port,Centre(ROOT))
