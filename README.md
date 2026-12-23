# SportyBet Real Football ACCA Engine — v0.1.0

Independent real-football project; separate from all VFL projects.

## Data-source reality
SportyBet has no official public developer API. This initial read-only adapter uses the undocumented public web endpoint `/api/ng/factsCenter/pcUpcomingEvents` for fixtures and market prices. It can change, be rate-limited or be restricted by SportyBet terms. The software does not log in, place bets, create booking codes or stake money.

The fixture endpoint does not by itself provide a complete historical H2H/team-form archive. This first version therefore imports verified completed matches from CSV and refuses to invent predictions when the sample is inadequate. The exact SportyBet H2H/statistics endpoint still needs live schema verification before automatic H2H enrichment is enabled.

## Windows PowerShell setup
```powershell
cd $HOME\Desktop
# Extract the project zip, then:
cd .\sportybet_real_football_acca
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
Copy-Item .env.example .env
```
If activation is blocked:
```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

## Commands
```powershell
python -m src.cli collect-fixtures
python -m src.cli status
python -m src.cli analyse-matches
python -m src.cli acca
python -m src.cli import-results .\data\historical_results.csv
```

CSV columns: `event_id,competition,home_team,away_team,home_goals,away_goals,kickoff_utc`

## Current model
- Venue-specific recent scoring and conceding rates.
- Poisson score matrix for Over 1.5 and 1X2 probabilities.
- Draw is modelled as a competing outcome, never selected as a straight win.
- At least four verified home results and four verified away results are required.
- ACCA builder selects at most one market per match, requires odds and uses a configurable probability threshold.
- Combined probability is a naive independence product, not a calibrated guarantee.

## Important next development stage
Verify and implement SportyBet real-match historical results, team form and H2H endpoints. Then add H2H features, bookmaker-margin removal, probability calibration, walk-forward backtesting and settled-prediction tracking. The 10-leg target is a maximum, not a requirement to fill ten weak slots.
