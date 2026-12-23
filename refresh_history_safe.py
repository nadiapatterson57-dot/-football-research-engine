"""Preview-first recurring Football-Data.co.uk result refresh (current season).
Default: download and archive a fresh batch, audit read-only, print batch ID.
--apply BATCH_ID: revalidate that exact archived batch and import new prior-day
rows atomically after backup. No booking, grading, or prediction changes.
"""
import argparse
import csv
import io
import json
import sqlite3
import sys
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path, PurePosixPath

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent
DB = ROOT / 'data' / 'real_football.db'
BATCHES = ROOT / 'data' / 'history_batches'
BASE = 'https://football-data.co.uk/mmz4281'
SOURCE = 'football-data.co.uk'
LIMIT = 20_000_000
REQUIRED = {'Div','Date','HomeTeam','AwayTeam','FTHG','FTAG','FTR'}
INSERT = '''INSERT INTO team_matches(event_id,competition,home_team,away_team,
            home_goals,away_goals,kickoff_utc,source) VALUES(?,?,?,?,?,?,?,?)'''


def digest(data):
    return sha256(data).hexdigest()


def stable(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def season_for(day):
    y = day.year if day.month >= 7 else day.year - 1
    return f'{y%100:02d}{(y+1)%100:02d}', f'{y}-{(y+1)%100:02d}', date(y,7,1), date(y+1,7,1)


def day_of(value):
    try:
        return datetime.fromisoformat(value.replace('Z','+00:00')).date()
    except (ValueError, AttributeError, TypeError):
        return None


def parse_day(value):
    for fmt in ('%d/%m/%Y','%d/%m/%y'):
        try: return datetime.strptime(value.strip(), fmt).date()
        except (ValueError, AttributeError): pass
    raise ValueError(f'Invalid CSV date: {value!r}')


def download(url):
    import requests
    chunks = []; size = 0
    with requests.get(url, timeout=(15,90), stream=True) as response:
        response.raise_for_status()
        for chunk in response.iter_content(65536):
            size += len(chunk)
            if size > LIMIT: raise ValueError('Archive exceeds safety limit')
            chunks.append(chunk)
    return b''.join(chunks)


def archive_files(blob, divisions):
    if len(blob)>LIMIT: raise ValueError('Archive exceeds safety limit')
    out = {}
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        members = defaultdict(list)
        for f in z.infolist():
            if not f.is_dir(): members[PurePosixPath(f.filename).name.upper()].append(f)
        for div in sorted(divisions):
            found = members[div.upper()+'.CSV']
            if len(found)!=1: raise ValueError(f'{div}: missing or ambiguous archive member')
            f=found[0]
            if f.file_size>LIMIT: raise ValueError(f'{div}: oversized CSV')
            out[div]=z.read(f)  # no extraction to filesystem; CRC verified by zipfile
    return out


def plan(con, files, divisions, resolve, canonical, cutoff):
    season,label,start,end=season_for(cutoff)
    if set(files)!=set(divisions): raise ValueError('Incomplete download batch')
    existing=defaultdict(set); ids=set(); known_teams=defaultdict(set); known_csv=set()
    comps=set(divisions.values())
    for eid,c,h,a,hg,ag,stamp,source in con.execute('SELECT event_id,competition,home_team,away_team,home_goals,away_goals,kickoff_utc,source FROM team_matches'):
        ids.add(eid)
        if c not in comps: continue
        day=day_of(stamp)
        if day is None or not isinstance(h,str) or not h.strip() or not isinstance(a,str) or not a.strip():
            raise ValueError(f'Invalid existing supported history identity: {eid}')
        ch,ca=canonical(c,h),canonical(c,a)
        if not ch or not ca or ch==ca: raise ValueError(f'Invalid existing canonical match: {eid}')
        key=(c,ch,ca,day.isoformat())
        existing[key].add((hg,ag)); known_teams[c].update((ch,ca))
        if source==SOURCE and start<=day<min(end,cutoff): known_csv.add(key)
    pending=[]; evidence=[]; seen=set(); totals=Counter(); unknown=set(); reports=[]
    for div in sorted(divisions):
        c=divisions[div]; data=files[div]
        try: text=data.decode('utf-8-sig')
        except UnicodeDecodeError: text=data.decode('cp1252')
        reader=csv.DictReader(io.StringIO(text,newline=''))
        if not REQUIRED.issubset(reader.fieldnames or []): raise ValueError(f'{div}: missing required columns')
        stats=Counter(); days=[]
        for line,r in enumerate(reader,2):
            if not any(str(r.get(k) or '').strip() for k in REQUIRED): continue
            h=(r.get('HomeTeam') or '').strip(); a=(r.get('AwayTeam') or '').strip()
            hg=(r.get('FTHG') or '').strip(); ag=(r.get('FTAG') or '').strip(); result=(r.get('FTR') or '').strip()
            if not hg and not ag and not result:
                stats['no score']+=1; continue
            if not h or not a or (r.get('Div') or '').strip()!=div: raise ValueError(f'{div}:{line}: invalid division/team')
            day=parse_day(r.get('Date'))
            if not start<=day<end: raise ValueError(f'{div}:{line}: outside season')
            if not hg.isascii() or not ag.isascii() or not hg.isdecimal() or not ag.isdecimal(): raise ValueError(f'{div}:{line}: invalid/partial score')
            score=int(hg),int(ag)
            expected='H' if score[0]>score[1] else 'A' if score[1]>score[0] else 'D'
            if result!=expected: raise ValueError(f'{div}:{line}: FTR and score disagree')
            if day>=cutoff:
                stats['same-day/future excluded']+=1; continue
            # Store using established CSV resolver; compare using model's scoped canonical identity.
            home,away=resolve(h),resolve(a)
            ch,ca=canonical(c,home),canonical(c,away)
            if not ch or not ca or ch==ca: raise ValueError(f'{div}:{line}: invalid canonical match')
            key=(c,ch,ca,day.isoformat())
            if key in seen: raise ValueError(f'{div}:{line}: duplicate canonical CSV match {key}')
            seen.add(key); days.append(day)
            if key in existing:
                if existing[key]!={score}: raise ValueError(f'{div}:{line}: historical score conflict {key}: {existing[key]} versus {score}')
                stats['overlap']+=1; continue
            stamp=datetime.combine(day,datetime.min.time()).isoformat()
            eid=f'fdcouk_{label}_{div}_{h}_{a}_{stamp}'
            if eid in ids: raise ValueError(f'{div}:{line}: event ID collision {eid}')
            ids.add(eid)
            pending.append((eid,c,home,away,*score,stamp,SOURCE))
            evidence.append({'event_id':eid,'division':div,'csv_line':line,'raw_home':h,'raw_away':a,'canonical_home':ch,'canonical_away':ca,'csv_sha256':digest(data),'date':day.isoformat(),'score':list(score)})
            for t in (ch,ca):
                if t not in known_teams[c]: unknown.add((c,t))
            stats['new']+=1
        if not days: raise ValueError(f'{div}: no usable prior-day results; refusing incomplete batch')
        totals.update(stats)
        reports.append((div,c,dict(stats),min(days).isoformat(),max(days).isoformat()))
    missing=known_csv-seen
    if missing: raise ValueError(f'Previously stored current-season CSV matches missing from new archive: {len(missing)}; examples: {sorted(missing)[:5]}')
    return pending,evidence,dict(totals),reports,sorted(unknown)


def counts(con):
    return {t:con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in ('team_matches','predictions_log','paper_predictions')}


def protected(con):
    # Hash the actual rows, not only counts. Both tables use an integer primary key.
    return {t:digest(stable(con.execute(f'SELECT * FROM {t} ORDER BY id').fetchall())) for t in ('predictions_log','paper_predictions')}


def code_hashes():
    return {str(p.relative_to(ROOT)):digest(p.read_bytes()) for p in (Path(__file__).resolve(), *(ROOT/'src'/n for n in ('model.py','fixture_identity.py','team_aliases.py','history_csv.py')))}


def report(reports,totals,unknown,before,pending):
    for div,c,s,first,last in reports:
        print(f'{div:4} {c:28} new={s.get("new",0):3} overlap={s.get("overlap",0):4} no_score={s.get("no score",0):2} excluded={s.get("same-day/future excluded",0):2} | {first} to {last}')
    print('Totals:',totals)
    print('New canonical team names requiring review:',unknown)
    print('Before:',before,'| New:',len(pending),'| Expected after:',before['team_matches']+len(pending))


def self_test():
    con=sqlite3.connect(':memory:')
    con.execute('CREATE TABLE team_matches(event_id TEXT,competition TEXT,home_team TEXT,away_team TEXT,home_goals INTEGER,away_goals INTEGER,kickoff_utc TEXT,source TEXT)')
    con.execute(INSERT,('legacy','Test','Alpha','B',2,0,'2026-12-01T00:00:00',SOURCE))
    cutoff=date(2026,12,14); divs={'T':'Test'}
    header='Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR\n'
    base='T,01/12/26,A,B,2,0,H\nT,13/12/26,B,A,1,1,D\nT,14/12/26,A,B,1,0,H\n'
    canon=lambda c,t:'Alpha' if t=='A' else t
    def audit(text): return plan(con,{'T':(header+text).encode()},divs,lambda t:t,canon,cutoff)
    p,e,s,r,u=audit(base)
    assert len(p)==1 and s=={'overlap':1,'new':1,'same-day/future excluded':1} and e[0]['canonical_away']=='Alpha'
    con.executemany(INSERT,p)
    assert audit(base)[0]==[]
    for bad in (base.replace('2,0,H','3,0,H'),base+'T,13/12/26,B,A,1,1,D\n',base.replace('1,1,D','1,1,H'),base.replace('1,1,D','1,,D'),base.split('\n',1)[1]):
        try: audit(bad)
        except ValueError: pass
        else: raise AssertionError('Bad batch accepted')
    b=io.BytesIO()
    with zipfile.ZipFile(b,'w') as z: z.writestr('T.csv',header+base)
    assert set(archive_files(b.getvalue(),divs))=={'T'}
    try: archive_files(b.getvalue(),{'T':'Test','U':'Other'})
    except ValueError: pass
    else: raise AssertionError('Incomplete archive accepted')
    con.close()
    print('Synthetic tests passed: canonical overlaps, idempotence, score conflict, duplicate, FTR mismatch, partial score, missing existing rows, same-day cutoff, incomplete archive.')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    g=parser.add_mutually_exclusive_group(); g.add_argument('--self-test',action='store_true'); g.add_argument('--apply',metavar='BATCH_ID')
    args=parser.parse_args(); self_test()
    if args.self_test:return
    from src.history_csv import DIVISION_NAMES
    from src.team_aliases import resolve_fdcouk_team
    from src.fixture_identity import canonical_history_team
    from import_verified_history import backup
    from src import model, fixture_identity
    if model.MODEL_VERSION!='hybrid_v2': raise RuntimeError('Expected installed Hybrid V2')
    now=datetime.now(timezone.utc); cutoff=now.date(); season,*_=season_for(cutoff)
    hashes=code_hashes(); url=f'{BASE}/{season}/data.zip'
    if args.apply:
        if not args.apply.isascii() or not all(c.isalnum() or c=='_' for c in args.apply): raise ValueError('Invalid batch ID')
        folder=BATCHES/args.apply
        manifest=json.loads((folder/'manifest.json').read_text(encoding='utf-8'))
        blob=(folder/'source.zip').read_bytes()
        if manifest['source_url']!=url or manifest['cutoff']!=cutoff.isoformat() or manifest['archive_sha256']!=digest(blob) or manifest['code_hashes']!=hashes:
            raise ValueError('Batch date, source archive or code changed; run a fresh preview')
    else:
        blob=download(url)
        folder=BATCHES/now.strftime('%Y%m%d_%H%M%S_%f')
        folder.mkdir(parents=True,exist_ok=False)
        (folder/'source.zip').write_bytes(blob)
    files=archive_files(blob,DIVISION_NAMES)
    mode='rw' if args.apply else 'ro'
    con=sqlite3.connect(DB.resolve().as_uri()+'?mode='+mode,uri=True,timeout=30)
    try:
        con.execute('BEGIN IMMEDIATE' if args.apply else 'BEGIN')
        before=counts(con); protection=protected(con)
        p,e,s,r,u=plan(con,files,DIVISION_NAMES,resolve_fdcouk_team,canonical_history_team,cutoff)
        supported={v for m in fixture_identity.COUNTRY_LEAGUES.values() for v in m.values()}
        prior,prior_audit=model._load_prior_rows(con,canonical_history_team,supported,cutoff)
        planhash=digest(stable({'pending':p,'evidence':e,'counts':before,'protected':protection,'prior_sha256':digest(repr(prior).encode()),'audit':dict(prior_audit)}))
        print('Source:',url,'| UTC cutoff exclusive:',cutoff,'| Archive SHA256:',digest(blob))
        report(r,s,u,before,p)
        if code_hashes()!=hashes or datetime.now(timezone.utc).date()!=cutoff: raise RuntimeError('Code or UTC date changed during audit')
        if not args.apply:
            manifest={'batch_id':folder.name,'downloaded_at_utc':now.isoformat(),'source_url':url,'cutoff':cutoff.isoformat(),'archive_sha256':digest(blob),'code_hashes':hashes,'plan_sha256':planhash,'new_rows':e,'new_canonical_names':u,'reports':r}
            (folder/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
            print('Batch ID:',folder.name,'| Evidence archive:',folder)
            print('PREVIEW ONLY: SQLite and source unchanged. Download evidence saved locally. No grades written.')
            return
        if manifest['plan_sha256']!=planhash: raise RuntimeError('Database or audited plan changed; run fresh preview')
        if u: raise RuntimeError('New canonical team names require review; no import permitted')
        if not p: print('No new matches; database unchanged.'); return
        if con.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise RuntimeError('Database integrity check failed')
        print('Verified backup:',backup(DB))
        con.executemany(INSERT,p)
        after=counts(con)
        if after!={**before,'team_matches':before['team_matches']+len(p)} or protected(con)!=protection: raise RuntimeError('Protected data changed; rollback')
        newprior,newaudit=model._load_prior_rows(con,canonical_history_team,supported,cutoff)
        expected=sorted(prior+[(day_of(stamp),c,canonical_history_team(c,h),canonical_history_team(c,a),hg,ag) for _,c,h,a,hg,ag,stamp,_ in p],key=lambda x:x[:4])
        if newprior!=expected or newaudit!=prior_audit: raise RuntimeError('Unexpected training history change; rollback')
        if con.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise RuntimeError('Post-import integrity failed; rollback')
        if code_hashes()!=hashes or datetime.now(timezone.utc).date()!=cutoff: raise RuntimeError('Code or UTC date changed; rollback')
        con.commit()
        print('COMMITTED:',len(p),'new matches |',after,'| protected prediction rows unchanged')
        print('Result candidates still require verification. No grades written.')
    finally:
        if con.in_transaction:con.rollback()
        con.close()

if __name__=='__main__':
    try: main()
    except Exception as exc: raise SystemExit(f'STOPPED: {exc}')
