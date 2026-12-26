"""V13: remembered private dashboard sign-in, fast Vercel home, optional Render
cache hydration batching. Preserves V11 styling, V12 cloud jobs and V9 engine.
No change to prediction models, credits, database schema or scheduled jobs.
"""
from __future__ import annotations

import argparse
import ast
import base64
import hashlib
import hmac
from html import escape
import json
import os
from pathlib import Path
import re
import secrets
import time
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, build_opener

ROOT = Path(__file__).resolve().parent
COOKIE = "__Host-fr_session"
REMEMBER = 30 * 86400
BROWSER_SESSION = 12 * 3600
MAX_FORM = 4096
BATCH_BYTES = 512 * 1024
BATCH_FILES = 32
SUFFIX = "\n\n# Football Research V13 remembered sessions and fast home\nfrom football_cloud_session_v13 import wrap_app as _fr_session_wrap\napp = _fr_session_wrap(app)\n"

# One status check per deliberate home visit; never poll or schedule keep-alive.
# Health checks do not consume provider credits or import data.
WAKE_JS = """(function(){const el=document.getElementById('engine-status');if(!el)return;fetch('/engine-status',{credentials:'same-origin',cache:'no-store'}).then(function(r){return r.json();}).then(function(j){el.textContent=j.ready?'Engine online. Detailed pages still load their saved data.':'Engine not confirmed ready. It may still be starting; open a research page or refresh later.';el.dataset.state=j.ready?'online':'waiting';}).catch(function(){el.textContent='Engine status unavailable. You can still navigate the dashboard.';el.dataset.state='waiting';});})();"""
SCRIPT_HASH = base64.b64encode(hashlib.sha256(WAKE_JS.encode()).digest()).decode()
CSS = """
:root{color-scheme:light;--ink:#16332b;--muted:#526a60;--bg:#f1f5f3;--panel:#fff;--line:#d9e4de;--accent:#08785e}
*{box-sizing:border-box}body{margin:0;font:15px/1.55 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:var(--ink);background:var(--bg)}
body.dark{color-scheme:dark;--ink:#e4f0e8;--muted:#a6b8ae;--bg:#10211a;--panel:#1a2f25;--line:#385347;--accent:#58d6a4}
main{max-width:1120px;margin:auto;padding:24px 20px}h1,h2,h3,p{margin:0}h1{font-size:clamp(22px,4.7vw,34px);line-height:1.18}h2{font-size:20px}
.fr13-head{display:flex;justify-content:space-between;gap:14px;align-items:center;margin:0 0 24px}.fr13-brand{display:flex;gap:12px;align-items:center}.fr13-mark{display:grid;place-items:center;background:#0d3528;color:#98e5bd;font-weight:750;width:44px;height:44px;border-radius:12px}.fr13-sub{color:var(--muted);font-size:13px;margin-top:5px}
.fr13-status{padding:13px 15px;background:var(--panel);border:1px solid var(--line);border-radius:12px;margin:0 0 18px;color:var(--muted)}
.fr13-status[data-state=online]{border-color:#82bca2}.fr13-links{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,230px),1fr));gap:12px;margin:12px 0 24px}
.fr13-card{display:block;border:1px solid var(--line);background:var(--panel);border-radius:13px;padding:17px;color:var(--ink);text-decoration:none;min-height:100px;transition:border-color .12s}.fr13-card:hover{border-color:#08785e}.fr13-card h3{font-size:16px}.fr13-card p{margin-top:5px;font-size:13px;color:var(--muted)}
.fr13-quiet{border:1px solid var(--line);background:var(--panel);color:var(--ink);border-radius:8px;padding:10px 13px;text-decoration:none;cursor:pointer;font-weight:600;font-size:13px;min-height:42px}
.fr13-login{min-height:100dvh;display:grid;place-items:center;padding:20px}.fr13-login-box{width:min(100%,420px);padding:30px;background:var(--panel);border:1px solid var(--line);border-radius:18px;box-shadow:0 12px 45px #173c2720}
.fr13-login-box h1{margin:18px 0 6px;font-size:27px}.fr13-login-box p{color:var(--muted);margin-bottom:20px}.fr13-login-box label{display:block;font-weight:600;margin:12px 0 5px}.fr13-login-box input:not([type=checkbox]){width:100%;border:1px solid var(--line);padding:13px;background:var(--bg);color:var(--ink);border-radius:9px;font:inherit;min-height:46px}
.fr13-login-box .remember{display:flex;align-items:center;gap:9px;font-size:14px;font-weight:500;margin:18px 0}.fr13-login-box input[type=checkbox]{width:19px;height:19px;accent-color:#08785e}
.fr13-login-box button{width:100%;padding:13px;background:#08785e;color:white;border:0;border-radius:9px;font:650 15px system-ui;min-height:46px;cursor:pointer}.fr13-error{color:#a52e34!important;font-size:14px}
@media(max-width:820px){main{padding:16px 12px}.fr13-head{margin-bottom:16px}.fr13-links{grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}.fr13-card{padding:12px;min-height:110px}.fr13-card h3{font-size:14px}.fr13-card p{font-size:12px}}
@media(max-width:360px){.fr13-links{grid-template-columns:1fr}.fr13-head{gap:8px}}
"""
LINKS = (
    ("/over15-intelligence","Over 1.5 intelligence","Upcoming model forecasts and paper research."),
    ("/predictions","Prediction preview","Review stored eligible fixtures and estimates."),
    ("/match-results","Match results","Find completed matches and archive scores."),
    ("/over15-intelligence?view=report&days=14","Performance","V3 and V4 accuracy and historical evidence."),
    ("/dashboard","Full control centre","Original overview, research records and system status."),
    ("/draws","Full-time draw research","Independent draw model analysis."),
    ("/daily-two","Daily 2 Odds research","Original read-only research page."),
    ("/expanded","Expanded leagues","Additional league research."),
    ("/analytics","Analytics","Detailed original performance analytics."),
    ("/draw-intelligence","Draw intelligence","Source-separated draw analysis."),
    ("/connection-check","Connection check","Existing diagnostics."),
)
escape_html = lambda x: escape(str(x),quote=True)


