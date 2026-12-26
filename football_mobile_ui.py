"""Football Research · mobile interface V11.

Presentation-only middleware for the existing Vercel WSGI application.
Install by running --install in the project root. No API calls, database
writes, new routes, booking changes, JavaScript or external assets.
"""
from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass, field
from html import escape
from html.parser import HTMLParser
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent
VERSION = "fr-mobile-v11"
MARKER = 'data-fr-v11="1"'
MAX_HTML = 4 * 1024 * 1024
INSTALL_SUFFIX = "\n\n# Football Research mobile presentation V11\nfrom football_mobile_ui import wrap_app as _fr_mobile_wrap\napp = _fr_mobile_wrap(app)\n"
NAV = (
    ("/", "Overview", "home", "Control centre"),
    ("/over15-intelligence", "Over 1.5", "goal", "Over 1.5 intelligence"),
    ("/predictions", "Preview", "preview", "Predictions & booking"),
    ("/match-results", "Results", "results", "Match results"),
    ("/over15-intelligence?view=report&days=14", "Performance", "chart", "Daily accuracy & history"),
)
MORE = (
    ("/analytics","Performance analytics"),
    ("/daily-two","Daily 2 Odds"),
    ("/draws","Full-time draw engine"),
    ("/draw-intelligence","Draw intelligence"),
    ("/expanded","Expanded league research"),
    ("/connection-check","Connection check"),
)
GET_ROUTES = frozenset(("/", "/analytics", "/predictions", "/expanded", "/daily-two",
    "/match-results", "/draws", "/draw-intelligence", "/draw-intelligence-results",
    "/draw-intelligence-ethiopia", "/over15-intelligence", "/connection-check"))
POST_ROUTES = frozenset(("/action", "/prediction-preview", "/expanded-preview",
    "/expanded-review", "/daily-two-record", "/daily-two-grade", "/match-results-refresh",
    "/draw-intelligence-record", "/draw-intelligence-grade",
    "/draw-intelligence-ethiopia-cycle", "/connection-check"))

