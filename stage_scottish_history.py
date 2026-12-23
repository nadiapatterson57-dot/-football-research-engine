"""Stage Scottish lower-division history for isolated research; never write SQLite.
Requires existing refresh_history_safe.py and (for fixture-name audit) src.fixture_identity.
"""
import argparse
import csv
import io
import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
import sys
import zipfile

sys.dont_write_bytecode = True
import refresh_history_safe as r

ROOT = Path(__file__).resolve().parent
DIVS = {'SC1': ('Scottish Championship', 'Championship', 'sr:tournament:206'),
        'SC2': ('Scottish League One', 'League 1', 'sr:tournament:207'),
        'SC3': ('Scottish League Two', 'League 2', 'sr:tournament:209')}
SEASONS = ('2425', '2526', '2627')


def validate(blob, season, cutoff):
    start = date(2000+int(season[:2]), 7, 1)
    end = date(start.year+1, 7, 1)
    if season != f'{start.year%100:02d}{end.year%100:02d}':
        raise ValueError('Invalid season')
    files = r.archive_files(blob, DIVS)
    out = {}; reports = {}; seen = set()
    for div, data in sorted(files.items()):
        try: text = data.decode('utf-8-sig')
        except UnicodeDecodeError: text = data.decode('cp1252')
        reader = csv.DictReader(io.StringIO(text, newline=''))
        if not r.REQUIRED.issubset(reader.fieldnames or []) or len(reader.fieldnames)!=len(set(reader.fieldnames)):
            raise ValueError(f'{div}: missing or duplicate columns')
        rows=[]; stats=Counter(); teams=Counter()
        for line, row in enumerate(reader, 2):
            if not any((row.get(k) or '').strip() for k in r.REQUIRED): continue
            if None in row and any((x or '').strip() for x in row[None]):
                raise ValueError(f'{div}:{line}: unexpected extra data')
            h,a,hg,ag,ftr = [(row.get(k) or '').strip() for k in ('HomeTeam','AwayTeam','FTHG','FTAG','FTR')]
            if not h or not a or h==a or (row.get('Div') or '').strip()!=div:
                raise ValueError(f'{div}:{line}: invalid division/team')
            d=r.parse_day(row.get('Date'))
            if not start<=d<end: raise ValueError(f'{div}:{line}: outside season')
            if not hg and not ag and not ftr:
                stats['no score']+=1; continue
            if not (hg.isascii() and hg.isdecimal() and ag.isascii() and ag.isdecimal()):
                raise ValueError(f'{div}:{line}: partial or invalid score')
            hg,ag=int(hg),int(ag)
            if ftr!=('H' if hg>ag else 'A' if hg<ag else 'D'):
                raise ValueError(f'{div}:{line}: FTR conflict')
            key=(div,d.isoformat(),h,a)
            if key in seen: raise ValueError(f'{div}:{line}: duplicate fixture')
            seen.add(key)
            if d>=cutoff: stats['same-day/future excluded']+=1; continue
            rows.append((d.isoformat(),h,a,hg,ag,ftr,line)); teams.update((h,a))
        if not rows: raise ValueError(f'{div}: no usable results')
        out[div]=rows
        reports[div]={'rows':len(rows),'first':min(x[0] for x in rows),'last':max(x[0] for x in rows),'skips':dict(stats),'teams':dict(sorted(teams.items())), 'csv_sha256':r.digest(data)}
    return files,out,reports


def self_test():
    def archive(extra='', missing=False):
        b=io.BytesIO()
        with zipfile.ZipFile(b,'w') as z:
            for div in DIVS:
                if missing and div=='SC3': continue
                z.writestr(div+'.csv','Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR\n'+f'{div},01/12/2026,A,B,2,1,H\n'+extra.replace('DIV',div))
        return b.getvalue()
    cutoff=date(2026,12,15)
    _,rows,reports=validate(archive('DIV,15/12/2026,B,A,1,0,H\n'), '2627',cutoff)
    assert all(len(x)==1 for x in rows.values())
    assert reports['SC1']['skips']=={'same-day/future excluded':1}
    for blob in (archive('DIV,01/12/2026,A,B,2,1,H\n'),archive('DIV,02/12/2026,A,B,2,1,D\n'),archive('DIV,02/12/2026,A,B,2,,H\n'),archive('DIV,02/12/2025,A,B,2,1,H\n'),archive(missing=True)):
        try: validate(blob,'2627',cutoff)
        except ValueError: pass
        else: raise AssertionError('Expected rejection')
    print('Staging tests passed: exact divisions, score/FTR, duplicate, partial score, season, cutoff, missing archive member.')


