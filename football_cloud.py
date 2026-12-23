"""Authenticated Vercel gateway + persistent Python engine launcher.
Run --install in the original project. No prediction model changes.
The backend must be a single always-on Linux service with a persistent data/ mount.
"""
from __future__ import annotations
import argparse
from contextlib import closing
import base64
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
import zipfile

ROOT = Path(__file__).resolve().parent
LOCAL_PORT = 8770
MAX_BODY = 131072
MAX_REPLY = 4 * 1024 * 1024
MAX_SEED = 2 * 1024**3
READY = '.cloud-seeded-v1'
GET_ROUTES = frozenset(('/', '/analytics', '/predictions', '/expanded', '/daily-two', '/match-results', '/draws', '/draw-intelligence', '/draw-intelligence-results', '/draw-intelligence-ethiopia', '/over15-intelligence', '/connection-check'))
POST_ROUTES = frozenset(('/action', '/prediction-preview', '/expanded-preview', '/expanded-review', '/daily-two-record', '/daily-two-grade', '/match-results-refresh', '/draw-intelligence-record', '/draw-intelligence-grade', '/draw-intelligence-ethiopia-cycle', '/connection-check'))
FORWARDED_HEADERS = frozenset(('content-type','content-security-policy','x-content-type-options','x-frame-options','referrer-policy'))
# Share-code generation deliberately unavailable through the internet gateway.
DB_FILES = frozenset(('real_football.db','league_research/daily_two_odds_paper.db','league_research/draw_africa_candidates.db','league_research/draw_api_history.db','league_research/draw_history.db','league_research/draw_intelligence_paper.db','league_research/ethiopia_automation.db','league_research/match_results_cache.db','league_research/over15_challenger_paper.db','league_research/over15_consensus_v3.db','league_research/over15_v4_shadow.db','league_research/remaining_leagues.db','league_research/scotland/paper_forecasts.db','realnaps/realnaps_feed.sqlite3','vfl/vfl_research.sqlite3'))

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs): return None


def good_secret(s): return isinstance(s,str) and len(s)>=32 and s.isascii() and not any(c.isspace() for c in s)
def equal(a,b): return hmac.compare_digest(str(a).encode(),str(b).encode())
def valid_origin(s):
    try:
        p=urlsplit(s)
        return p.scheme=='https' and bool(p.hostname) and not p.username and not p.password and not p.path and not p.query and not p.fragment and p.port in (None,443)
    except ValueError: return False

def cfg():
    origin=os.getenv('PUBLIC_ORIGIN','').rstrip('/')
    backend=os.getenv('ENGINE_BACKEND_URL','').rstrip('/')
    user=os.getenv('DASHBOARD_USERNAME',''); password=os.getenv('DASHBOARD_PASSWORD',''); key=os.getenv('ENGINE_GATEWAY_KEY','')
    if not (valid_origin(origin) and valid_origin(backend) and origin!=backend and user and ':' not in user and good_secret(password) and good_secret(key) and not equal(password,key)):
        raise ValueError('Cloud environment missing or invalid')
    return origin,backend,user,password,key

def auth_ok(header,user,password):
    try:
        scheme,encoded=header.split(' ',1)
        if scheme.lower()!='basic':return False
        decoded=base64.b64decode(encoded,validate=True).decode('utf-8')
        return equal(decoded,user+':'+password)
    except (ValueError,UnicodeError):return False

def request_target(path,query):
    if not path.startswith('/') or path.startswith('//') or '\\' in path or any(ord(x)<32 for x in path+query):raise ValueError('Bad target')
    if len(path)+len(query)>4096:raise ValueError('Target too long')
    return quote(path,safe='/')+('?' + query if query else '')

def origin_ok(origin,ref,site,expected):
    if site and site!='same-origin':return False
    if origin and origin!=expected:return False
    if ref:
        try:p=urlsplit(ref)
        except ValueError:return False
        if p.scheme+'://'+p.netloc!=expected:return False
    return origin==expected or bool(ref)

def safe_location(value):
    if not value or not value.startswith('/') or value.startswith('//') or '\\' in value or any(ord(c)<32 for c in value):return False
    p=urlsplit(value)
    return not p.scheme and not p.netloc and p.path in GET_ROUTES