# New UI is isolated to mobile viewport; existing desktop design stays intact.
# Native details/summary works with the current no-script CSP.
CSS = r"""
.fr-app-header,.fr-bottom-nav{display:none}
.fr-table-shell{display:contents}
@media(max-width:820px){
  body[data-fr-v11]{--fr-bg:#f0f5f3;--fr-surface:#fff;--fr-ink:#172d27;
    --fr-muted:#536860;--fr-line:#dce6e0;--fr-accent:#08785e;--fr-soft:#e6f6ee;
    --fr-top:#102e25;--fr-nav:#fff;--fr-nav-ink:#486259;--fr-focus:#08785e;
    background:var(--fr-bg)!important;color:var(--fr-ink);font-family:system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
    font-size:15px;line-height:1.55;margin:0;padding:0;min-width:0}
  body[data-fr-v11].dark{--fr-bg:#0f1c17;--fr-surface:#172920;--fr-ink:#e6f0eb;
    --fr-muted:#a8bdb2;--fr-line:#30463b;--fr-accent:#82e0b2;--fr-soft:#244737;
    --fr-top:#102e25;--fr-nav:#15261e;--fr-nav-ink:#b1c9bb;--fr-focus:#82e0b2}
  body[data-fr-v11] *{box-sizing:border-box}
  body[data-fr-v11] > aside{display:none!important}
  body[data-fr-v11].pro{--sidebar:0px}
  body[data-fr-v11] .fr-app-header{display:flex;position:sticky;top:0;z-index:24;align-items:center;
    justify-content:space-between;gap:12px;padding:10px 15px;padding-top:max(10px,env(safe-area-inset-top));
    background:var(--fr-top);color:#fff;box-shadow:0 2px 12px #07221814;min-height:58px}
  body[data-fr-v11] .fr-brand{color:#fff;text-decoration:none;display:flex;align-items:center;gap:10px;
    min-width:0;font-size:15px;font-weight:760;letter-spacing:-.025em;line-height:1.15}
  .fr-brand-mark{width:35px;height:35px;display:grid;place-items:center;flex:0 0 35px;border-radius:10px;
    color:#123529;background:#a2e7c0;font-size:13px;font-weight:850;letter-spacing:-.04em}
  .fr-brand-name{white-space:normal}
  body[data-fr-v11] .fr-menu{margin:0;flex:0 0 auto}
  body[data-fr-v11] .fr-menu summary{list-style:none;display:flex;align-items:center;justify-content:center;
    min-height:42px;gap:7px;margin:0;padding:8px 11px;border:1px solid #53796a;border-radius:10px;
    color:#fff;background:#1c4034;font-size:13px;font-weight:680;cursor:pointer}
  .fr-menu summary::-webkit-details-marker{display:none}
  .fr-menu summary::before{content:"";width:14px;height:12px;display:block;border-top:2px solid currentColor;
    border-bottom:2px solid currentColor;background:linear-gradient(currentColor,currentColor) center/100% 2px no-repeat}
  body[data-fr-v11] .fr-menu-list{position:absolute;right:12px;left:12px;top:100%;margin-top:6px;
    max-height:min(70vh,580px);overflow-y:auto;overscroll-behavior:contain;padding:8px;
    background:var(--fr-surface);color:var(--fr-ink);border:1px solid var(--fr-line);
    border-radius:14px;box-shadow:0 12px 36px #0b28243b}
  body[data-fr-v11] .fr-menu-list a{display:flex;align-items:center;min-height:44px;padding:10px 12px;
    border-radius:8px;text-decoration:none;font-size:14px;color:var(--fr-ink);font-weight:600}
  body[data-fr-v11] .fr-menu-list a[aria-current="page"]{background:var(--fr-soft);color:var(--fr-accent)}
  body[data-fr-v11] .fr-bottom-nav{position:fixed;z-index:23;inset:auto 0 0;display:grid;
    grid-template-columns:repeat(5,minmax(0,1fr));gap:1px;background:var(--fr-nav);color:var(--fr-nav-ink);
    border-top:1px solid var(--fr-line);box-shadow:0 -5px 24px #1737290e;
    padding:6px 4px max(7px,env(safe-area-inset-bottom));margin:0}
  body[data-fr-v11] .fr-bottom-nav a{position:relative;display:flex;flex-direction:column;align-items:center;justify-content:center;
    min-width:0;min-height:54px;gap:5px;padding:5px 1px;text-decoration:none;color:var(--fr-nav-ink);border-radius:10px;
    font-size:10px;font-weight:650;line-height:1.1;white-space:nowrap}
  body[data-fr-v11] .fr-bottom-nav a[aria-current="page"]{background:var(--fr-soft);color:var(--fr-accent);font-weight:800}
  .fr-icon{display:block;width:19px;height:19px;position:relative;color:inherit}
  .fr-icon.home{border:1.8px solid currentColor;border-radius:4px;margin-top:2px;height:15px;width:17px}
  .fr-icon.home:before{content:"";position:absolute;left:3px;top:-6px;width:9px;height:9px;border-top:1.8px solid currentColor;border-left:1.8px solid currentColor;transform:rotate(45deg);background:var(--fr-nav)}
  .fr-icon.home:after{content:"";position:absolute;bottom:0;left:5px;width:5px;height:6px;border:1.5px solid currentColor;border-bottom:0}
  .fr-bottom-nav a[aria-current="page"] .fr-icon.home:before{background:var(--fr-soft)}
  .fr-icon.goal{border:1.8px solid currentColor;border-radius:50%}
  .fr-icon.goal:before{content:"";position:absolute;inset:4px;border:1.5px solid currentColor;transform:rotate(45deg);border-radius:2px}
  .fr-icon.preview{border:1.8px solid currentColor;border-radius:3px;width:16px}
  .fr-icon.preview:before,.fr-icon.results:before{content:"";position:absolute;left:3px;right:3px;top:4px;height:1.5px;background:currentColor;box-shadow:0 4px 0 currentColor,0 8px 0 currentColor}
  .fr-icon.results{border:1.8px solid currentColor;border-radius:4px}
  .fr-icon.chart{border-bottom:1.8px solid currentColor;border-left:1.8px solid currentColor;border-radius:1px}
  .fr-icon.chart:before{content:"";position:absolute;bottom:2px;left:3px;width:3px;height:6px;background:currentColor;box-shadow:5px -3px 0 currentColor,10px -6px 0 currentColor}
  body[data-fr-v11] main,body[data-fr-v11].pro .main{width:100%;max-width:100%;padding:20px 13px calc(90px + env(safe-area-inset-bottom));margin:0;min-width:0}
  body[data-fr-v11] main header{gap:12px;margin:0 0 18px;display:flex;flex-wrap:wrap;align-items:start}
  body[data-fr-v11] main header>div{min-width:0;max-width:100%}
  body[data-fr-v11] main h1{color:var(--fr-ink);font-size:clamp(25px,6.5vw,32px);line-height:1.14;letter-spacing:-.038em;margin:2px 0 7px;font-weight:770}
  body[data-fr-v11] main h2{color:var(--fr-ink);font-size:19px;line-height:1.24;margin:0 0 12px;font-weight:735;letter-spacing:-.025em;overflow-wrap:anywhere}
  body[data-fr-v11] main h3{font-size:16px;line-height:1.3;color:var(--fr-ink);margin:5px 0 9px}
  body[data-fr-v11] main p{font-size:14px;line-height:1.63;margin:6px 0;overflow-wrap:anywhere}
  body[data-fr-v11] .muted,body[data-fr-v11] main small{color:var(--fr-muted)}
  body[data-fr-v11] .pro-topbar{padding:0 0 10px;margin:0 0 12px;gap:8px;line-height:1.35}
  body[data-fr-v11] .pro-topbar>span{font-size:12px}
  body[data-fr-v11] .pro-theme{min-height:40px;padding:8px 10px}
  body[data-fr-v11] main .panel,body[data-fr-v11] main>section,body[data-fr-v11] main .filterbox{
    background:var(--fr-surface);border:1px solid var(--fr-line);border-radius:15px;padding:16px 13px;margin:0 0 14px;
    box-shadow:0 3px 14px #14332606;min-width:0;max-width:100%;scroll-margin-top:76px}
  body[data-fr-v11] main .cards,body[data-fr-v11] main .kpis,body[data-fr-v11] main .pro-metrics{
    display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:9px;margin:0 0 14px}
  body[data-fr-v11] main .card,body[data-fr-v11] main .kpi,body[data-fr-v11] main .pro-metric{
    min-width:0;min-height:95px;padding:13px 12px;border-radius:13px;border:1px solid var(--fr-line);box-shadow:none;background:var(--fr-surface)}
  body[data-fr-v11] main .card strong,body[data-fr-v11] main .kpi strong,body[data-fr-v11] main .pro-metric strong{
    color:var(--fr-ink);font-size:clamp(23px,6.5vw,30px);line-height:1.12;letter-spacing:-.045em;display:block;overflow-wrap:anywhere;margin:5px 0}
  body[data-fr-v11] main .card label,body[data-fr-v11] main .card small,body[data-fr-v11] main .kpi span,
  body[data-fr-v11] main .pro-metric small{color:var(--fr-muted);font-size:12px;line-height:1.3;font-weight:600;overflow-wrap:anywhere}
  body[data-fr-v11] .two,body[data-fr-v11] .actions,body[data-fr-v11] .filters{display:grid;grid-template-columns:minmax(0,1fr);gap:10px;min-width:0}
  body[data-fr-v11] main .action{min-height:0;padding:14px;border-radius:11px}
  body[data-fr-v11] main button,body[data-fr-v11] main .btn{min-height:45px;padding:11px 13px;font-size:14px;border-radius:10px;white-space:normal;max-width:100%;text-align:center}
  body[data-fr-v11] main input:not([type=hidden]):not([type=checkbox]):not([type=radio]),body[data-fr-v11] main select,body[data-fr-v11] main textarea{
    font-size:16px!important;min-height:45px;width:100%;max-width:100%;border-radius:9px;min-width:0}
  body[data-fr-v11] main input[type=checkbox],body[data-fr-v11] main input[type=radio]{width:20px;height:20px;vertical-align:middle;margin-right:7px;accent-color:var(--fr-accent)}
  body[data-fr-v11] main label{overflow-wrap:anywhere;max-width:100%}
  body[data-fr-v11] main .top,body[data-fr-v11] main .top-actions{display:flex;flex-wrap:wrap;gap:8px;width:100%}
  body[data-fr-v11] main .top .btn,body[data-fr-v11] main .top-actions .btn{flex:1 1 115px}
  body[data-fr-v11] .pro-build form[action$="-preview"]{display:grid;grid-template-columns:minmax(0,1fr);gap:12px;align-items:stretch}
  body[data-fr-v11] .pro-build form[action$="-preview"] label{font-size:13px}
  body[data-fr-v11] .pro-build form[action$="-preview"] button,body[data-fr-v11] .pro-review-actions button{width:100%;min-height:47px}
  body[data-fr-v11] .range{display:flex;gap:7px;flex-wrap:wrap}
  body[data-fr-v11] .range a{flex:1 1 76px;min-height:43px;text-align:center;padding:10px}
  body[data-fr-v11] .fr-table-shell,body[data-fr-v11] .table-wrap,body[data-fr-v11] .scroll{
    display:block;overflow-x:auto!important;max-width:100%;min-width:0;overscroll-behavior-x:contain;
    margin:11px 0;border-radius:10px;scrollbar-width:thin}
  body[data-fr-v11] main table{font-size:13px;max-width:none}
  body[data-fr-v11] main th,body[data-fr-v11] main td{padding:11px 10px;font-size:13px;vertical-align:top}
  body[data-fr-v11] main th{font-size:12px;background:var(--fr-soft);color:var(--fr-muted);text-transform:none;letter-spacing:0}
  body[data-fr-v11] main table:not([data-fr-cards]) td:first-child{min-width:112px;white-space:normal}
  /* Only simple, labelable fixture tables are turned into readable match cards.
     Other tables stay scrollable, preserving complex or interactive controls. */
  body[data-fr-v11] main table[data-fr-cards]{display:block;width:100%!important;min-width:0!important;max-width:100%!important;
    border:0;border-collapse:separate;border-spacing:0;margin:0;background:transparent;white-space:normal!important}
  body[data-fr-v11] main table[data-fr-cards]>thead{position:absolute!important;width:1px!important;height:1px!important;
    clip:rect(0 0 0 0);clip-path:inset(50%);overflow:hidden;white-space:nowrap;padding:0;border:0}
  body[data-fr-v11] main table[data-fr-cards]>tbody{display:grid;gap:11px;width:100%;min-width:0}
  body[data-fr-v11] main table[data-fr-cards]>tbody>tr{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));
    align-items:start;gap:0 10px;padding:12px;border:1px solid var(--fr-line);border-radius:12px;
    background:var(--fr-surface);min-width:0;box-shadow:0 1px 3px #17332606}
  body[data-fr-v11] main table[data-fr-cards]>tbody>tr>td{display:block;width:auto!important;max-width:100%!important;min-width:0!important;
    padding:8px 0;border:0;border-bottom:1px solid var(--fr-line);background:transparent!important;
    font-size:14px;font-weight:630;white-space:normal!important;overflow-wrap:anywhere;line-height:1.42;text-align:left!important}
  body[data-fr-v11] main table[data-fr-cards]>tbody>tr>td::before{content:attr(data-fr-label);display:block;
    font-size:11px;font-weight:600;color:var(--fr-muted);line-height:1.25;letter-spacing:0;margin-bottom:4px;overflow-wrap:anywhere}
  body[data-fr-v11] main table[data-fr-cards]>tbody>tr>td[data-fr-primary]{grid-column:1/-1;grid-row:1;order:-1;
    color:var(--fr-ink);font-weight:750;font-size:16px;letter-spacing:-.02em;padding:0 0 10px;border-bottom:1px solid var(--fr-line)}
  body[data-fr-v11] main table[data-fr-cards]>tbody>tr>td[data-fr-primary]::before{display:none}
  body[data-fr-v11] main table[data-fr-cards]>tbody>tr>td[data-fr-metric]{color:var(--fr-accent);font-variant-numeric:tabular-nums}
  body[data-fr-v11] main table[data-fr-cards]>tbody>tr>td:last-child{border-bottom:0}
  body[data-fr-v11] main table[data-fr-cards] .pro-estimate{display:inline-block;white-space:normal;max-width:100%;font-size:13px}
  body[data-fr-v11] .pro-fixtures .scroll,body[data-fr-v11] .scroll.fr-card-container,body[data-fr-v11] .fr-table-shell.fr-card-container{max-height:none!important;border:0;background:transparent}
  body[data-fr-v11] main .log,body[data-fr-v11] main pre{white-space:pre-wrap;overflow-wrap:anywhere;max-width:100%;font-size:12px}
  body[data-fr-v11] main svg,body[data-fr-v11] main canvas,body[data-fr-v11] main img{max-width:100%;height:auto}
  body[data-fr-v11] a:focus-visible,body[data-fr-v11] button:focus-visible,body[data-fr-v11] summary:focus-visible,
  body[data-fr-v11] input:focus-visible,body[data-fr-v11] select:focus-visible{outline:2px solid var(--fr-focus);outline-offset:3px}
}
@media(max-width:360px){
  body[data-fr-v11] main,body[data-fr-v11].pro .main{padding-left:10px;padding-right:10px}
  body[data-fr-v11] main .panel,body[data-fr-v11] main>section{padding:13px 10px}
  body[data-fr-v11] .fr-bottom-nav a{font-size:9px}
  body[data-fr-v11] .fr-brand{font-size:14px}
}
"""