def signing_key(config):
    # Domain separation. Changing the existing password, username, origin or
    # gateway key invalidates every remembered session.
    origin,backend,user,password,key=config
    context=json.dumps(["fr-session-v13",origin,user,password],ensure_ascii=False,separators=(",",":")).encode()
    return hmac.new(key.encode(),context,hashlib.sha256).digest()


def session_token(config,remember=True,now=None):
    now=int(time.time() if now is None else now)
    lifetime=REMEMBER if remember else BROWSER_SESSION
    payload=f"{now}.{now+lifetime}.{secrets.token_hex(24)}"
    return payload+"."+hmac.new(signing_key(config),payload.encode(),hashlib.sha256).hexdigest()


def verify_token(token,config,now=None):
    if not isinstance(token,str) or not re.fullmatch(r"\d{1,12}\.\d{1,12}\.[0-9a-f]{48}\.[0-9a-f]{64}",token):
        return False
    issue,exp,nonce,mac=token.split(".")
    now=int(time.time() if now is None else now)
    issue,exp=int(issue),int(exp)
    if not issue<=now<exp or exp-issue not in (REMEMBER,BROWSER_SESSION):
        return False
    expected=hmac.new(signing_key(config),token.rsplit(".",1)[0].encode(),hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac,expected)


def cookie_value(header):
    if not isinstance(header,str) or len(header)>16384:
        return ""
    found=[]
    for segment in header.split(";"):
        name,sep,value=segment.strip().partition("=")
        if sep and name==COOKIE:
            found.append(value)
    return found[0] if len(found)==1 else ""


