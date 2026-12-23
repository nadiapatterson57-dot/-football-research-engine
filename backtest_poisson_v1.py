"""Read-only chronological development backtest of installed Poisson V1.
Run in project root. No provider requests, booking, grading, or source edits.
The 2026-07-01 onward holdout is deliberately not evaluated.
"""
import argparse
from collections import Counter, defaultdict
from datetime import date, datetime
from itertools import groupby
from math import isfinite, log, log1p
from pathlib import Path
import sqlite3
import sys

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent
START = date(2025, 7, 1)
END = date(2026, 7, 1)
MARKETS = ('over15', 'home_win', 'draw', 'away_win', 'double_1x', 'double_x2')
EPS = 1e-12


def outcomes(hg, ag):
    return (int(hg + ag >= 2), int(hg > ag), int(hg == ag), int(hg < ag), int(hg >= ag), int(hg <= ag))


class History:
    def __init__(self):
        self.teams = defaultdict(lambda: [0, 0, 0])  # played, scored, conceded
        self.goals = self.played = 0
        self.outcomes = [0] * len(MARKETS)

    def add(self, h, a, hg, ag):
        for name, scored, conceded in ((h, hg, ag), (a, ag, hg)):
            s = self.teams[name]
            s[0] += 1
            s[1] += scored
            s[2] += conceded
        self.goals += hg + ag
        self.played += 1
        for i, y in enumerate(outcomes(hg, ag)):
            self.outcomes[i] += y

    def predict(self, h, a, model):
        hs, aws = self.teams.get(h), self.teams.get(a)
        if not hs or not aws or min(hs[0], aws[0]) < model.MIN_HISTORY_MATCHES:
            return None
        avg = self.goals / (2 * self.played)
        if avg <= 0:
            return None
        # Same operation order and formulas as installed V1.
        ha, hd = (hs[1] / hs[0]) / avg, (hs[2] / hs[0]) / avg
        aa, ad = (aws[1] / aws[0]) / avg, (aws[2] / aws[0]) / avg
        lh = ha * ad * avg * model.HOME_ADVANTAGE_MULT_HOME
        la = aa * hd * avg * model.HOME_ADVANTAGE_MULT_AWAY
        po, ph, pa = model._probabilities(lh, la)
        pd = 1.0 - ph - pa
        clamp = lambda p: min(max(p, model.PROB_FLOOR), model.PROB_CAP)
        p = (po, ph, pd, pa, clamp(ph + pd), clamp(pa + pd))
        if any(not isfinite(x) or not 0 <= x <= 1 for x in p):
            raise ValueError(f'Invalid V1 probabilities: {p}; {h} vs {a}')
        # League-only baseline, using earlier dates; add-one smoothing for 1X2,
        # add-one binary smoothing for total goals; derive double chance.
        n = self.played
        bh, bd, ba = ((self.outcomes[i] + 1) / (n + 3) for i in (1, 2, 3))
        b = ((self.outcomes[0] + 1) / (n + 2), bh, bd, ba, bh + bd, ba + bd)
        return p, b


class Score:
    def __init__(self):
        self.n = 0
        self.sq = self.loss = self.hits = self.sum_p = self.sum_y = 0.0
        self.bins = [[0, 0., 0.] for _ in range(10)]

    def add(self, p, y):
        self.n += 1
        self.sq += (p - y) ** 2
        q = min(max(p, EPS), 1-EPS)
        self.loss -= log(q) if y else log1p(-q)
        self.hits += ((p >= .5) == bool(y))
        self.sum_p += p
        self.sum_y += y
        bin_ = self.bins[min(9, int(p * 10))]
        bin_[0] += 1
        bin_[1] += p
        bin_[2] += y

    def brier(self):
        return self.sq / self.n if self.n else float('nan')

    def logloss(self):
        return self.loss / self.n if self.n else float('nan')


class Evaluation:
    def __init__(self):
        self.target = self.n = 0
        self.model = [Score() for _ in MARKETS]
        self.base = [Score() for _ in MARKETS]
        self.multi_sq = self.multi_loss = self.multi_hits = 0.
        self.base_multi_sq = self.base_multi_loss = self.base_multi_hits = 0.

    def add(self, p, b, y):
        self.n += 1
        for i in range(len(MARKETS)):
            self.model[i].add(p[i], y[i])
            self.base[i].add(b[i], y[i])
        actual = y[1:4].index(1)
        for pred, prefix in ((p, ''), (b, 'base_')):
            vec = pred[1:4]
            if abs(sum(vec)-1) > 1e-9:
                raise AssertionError('1X2 distribution not coherent')
            setattr(self, prefix+'multi_sq', getattr(self, prefix+'multi_sq') + sum((x-t)**2 for x,t in zip(vec,y[1:4])))
            setattr(self, prefix+'multi_loss', getattr(self, prefix+'multi_loss') - log(max(EPS,vec[actual])))
            setattr(self, prefix+'multi_hits', getattr(self, prefix+'multi_hits') + (max(range(3),key=lambda i:vec[i]) == actual))