def wsgi_reply(start,code,body,headers=()):
    from http import HTTPStatus
    if isinstance(body,str):body=body.encode('utf-8')
    hs=list(headers); names={k.lower() for k,v in hs}
    for k,v in [('Content-Type','text/plain; charset=utf-8'),('Cache-Control','no-store, private'),('X-Content-Type-Options','nosniff'),('X-Frame-Options','DENY'),('Referrer-Policy','same-origin')]:
        if k.lower() not in names:hs.append((k,v))
    hs.append(('Content-Length',str(len(body))))
    start(f'{code} {HTTPStatus(code).phrase}',hs);return [body]

def app(environ,start_response):
    """Vercel WSGI entry point; password protected, no database writes here."""
    try:origin,backend,user,password,key=cfg()
    except ValueError:return wsgi_reply(start_response,503,'Cloud gateway not configured. Set the required Vercel environment variables.')
    if not auth_ok(environ.get('HTTP_AUTHORIZATION',''),user,password):
        return wsgi_reply(start_response,401,'Authentication required.',[('WWW-Authenticate','Basic realm="Football Research", charset="UTF-8"')])
    if environ.get('HTTP_HOST','').lower()!=urlsplit(origin).netloc.lower():return wsgi_reply(start_response,403,'Use the configured production URL.')
    method=environ.get('REQUEST_METHOD','');path=environ.get('PATH_INFO',''); query=environ.get('QUERY_STRING','')
    if method not in ('GET','POST'):return wsgi_reply(start_response,405,'Method unavailable.')
    if path not in (GET_ROUTES if method=='GET' else POST_ROUTES):return wsgi_reply(start_response,404,'Route unavailable in the cloud research gateway.')
    try:target=request_target(path,query)
    except ValueError:return wsgi_reply(start_response,400,'Invalid request target.')
    headers={'X-Engine-Gateway-Key':key,'Accept-Encoding':'identity'};data=None
    if method=='POST':
        if not origin_ok(environ.get('HTTP_ORIGIN',''),environ.get('HTTP_REFERER',''),environ.get('HTTP_SEC_FETCH_SITE',''),origin):return wsgi_reply(start_response,403,'Cross-origin form blocked.')
        if query:return wsgi_reply(start_response,400,'Unexpected form query.')
        if environ.get('CONTENT_TYPE','').split(';')[0]!='application/x-www-form-urlencoded':return wsgi_reply(start_response,415,'Unsupported form type.')
        try:n=int(environ.get('CONTENT_LENGTH',''))
        except ValueError:return wsgi_reply(start_response,400,'Invalid form length.')
        if not 1<=n<=MAX_BODY:return wsgi_reply(start_response,400,'Invalid form length.')
        data=environ['wsgi.input'].read(n)
        if len(data)!=n:return wsgi_reply(start_response,400,'Incomplete form.')
        headers['Content-Type']='application/x-www-form-urlencoded'
    try:
        req=Request(backend+target,data=data,headers=headers,method=method)
        try:r=build_opener(NoRedirect()).open(req,timeout=50)
        except HTTPError as exc:r=exc
        with r:
            code=r.code; content=r.read(MAX_REPLY+1)
            if len(content)>MAX_REPLY:return wsgi_reply(start_response,502,'Backend response too large.')
            out=[(k,v) for k,v in r.headers.items() if k.lower() in FORWARDED_HEADERS]
            if 300<=code<400:
                location=r.headers.get('Location','')
                if code!=303 or not safe_location(location):return wsgi_reply(start_response,502,'Unsafe backend redirect.')
                out.append(('Location',location))
            return wsgi_reply(start_response,code,content,out)
    except (OSError,ValueError,http.client.HTTPException):return wsgi_reply(start_response,503,'Persistent engine unavailable. Check backend logs.')


