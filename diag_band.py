from src.model import analyse

rows = analyse()
modelled = [r for r in rows if r.get("probabilities")]
print("Modelled:", len(modelled))

band = []
for r in modelled:
    p = r.get("probabilities") or {}
    for k in ("home_win", "away_win"):
        v = p.get(k)
        if v is not None and 0.70 <= v <= 0.92:
            band.append((r["home"], r["away"], k, round(v, 3)))

print("In 70-92 band:", len(band))
for x in band:
    print(f"  {x[0]} vs {x[1]} ({x[2]}: {x[3]})")