def walk(rows, model, start=START, end=END):
    histories = defaultdict(History)
    overall = Evaluation()
    leagues = defaultdict(Evaluation)
    for day, batch_iter in groupby(rows, key=lambda r:r[0]):
        if day >= end:
            break
        batch = list(batch_iter)
        # All predictions for this calendar day precede ALL updates for that day.
        if day >= start:
            for _, comp, h, a, hg, ag in batch:
                league = leagues[comp]
                overall.target += 1
                league.target += 1
                prediction = histories[comp].predict(h, a, model)
                if prediction is None:
                    continue
                p,b = prediction
                y = outcomes(hg,ag)
                overall.add(p,b,y)
                league.add(p,b,y)
        for _, comp, h, a, hg, ag in batch:
            histories[comp].add(h,a,hg,ag)
    return overall, leagues


def load_rows(con, canonical, supported):
    # Holdout scores are not selected. Match-day strings are used because CSV
    # history records dates at midnight, not verified actual kickoff times.
    sql = '''SELECT event_id,competition,home_team,away_team,home_goals,away_goals,kickoff_utc
             FROM team_matches WHERE substr(kickoff_utc,1,10) < ? OR kickoff_utc IS NULL'''
    rows, seen = [], {}
    audit = Counter()
    for eid,comp,h,a,hg,ag,stamp in con.execute(sql,(END.isoformat(),)):
        if comp not in supported:
            audit['unsupported competition'] += 1
            continue
        try:
            if not isinstance(stamp,str):
                raise ValueError('missing date')
            day = datetime.fromisoformat(stamp.replace('Z','+00:00')).date()
        except (ValueError,TypeError):
            audit['invalid date'] += 1
            continue
        if day >= END:
            raise AssertionError('Holdout row loaded')
        if not isinstance(h,str) or not h.strip() or not isinstance(a,str) or not a.strip():
            audit['invalid team'] += 1
            continue
        if type(hg) is not int or type(ag) is not int or min(hg,ag)<0:
            audit['invalid or missing score'] += 1
            continue
        h,a = canonical(comp,h),canonical(comp,a)
        if h==a:
            raise ValueError(f'Canonical self-match: {eid} {comp} {h}')
        key=(day,comp,h,a)
        if key in seen:
            if seen[key] != (hg,ag):
                raise ValueError(f'Conflicting historical duplicate: {key}')
            audit['exact duplicate skipped'] += 1
            continue
        seen[key]=(hg,ag)
        rows.append((*key,hg,ag))
    rows.sort(key=lambda r:r[:4])
    return rows,audit


def tests(model):
    # Match incremental strengths against actual installed _team_strengths.
    con=sqlite3.connect(':memory:')
    con.execute('CREATE TABLE team_matches(competition TEXT,home_team TEXT,away_team TEXT,home_goals INTEGER,away_goals INTEGER)')
    hist=History()
    train=[('A','B',2,0),('B','A',1,1),('A','B',1,2),('B','A',0,3),('A','B',2,2)]
    for h,a,hg,ag in train:
        hist.add(h,a,hg,ag)
        con.execute('INSERT INTO team_matches VALUES(?,?,?,?,?)',('Test',h,a,hg,ag))
    strengths,avg=model._team_strengths(con,'Test')
    h,a=strengths['A'],strengths['B']
    expected=model._probabilities(h['attack']*a['defence']*avg*model.HOME_ADVANTAGE_MULT_HOME,a['attack']*h['defence']*avg*model.HOME_ADVANTAGE_MULT_AWAY)
    p,_=hist.predict('A','B',model)
    assert max(abs(x-y) for x,y in zip((p[0],p[1],p[3]),expected)) < 1e-12
    con.close()
    d0,d1,d2=date(2025,6,30),START,date(2025,7,2)
    # Four prior matches, two same-day matches: neither same-day match qualifies.
    # Next day qualifies; holdout is never scored.
    rows=[(d0,'Test',*r) for r in train[:4]]+[(d1,'Test','A','B',2,0),(d1,'Test','B','A',0,1),(d2,'Test','A','B',3,1),(END,'Test','A','B',0,0)]
    result,_=walk(rows,model)
    assert (result.target,result.n)==(3,1),(result.target,result.n)
    # Check target result does not alter its own prediction.
    changed=rows[:-2]+[(d2,'Test','A','B',0,0),rows[-1]]
    other,_=walk(changed,model)
    assert all(abs(x.sum_p-y.sum_p)<1e-12 for x,y in zip(result.model,other.model))
    s=Score();s.add(.75,1);s.add(.25,0)
    assert abs(s.brier()-.0625)<1e-12 and abs(s.logloss()+log(.75))<1e-12
    print('Synthetic tests passed: V1 parity, same-day isolation, target-score independence, holdout isolation and scoring.')