def cookie(token,remember=True,clear=False):
    # __Host- prefix: Secure, Path=/, no Domain. Never store credentials in it.
    result=f"{COOKIE}={token}; Path=/; Secure; HttpOnly; SameSite=Lax"
    if clear:
        return result+"; Max-Age=0"
    return result+(f"; Max-Age={REMEMBER}" if remember else "")


def logout_token(config,session):
    return hmac.new(signing_key(config),("fr-logout-v13|"+session).encode(),hashlib.sha256).hexdigest()


def parse_form(env,allowed,max_fields):
    if env.get("HTTP_TRANSFER_ENCODING") or env.get("CONTENT_TYPE","").split(";")[0]!="application/x-www-form-urlencoded":
        raise ValueError("Unsupported form")
    n=int(env.get("CONTENT_LENGTH",""))
    if not 1<=n<=MAX_FORM:
        raise ValueError("Invalid form length")
    raw=env["wsgi.input"].read(n)
    if len(raw)!=n:
        raise ValueError("Incomplete form")
    result=parse_qs(raw.decode("utf-8"),keep_blank_values=True,strict_parsing=True,max_num_fields=max_fields)
    if not set(result)<=allowed or any(len(v)!=1 for v in result.values()):
        raise ValueError("Invalid form fields")
    return {k:v[0] for k,v in result.items()}


def login_page(error=""):
    """No backend calls, no credentials in HTML, no remote assets."""
    html='<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Sign in | Football Research</title><style>'+CSS+'</style></head><body><main class="fr13-login"><section class="fr13-login-box"><span class="fr13-mark">FR</span><h1>Football Research</h1><p>Sign in to your private dashboard.</p>'
    if error:
        html+='<p class="fr13-error" role="alert">'+escape_html(error)+'</p>'
    html+='<form action="/login" method="post"><label for="username">Username</label><input id="username" name="username" autocomplete="username" required maxlength="256"><label for="password">Password</label><input id="password" name="password" type="password" autocomplete="current-password" required maxlength="1024"><label class="remember"><input type="checkbox" name="remember" value="yes" checked> Remember this device for 30 days</label><button type="submit">Sign in</button></form></section></main></body></html>'
    return html


def home(config,session,theme):
    import football_cloud_controls_v12 as controls
    origin,backend,user,password,key=config
    theme="dark" if theme=="dark" else "light"
    out='<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Football Research | Control centre</title><style>'+CSS+controls.CSS+'</style></head><body class="'+theme+'"><main><header class="fr13-head"><div class="fr13-brand"><span class="fr13-mark">FR</span><div><h1>Football Research</h1><p class="fr13-sub">Control centre</p></div></div><form method="post" action="/logout"><input type="hidden" name="token" value="'+logout_token(config,session)+'"><button type="submit" class="fr13-quiet">Sign out</button></form></header>'
    out+='<div role="status" aria-live="polite" class="fr13-status" id="engine-status" data-state="waiting">Checking engine connection… Detailed research pages may take longer after inactivity.</div>'
    out+='<h2>Research workspace</h2><div class="fr13-links">'
    for href,label,desc in LINKS:
        out+='<a class="fr13-card" href="'+escape_html(href)+'"><h3>'+escape_html(label)+'</h3><p>'+escape_html(desc)+'</p></a>'
    out+='</div>'+controls.panel(key,user,theme)
    out+='<p><a class="fr13-quiet" href="/?theme='+("light" if theme=="dark" else "dark")+'">'+("Light" if theme=="dark" else "Dark")+' appearance</a></p>'
    out+='</main><script>'+WAKE_JS+'</script></body></html>'
    try:
        import football_mobile_ui as mobile
        return mobile.transform(out,"/","")
    except Exception:
        return out


