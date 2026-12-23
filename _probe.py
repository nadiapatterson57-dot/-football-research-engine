from src.model import analyse
from src.db import connect
from src.collector import local_day_window_utc
con = connect()
lo, hi = local_day_window_utc(2)
rows = [r for r in analyse() if r['probabilities']]
print(f'{len(rows)} modelled fixtures in day+2')
for r in rows:
    p = r['probabilities']
    print(f"{r['home']:20} vs {r['away']:20} ^| home={p['home_win']:.1%} away={p['away_win']:.1%} over15={p['over15']:.1%}")
