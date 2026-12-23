"""Preview-first odds integrity patch. Run from project root; no network or database writes."""
import argparse
import ast
import json
import math
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
import sqlite3
import os
import tempfile
import shutil

ODDS = '''def odds_rows(eid, markets):
    """Accept only complete, active standard full-time markets; preserve DB labels."""
    from math import isfinite
    from decimal import Decimal, InvalidOperation
    groups = {}
    ambiguous = set()
    for m in markets or []:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id", ""))
        name = m.get("desc")
        spec = m.get("specifier") or ""
        if mid == "1" and name == "1X2" and spec == "":
            key = (name, "")
            expected = {"Home", "Draw", "Away"}
        elif mid == "18" and name == "Over/Under" and isinstance(spec, str) and spec.startswith("total="):
            try:
                total = Decimal(spec[6:])
                if not total.is_finite() or total < 0 or total > 50 or total % Decimal("0.5") != 0:
                    continue
                line = format(total.normalize(), "f")
            except (InvalidOperation, ValueError):
                continue
            key = (name, line)
            expected = {"Over " + line, "Under " + line}
        else:
            continue
        if key in groups:
            ambiguous.add(key)
            continue
        groups[key] = []
        if str(m.get("status")) != "0" or m.get("banned") is not False:
            continue
        prices = {}
        valid = True
        for o in m.get("outcomes") or []:
            if not isinstance(o, dict) or str(o.get("isActive")) != "1":
                valid = False
                break
            label = o.get("desc")
            try:
                price = float(o.get("odds"))
            except (ValueError, TypeError, OverflowError):
                valid = False
                break
            if label not in expected or label in prices or not isfinite(price) or price <= 1:
                valid = False
                break
            prices[label] = price
        if valid and set(prices) == expected:
            groups[key] = [(eid, name, label, price) for label, price in prices.items()]
    return [row for key, rows in groups.items() if key not in ambiguous for row in rows]
'''

def replace_odds(source):
    nodes = [n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == 'odds_rows']
    if len(nodes) != 1:
        raise ValueError('Unexpected odds_rows definition')
    n = nodes[0]
    lines = source.splitlines(keepends=True)
    old = ''.join(lines[n.lineno-1:n.end_lineno])
    if old.strip() == ODDS.strip():
        return source
    if not all(x in old for x in ('for m in markets:', 'o.get("odds")', 'if price > 1:')):
        raise ValueError('Unexpected odds_rows implementation; no changes')
    return ''.join(lines[:n.lineno-1]) + ODDS + ''.join(lines[n.end_lineno:])

def replace_collector(source):
    anchor = '            new_rows = odds_rows(x["event_id"], x["markets"])\n'
    addition = '''            # Replace accepted fixture odds atomically, not just upsert present outcomes.
            con.execute("DELETE FROM odds WHERE event_id=?", (x["event_id"],))
'''
    if anchor + addition in source:
        return source
    if source.count(anchor) != 1:
        raise ValueError('Unexpected collector implementation; no changes')
    return source.replace(anchor, anchor + addition)

def self_test(fn):
    def market(mid='18', desc='Over/Under', spec='total=1.5', status=0, banned=False):
        labels = ['Over 1.5', 'Under 1.5'] if mid == '18' else ['Home', 'Draw', 'Away']
        return dict(id=mid, desc=desc, specifier=spec, status=status, banned=banned,
                    outcomes=[dict(desc=l, odds='2.0', isActive=1) for l in labels])
    m = market()
    assert len(fn('a',[m])) == 2
    assert len(fn('a',[market('1','1X2','')])) == 3
    assert fn('a',[market(status=1)]) == []
    assert fn('a',[market(banned=True)]) == []
    assert fn('a',[m,m]) == []
    m['outcomes'][0]['isActive'] = 0
    assert fn('a',[m]) == []
    m = market(); m['outcomes'].pop()
    assert fn('a',[m]) == []
    m = market(); m['outcomes'][0]['odds'] = 'nan'
    assert fn('a',[m]) == []
    m = market(); m['specifier']='total=2.5'
    assert fn('a',[m]) == []
    m = market(); del m['banned']
    assert fn('a',[m]) == []
    with sqlite3.connect(':memory:') as c:
        c.execute('CREATE TABLE odds(event_id,market,selection,odds)')
        c.executemany('INSERT INTO odds VALUES(?,?,?,?)',fn('a',[market()])+fn('b',[market()]))
        c.execute('DELETE FROM odds WHERE event_id=?',('a',))
        assert c.execute('SELECT DISTINCT event_id FROM odds').fetchall()==[('b',)]
    print('Synthetic tests passed: active/complete markets, suspended/banned markets, duplicate markets, invalid prices, line mismatch and per-event deletion.')