def active_route(path, query):
    if path.startswith("/prediction"):return "/predictions"
    if path.startswith("/match-results"):return "/match-results"
    if path=="/over15-intelligence":
        from urllib.parse import parse_qs
        try:report=parse_qs(query,max_num_fields=20).get("view")==["report"]
        except ValueError:report=False
        return NAV[4][0] if report else NAV[1][0]
    if path=="/analytics":return "/analytics"
    if path in GET_ROUTES:return path
    if path.startswith("/draw-intelligence"):return "/draw-intelligence"
    if path.startswith("/expanded"):return "/expanded"
    if path.startswith("/daily-two"):return "/daily-two"
    return "/"


def nav_markup(path, query):
    active=active_route(path,query)
    def link(href,label,icon=None,title=None):
        current=' aria-current="page"' if href==active else ''
        title_attr=f' aria-label="{escape(title,quote=True)}"' if title else ''
        glyph=f'<span class="fr-icon {icon}" aria-hidden="true"></span>' if icon else ''
        return f'<a href="{escape(href,quote=True)}"{current}{title_attr}>{glyph}<span>{escape(label)}</span></a>'
    menu="".join(link(href,title) for href,_,_,title in NAV)+"".join(link(href,title) for href,title in MORE)
    header=('<div class="fr-app-header"><a class="fr-brand" href="/" aria-label="Football Research home">'
            '<span class="fr-brand-mark" aria-hidden="true">FR</span><span class="fr-brand-name">Football Research</span></a>'
            '<details class="fr-menu"><summary>Menu</summary><nav class="fr-menu-list" aria-label="All dashboard pages">'
            +menu+'</nav></details></div>')
    bottom='<nav class="fr-bottom-nav" aria-label="Mobile dashboard">'+''.join(link(*row) for row in NAV)+'</nav>'
    return header,bottom