def check_engine(backend):
    """Only the existing fixed health endpoint. One request, no retries."""
    import football_cloud as fc
    if not fc.valid_origin(backend):
        return False
    try:
        req=Request(backend+"/__cloud_health",method="GET",headers={"Accept-Encoding":"identity"})
        with build_opener(fc.NoRedirect()).open(req,timeout=75) as response:
            return response.code==200 and response.read(256).strip()==b"Gateway process running"
    except Exception:
        return False


def wrap_app(base_app,health=check_engine):
    """Outer WSGI session wall. The old app receives Basic auth internally ONLY
    after we have independently verified a signed session cookie.
    """
    if getattr(base_app,"_fr_session_v13",False):
        return base_app
    import football_cloud as fc
    def reply(start,code,body,content_type="text/html; charset=utf-8",extra=(),script=False):
        csp="default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        if script:
            csp+="; script-src 'sha256-"+SCRIPT_HASH+"'; connect-src 'self'"
        return fc.wsgi_reply(start,code,body,[("Content-Type",content_type),("Content-Security-Policy",csp),*extra])
    def redirect(start,target,extra=()):
        # All redirect destinations are fixed local paths.
        return fc.wsgi_reply(start,303,"", [("Location",target),*extra])
    def app(env,start):
        path,method=env.get("PATH_INFO",""),env.get("REQUEST_METHOD","")
        q=env.get("QUERY_STRING","")
        try:
            config=fc.cfg()
        except ValueError:
            return fc.wsgi_reply(start,503,"Cloud gateway not configured.")
        origin,backend,user,password,key=config
        if env.get("HTTP_HOST","").lower()!=urlsplit(origin).netloc.lower():
            return fc.wsgi_reply(start,403,"Use the configured production URL.")
        # Avoid browser favicon triggering an unnecessary challenge.
        if path=="/favicon.ico" and method in ("GET","HEAD"):
            return fc.wsgi_reply(start,204,b"")
        if method not in ("GET","POST"):
            return fc.wsgi_reply(start,405,"Method unavailable.")
        session=cookie_value(env.get("HTTP_COOKIE",""))
        authenticated=verify_token(session,config)
        def same_origin():
            return not q and fc.origin_ok(env.get("HTTP_ORIGIN",""),env.get("HTTP_REFERER",""),
                 env.get("HTTP_SEC_FETCH_SITE",""),origin)
        if path=="/login":
            if method=="GET":
                return redirect(start,"/") if authenticated else reply(start,200,login_page())
            if not same_origin():
                return fc.wsgi_reply(start,403,"Cross-origin sign-in blocked.")
            try:
                f=parse_form(env,{"username","password","remember"},3)
                if not {"username","password"}<=set(f) or f.get("remember","yes")!="yes":
                    raise ValueError("Invalid fields")
                if len(f["username"])>256 or len(f["password"])>1024:
                    raise ValueError("Invalid credentials length")
                # Bitwise AND avoids short-circuit on the username comparison.
                match=fc.equal(f["username"],user) & fc.equal(f["password"],password)
            except (ValueError,KeyError,UnicodeError):
                return reply(start,400,login_page("Please check the sign-in form."))
            if not match:
                # No WWW-Authenticate header; a browser popup is never triggered.
                return reply(start,401,login_page("Incorrect username or password."))
            remember=f.get("remember")=="yes"
            return redirect(start,"/",[("Set-Cookie",cookie(session_token(config,remember),remember))])
        if not authenticated:
            if path=="/engine-status":
                return reply(start,401,'{"ready":false}',"application/json")
            if method=="GET":
                return redirect(start,"/login")
            return reply(start,403,login_page("Your session expired. Sign in and submit your action again."))
        if path=="/logout":
            if method!="POST" or not same_origin():
                return fc.wsgi_reply(start,403,"Use the dashboard sign-out button.")
            try:
                f=parse_form(env,{"token"},1)
                if set(f)!={"token"} or not hmac.compare_digest(f["token"],logout_token(config,session)):
                    raise ValueError("Invalid sign-out token")
            except (ValueError,UnicodeError,KeyError,TypeError):
                return fc.wsgi_reply(start,403,"Sign-out form invalid; reload the dashboard.")
            return redirect(start,"/login",[("Set-Cookie",cookie("",clear=True))])
        if path=="/engine-status":
            if method!="GET" or q:
                return fc.wsgi_reply(start,400,"Invalid status request.")
            return reply(start,200,json.dumps({"ready":bool(health(backend))}),"application/json")
        if path=="/" and method=="GET" and q in ("","theme=light","theme=dark"):
            # No Render or Neon round trip for the first authenticated screen.
            return reply(start,200,home(config,session,"dark" if q=="theme=dark" else "light"),script=True)
        # Preserve all existing V11/V12 routes, origin tests, forms and responses.
        # Incoming browser Authorization is ignored, including after sign-out.
        inner=dict(env)
        inner["HTTP_AUTHORIZATION"]="Basic "+base64.b64encode((user+":"+password).encode()).decode()
        inner.pop("HTTP_COOKIE",None)
        if path=="/dashboard":
            if method!="GET":
                return fc.wsgi_reply(start,405,"GET required.")
            inner["PATH_INFO"]="/"
        # Only internal authentication is injected; no secret is returned.
        def safe_start(status,headers,exc_info=None):
            headers=[(k,v) for k,v in headers if k.lower() not in ("www-authenticate","set-cookie")]
            return start(status,headers,exc_info)
        return base_app(inner,safe_start)
    app._fr_session_v13=True
    return app