def audit(db, fn):
    with sqlite3.connect(db.as_uri()+'?mode=ro',uri=True) as c:
        fixtures = c.execute("SELECT event_id,raw_json FROM fixtures WHERE status='not start'").fetchall()
        stored = defaultdict(dict)
        for eid,m,s,o in c.execute('SELECT event_id,market,selection,odds FROM odds'):
            stored[eid][(m,s)] = o
        counts = Counter(); variants = Counter(); examples=[]
        for eid,raw in fixtures:
            try:
                event=json.loads(raw)
                if not isinstance(event,dict) or not isinstance(event.get('markets'),list):
                    raise ValueError('missing markets')
            except (ValueError,TypeError):
                counts['invalid raw fixtures']+=1; continue
            markets=event['markets']
            for m in markets:
                if isinstance(m,dict):
                    variants[(str(m.get('id')),str(m.get('desc')),str(m.get('status')),str(m.get('banned')))]+=1
            old=stored[eid]
            new={(m,s):o for _,m,s,o in fn(eid,markets)}
            counts['stored rows']+=len(old); counts['proposed rows']+=len(new)
            counts['stored-only rows']+=len(old.keys()-new.keys()); counts['raw-only rows']+=len(new.keys()-old.keys())
            counts['price differences']+=sum(old[k]!=new[k] for k in old.keys() & new.keys())
            for label,keys in [('over15',{('Over/Under','Over 1.5'),('Over/Under','Under 1.5')}),('1x2',{('1X2',s) for s in ('Home','Draw','Away')})]:
                counts[label+' stored complete']+=keys <= old.keys()
                counts[label+' proposed complete']+=keys <= new.keys()
            if old!=new and len(examples)<10:
                examples.append((eid,len(old),len(new)))
        print('Prematch fixtures:',len(fixtures))
        for key in ('invalid raw fixtures','stored rows','proposed rows','stored-only rows','raw-only rows','price differences','over15 stored complete','over15 proposed complete','1x2 stored complete','1x2 proposed complete'):
            print(key+':',counts[key])
        print('Raw market variants (id, description, status, banned):')
        for k,v in sorted(variants.items()): print(k,v)
        print('Changed fixture examples (event_id, stored rows, proposed rows):',examples)
        return counts

def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('--apply',action='store_true'); args=p.parse_args()
    root=Path(__file__).resolve().parent
    paths={n:root/'src'/n for n in ('normalize.py','collector.py')}
    originals={n:p.read_bytes() for n,p in paths.items()}
    source={n:b.decode('utf-8-sig').replace('\r\n','\n') for n,b in originals.items()}
    patched={'normalize.py':replace_odds(source['normalize.py']),'collector.py':replace_collector(source['collector.py'])}
    for n,s in patched.items(): compile(s,n,'exec')
    ns={}; exec(ODDS,ns); fn=ns['odds_rows']; self_test(fn)
    counts=audit(root/'data'/'real_football.db',fn)
    changed=[n for n in source if source[n]!=patched[n]]
    print('Files to change:',', '.join(changed) or 'none')
    if not args.apply:
        print('PREVIEW ONLY: database and source unchanged. Raw snapshot is not a live odds check.'); return
    if counts['invalid raw fixtures'] or not counts['1x2 proposed complete']:
        raise RuntimeError('Audit safety check failed; no source changed')
    stamp=datetime.now().strftime('%Y%m%d_%H%M%S_%f'); backups={}; written=[]
    try:
        for n in changed:
            if paths[n].read_bytes()!=originals[n]: raise RuntimeError('Source changed during preview')
            b=paths[n].with_name(n+'.bak_odds_integrity_'+stamp); shutil.copy2(paths[n],b); backups[n]=b
        for n in changed:
            payload=patched[n].encode('utf-8'); payload=(b'\xef\xbb\xbf'+payload) if originals[n].startswith(b'\xef\xbb\xbf') else payload
            with tempfile.NamedTemporaryFile(dir=paths[n].parent,delete=False) as f:
                temp=Path(f.name); f.write(payload)
            try:
                os.replace(temp,paths[n]); written.append(n)
            finally:
                if temp.exists(): temp.unlink()
    except Exception:
        for n in written: shutil.copy2(backups[n],paths[n])
        raise
    for n,b in backups.items(): print('Backup:',b)
    print('APPLIED: source only. Existing odds unchanged until collection. No network requests.')

if __name__=='__main__': main()