def report(overall, leagues):
    n=overall.n
    if not n:
        print('No eligible development matches; no metrics calculated.')
        return
    print(f'Development targets: {overall.target} | Scored: {n} | Skipped for insufficient evidence: {overall.target-n}')
    print(f'Coverage: {n/overall.target:.2%}')
    print('\nMARKET | N | MEAN P | ACTUAL RATE | ACC@0.5 | V1 BRIER | BASE BRIER | V1 LOGLOSS | BASE LOGLOSS')
    for name,s,b in zip(MARKETS,overall.model,overall.base):
        print(f'{name:12} {n:6d} {s.sum_p/n:8.3%} {s.sum_y/n:8.3%} {s.hits/n:8.3%} {s.brier():9.5f} {b.brier():9.5f} {s.logloss():9.5f} {b.logloss():9.5f}')
    print('\n1X2 MULTICLASS | V1 | LEAGUE BASELINE')
    print(f'Accuracy: {overall.multi_hits/n:.4f} | {overall.base_multi_hits/n:.4f}')
    print(f'Brier (sum over 3 classes): {overall.multi_sq/n:.5f} | {overall.base_multi_sq/n:.5f}')
    print(f'Log loss: {overall.multi_loss/n:.5f} | {overall.base_multi_loss/n:.5f}')
    print('\nLEAGUE | SCORED/TARGET | OVER15 V1/BASE BRIER | 1X2 V1/BASE LOGLOSS')
    for comp,e in sorted(leagues.items()):
        if e.n:
            print(f'{comp:30} {e.n:5}/{e.target:<5} {e.model[0].brier():.5f}/{e.base[0].brier():.5f} {e.multi_loss/e.n:.5f}/{e.base_multi_loss/e.n:.5f}')
        else:
            print(f'{comp:30} 0/{e.target} insufficient evidence')
    for name,s in zip(MARKETS,overall.model):
        print('\nCALIBRATION',name,'| BIN | N | MEAN P | ACTUAL RATE')
        for i,(count,sp,sy) in enumerate(s.bins):
            if count:
                print(f'{i/10:.1f}-{(i+1)/10:.1f} {count:6} {sp/count:8.3%} {sy/count:8.3%}')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test',action='store_true',help='Run synthetic tests only')
    args=parser.parse_args()
    from src import model
    from src.fixture_identity import COUNTRY_LEAGUES, canonical_history_team
    # Refuse to silently benchmark a different version of the core.
    expected=(5,8,1.18,.95,.01,.95)
    observed=tuple(getattr(model,k,None) for k in ('MIN_HISTORY_MATCHES','MAX_GOALS','HOME_ADVANTAGE_MULT_HOME','HOME_ADVANTAGE_MULT_AWAY','PROB_FLOOR','PROB_CAP'))
    if observed != expected:
        raise RuntimeError(f'V1 constants differ from expected: {observed}')
    tests(model)
    if args.self_test:
        return
    supported={league for mapping in COUNTRY_LEAGUES.values() for league in mapping.values()}
    db=ROOT/'data'/'real_football.db'
    con=sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)
    try:
        con.execute('PRAGMA query_only=ON')
        con.execute('BEGIN')
        print('Historical rows:',con.execute('SELECT COUNT(*) FROM team_matches').fetchone()[0])
        print('Holdout rows reserved (all competitions):',con.execute('SELECT COUNT(*) FROM team_matches WHERE substr(kickoff_utc,1,10)>=?',(END.isoformat(),)).fetchone()[0])
        rows,audit=load_rows(con,canonical_history_team,supported)
    finally:
        con.close()
    print('Development window:',START,'through',END,'(end exclusive)')
    print('Usable pre-holdout history:',len(rows))
    print('History date range:',rows[0][0],rows[-1][0] if rows else None) if rows else None
    print('History audit:',dict(audit))
    print('Model constants:',observed)
    overall,leagues=walk(rows,model)
    report(overall,leagues)
    print('\nREAD ONLY: no database or project source changes. Holdout not scored.')
    print('Retrospective test assumes stored historical scores were available by the next calendar day. No historical odds or profit simulation.')

if __name__=='__main__':
    main()