@dataclass
class Cell:
    tag: str
    pos: int
    end: int
    text: list = field(default_factory=list)

@dataclass
class Table:
    pos: int
    open_end: int
    rows: list = field(default_factory=list)
    row: list|None = None
    cell: Cell|None = None
    invalid: bool = False
    nested: bool = False
    interactive: bool = False
    parent: tuple|None = None
    has_thead: bool = False
    has_tbody: bool = False
    end: int|None = None


class LayoutParser(HTMLParser):
    """Collect literal insertion offsets without reserializing existing HTML."""
    def __init__(self,source):
        super().__init__(convert_charrefs=True)
        self.source=source
        self.offsets=[0]+[m.end() for m in re.finditer("\n",source)]
        self.tables=[]
        self.active=[]
        self.stack=[]
        self.body_open=None
        self.body_end=None
        self.head_end=None
        self.viewport=False
        self.void={"area","base","br","col","embed","hr","img","input","link","meta","param","source","track","wbr"}
    def pos(self):
        line,col=self.getpos()
        return self.offsets[line-1]+col
    def handle_starttag(self,tag,attrs):
        pos=self.pos()
        raw=self.get_starttag_text()
        end=pos+len(raw)
        at=dict(attrs)
        if tag=="body":self.body_open=(pos,end)
        if tag=="meta" and (at.get("name") or "").lower()=="viewport":self.viewport=True
        if tag=="table":
            if self.active:
                for p in self.active:p.invalid=True;p.nested=True
            t=Table(pos,end,parent=self.stack[-1] if self.stack else None)
            t.nested=bool(self.active)
            self.active.append(t);self.tables.append(t)
        elif self.active:
            t=self.active[-1]
            if tag=="thead":t.has_thead=True
            if tag=="tbody":t.has_tbody=True
            if tag=="tr":
                if t.row is not None:t.invalid=True
                t.row=[]
                t.rows.append(t.row)
            if tag in ("td","th"):
                if t.row is None or t.cell is not None or any(k in at for k in ("colspan","rowspan")):t.invalid=True
                else:
                    t.cell=Cell(tag,pos,end);t.row.append(t.cell)
            if tag in ("input","button","select","textarea","form","details"):
                t.interactive=True
        if tag not in self.void:self.stack.append((tag,at,pos,end))
    def handle_startendtag(self,tag,attrs):
        self.handle_starttag(tag,attrs)
        if tag not in self.void:self.handle_endtag(tag)
    def handle_data(self,data):
        if self.active and self.active[-1].cell is not None:
            self.active[-1].cell.text.append(data)
    def handle_endtag(self,tag):
        pos=self.pos()
        if tag=="head":self.head_end=pos
        if tag=="body":self.body_end=pos
        if self.active:
            t=self.active[-1]
            if tag in ("th","td"):
                if t.cell is None or t.cell.tag!=tag:t.invalid=True
                t.cell=None
            elif tag=="tr":
                if t.cell is not None:t.invalid=True
                t.row=None
            elif tag=="table":
                if t.row is not None or t.cell is not None:t.invalid=True
                m=re.match(r"</table\s*>",self.source[pos:],re.I)
                t.end=pos+len(m.group(0)) if m else None
                self.active.pop()
        for i in range(len(self.stack)-1,-1,-1):
            if self.stack[i][0]==tag:
                del self.stack[i:];break