def batches(pending,remote):
    """Small payload groups bounded by compressed bytes AND file count;
    large payloads retain the original one-file retrieval path."""
    group=[]
    total=0
    for rel in pending:
        size=remote[rel][2]
        if size>BATCH_BYTES:
            if group:
                yield group
                group,total=[],0
            yield [rel]
            continue
        if group and (total+size>BATCH_BYTES or len(group)>=BATCH_FILES):
            yield group
            group,total=[],0
        group.append(rel)
        total+=size
    if group:
        yield group


def batched_hydrate(c,remote,free=None):
    """Original hydration semantics, fewer SQL round trips on cold cache.
    Never change durable snapshots, skip hash validation, or trust partial files.
    Called under the existing Neon transaction/lock, just like V9 hydration.
    """
    if free is None:
        import football_cloud_free as free
    import gc
    if "real_football.db" not in remote:
        raise ValueError("Neon seed missing")
    free.check_limits(remote)
    gc.collect()
    for p in free.DATA.rglob("*"):
        if p.is_symlink():
            raise ValueError("Unexpected symlink in cache")
        if p.is_file() and p.name.endswith(("-wal","-shm","-journal")):
            p.unlink()
    for rel,p in free.local_files().items():
        if rel not in remote:
            p.unlink()
    pending=[]
    for rel,(size,digest,_) in remote.items():
        p=free.DATA/rel
        if p.is_file() and p.stat().st_size==size and free.fc.digest(p)==digest:
            continue
        pending.append(rel)
    queries=0
    for group in batches(pending,remote):
        if len(group)==1:
            rel=group[0]
            values=c.run("SELECT raw_size,sha256,payload FROM "+free.TABLE+" WHERE path=:p",p=rel)
            rows=[(rel,*r) for r in values]
        else:
            params={f"p{i}":p for i,p in enumerate(group)}
            marks=",".join(":"+k for k in params)
            rows=c.run("SELECT path,raw_size,sha256,payload FROM "+free.TABLE+" WHERE path IN ("+marks+")",**params)
        queries+=1
        if len(rows)!=len(group) or {r[0] for r in rows}!=set(group):
            raise ValueError("Hydration group mismatch")
        for rel,n,h,payload in rows:
            if (int(n),h,len(payload))!=remote[rel]:
                raise ValueError("Hydration inventory changed")
            raw=free.unpack(int(n),h,payload)
            p=free.DATA/rel
            p.parent.mkdir(parents=True,exist_ok=True)
            temp=p.with_name("."+p.name+".hydrate")
            if temp.is_symlink():
                raise ValueError("Unexpected staging symlink")
            temp.write_bytes(raw)
            temp.replace(p)
    (free.DATA/free.fc.READY).write_text("Verified Neon cache\n")
    if pending:
        print("Cloud hydration V13:",len(pending),"files in",queries,"payload queries",flush=True)