def gateway_handler(key):
    class Gateway(BaseHTTPRequestHandler):
        protocol_version='HTTP/1.0'
        def log_message(self,fmt,*args):
            # No URL query, form, API credential or authorization logging.
            return
        def send(self,status,body,headers=()):
            if isinstance(body,str):body=body.encode()
            self.send_response(status)
            for k,v in headers:self.send_header(k,v)
            if not any(k.lower()=='content-type' for k,v in headers):self.send_header('Content-Type','text/plain; charset=utf-8')
            self.send_header('Cache-Control','no-store, private');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        def do_GET(self):
            if self.path=='/__cloud_health':return self.send(200,'Gateway process running')
            self.forward('GET')
        def do_POST(self):self.forward('POST')
        def forward(self,method):
            values=self.headers.get_all('X-Engine-Gateway-Key',[])
            if len(values)!=1 or not equal(values[0],key):return self.send(403,'Forbidden')
            p=urlsplit(self.path)
            if p.scheme or p.netloc or p.fragment or p.path not in (GET_ROUTES if method=='GET' else POST_ROUTES):return self.send(404,'Unavailable')
            try:target=request_target(p.path,p.query)
            except ValueError:return self.send(400,'Bad request')
            if not (ROOT/'data'/READY).is_file():return self.send(503,'Historical data not imported. Complete the private data migration first.')
            headers={'Host':f'127.0.0.1:{LOCAL_PORT}'};data=None
            if method=='POST':
                if p.query or self.headers.get('Transfer-Encoding') or self.headers.get_content_type()!='application/x-www-form-urlencoded' or len(self.headers.get_all('Content-Length',[]))!=1:return self.send(400,'Invalid form')
                try:n=int(self.headers['Content-Length'])
                except ValueError:return self.send(400,'Invalid form length')
                if not 1<=n<=MAX_BODY:return self.send(400,'Invalid form length')
                self.connection.settimeout(15);data=self.rfile.read(n)
                if len(data)!=n:return self.send(400,'Incomplete form')
                headers.update({'Content-Type':'application/x-www-form-urlencoded','Origin':f'http://127.0.0.1:{LOCAL_PORT}','Sec-Fetch-Site':'same-origin'})
            con=http.client.HTTPConnection('127.0.0.1',LOCAL_PORT,timeout=45)
            try:
                con.request(method,target,data,headers);r=con.getresponse();body=r.read(MAX_REPLY+1)
                if len(body)>MAX_REPLY:return self.send(502,'Engine response too large')
                out=[(k,v) for k,v in r.getheaders() if k.lower() in FORWARDED_HEADERS]
                if 300<=r.status<400:
                    location=r.getheader('Location','')
                    if r.status!=303 or not safe_location(location):return self.send(502,'Unsafe engine redirect')
                    out.append(('Location',location))
                return self.send(r.status,body,out)
            except (OSError,http.client.HTTPException):return self.send(503,'Engine starting or unavailable')
            finally:con.close()
    return Gateway


def serve():
    key=os.getenv('ENGINE_GATEWAY_KEY','');data=ROOT/'data'
    if not good_secret(key):raise SystemExit('Set a separate ENGINE_GATEWAY_KEY (32+ characters).')
    if os.name!='posix' or not data.is_dir() or not os.path.ismount(data):raise SystemExit('Mount a persistent volume on the project data/ directory before starting. No ephemeral writes allowed.')
    # Original collector uses datetime.now().astimezone() for today/tomorrow.
    env=dict(os.environ,TZ='Africa/Lagos',DATABASE_PATH=str(data/'real_football.db'),PYTHONUNBUFFERED='1',PYTHONDONTWRITEBYTECODE='1')
    stop=threading.Event();child=None
    def supervise():
        nonlocal child
        while not stop.is_set():
            if (data/READY).is_file() and (data/'real_football.db').is_file() and (child is None or child.poll() is not None):
                child=subprocess.Popen([sys.executable,'control_centre_auto_refresh.py','--serve','--interval','10','--port',str(LOCAL_PORT)],cwd=ROOT,env=env,start_new_session=True)
                print('Existing dashboard process launched.',flush=True)
            stop.wait(15)
    server=ThreadingHTTPServer(('0.0.0.0',int(os.getenv('PORT','10000'))),gateway_handler(key))
    t=threading.Thread(target=supervise,daemon=True);t.start()
    def terminate(*_):raise KeyboardInterrupt
    signal.signal(signal.SIGTERM,terminate)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:
        stop.set();t.join(timeout=16);server.server_close()
        if child is not None and child.poll() is None:
            os.killpg(child.pid,signal.SIGTERM)
            try:child.wait(timeout=15)
            except subprocess.TimeoutExpired:os.killpg(child.pid,signal.SIGKILL);child.wait()


def eligible(rel):
    p=PurePosixPath(rel);parts=p.parts; name=p.name.lower()
    if not parts or p.is_absolute() or '..' in parts or '\\' in rel or any(x.startswith('.') for x in parts):return False
    if any('backup' in x.lower() or '.bak' in x.lower() or x.lower() in ('control_logs','logs') for x in parts):return False
    if p.suffix.lower() in ('.db','.sqlite','.sqlite3'):return rel in DB_FILES
    if name.endswith(('-wal','-shm','-journal','.lock','.log','.key','.pem','.py','.exe','.env')):return False
    return parts[0] in ('league_research','history_batches','csv_staging','vfl','realnaps') and p.suffix.lower() in ('.json','.csv','.html','.htm','.zip','.txt','.gz')