def compact(text):
    return " ".join(text.split())[:100]


def card_columns(t):
    if t.invalid or t.interactive or t.nested or not t.has_thead or not t.has_tbody or len(t.rows)<2:
        return None
    header=t.rows[0]
    if not 3<=len(header)<=18 or not all(c.tag=="th" for c in header):return None
    if any(len(row)!=len(header) or any(c.tag!="td" for c in row) for row in t.rows[1:]):return None
    labels=[compact("".join(c.text)) for c in header]
    if not all(labels):return None
    primary=next((i for i,l in enumerate(labels) if "fixture" in l.lower() or l.lower() in ("match","match / league")),None)
    if primary is None:return None
    # Keep short identifiers and all data. Do not alter page/business logic.
    return labels,primary


def transform(html,path,query):
    if MARKER in html or len(html)>MAX_HTML:return html
    # Only complete engine documents; plain-text errors, redirects and API
    # responses are untouched.
    parser=LayoutParser(html)
    parser.feed(html);parser.close()
    if not parser.body_open or parser.head_end is None or parser.body_end is None:return html
    edits=[]
    def at(pos,data):edits.append((pos,data))
    start,end=parser.body_open
    if html[end-1]!=">":return html
    header,bottom=nav_markup(path,query)
    at(end-1," "+MARKER)
    at(end,header)
    at(parser.body_end,bottom)
    at(parser.head_end,('' if parser.viewport else '<meta name="viewport" content="width=device-width, initial-scale=1">')+
       '<style id="fr-mobile-v11">'+CSS+'</style>')
    for t in parser.tables:
        if t.end is None or t.nested:continue
        col=card_columns(t)
        # Wrap unwrapped root tables. Existing scroll containers are retained.
        parent=t.parent
        classes=set((parent[1].get("class") or "").split()) if parent else set()
        style=(parent[1].get("style") or "").lower().replace(" ","") if parent else ""
        wrapped=bool(classes&{"scroll","table-wrap","fr-table-shell"}) or "overflow:auto" in style or "overflow-x:auto" in style or "overflow: auto" in style
        if not wrapped:
            at(t.pos,'<div class="fr-table-shell'+(' fr-card-container' if col else '')+'" role="region" aria-label="Table data" tabindex="0">')
            at(t.end,'</div>')
        if col:
            labels,primary=col
            at(t.open_end-1,' data-fr-cards="1"')
            for row in t.rows[1:]:
                for i,c in enumerate(row):
                    attr=' data-fr-label="'+escape(labels[i],quote=True)+'"'
                    if i==primary:attr+=' data-fr-primary="1"'
                    if any(x in labels[i].lower() for x in ("probability","estimate","v3","v4","v10","over 1.5","o1.5")):
                        attr+=' data-fr-metric="1"'
                    at(c.end-1,attr)
    # Literal insertions preserve the original values, links, token inputs and
    # every character of existing business content. Ties retain append order.
    edits.sort(key=lambda x:x[0])
    result=[]
    cursor=0
    for pos,data in edits:
        result.append(html[cursor:pos]);result.append(data);cursor=pos
    result.append(html[cursor:])
    return "".join(result)