def serve():
    if os.getenv("RENDER","").lower()!="true" or os.name!="posix":
        raise SystemExit("Use --serve only as the Render start command.")
    import football_cloud_free as free
    import football_cloud_history_v9 as history
    # Keep every existing V9 job, worker, quota, lock and commit path intact.
    free.hydrate=batched_hydrate
    print("V13 batched cache hydration enabled; V9 cloud jobs retained.",flush=True)
    history.serve()


def install():
    path=ROOT/"app.py"
    for name in ("app.py","football_cloud.py","football_mobile_ui.py","football_cloud_controls_v12.py"):
        if not (ROOT/name).is_file():
            raise SystemExit("Missing "+name+"; use the existing V12 project folder.")
    old=path.read_text(encoding="utf-8")
    if old.endswith(SUFFIX):
        print("V13 already installed.")
        return
    if "_fr_session_wrap" in old or "football_cloud_session_v13" in old:
        raise SystemExit("Unexpected existing V13 changes; no update made.")
    if "_fr_cloud_controls" not in old or "_fr_mobile_wrap" not in old:
        raise SystemExit("Existing V11 and V12 app wrappers not found; no update made.")
    ast.parse(old)
    new=old+SUFFIX
    ast.parse(new)
    backup=ROOT/"data"/"app.pre-v13.py"
    backup.parent.mkdir(parents=True,exist_ok=True)
    if backup.exists() and backup.read_text(encoding="utf-8")!=old:
        raise SystemExit("Existing backup differs; no changes made.")
    backup.write_text(old,encoding="utf-8")
    temp=path.with_suffix(".v13.tmp")
    temp.write_text(new,encoding="utf-8")
    temp.replace(path)
    print("V13 installed. Existing V11/V12 gateway kept.")


def uninstall():
    path=ROOT/"app.py"
    old=path.read_text(encoding="utf-8")
    if not old.endswith(SUFFIX):
        raise SystemExit("Exact V13 suffix missing; no changes made.")
    path.write_text(old[:-len(SUFFIX)],encoding="utf-8")
    print("Removed V13 frontend wrapper; V11 and V12 retained.")


