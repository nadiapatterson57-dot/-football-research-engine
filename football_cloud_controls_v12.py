"""Authenticated Vercel controls for existing V9 cloud jobs.

Install in the original project beside football_cloud.py and football_mobile_ui.py.
No new provider API, no database migration, no Render/workflow changes.
The existing V7 credit/cooldown and V3/V4 first-paper validation gates stay intact.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import hmac
from datetime import datetime, timezone, timedelta
from html import escape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, build_opener
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parent
ROUTE = "/cloud-operations"
MAX_REPLY = 65536
MAX_HTML = 4 * 1024 * 1024
WAT = timezone(timedelta(hours=1))
SUFFIX = "\n\n# Football Research cloud controls V12\nfrom football_cloud_controls_v12 import wrap_app as _fr_cloud_controls\napp = _fr_cloud_controls(app)\n"
JOBS = {
    "fixtures": ("Collect fixtures & odds", "Dino / SportyBet NG. Existing six-hour quota-aware collection."),
    "record-v3": ("Record V3 paper forecasts", "First Over 1.5 observations from fresh, eligible fixtures."),
    "record-v4": ("Record V4 paper forecasts", "Separate frozen-model research journal."),
    "results": ("Refresh match results", "Existing verified result-source archive and cooldown."),
    "grade-v3": ("Grade V3 paper forecasts", "Source-matched completed results only."),
    "grade-v4": ("Grade V4 paper forecasts", "Independent grading of frozen V4 observations."),
    "history": ("Refresh historical scores", "Daily prior-day history update; uses no Dino credits."),
}
READ_POSTS = frozenset(("/prediction-preview", "/connection-check"))
LEGACY_POSTS = frozenset(("/action", "/expanded-preview", "/expanded-review",
    "/expanded-share", "/prediction-share", "/daily-two-record", "/daily-two-grade",
    "/match-results-refresh", "/draw-intelligence-record", "/draw-intelligence-grade",
    "/draw-intelligence-ethiopia-cycle"))
PAGES = frozenset(("/", "/analytics", "/predictions", "/expanded", "/daily-two",
    "/match-results", "/draws", "/draw-intelligence", "/draw-intelligence-results",
    "/draw-intelligence-ethiopia", "/over15-intelligence", "/connection-check"))
CSS = """
.fr-cloud-box{border:1px solid #91b8aa;border-radius:14px;padding:18px;margin:16px 0;background:var(--panel,#fff);color:var(--text,#19352c)}
.fr-cloud-box h2{font-size:1.25rem;margin:0 0 6px}
.fr-cloud-box p{margin:6px 0;line-height:1.5}
.fr-cloud-controls{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,230px),1fr));gap:12px;margin-top:14px}
.fr-cloud-card{border:1px solid #b5c9c0;border-radius:10px;padding:12px;min-width:0}
.fr-cloud-card form{display:block;margin:0}
.fr-cloud-card button,.fr-cloud-link{display:inline-block;background:#08785e;color:#fff!important;border:0;border-radius:8px;min-height:44px;box-sizing:border-box;padding:12px 15px;font:600 14px/1.4 system-ui,sans-serif;text-decoration:none;cursor:pointer}
.fr-cloud-card button{width:100%;text-align:left}
.fr-cloud-box a:not(.fr-cloud-link){color:inherit;text-decoration:underline}
.fr-cloud-box .fr-cloud-small{font-size:.88rem;opacity:.88}
.fr-cloud-return{display:flex;gap:10px;flex-wrap:wrap;margin:12px 0}
.dark .fr-cloud-box{background:#172920;color:#e6f0eb;border-color:#486858}
.fr-cloud-held{color:inherit;font-size:.9rem;opacity:.8}
@media(max-width:820px){.fr-cloud-box{padding:14px;margin:10px 0}.fr-cloud-controls{grid-template-columns:1fr}.fr-cloud-card{padding:10px}}
"""
e = lambda v: escape(str(v), quote=True)


def token(key, username, stamp=None):
    t = int(time.time() if stamp is None else stamp)
    message = "football-cloud-v12|" + username + "|" + str(t)
    return str(t) + "." + hmac.new(key.encode(), message.encode(), hashlib.sha256).hexdigest()


def valid_token(value, key, username, stamp=None):
    if not re.fullmatch(r"\d{1,12}\.[0-9a-f]{64}", value):
        return False
    t = int(value.split(".", 1)[0])
    now = int(time.time() if stamp is None else stamp)
    return 0 <= now - t <= 1800 and hmac.compare_digest(value, token(key, username, t))


def panel(key, user, theme="light", full=True):
    signed = token(key, user)
    out = '<section id="operations" class="panel fr-cloud-box" data-fr-cloud-v12="1"><h2>Cloud operations</h2>'
    out += '<p>Run collection, recording and grading from your dashboard. Every confirmed job saves to Neon.</p>'
    out += '<p class="fr-cloud-small"><strong>Fixture schedule:</strong> one collection per six-hour slot; the existing provider-credit limit stays active. Paper jobs require fresh pre-kickoff snapshots (normally at most 30 minutes old). A cooldown is not a new collection.</p>'
    if full:
        out += '<div class="fr-cloud-controls">'
        for job, (label, desc) in JOBS.items():
            out += '<div class="fr-cloud-card"><form method="post" action="'+ROUTE+'">'
            out += '<input type="hidden" name="token" value="'+e(signed)+'"><input type="hidden" name="job" value="'+job+'">'
            out += '<input type="hidden" name="theme" value="'+theme+'"><button type="submit">'+e(label)+'</button></form><p class="fr-cloud-small">'+e(desc)+'</p></div>'
        out += '</div><p class="fr-cloud-small">Run one job at a time. Wait for its confirmation before starting another. No booking or stake placement.</p>'
    else:
        out += '<p><a class="fr-cloud-link" href="'+ROUTE+'?theme='+theme+'">Open cloud operations</a></p>'
    return out+'</section>'


class Spans(HTMLParser):
    """Locate exact HTML spans, never reserialize unrelated page/form data."""
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.html = html
        self.lines = [0]
        for m in re.finditer("\n", html):
            self.lines.append(m.end())
        self.main = self.head_end = None
        self.forms = []
        self.operation_sections = []
        self.stack = []
        self.void = set("area base br col embed hr img input link meta param source track wbr".split())
    def pos(self):
        line, col = self.getpos()
        return self.lines[line-1]+col
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        start = self.pos()
        end = start+len(self.get_starttag_text())
        if tag == "main" and self.main is None:
            self.main = end
        if tag not in self.void:
            self.stack.append((tag,a,start))
    def handle_startendtag(self, tag, attrs):
        if tag in self.void:
            self.handle_starttag(tag,attrs)
    def handle_endtag(self, tag):
        pos = self.pos()
        if tag == "head":
            self.head_end = pos
        for i in range(len(self.stack)-1,-1,-1):
            t,a,start = self.stack[i]
            if t == tag:
                del self.stack[i:]
                m = re.match(r"</"+tag+r"\s*>",self.html[pos:],re.I)
                if not m:
                    return
                end = pos+len(m.group(0))
                if tag == "form" and (a.get("method") or "get").lower()=="post":
                    self.forms.append((start,end,a.get("action","")))
                if tag == "section" and a.get("id")=="operations":
                    self.operation_sections.append((start,end))
                return


def decorate(html, path, query, key, user):
    if 'data-fr-cloud-v12="1"' in html:
        return html
    parser = Spans(html)
    parser.feed(html)
    parser.close()
    if parser.main is None or parser.head_end is None:
        return html
    try:
        dark = parse_qs(query,max_num_fields=30).get("theme")==["dark"] or bool(re.search(r'<body[^>]*class="[^"]*\bdark\b',html,re.I))
    except ValueError:
        dark = False
    theme = "dark" if dark else "light"
    edits = [(parser.head_end,parser.head_end,"<style>"+CSS+"</style>")]
    replaced = []
    if path=="/" and len(parser.operation_sections)==1:
        lo,hi = parser.operation_sections[0]
        replaced.append((lo,hi))
        edits.append((lo,hi,panel(key,user,theme)))
    else:
        edits.append((parser.main,parser.main,panel(key,user,theme,full=path=="/")))
    for lo,hi,action in parser.forms:
        if any(a<=lo and hi<=b for a,b in replaced):
            continue
        if action not in LEGACY_POSTS:
            continue
        if action in ("/action","/match-results-refresh"):
            label = "Open supported cloud actions"
            repl = '<p><a class="fr-cloud-link" href="'+ROUTE+'?theme='+theme+'">'+label+'</a></p>'
        else:
            repl = '<p class="fr-cloud-held">This local-only action is unavailable on the hosted research engine.</p>'
        edits.append((lo,hi,repl))
    out = []
    end = 0
    for lo,hi,repl in sorted(edits):
        if lo<end:
            raise ValueError("Overlapping HTML edits")
        out.extend((html[end:lo],repl))
        end = hi
    out.append(html[end:])
    return "".join(out)


def wat(value):
    try:
        t = datetime.fromisoformat(str(value).replace("Z","+00:00"))
        if t.tzinfo is None:
            return None
        return t.astimezone(WAT).strftime("%d %b %Y, %H:%M WAT")
    except (ValueError,TypeError,OverflowError):
        return None


def run_job(backend,key,job):
    """Only send empty POSTs to an allowlisted existing Render job endpoint."""
    import football_cloud as fc
    if job not in JOBS or not fc.valid_origin(backend):
        raise ValueError("Unexpected job destination")
    req = Request(backend+"/cloud-"+job,data=b"",method="POST",
                  headers={"X-Engine-Gateway-Key":key,"Accept-Encoding":"identity",
                           "Content-Length":"0"})
    try:
        try:
            r=build_opener(fc.NoRedirect()).open(req,timeout=145)
        except HTTPError as exc:
            r=exc
        with r:
            code = r.code
            if code==409:
                return 409,None,"Another cloud job is running, or the operation is paused. Wait and check again."
            if code!=200:
                return 503,None,"Cloud request not confirmed (HTTP "+str(code)+"). Check Render logs before retrying."
            raw=r.read(MAX_REPLY+1)
        if len(raw)>MAX_REPLY:
            raise ValueError("Oversized job response")
        text=raw.decode("utf-8")
        prefix="Cloud job committed to Neon: "+job+" | "
        if not text.startswith(prefix):
            raise ValueError("Unconfirmed job response")
        report=json.loads(text[len(prefix):])
        if (not isinstance(report,dict) or report.get("status") not in ("ok","cooldown")
                or type(report.get("updated_files")) is not int or report["updated_files"]<0):
            raise ValueError("Invalid commit report")
        return 200,report,None
    except Exception:
        # A timeout can occur AFTER a database commit. Do not auto-retry.
        return 503,None,"Completion not confirmed. Check the dashboard or Render logs before retrying; the job may have finished."


def summary(job,report,error=None):
    out='<section class="panel fr-cloud-box"><h2>'+e(JOBS[job][0])+'</h2>'
    if error:
        return out+'<p role="alert">'+e(error)+'</p></section>'
    cooldown=report["status"]=="cooldown"
    out+='<p><strong>'+("Cooldown / no new collection" if cooldown else "Cloud job confirmed")+'</strong> · Neon commit acknowledged.</p>'
    if isinstance(report.get("reason"),str):
        out+='<p>'+e(report["reason"][:250])+'</p>'
    fields = {"fixtures":"Fixtures returned","odds":"Odds rows","over15_complete":"Complete O/U 1.5 pairs",
              "credits":"Credits consumed","credits_remaining":"Credits remaining","leagues_queried":"Leagues queried",
              "eligible":"Eligible forecasts","recorded":"New paper records","new_grades":"New grades",
              "source_rows":"Result-source rows","new_matches":"New historical matches",
              "history_rows":"Historical matches","updated_files":"Updated database files"}
    out+="<dl>"
    for key,label in fields.items():
        n=report.get(key)
        if type(n) is int and n>=0:
            out+="<dt>"+label+"</dt><dd>"+format(n,",")+"</dd>"
    out+="</dl>"
    next_time=wat(report.get("next_refresh_utc"))
    if next_time:
        out+="<p>Next scheduled fixture slot: <strong>"+e(next_time)+"</strong></p>"
    held=report.get("held")
    if isinstance(held,dict):
        out+='<ul>'
        for k,v in list(held.items())[:25]:
            if type(v) is int and v>=0:
                out+='<li>'+e(str(k)[:160])+': '+str(v)+'</li>'
        out+='</ul>'
    if job.startswith("record-") and report.get("recorded")==0:
        out+='<p>No new paper observation was written. Existing records remain unchanged. Stale, unsupported and duplicate fixtures are not forced into the journal.</p>'
    if job=="fixtures" and not cooldown and report.get("fixtures",0):
        out+='<p>Next, run the V3 or V4 recording job while snapshots remain fresh, or open the Over 1.5 dashboard.</p>'
    return out+'</section>'


def document(key,user,theme="light",result=""):
    html='<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Cloud operations | Football Research</title><style>body{font:15px/1.5 system-ui,sans-serif;color:#19352c;background:#f2f6f4;margin:0}body.dark{background:#0f1c17;color:#e6f0eb}main{max-width:1060px;margin:auto;padding:22px}h1{margin:0;font-size:25px}dd{font-weight:600;margin:0 0 6px}dt{color:inherit;opacity:.77}'+CSS+'</style></head><body class="'+theme+'"><main><header><h1>Football Research</h1></header>'
    html+='<nav class="fr-cloud-return" aria-label="Dashboard pages"><a class="fr-cloud-link" href="/?theme='+theme+'">Control centre</a><a class="fr-cloud-link" href="/over15-intelligence">Over 1.5</a><a class="fr-cloud-link" href="/match-results">Results</a></nav>'
    html+=result+panel(key,user,theme)+'</main></body></html>'
    try:
        import football_mobile_ui as mobile
        return mobile.transform(html,"/","")
    except Exception:
        return html


def wrap_app(base_app, runner=run_job):
    """Preserve the original gateway and use its exact auth/origin policy."""
    if getattr(base_app,"_fr_cloud_v12",False):
        return base_app
    import football_cloud as fc
    def reply(start,code,body):
        return fc.wsgi_reply(start,code,body,[("Content-Type","text/html; charset=utf-8"),
                    ("Content-Security-Policy","default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")])
    def app(env,start):
        path=env.get("PATH_INFO","")
        method=env.get("REQUEST_METHOD","")
        is_control=path==ROUTE
        # Do not change legacy mutation routes, auth, or backend request rules.
        if not is_control and not (path in PAGES and method=="GET" or path in READ_POSTS and method=="POST"):
            return base_app(env,start)
        try:
            origin,backend,user,password,key=fc.cfg()
        except ValueError:
            return base_app(env,start) if not is_control else fc.wsgi_reply(start,503,"Cloud gateway not configured.")
        if is_control:
            if not fc.auth_ok(env.get("HTTP_AUTHORIZATION",""),user,password):
                return fc.wsgi_reply(start,401,"Authentication required.",[("WWW-Authenticate",'Basic realm="Football Research", charset="UTF-8"')])
            if env.get("HTTP_HOST","").lower()!=urlsplit(origin).netloc.lower():
                return fc.wsgi_reply(start,403,"Use the configured production URL.")
            q=env.get("QUERY_STRING","")
            if method=="GET":
                if q not in ("","theme=light","theme=dark"):
                    return fc.wsgi_reply(start,400,"Unexpected query.")
                return reply(start,200,document(key,user,"dark" if q=="theme=dark" else "light"))
            if method!="POST":
                return fc.wsgi_reply(start,405,"POST required.")
            if (q or not fc.origin_ok(env.get("HTTP_ORIGIN",""),env.get("HTTP_REFERER",""),
                    env.get("HTTP_SEC_FETCH_SITE",""),origin)):
                return fc.wsgi_reply(start,403,"Cross-origin or malformed request blocked.")
            if env.get("CONTENT_TYPE","").split(";")[0]!="application/x-www-form-urlencoded" or env.get("HTTP_TRANSFER_ENCODING"):
                return fc.wsgi_reply(start,415,"Unsupported form type.")
            try:
                n=int(env.get("CONTENT_LENGTH",""))
                if not 1<=n<=2048:
                    raise ValueError("Invalid length")
                data=env["wsgi.input"].read(n)
                if len(data)!=n:
                    raise ValueError("Incomplete form")
                f=parse_qs(data.decode("utf-8"),max_num_fields=3,strict_parsing=True,keep_blank_values=True)
                if set(f)!={"job","token","theme"} or not all(len(v)==1 for v in f.values()):
                    raise ValueError("Invalid fields")
                job,csrf,theme=(f[x][0] for x in ("job","token","theme"))
                if job not in JOBS or theme not in ("light","dark"):
                    raise ValueError("Unknown job")
                if not valid_token(csrf,key,user):
                    return fc.wsgi_reply(start,403,"Form expired or invalid. Reload cloud operations.")
            except (ValueError,UnicodeError,KeyError):
                return fc.wsgi_reply(start,400,"Invalid cloud form.")
            code,report,error=runner(backend,key,job)
            return reply(start,code,document(key,user,theme,summary(job,report,error)))
        # Only decorate successful responses already served by the authenticated base.
        captured={}
        pieces=[]
        def capture(status,headers,exc_info=None):
            captured.update(status=status,headers=list(headers),exc_info=exc_info)
            return pieces.append
        it=base_app(env,capture)
        try:
            for part in it:
                pieces.append(part)
        finally:
            close=getattr(it,"close",None)
            if close:
                close()
        body=b"".join(pieces)
        hs=captured["headers"]
        content_type=next((v for k,v in hs if k.lower()=="content-type"),"")
        encoding=next((v for k,v in hs if k.lower()=="content-encoding"),"identity")
        if captured["status"].startswith("200 ") and content_type.lower().startswith("text/html") and encoding.lower()=="identity" and len(body)<=MAX_HTML and fc.auth_ok(env.get("HTTP_AUTHORIZATION",""),user,password) and env.get("HTTP_HOST","").lower()==urlsplit(origin).netloc.lower():
            try:
                candidate=decorate(body.decode("utf-8"),path,env.get("QUERY_STRING",""),key,user).encode("utf-8")
                if candidate!=body and len(candidate)<=MAX_HTML:
                    body=candidate
                    hs=[(k,v) for k,v in hs if k.lower() not in ("content-length","etag","content-md5","digest")]
                    hs.append(("Content-Length",str(len(body))))
            except Exception:
                pass
        start(captured["status"],hs,captured.get("exc_info"))
        return [body]
    app._fr_cloud_v12=True
    return app


def install():
    path=ROOT/"app.py"
    for filename in ("app.py","football_cloud.py","football_mobile_ui.py"):
        if not (ROOT/filename).is_file():
            raise SystemExit("Missing "+filename+"; run inside your existing project.")
    old=path.read_text(encoding="utf-8")
    if old.endswith(SUFFIX):
        print("Cloud controls V12 already installed.")
        return
    if "_fr_cloud_controls" in old or "football_cloud_controls_v12" in old:
        raise SystemExit("Unexpected existing wrapper. No changes made.")
    ast.parse(old)
    new=old+SUFFIX
    ast.parse(new)
    backup=ROOT/"data"/"app.pre-cloud-controls-v12.py"
    backup.parent.mkdir(parents=True,exist_ok=True)
    if backup.exists() and backup.read_text(encoding="utf-8")!=old:
        raise SystemExit("Existing backup differs; no changes made.")
    backup.write_text(old,encoding="utf-8")
    tmp=ROOT/"app.cloud-v12.tmp"
    tmp.write_text(new,encoding="utf-8")
    tmp.replace(path)
    print("Cloud controls V12 installed. V11 mobile layout retained.")


def uninstall():
    path=ROOT/"app.py"
    old=path.read_text(encoding="utf-8")
    if not old.endswith(SUFFIX):
        raise SystemExit("Exact V12 suffix not found; no changes made.")
    path.write_text(old[:-len(SUFFIX)],encoding="utf-8")
    print("Cloud controls removed; original gateway and V11 retained.")


def selftest():
    import base64
    import io
    import os
    from unittest.mock import patch
    from urllib.parse import urlencode
    import football_cloud as fc
    test_env={"PUBLIC_ORIGIN":"https://dashboard.example","ENGINE_BACKEND_URL":"https://engine.example",
              "DASHBOARD_USERNAME":"tester","DASHBOARD_PASSWORD":"p"*40,"ENGINE_GATEWAY_KEY":"k"*40}
    user,password,key=test_env["DASHBOARD_USERNAME"],test_env["DASHBOARD_PASSWORD"],test_env["ENGINE_GATEWAY_KEY"]
    auth="Basic "+base64.b64encode((user+":"+password).encode()).decode()
    calls=[]
    fake_html='<html><head></head><body><main><section id="operations"><h2>Old operations</h2><form method="post" action="/action"><input name="action" value="collect"></form></section><form method="post" action="/prediction-preview"><input name="token" value="keepme"></form><form method="post" action="/prediction-share"><button>Book</button></form></main></body></html>'
    csp="default-src 'none'; style-src 'unsafe-inline'"
    def base(env,start):
        if not fc.auth_ok(env.get("HTTP_AUTHORIZATION",""),user,password):
            return fc.wsgi_reply(start,401,"Authentication required.")
        if env["REQUEST_METHOD"]=="POST":
            return fc.wsgi_reply(start,409,"Original gateway")
        return fc.wsgi_reply(start,200,fake_html,[("Content-Type","text/html"),("Content-Security-Policy",csp)])
    def run(backend,key_,job):
        assert backend==test_env["ENGINE_BACKEND_URL"] and key_==key
        calls.append(job)
        return 200,{"status":"ok","fixtures":12,"credits":12,"updated_files":1},None
    app=wrap_app(base,run)
    def req(path=ROUTE,method="GET",form=None,header=auth,origin="https://dashboard.example",extra=None):
        data=urlencode(form or {}).encode()
        env=dict(PATH_INFO=path,REQUEST_METHOD=method,QUERY_STRING="",HTTP_HOST="dashboard.example",
            HTTP_AUTHORIZATION=header,HTTP_ORIGIN=origin,HTTP_SEC_FETCH_SITE="same-origin",
            CONTENT_TYPE="application/x-www-form-urlencoded",CONTENT_LENGTH=str(len(data)),**{"wsgi.input":io.BytesIO(data)})
        env.update(extra or {})
        state={}
        def start(s,h,e=None):
            state.update(status=int(s.split()[0]),headers=dict(h))
        body=b"".join(app(env,start)).decode()
        return state,body
    with patch.dict(os.environ,test_env):
        assert valid_token(token(key,user,100),key,user,110)
        assert not valid_token(token(key,user,100),key,user,1901)
        assert not valid_token(token(key,user,100),key,"someone",110)
        assert req(header="")[0]["status"]==401
        state,html=req("/")
        assert 'Old operations' not in html and 'value="keepme"' in html and 'action="/prediction-share"' not in html
        assert state["headers"]["Content-Security-Policy"]==csp
        assert len(html.encode())==int(state["headers"]["Content-Length"])
        state,html=req()
        assert state["status"]==200 and "Record V3 paper forecasts" in html and key not in html and password not in html
        f={"job":"fixtures","token":token(key,user),"theme":"light"}
        assert req(method="POST",form=f,origin="https://evil.example")[0]["status"]==403
        assert req(method="POST",form=f,header="")[0]["status"]==401
        assert req(method="POST",form={**f,"token":"wrong"})[0]["status"]==403
        assert req(method="POST",form={**f,"job":"prediction-share"})[0]["status"]==400
        assert req(method="POST",form=f,extra={"HTTP_HOST":"evil.example"})[0]["status"]==403
        assert not calls
        state,html=req(method="POST",form=f)
        assert state["status"]==200 and "Cloud job confirmed" in html and calls==["fixtures"] and key not in html
        assert req("/prediction-share","POST",f)[0]["status"]==409 and calls==["fixtures"]
        assert "13:17 WAT" in summary("fixtures",{"status":"cooldown","next_refresh_utc":"2026-12-26T12:17:00+00:00","updated_files":0})
        assert "No new paper observation" in summary("record-v3",{"status":"ok","recorded":0,"held":{"No fresh Dino snapshots":1},"updated_files":0})
    class FakeResponse:
        code=200
        def __enter__(self):return self
        def __exit__(self,*a):pass
        def read(self,n):
            return b'Cloud job committed to Neon: fixtures | {"status":"ok","updated_files":1}'
    class FakeOpener:
        def open(self,req,timeout):
            assert req.full_url=="https://engine.example/cloud-fixtures" and req.data==b"" and req.get_method()=="POST"
            assert req.get_header("X-engine-gateway-key")==key and not req.get_header("Authorization")
            return FakeResponse()
    with patch(__name__+".build_opener",return_value=FakeOpener()):
        assert run_job("https://engine.example",key,"fixtures")[0]==200
        try:run_job("https://engine.example",key,"arbitrary")
        except ValueError:pass
        else:raise AssertionError("Unlisted job permitted")
    print("PASS: authenticated job routing, origin and CSRF gates, no secret exposure, mobile forms, unchanged previews, disabled booking, cooldown and Neon response checks.")
    print("Live Render and Vercel are not contacted during self-test.")


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    m=p.add_mutually_exclusive_group(required=True)
    m.add_argument("--self-test",action="store_true")
    m.add_argument("--install",action="store_true")
    m.add_argument("--uninstall",action="store_true")
    args=p.parse_args()
    if args.self_test:selftest()
    elif args.install:install()
    else:uninstall()