def wrap_app(base_app):
    """Wrap only authenticated successful HTML returned by the existing app."""
    if getattr(base_app,"_fr_mobile_v11",False):return base_app
    def app(environ,start_response):
        path=environ.get("PATH_INFO","")
        method=environ.get("REQUEST_METHOD","")
        allowed=path in (GET_ROUTES if method=="GET" else POST_ROUTES if method=="POST" else ())
        if not allowed:return base_app(environ,start_response)
        captured={}
        pieces=[]
        def capture(status,headers,exc_info=None):
            if captured and exc_info is None:raise RuntimeError("start_response called twice")
            captured.update(status=status,headers=list(headers),exc_info=exc_info)
            return pieces.append
        iterable=base_app(environ,capture)
        try:
            for part in iterable:pieces.append(part)
        finally:
            close=getattr(iterable,"close",None)
            if close:close()
        body=b"".join(pieces)
        headers=captured["headers"]
        content_type=next((v for k,v in headers if k.lower()=="content-type"),"")
        encoding=next((v for k,v in headers if k.lower()=="content-encoding"),"identity")
        if captured["status"].startswith("200 ") and content_type.lower().startswith("text/html") and encoding.lower()=="identity" and len(body)<=MAX_HTML:
            try:
                original=body.decode("utf-8")
                updated=transform(original,path,environ.get("QUERY_STRING",""))
                candidate=updated.encode("utf-8")
                if updated!=original and len(candidate)<=MAX_HTML:
                    body=candidate
                    # Keep every security/cache header; remove stale content
                    # validators and recalculate only the transformed length.
                    headers=[(k,v) for k,v in headers if k.lower() not in ("content-length","etag","content-md5","digest")]
                    headers.append(("Content-Length",str(len(body))))
            except Exception:  # Cosmetic transformation must not break the existing gateway.
                pass  # On malformed HTML, return original unmodified output.
        start_response(captured["status"],headers,captured.get("exc_info"))
        return [body]
    app._fr_mobile_v11=True
    return app