def fixture_names():
    from src.fixture_identity import fixture_identity
    db=ROOT/'data'/'real_football.db'
    result={div:[] for div in DIVS}
    now=datetime.now(timezone.utc).isoformat()
    with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)) as con:
        con.execute('PRAGMA query_only=ON')
        for eid,h,a,raw,kickoff in con.execute("SELECT event_id,home_team,away_team,raw_json,kickoff_utc FROM fixtures WHERE status='not start' AND julianday(kickoff_utc)>julianday(?)",(now,)):
            country,cat,tour,tid=fixture_identity(raw)
            for div,(_,name,id_) in DIVS.items():
                if (country,cat,tour,tid)==('Scotland','sr:category:22',name,id_):
                    result[div].append([eid,h,a,kickoff])
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('--self-test',action='store_true'); p.add_argument('--batch',help='Existing 2026/27 history batch ID'); a=p.parse_args()
    self_test()
    if a.self_test: return
    if not a.batch or not __import__('re').fullmatch(r'\d{8}_\d{6}_\d{6}',a.batch): p.error('Supply --batch with an existing history batch ID')
    now=datetime.now(timezone.utc); cutoff=now.date()
    if r.season_for(cutoff)[0]!='2627': raise ValueError('This fixed staging experiment is for 2026/27 only')
    folder=ROOT/'data'/'history_batches'/a.batch
    manifest=json.loads((folder/'manifest.json').read_text(encoding='utf-8'))
    current=(folder/'source.zip').read_bytes()
    if manifest['batch_id']!=a.batch or manifest['source_url']!=f'{r.BASE}/2627/data.zip' or r.digest(current)!=manifest['archive_sha256']:
        raise ValueError('Existing archive provenance mismatch')
    fixtures=fixture_names(); staged={}; evidence={}; teams={div:Counter() for div in DIVS}; total=0
    for season in SEASONS:
        url=f'{r.BASE}/{season}/data.zip'
        print('Reading',url,flush=True)
        blob=current if season=='2627' else r.download(url)
        files,rows,reports=validate(blob,season,cutoff)
        staged[season]=(blob,files)
        evidence[season]={'source_url':url,'archive_sha256':r.digest(blob),'reports':reports,'local_batch':a.batch if season=='2627' else None}
        for div,report in reports.items():
            teams[div].update(report['teams']); total+=report['rows']
            print(season,div,report['rows'],'rows',report['first'],'to',report['last'],'| skips',report['skips'])
    dest=ROOT/'data'/'league_research'/'scotland'/now.strftime('%Y%m%d_%H%M%S_%f')
    dest.mkdir(parents=True,exist_ok=False)
    for season,(blob,files) in staged.items():
        (dest/f'{season}.zip').write_bytes(blob)
        for div,data in files.items(): (dest/f'{div}_{season}.csv').write_bytes(data)
    (dest/'manifest.json').write_text(json.dumps({'cutoff':cutoff.isoformat(),'staged_at_utc':now.isoformat(),'seasons':evidence,'fixtures':fixtures},ensure_ascii=False,indent=2),encoding='utf-8')
    for div,(name,_,_) in DIVS.items():
        print('\n',name,'| raw history names and counts:')
        print(' | '.join(f'{t} ({n})' for t,n in sorted(teams[div].items())))
        print('Stored future fixtures (not freshness-validated):')
        for eid,h,a,k in fixtures[div]: print(f'{h} ({teams[div][h]}) vs {a} ({teams[div][a]}) | {k} | {eid}')
    print('\nValidated raw result rows:',total,'| Staged directory:',dest)
    print('STAGING ONLY. Exact raw-name counts are not canonical eligibility. No SQLite writes, alias changes, model updates or predictions.')

if __name__=='__main__':
    try: main()
    except Exception as exc: raise SystemExit(f'STOPPED: {exc}')