def selftest():
    import io
    import tempfile
    import zlib
    from types import SimpleNamespace
    from unittest.mock import patch
    from urllib.parse import urlencode
    import football_cloud as fc
    import football_mobile_ui as mobile
    import football_cloud_controls_v12 as controls
    envs={"PUBLIC_ORIGIN":"https://dashboard.example","ENGINE_BACKEND_URL":"https://engine.example",
          "DASHBOARD_USERNAME":"tester","DASHBOARD_PASSWORD":"p"*40,"ENGINE_GATEWAY_KEY":"k"*40}
    calls=[]
    def render(env,start):
        assert fc.auth_ok(env.get("HTTP_AUTHORIZATION",""),envs["DASHBOARD_USERNAME"],envs["DASHBOARD_PASSWORD"])
        assert "HTTP_COOKIE" not in env
        calls.append((env["PATH_INFO"],env["REQUEST_METHOD"]))
        return fc.wsgi_reply(start,200,'<!doctype html><html><head></head><body><main>Original '+escape_html(env["PATH_INFO"])+'</main></body></html>',[("Content-Type","text/html")])
    jobs=[]
    def job(backend,key,name):
        assert backend==envs["ENGINE_BACKEND_URL"] and key==envs["ENGINE_GATEWAY_KEY"]
        jobs.append(name)
        return 200,{"status":"ok","fixtures":14,"updated_files":1},None
    health_calls=[]
    def health(backend):
        health_calls.append(backend)
        return True
    app=wrap_app(controls.wrap_app(mobile.wrap_app(render),job),health)
    def req(path="/",method="GET",form=None,session="",extra=None):
        data=urlencode(form or {}).encode()
        env=dict(PATH_INFO=path,REQUEST_METHOD=method,QUERY_STRING="",HTTP_HOST="dashboard.example",
            HTTP_COOKIE=session,HTTP_ORIGIN="https://dashboard.example",HTTP_SEC_FETCH_SITE="same-origin",
            CONTENT_TYPE="application/x-www-form-urlencoded",CONTENT_LENGTH=str(len(data)),**{"wsgi.input":io.BytesIO(data)})
        env.update(extra or {})
        state={}
        def start(s,h,e=None):
            state.update(code=int(s.split()[0]),headers=dict(h))
        body=b"".join(app(env,start)).decode()
        assert "WWW-Authenticate" not in state["headers"]
        assert "no-store" in state["headers"].get("Cache-Control","")
        return state,body
    with patch.dict(os.environ,envs):
        cfg=fc.cfg()
        t=session_token(cfg,True,100)
        assert verify_token(t,cfg,100) and verify_token(t,cfg,100+REMEMBER-1)
        assert not verify_token(t,cfg,100+REMEMBER)
        assert not verify_token(t[:-1]+("a" if t[-1]!="a" else "b"),cfg,101)
        c=list(cfg);c[3]="q"*40
        assert not verify_token(t,tuple(c),101)
        assert not verify_token(session_token(cfg,False,100),cfg,100+BROWSER_SESSION)
        assert cookie_value(COOKIE+"="+t+"; "+COOKIE+"="+t)==""
        assert req()[0]["headers"]["Location"]=="/login"
        assert req("/predictions")[0]["code"]==303 and not calls
        # Browser-cached Basic credentials must not bypass logout or cookie requirement.
        basic="Basic "+base64.b64encode((cfg[2]+":"+cfg[3]).encode()).decode()
        assert req(extra={"HTTP_AUTHORIZATION":basic})[0]["code"]==303
        assert req("/favicon.ico")[0]["code"]==204
        assert req("/login")[0]["code"]==200 and not calls
        credentials={"username":cfg[2],"password":cfg[3],"remember":"yes"}
        assert req("/login","POST",credentials,extra={"HTTP_ORIGIN":"https://evil.example"})[0]["code"]==403
        assert req("/login","POST",{**credentials,"password":"bad"})[0]["code"]==401
        assert req("/login","POST",credentials,extra={"HTTP_HOST":"evil.example"})[0]["code"]==403
        state,body=req("/login","POST",credentials)
        assert state["code"]==303 and state["headers"]["Location"]=="/"
        sc=state["headers"]["Set-Cookie"]
        assert all(s in sc for s in ("Secure","HttpOnly","SameSite=Lax","Path=/","Max-Age=2592000"))
        sess=sc.split(";",1)[0]
        state,body=req(session=sess)
        assert state["code"]==200 and "Research workspace" in body and "Record V3 paper forecasts" in body
        assert "'sha256-"+SCRIPT_HASH+"'" in state["headers"]["Content-Security-Policy"]
        assert not calls and not health_calls and not jobs
        assert cfg[3] not in body and cfg[4] not in body
        assert req("/engine-status",session=sess)[1]=='{"ready": true}' and len(health_calls)==1
        assert req("/dashboard",session=sess)[0]["code"]==200 and calls==[("/","GET")]
        assert req("/over15-intelligence",session=sess)[0]["code"]==200
        assert req("/cloud-operations",session=sess)[0]["code"]==200
        f={"job":"fixtures","token":controls.token(cfg[4],cfg[2]),"theme":"light"}
        assert req("/cloud-operations","POST",f,session=sess,extra={"HTTP_ORIGIN":"https://evil.example"})[0]["code"]==403
        assert req("/cloud-operations","POST",f,session=sess)[0]["code"]==200 and jobs==["fixtures"]
        assert req("/cloud-operations","POST",f)[0]["code"]==403
        assert req("/logout",session=sess)[0]["code"]==403
        state,body=req("/logout","POST",{"token":logout_token(cfg,cookie_value(sess))},session=sess)
        assert state["code"]==303 and "Max-Age=0" in state["headers"]["Set-Cookie"]
        assert req(extra={"HTTP_AUTHORIZATION":basic})[0]["code"]==303
        # Existing no-remember checkbox path: no persistent Max-Age.
        state,_=req("/login","POST",{"username":cfg[2],"password":cfg[3]})
        assert "Max-Age" not in state["headers"]["Set-Cookie"]
    # Synthetic database payload transfer test with 101 small files.
    # Uses a fake SQL connection; no actual database access.
    with tempfile.TemporaryDirectory() as td:
        data=Path(td)
        raw={"real_football.db":b"db"}|{f"league_research/f{i}.json":b"x"+str(i).encode() for i in range(100)}
        payload={p:(len(b),hashlib.sha256(b).hexdigest(),zlib.compress(b)) for p,b in raw.items()}
        remote={p:(n,h,len(b)) for p,(n,h,b) in payload.items()}
        class Connection:
            def __init__(self):self.calls=0
            def run(self,sql,**params):
                self.calls+=1
                if "WHERE path=:p" in sql:
                    return [payload[params["p"]]]
                return [(p,*payload[p]) for p in params.values()]
        db=Connection()
        def unpack(n,h,b):
            r=zlib.decompress(b)
            assert len(r)==n and hashlib.sha256(r).hexdigest()==h
            return r
        def local_files():
            return {p.relative_to(data).as_posix():p for p in data.rglob("*") if p.is_file() and p.relative_to(data).as_posix() in raw}
        fake=SimpleNamespace(DATA=data,TABLE="test",check_limits=lambda _:None,unpack=unpack,local_files=local_files,
             fc=SimpleNamespace(digest=lambda p:hashlib.sha256(p.read_bytes()).hexdigest(),READY=".ready"))
        batched_hydrate(db,remote,fake)
        assert db.calls==4 and all((data/p).read_bytes()==v for p,v in raw.items())
        batched_hydrate(db,remote,fake)
        assert db.calls==4
        (data/"real_football.db").write_bytes(b"corrupt")
        batched_hydrate(db,remote,fake)
        assert db.calls==5 and (data/"real_football.db").read_bytes()==b"db"
        (data/"real_football.db").unlink()
        payload["real_football.db"]=(99,"f"*64,b"x")
        try:batched_hydrate(db,remote,fake)
        except ValueError:pass
        else:raise AssertionError("Bad metadata accepted")
    assert list(batches(["big","small"],{"big":(0,"",BATCH_BYTES+1),"small":(0,"",1)}))==[["big"],["small"]]
    print("PASS: session expiry, tampering, password rotation, login/logout, CSRF, V11/V12 compatibility, server-only credentials, fast homepage without backend request, health status and checksum-verified batched hydration.")
    print("Synthetic cold hydration: 101 file payloads in 4 SQL queries; warm cache: 0 payload queries.")
    print("Live Vercel, Render and Neon performance not measured.")


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    m=p.add_mutually_exclusive_group(required=True)
    for flag in ("self-test","install","uninstall","serve"):
        m.add_argument("--"+flag,action="store_true")
    a=p.parse_args()
    if a.self_test:selftest()
    elif a.install:install()
    elif a.uninstall:uninstall()
    else:serve()