def install():
    path=ROOT/"app.py"
    if not path.is_file():raise SystemExit("Run inside the original Vercel project; app.py not found")
    old=path.read_text(encoding="utf-8")
    if old.endswith(INSTALL_SUFFIX):
        print("Mobile V11 already installed.");return
    if "_fr_mobile_wrap" in old or "football_mobile_ui" in old:
        raise SystemExit("Unexpected existing mobile wrapper. No changes made.")
    # Do not hardcode the original gateway import; preserve the exact deployed
    # app.py, including any diagnostics or auth changes already made.
    ast.parse(old)
    new=old+INSTALL_SUFFIX
    ast.parse(new)
    backup=ROOT/"data"/"app.pre-mobile-v11.py"
    backup.parent.mkdir(parents=True,exist_ok=True)
    if backup.exists() and backup.read_text(encoding="utf-8")!=old:
        raise SystemExit("Existing backup differs. No changes made.")
    backup.write_text(old,encoding="utf-8")
    path.write_text(new,encoding="utf-8")
    print("Mobile V11 installed in app.py. Existing Vercel gateway retained.")


def uninstall():
    path=ROOT/"app.py"
    old=path.read_text(encoding="utf-8")
    if not old.endswith(INSTALL_SUFFIX):
        raise SystemExit("Known V11 suffix not present; no changes.")
    path.write_text(old[:-len(INSTALL_SUFFIX)],encoding="utf-8")
    print("Mobile V11 removed from app.py. Original gateway retained.")