def digest(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for b in iter(lambda:f.read(1048576),b''):h.update(b)
    return h.hexdigest()

def integrity(db):
    with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        if c.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:raise ValueError('SQLite integrity failure: '+db.name)
        if db.name=='real_football.db':
            for n in ('team_matches','fixtures','odds','predictions_log','paper_predictions'):
                count=c.execute('SELECT COUNT(*) FROM '+n).fetchone()[0]
                print(n,count)
                if n=='team_matches' and count==0:raise ValueError('No historical matches')

def export_data(root,out):
    data=root/'data';out=out.resolve()
    if out.exists():raise ValueError('Export already exists; choose a new filename')
    if not (data/'real_football.db').is_file():raise ValueError('Main database missing')
    with tempfile.TemporaryDirectory() as td:
        staging=Path(td);manifest={}
        for src in sorted(data.rglob('*')):
            rel=src.relative_to(data).as_posix()
            if not src.is_file() or src.is_symlink() or any(p.is_symlink() for p in src.parents if p!=data.parent) or not eligible(rel):continue
            dest=staging/rel;dest.parent.mkdir(parents=True,exist_ok=True)
            if rel in DB_FILES:
                with closing(sqlite3.connect(src.resolve().as_uri()+'?mode=ro',uri=True)) as c, closing(sqlite3.connect(dest)) as d:c.backup(d)
                integrity(dest)
            else:shutil.copyfile(src,dest)
            manifest[rel]={'size':dest.stat().st_size,'sha256':digest(dest)}
        if 'real_football.db' not in manifest:raise ValueError('Missing main database in export')
        if sum(v['size'] for v in manifest.values())>MAX_SEED:raise ValueError('Export exceeds 2 GiB cap')
        with zipfile.ZipFile(out,'x',compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr('manifest.json',json.dumps(manifest,sort_keys=True))
            for rel in manifest:z.write(staging/rel,'data/'+rel)
        print('Export:',out,'| files:',len(manifest),'| SHA256:',digest(out))
        print('Keep this private; do not commit or upload to Vercel.')

def import_data(root,archive):
    data=root/'data'
    if not data.is_dir() or not os.path.ismount(data):raise ValueError('Import requires the persistent disk mount')
    if (data/READY).exists() or any(data.iterdir()):raise ValueError('Persistent data directory is not empty; refusing to overwrite')
    with tempfile.TemporaryDirectory(dir=data,prefix='.seed-') as td,zipfile.ZipFile(archive) as z:
        staging=Path(td); infos=z.infolist();names=[i.filename for i in infos]
        if len(set(names))!=len(names) or len(names)>50000 or sum(i.file_size for i in infos)>MAX_SEED:raise ValueError('Unsafe archive limits')
        if 'manifest.json' not in names or z.getinfo('manifest.json').file_size>8*1024**2:raise ValueError('Manifest missing or too large')
        manifest=json.loads(z.read('manifest.json'))
        if not isinstance(manifest,dict) or 'real_football.db' not in manifest or set(names)!={'manifest.json',*('data/'+k for k in manifest)}:raise ValueError('Manifest mismatch')
        for rel,m in manifest.items():
            if not eligible(rel) or not isinstance(m,dict):raise ValueError('Unexpected path')
            info=z.getinfo('data/'+rel)
            if info.file_size!=m['size']:raise ValueError('File length mismatch')
            dest=staging/rel;dest.parent.mkdir(parents=True,exist_ok=True)
            with z.open(info) as f,dest.open('xb') as o:shutil.copyfileobj(f,o)
            if not equal(digest(dest),m['sha256']):raise ValueError('Hash mismatch')
            if rel in DB_FILES:integrity(dest)
        # Check all files before exposing data to the engine; marker is written last.
        for p in staging.iterdir():p.rename(data/p.name)
        (data/READY).write_text('Verified import\n',encoding='utf-8')
    print('Verified persistent seed imported:',len(manifest),'files.')


def install(root):
    if not (root/'paper_dashboard_v4_repaired.py').is_file() or not (root/'control_centre_auto_refresh.py').is_file():raise ValueError('Run in the original football engine root')
    files={'app.py':'from football_cloud import app\n','pyproject.toml':'[tool.vercel]\nentrypoint = "app:app"\n','.python-version':'3.12\n'}
    # Refuse to clobber unrelated application configuration.
    for name,value in files.items():
        p=root/name
        if p.exists() and p.read_text().strip()!=value.strip():raise ValueError('Existing '+name+' conflicts: review before proceeding')
    for name,value in files.items():
        (root/name).write_text(value,encoding='utf-8')
    ignore=root/'.gitignore';old=ignore.read_text(encoding='utf-8') if ignore.exists() else ''
    extra=['football_engine_source.zip','football_cloud_seed*.zip','data/','.env','.env.*','!.env.example']
    with ignore.open('a',encoding='utf-8') as f:
        f.write('\n'+''.join(x+'\n' for x in extra if x not in old.splitlines()))
    print('Created Vercel entry point and Python configuration. No existing model changed.')


def selftest():
    import unittest.mock as mock
    assert origin_ok('https://example.com','','same-origin','https://example.com')
    assert not origin_ok('https://evil.com','','same-origin','https://example.com')
    assert not origin_ok('','','','https://example.com')
    assert not eligible('../real_football.db') and not eligible('real_football_migration_backup.db')
    assert eligible('league_research/draw_history.db') and eligible('history_batches/sample/source.zip')
    assert '/prediction-share' not in POST_ROUTES and '/expanded-share' not in POST_ROUTES
    assert not auth_ok('Basic garbage','user','p'*32)
    assert safe_location('/?theme=light#logs') and not safe_location('//evil.test') and not safe_location('https://evil.test')
    with mock.patch.dict(os.environ,{},clear=True):
        state=[];assert b'not configured' in b''.join(app({},lambda s,h: state.append(s)));assert state[0].startswith('503')
    env={'PUBLIC_ORIGIN':'https://football.example','ENGINE_BACKEND_URL':'https://engine.example','DASHBOARD_USERNAME':'user','DASHBOARD_PASSWORD':'p'*32,'ENGINE_GATEWAY_KEY':'k'*32}
    basic='Basic '+base64.b64encode(('user:'+env['DASHBOARD_PASSWORD']).encode()).decode()
    class FakeResponse:
        code=200;headers={'Content-Type':'text/html'}
        def __enter__(self):return self
        def __exit__(self,*a):pass
        def read(self,n):return b'<h1>Existing engine</h1>'
    class FakeOpener:
        def open(self,req,timeout):
            assert req.full_url=='https://engine.example/' and req.get_header('X-engine-gateway-key')=='k'*32
            return FakeResponse()
    with mock.patch.dict(os.environ,env,clear=True),mock.patch(__name__+'.build_opener',return_value=FakeOpener()):
        state=[];app({},lambda s,h:state.append(s));assert state[-1].startswith('401')
        e={'HTTP_AUTHORIZATION':basic,'HTTP_HOST':'football.example','REQUEST_METHOD':'GET','PATH_INFO':'/','QUERY_STRING':''}
        assert b'Existing engine' in b''.join(app(e,lambda s,h:state.append(s)));assert state[-1].startswith('200')
        app(dict(e,REQUEST_METHOD='POST',PATH_INFO='/prediction-share'),lambda s,h:state.append(s));assert state[-1].startswith('404')
        app(dict(e,REQUEST_METHOD='POST',PATH_INFO='/action',HTTP_ORIGIN='https://evil.com'),lambda s,h:state.append(s));assert state[-1].startswith('403')
    with tempfile.TemporaryDirectory() as td:
        r=Path(td);(r/'data').mkdir();db=r/'data'/'real_football.db'
        with closing(sqlite3.connect(db)) as c, c:
            for n in ('team_matches','fixtures','odds','predictions_log','paper_predictions'):c.execute('create table '+n+'(id int)');c.execute('insert into '+n+' values(1)')
        out=r/'seed.zip';export_data(r,out)
        with zipfile.ZipFile(out) as z:assert set(z.namelist())=={'manifest.json','data/real_football.db'}
        r2=r/'mounted';(r2/'data').mkdir(parents=True)
        with mock.patch('os.path.ismount',return_value=True):import_data(r2,out)
        assert (r2/'data'/READY).is_file()
    print('PASS: authentication, origin/route gates, gateway forwarding, isolated SQLite export and verified import.')

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);g=p.add_mutually_exclusive_group(required=True)
    g.add_argument('--install',action='store_true');g.add_argument('--serve',action='store_true');g.add_argument('--export',type=Path);g.add_argument('--import-seed',type=Path);g.add_argument('--self-test',action='store_true')
    a=p.parse_args()
    if a.self_test:selftest()
    elif a.install:install(ROOT)
    elif a.serve:serve()
    elif a.export:export_data(ROOT,a.export)
    else:import_data(ROOT,a.import_seed)