def selftest():
    form='<form method="post" action="/prediction-preview"><input type="hidden" name="token" value="test&amp;1"><input type="checkbox" required name="confirm"><button type="submit">Preview</button></form>'
    table='<table><thead><tr><th>Fixture</th><th>Kickoff WAT</th><th>V3 O1.5</th><th>Odds</th></tr></thead><tbody><tr><td>North &amp; South v Riverside</td><td>16:00</td><td>80.5%</td><td>1.20</td></tr></tbody></table>'
    complex_table='<table><thead><tr><th>Fixture</th><th>Side</th><th>Score</th></tr></thead><tbody><tr><td colspan="3">Empty or pending</td></tr></tbody></table>'
    html='<!doctype html><html><head><title>Example</title></head><body class="pro dark"><aside></aside><main>'+form+table+complex_table+'</main></body></html>'
    updated=transform(html,"/predictions","")
    assert 'data-fr-v11="1"' in updated and 'fr-bottom-nav' in updated
    assert 'class="pro dark"' in updated and 'name="viewport"' in updated
    assert form in updated and updated.count('data-fr-cards="1"')==1
    assert 'data-fr-label="V3 O1.5"' in updated and '80.5%' in updated and 'North &amp; South' in updated
    assert complex_table in updated
    assert transform(updated,"/predictions","")==updated
    assert active_route("/over15-intelligence","view=report&days=14")==NAV[4][0]
    assert transform("plain text","/","")=="plain text"
    csp="default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"
    def orig(env,start):
        if env["PATH_INFO"]=="/predictions":
            body=html.encode()
            start("200 OK",[("Content-Type","text/html; charset=utf-8"),("Content-Length",str(len(body))),("Content-Security-Policy",csp),("Cache-Control","no-store, private")])
            return [body[:100],body[100:]]
        if env["PATH_INFO"]=="/":
            start("401 Unauthorized",[("Content-Type","text/plain"),("WWW-Authenticate",'Basic realm="Football Research"'),("Content-Length","4")])
            return [b"Auth"]
        start("303 See Other",[("Location","/"),("Content-Length","0")])
        return [b""]
    wrapped=wrap_app(orig)
    assert wrap_app(wrapped) is wrapped
    def call(path):
        response={}
        def start(s,h,e=None):response.update(s=s,h=dict(h))
        body=b"".join(wrapped({"PATH_INFO":path,"REQUEST_METHOD":"GET"},start))
        return body,response
    body,res=call("/predictions")
    assert int(res["h"]["Content-Length"])==len(body)
    assert res["h"]["Content-Security-Policy"]==csp and res["h"]["Cache-Control"]=="no-store, private"
    assert form.encode() in body
    body,res=call("/")
    assert body==b"Auth" and res["s"]=="401 Unauthorized" and "WWW-Authenticate" in res["h"]
    body,res=call("/analytics")
    assert body==b"" and res["h"]["Location"]=="/"
    print("PASS: mobile layout, original forms/values, card labels, complex-table fallback, idempotence, auth/redirect/CSP preservation.")
    print("No live deployment was contacted.")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    m=parser.add_mutually_exclusive_group(required=True)
    m.add_argument("--self-test",action="store_true")
    m.add_argument("--install",action="store_true")
    m.add_argument("--uninstall",action="store_true")
    args=parser.parse_args()
    if args.self_test:selftest()
    elif args.install:install()
    else:uninstall()
