import typer
from rich.console import Console
from rich.table import Table
from rich.panel import Panel

from .collector import collect, log_predictions, local_day_window_utc
from .model import analyse
from .acca import build
from .db import connect
from .history_football_data_org import (
    import_all as import_fdorg_all,
    DEFAULT_COMPETITIONS,
    DEFAULT_SEASONS,
)
from .history_csv import import_all_csvs

app = typer.Typer(help="SportyBet real-football prediction engine")
console = Console()


def _parse_day(day_str):
    """Shared --day parser. Returns (day_offset_or_None, label)."""
    d = (day_str or "").strip().lower()
    if d in ("all", "", "default"):
        return None, "all upcoming"
    if d == "today":
        return 0, "today only"
    if d == "tomorrow":
        return 1, "tomorrow only"
    try:
        n = int(d)
        return n, f"day +{n}"
    except ValueError:
        console.print(
            f"[red]Invalid --day value:[/red] {day_str!r}. "
            "Use 'today', 'tomorrow', 'all', or an integer."
        )
        raise typer.Exit(1)


def _filter_rows_by_day(rows, day_offset, con):
    """Filter analyse() rows to the local-day window, comparing datetimes."""
    from datetime import datetime, timezone
    if day_offset is None:
        return rows
    lo, hi = local_day_window_utc(day_offset)
    filtered = []
    for r in rows:
        k = con.execute(
            "SELECT kickoff_utc FROM fixtures WHERE event_id=?",
            (r["event_id"],),
        ).fetchone()
        if not k or not k[0]:
            continue
        try:
            dt = datetime.fromisoformat(k[0].replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
        if lo <= dt < hi:
            filtered.append(r)
    return filtered


# ---------------------------------------------------------------------------
# Shared per-day builders (used by book-week, and mirror book-* logic)
# ---------------------------------------------------------------------------

def _build_acca_for_day(con, day_offset):
    """Return the same candidate list book-acca would build for this day."""
    from .acca import _latest_odds
    from . import config

    rows = _filter_rows_by_day(analyse(), day_offset, con)
    candidates = []
    for c in rows:
        p = c.get("probabilities")
        if not p:
            continue
        prob = p.get("over15")
        if prob is None or prob < config.MIN_SELECTION_PROBABILITY:
            continue
        price = _latest_odds(con, c["event_id"], "over15")
        if price is None:
            continue
        candidates.append({
            "event_id":   c["event_id"],
            "home_team":  c["home"],
            "away_team":  c["away"],
            "competition": c["competition"],
            "market":     "over15",
            "selection":  "Over 1.5",
            "probability": prob,
            "odds":       price,
        })
    candidates.sort(key=lambda x: x["probability"], reverse=True)
    return candidates[: config.MAX_ACCA_LEGS]


def _build_core_for_day(con, day_offset):
    """Return the same leg list book-core would build for this day."""
    from .core import build_core
    return build_core(day_offset=day_offset)["legs"]


def _build_longshot_for_day(con, day_offset):
    """Return the same leg list book-longshot would build for this day."""
    from .longshot import build_longshot
    r = build_longshot(day_offset=day_offset, auto_widen=True)
    return r["legs"]


def _book_legs_safe(legs):
    """Try to create a booking code for `legs`."""
    if not legs:
        return "—", None
    from .booking import create_booking_code, BookingError
    try:
        r = create_booking_code(legs)
        return r.get("shareCode") or "—", None
    except BookingError as e:
        return "—", str(e)
    except Exception as e:
        return "—", f"unexpected: {e}"


def _summarise_legs(legs):
    """Return (legs_count_display, combined_odds_display) for a summary row."""
    if not legs:
        return "0", "—"
    combined = 1.0
    for x in legs:
        combined *= x.get("odds") or 1.0
    return str(len(legs)), f"{combined:.2f}x"


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

@app.command()
def collect_fixtures(
    day: str = typer.Option(
        "all", "--day", "-d",
        help="Which day: 'today', 'tomorrow', 'all', or an integer offset.",
    ),
):
    """Fetch upcoming real football fixtures and odds."""
    day_offset, label = _parse_day(day)
    try:
        r = collect(day_offset=day_offset)
    except Exception as e:
        console.print(f"[red]Collector error:[/red] {e}")
        raise typer.Exit(1)
    console.print(Panel(
        f"Mode:    {label}\n"
        f"Window:  {r['window_lo']}  →  {r['window_hi']}\n"
        f"Fetched: {r['fetched']}\n"
        f"Saved:   {r['saved']}\n"
        f"Skipped: {r['skipped']}  "
        f"(status={r['skipped_status']}, window={r['skipped_window']}, bad={r['skipped_bad']})\n"
        f"Odds:    {r['odds_upserts']} upserts, "
        f"{r['odds_skipped_empty']} fixtures with no odds\n"
        f"Purged:  {r.get('purged', 0)} stale fixtures removed",
        title="Collection",
    ))


@app.command()
def import_history(
    competitions: str = typer.Option(
        ",".join(DEFAULT_COMPETITIONS),
        help="Comma-separated football-data.org competition codes.",
    ),
    seasons: str = typer.Option(
        ",".join(str(s) for s in DEFAULT_SEASONS),
        help="Comma-separated season start years.",
    ),
):
    """Backfill historical results from football-data.org into team_matches."""
    comps = [c.strip() for c in competitions.split(",") if c.strip()]
    try:
        ssn = [int(s.strip()) for s in seasons.split(",") if s.strip()]
    except ValueError:
        console.print("[red]seasons must be comma-separated integers[/red]")
        raise typer.Exit(1)
    console.print(Panel(
        f"Competitions: {', '.join(comps)}\nSeasons: {', '.join(map(str, ssn))}",
        title="History import (football-data.org)",
    ))
    try:
        r = import_fdorg_all(comps, ssn, verbose=True)
    except Exception as e:
        console.print(f"[red]History import error:[/red] {e}")
        raise typer.Exit(1)
    t = Table(title="Import summary")
    for c in ("Competition", "Fetched", "Written", "Rejected"):
        t.add_column(c)
    for p in r["per_competition"]:
        t.add_row(
            p["competition"], str(p["fetched"]),
            str(p["written"]), str(p["rejected"]),
        )
    t.add_row(
        "[bold]TOTAL[/bold]",
        f"[bold]{r['fetched']}[/bold]",
        f"[bold]{r['written']}[/bold]",
        f"[bold]{r['rejected']}[/bold]",
    )
    console.print(t)


@app.command()
def import_csv(
    path: str = typer.Argument(..., help="Path to a football-data.co.uk CSV."),
    division: str = typer.Option(..., "--division", "-d", help="E0, E1, SP1, etc."),
    season: str = typer.Option(..., "--season", "-s", help="e.g. 2024-25."),
):
    """Import a single football-data.co.uk CSV into team_matches."""
    r = import_all_csvs([(path, division, season)])[0]
    if r["error"]:
        console.print(f"[red]Import error:[/red] {r['error']}")
        raise typer.Exit(1)
    console.print(Panel(
        f"Competition: {r['competition']}\n"
        f"Inserted: {r['inserted']}\nSkipped: {r['skipped']}",
        title=f"Imported {path}",
    ))


@app.command()
def import_csv_batch(
    directory: str = typer.Option(".", "--dir", help="Folder with CSVs <DIV>_<SEASON>.csv."),
):
    """Import every CSV in a directory matching '<DIV>_<SEASON>.csv'."""
    import os
    import re
    pat = re.compile(r"^(?P<div>[A-Z]{1,2}\d?)_(?P<season>\d{4})\.csv$", re.IGNORECASE)
    pairs = []
    for name in sorted(os.listdir(directory)):
        m = pat.match(name)
        if not m:
            continue
        div = m.group("div").upper()
        season_code = m.group("season")
        season_label = f"20{season_code[:2]}-{season_code[2:]}"
        pairs.append((os.path.join(directory, name), div, season_label))
    if not pairs:
        console.print("[yellow]No CSVs matched pattern <DIV>_<SEASON>.csv.[/yellow]")
        return
    results = import_all_csvs(pairs)
    t = Table(title="CSV import summary")
    for c in ("File", "Competition", "Inserted", "Skipped", "Error"):
        t.add_column(c)
    for r in results:
        t.add_row(
            r["path"].split(os.sep)[-1],
            r["competition"] or "-",
            str(r["inserted"]),
            str(r["skipped"]),
            r["error"] or "",
        )
    console.print(t)


@app.command()
def analyse_matches():
    """Analyse fixtures when verified team history exists."""
    rows = analyse()
    t = Table(title="Match analysis")
    for c in ["Fixture", "Competition", "Status", "Over 1.5", "Home win", "Away win", "1X", "X2"]:
        t.add_column(c)
    from .markets import derive as derive_markets
    for x in rows:
        p = x.get("probabilities", {})
        if p:
            d = derive_markets(p)
            c1x = f"{d.get('double_1x', 0):.1%}" if d else "-"
            cx2 = f"{d.get('double_x2', 0):.1%}" if d else "-"
        else:
            c1x = cx2 = "-"
        t.add_row(
            f"{x['home']} vs {x['away']}",
            x["competition"],
            x["status"],
            f"{p.get('over15', 0):.1%}" if p else "-",
            f"{p.get('home_win', 0):.1%}" if p else "-",
            f"{p.get('away_win', 0):.1%}" if p else "-",
            c1x,
            cx2,
        )
    console.print(t)
    console.print("[yellow]No probabilities are fabricated where history is missing.[/yellow]")


@app.command()
def acca(
    json_out: bool = typer.Option(False, "--json", help="Emit JSON instead of a Rich table."),
):
    """Build up to ten eligible selections (mixed markets)."""
    import json
    r = build()
    if json_out:
        typer.echo(json.dumps(r, default=str))
        return
    if not r["legs"]:
        console.print("[yellow]No qualifying selections.[/yellow]")
        return
    t = Table(title=f"ACCA candidates ({len(r['legs'])})")
    for c in ["Fixture", "Market", "Pick", "Probability", "Odds"]:
        t.add_column(c)
    for x in r["legs"]:
        t.add_row(
            f"{x['home_team']} vs {x['away_team']}",
            x["market"], x["selection"],
            f"{x['probability']:.1%}", f"{x['odds']:.2f}",
        )
    console.print(t)
    console.print(f"Combined odds: {r['combined_odds']:.2f}")
    console.print(f"Naive joint probability: {r['independence_probability']:.4%}")
    console.print(r["warning"])


@app.command()
def book_acca(
    day: str = typer.Option("all", "--day", "-d",
        help="Which day to book: today / tomorrow / all / integer offset."),
    json_out: bool = typer.Option(False, "--json",
        help="Emit machine-readable JSON; do not create a booking code."),
):
    """Build an Over 1.5 ACCA and generate a SportyBet booking code."""
    import json
    from .acca import _latest_odds
    from .booking import create_booking_code, BookingError
    from . import config

    day_offset, label = _parse_day(day)
    rows = analyse()

    with connect() as con:
        rows = _filter_rows_by_day(rows, day_offset, con)
        candidates = []
        for c in rows:
            p = c.get("probabilities")
            if not p:
                continue
            prob = p.get("over15")
            if prob is None or prob < config.MIN_SELECTION_PROBABILITY:
                continue
            price = _latest_odds(con, c["event_id"], "over15")
            if price is None:
                continue
            candidates.append({
                "event_id": c["event_id"],
                "home_team": c["home"],
                "away_team": c["away"],
                "competition": c["competition"],
                "market": "over15",
                "selection": "Over 1.5",
                "probability": prob,
                "odds": price,
            })

    candidates.sort(key=lambda x: x["probability"], reverse=True)
    candidates = candidates[: config.MAX_ACCA_LEGS]

    if json_out:
        code = "—"
        if candidates:
            try:
                res = create_booking_code(candidates)
                code = res['shareCode']
            except Exception:
                code = "ERROR"
                
        for c in candidates:
            if "reason" not in c:
                c["reason"] = f"High probability Over 1.5 market. Model confidence: {c['probability']:.1%}"

        typer.echo(json.dumps({
            "legs": candidates,
            "combined_odds": _product_odds(candidates),
            "booking_code": code,
            "label": label,
        }, default=str))
        return

    if not candidates:
        console.print(f"[yellow]No Over 1.5 selections for {label} with odds available.[/yellow]")
        return

    console.print(f"[cyan]Building Over 1.5 ACCA for {label} ({len(candidates)} legs)[/cyan]")
    t = Table(title="Over 1.5 legs")
    for c in ("Fixture", "Competition", "Probability", "Odds"):
        t.add_column(c)
    for x in candidates:
        t.add_row(
            f"{x['home_team']} vs {x['away_team']}",
            x["competition"],
            f"{x['probability']:.1%}",
            f"{x['odds']:.2f}",
        )
    console.print(t)

    with connect() as con:
        log_predictions(con, candidates, slip_kind=f"book_acca:{label}")

    try:
        result = create_booking_code(candidates)
    except BookingError as e:
        console.print(f"[red]Booking failed:[/red] {e}")
        raise typer.Exit(1)

    console.print(Panel(
        f"[bold green]{result['shareCode']}[/bold green]\n{result.get('shareURL') or ''}",
        title=f"SportyBet Booking Code — {label}",
    ))


@app.command()
def book_longshot(
    day: str = typer.Option("all", "--day", "-d",
        help="Which day to book: today / tomorrow / all / integer offset."),
    target: float = typer.Option(200.0, "--target", "-t",
        help="Combined odds target (default 200x)."),
    min_prob: float = typer.Option(0.55, "--min",
        help="Lower probability bound (default 0.55). Auto-widens if too few legs."),
    max_prob: float = typer.Option(0.92, "--max",
        help="Upper probability bound (default 0.92)."),
    json_out: bool = typer.Option(False, "--json",
        help="Emit machine-readable JSON; do not create a booking code."),
):
    """Build a longshot straight-win ACCA and generate a booking code."""
    import json
    from .longshot import build_longshot
    from .booking import create_booking_code, BookingError

    day_offset, label = _parse_day(day)

    r = build_longshot(
        target_odds=target,
        day_offset=day_offset,
        min_prob=min_prob,
        max_prob=max_prob,
        auto_widen=True,
    )

    if json_out:
        code = "—"
        if r["legs"]:
            try:
                res = create_booking_code(r["legs"])
                code = res['shareCode']
            except Exception:
                code = "ERROR"
                
        for leg in r["legs"]:
            if "reason" not in leg:
                leg["reason"] = f"Value pick at {leg['probability']:.1%} probability."

        typer.echo(json.dumps({
            "legs": r["legs"],
            "combined_odds": r["combined_odds"],
            "naive_probability": r["naive_probability"],
            "target_reached": r["target_reached"],
            "final_band": r["final_band"],
            "attempts": r["attempts"],
            "booking_code": code,
            "label": label,
        }, default=str))
        return

    if not r["legs"]:
        console.print(f"[yellow]No straight-win legs for {label} even at widest band.[/yellow]")
        console.print(f"[dim]Attempts: {r['attempts']}[/dim]")
        return

    final_min, final_max = r["final_band"]
    widened_note = ""
    if (final_min, final_max) != (min_prob, max_prob):
        widened_note = (
            f" [yellow](band widened from "
            f"{min_prob:.2f}-{max_prob:.2f} to "
            f"{final_min:.2f}-{final_max:.2f})[/yellow]"
        )

    console.print(
        f"[cyan]Longshot for {label}: {len(r['legs'])} legs, "
        f"combined {r['combined_odds']:.1f}x{widened_note}[/cyan]"
    )
    if not r["target_reached"]:
        console.print(
            f"[yellow]Target {target}x not reached "
            f"(max {r['combined_odds']:.1f}x).[/yellow]"
        )

    t = Table(title=f"Straight-win legs — {label} ({len(r['legs'])})")
    for c in ("Fixture", "Competition", "Pick", "Prob", "Odds"):
        t.add_column(c)
    for x in r["legs"]:
        t.add_row(
            f"{x['home_team']} vs {x['away_team']}",
            x["competition"], x["selection"],
            f"{x['probability']:.1%}", f"{x['odds']:.2f}",
        )
    console.print(t)
    console.print(f"Naive probability: {r['naive_probability']:.6%}")
    console.print(f"[dim]Band attempts: {r['attempts']}[/dim]")

    with connect() as con:
        log_predictions(con, r["legs"], slip_kind=f"book_longshot:{label}")

    try:
        result = create_booking_code(r["legs"])
    except BookingError as e:
        console.print(f"[red]Booking failed:[/red] {e}")
        raise typer.Exit(1)

    console.print(Panel(
        f"[bold green]{result['shareCode']}[/bold green]\n{result.get('shareURL') or ''}",
        title=f"SportyBet Booking Code — {label}",
    ))


@app.command()
def book_core(
    day: str = typer.Option("all", "--day", "-d",
        help="Which day to book: today / tomorrow / all / integer offset."),
    json_out: bool = typer.Option(False, "--json",
        help="Emit machine-readable JSON; do not create a booking code."),
):
    """Build a STRICT straight-win ACCA (70-92% band, no widening)."""
    import json
    from .core import build_core
    from .booking import create_booking_code, BookingError

    day_offset, label = _parse_day(day)
    r = build_core(day_offset=day_offset)

    if json_out:
        code = "—"
        if r["legs"]:
            try:
                res = create_booking_code(r["legs"])
                code = res['shareCode']
            except Exception:
                code = "ERROR"
                
        for leg in r["legs"]:
            if "reason" not in leg:
                leg["reason"] = f"Strict favourite at {leg['probability']:.1%} probability."

        typer.echo(json.dumps({
            "legs": r.get("legs", []),
            "combined_odds": r.get("combined_odds", 0.0),
            "naive_probability": r.get("naive_probability", 0.0),
            "band": r.get("band"),
            "booking_code": code,
            "label": label,
        }, default=str))
        return

    if not r["legs"]:
        console.print(
            f"[yellow]No straight-win legs for {label} in strict 70%-92% band.[/yellow]\n"
            f"[dim]This means the model has no fixtures where one side is a 70%+ favourite. "
            f"Either the fixtures are too balanced today, or those fixtures aren't modelled "
            f"(no history for their teams). This is expected — use `book-longshot` for a "
            f"wider band.[/dim]"
        )
        return

    band_min, band_max = r["band"]
    console.print(
        f"[cyan]Core ACCA for {label}: {len(r['legs'])} legs, "
        f"combined {r['combined_odds']:.2f}x "
        f"(band {band_min:.2f}-{band_max:.2f}, strict, no widening)[/cyan]"
    )

    t = Table(title=f"Core straight-win legs — {label} ({len(r['legs'])})")
    for c in ("Fixture", "Competition", "Pick", "Prob", "Odds"):
        t.add_column(c)
    for x in r["legs"]:
        t.add_row(
            f"{x['home_team']} vs {x['away_team']}",
            x["competition"], x["selection"],
            f"{x['probability']:.1%}", f"{x['odds']:.2f}",
        )
    console.print(t)
    console.print(f"Naive probability: {r['naive_probability']:.4%}")

    with connect() as con:
        log_predictions(con, r["legs"], slip_kind=f"book_core:{label}")

    try:
        result = create_booking_code(r["legs"])
    except BookingError as e:
        console.print(f"[red]Booking failed:[/red] {e}")
        raise typer.Exit(1)

    console.print(Panel(
        f"[bold green]{result['shareCode']}[/bold green]\n{result.get('shareURL') or ''}",
        title=f"SportyBet Booking Code — {label} (CORE)",
    ))


@app.command()
def book_week(
    start: int = typer.Option(1, "--from", help="Start day offset (1=tomorrow)."),
    end: int = typer.Option(6, "--to", help="End day offset (6=six days out)."),
    collect_first: bool = typer.Option(True, "--collect/--no-collect",
        help="Collect fixtures for each day before booking (default: yes)."),
    print_codes: bool = typer.Option(False, "--print-codes",
        help="Print each booking URL below the summary table."),
):
    """
    Collect and book ACCAs for every day in [start, end].
    """
    if end < start:
        console.print("[red]--to must be >= --from[/red]")
        raise typer.Exit(1)

    days = list(range(start, end + 1))
    summary = []
    printed_codes = []

    with connect() as con:
        for d in days:
            label = _day_word_for_cli(d)

            if collect_first:
                try:
                    collect(day_offset=d)
                except Exception as e:
                    summary.append((d, "collect", "—", "—", "—", str(e)[:40]))
                    continue

            # --- Over 1.5 ACCA ---
            acca_legs = _build_acca_for_day(con, d)
            if acca_legs:
                with connect() as con2:
                    log_predictions(con2, acca_legs, slip_kind=f"book_week:acca:{label}")
            legs_s, odds_s = _summarise_legs(acca_legs)
            code, err = _book_legs_safe(acca_legs)
            summary.append((d, "Over 1.5", legs_s, odds_s, code, err or ""))
            if code != "—":
                printed_codes.append((d, "Over 1.5", f"http://www.sportybet.com/ng/?shareCode={code}"))

            # --- Core ACCA ---
            core_legs = _build_core_for_day(con, d)
            if core_legs:
                with connect() as con2:
                    log_predictions(con2, core_legs, slip_kind=f"book_week:core:{label}")
            legs_s, odds_s = _summarise_legs(core_legs)
            code, err = _book_legs_safe(core_legs)
            summary.append((d, "Core", legs_s, odds_s, code, err or ""))
            if code != "—":
                printed_codes.append((d, "Core", f"http://www.sportybet.com/ng/?shareCode={code}"))

            # --- Longshot ---
            ls_legs = _build_longshot_for_day(con, d)
            if ls_legs:
                with connect() as con2:
                    log_predictions(con2, ls_legs, slip_kind=f"book_week:longshot:{label}")
            legs_s, odds_s = _summarise_legs(ls_legs)
            code, err = _book_legs_safe(ls_legs)
            summary.append((d, "Longshot", legs_s, odds_s, code, err or ""))
            if code != "—":
                printed_codes.append((d, "Longshot", f"http://www.sportybet.com/ng/?shareCode={code}"))

    t = Table(title=f"Week booking (day +{start} to day +{end})")
    for c in ("Day", "Market", "Legs", "Odds", "Booking Code", "Note"):
        t.add_column(c)
    for row in summary:
        day, market, legs, odds, code, note = row
        style = "green" if code != "—" else "dim"
        t.add_row(
            str(day), market, legs, odds,
            f"[{style}]{code}[/{style}]",
            f"[red]{note}[/red]" if note else "",
        )
    console.print(t)

    if print_codes and printed_codes:
        console.print("\n[bold]Booking URLs:[/bold]")
        for d, market, url in printed_codes:
            console.print(f"  day +{d}  {market:10} {url}")


def _day_word_for_cli(offset):
    if offset == 0:
        return "today"
    if offset == 1:
        return "tomorrow"
    return f"day{offset}"


@app.command()
def grade():
    """Grade only a verified event ID with a known kickoff and final score."""
    from datetime import datetime, timezone
    def utc(value):
        if not value:
            return None
        try:
            d = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)
        except (ValueError, TypeError, AttributeError):
            return None

    n_hit = n_miss = n_unresolved = 0
    now = datetime.now(timezone.utc)
    with connect() as con:
        rows = con.execute("""
            SELECT id, event_id, market, selection, kickoff_utc, created_at
            FROM predictions_log WHERE result IS NULL
        """).fetchall()
        for pid, event_id, market, selection, kickoff, created_at in rows:
            start, created = utc(kickoff), utc(created_at)
            if not event_id or start is None or created is None or not (created < start < now):
                n_unresolved += 1
                continue
            matches = con.execute("""
                SELECT home_goals, away_goals, kickoff_utc FROM team_matches
                WHERE event_id=?
            """, (event_id,)).fetchall()
            if len(matches) != 1:
                n_unresolved += 1
                continue
            hg, ag, result_kickoff = matches[0]
            if utc(result_kickoff) != start or not isinstance(hg, int) or not isinstance(ag, int) or min(hg, ag) < 0:
                n_unresolved += 1
                continue
            won = _selection_won(market, selection, hg, ag)
            if won is None:
                n_unresolved += 1
                continue
            con.execute("UPDATE predictions_log SET result=? WHERE id=? AND result IS NULL",
                        ("win" if won else "loss", pid))
            n_hit += int(bool(won))
            n_miss += int(not won)
    console.print(Panel(
        f"Total unresolved: {len(rows)}\n"
        f"Won:              {n_hit}\n"
        f"Lost:             {n_miss}\n"
        f"Still unresolved: {n_unresolved}",
        title="Grade summary (strict event ID)",
    ))


def _selection_won(market, selection, hg, ag):
    total = hg + ag
    if market == "over15":
        return total >= 2
    if market == "home_win":
        return hg > ag
    if market == "away_win":
        return ag > hg
    if market == "double_1x":
        return hg >= ag
    if market == "double_x2":
        return ag >= hg
    return None


def _product_odds(legs):
    p = 1.0
    for leg in legs:
        p *= leg.get("odds") or 1.0
    return p


@app.command()
def status():
    """Show database record counts."""
    with connect() as con:
        for name in ["fixtures", "odds", "team_matches", "predictions", "acca_runs", "predictions_log"]:
            try:
                n = con.execute('SELECT COUNT(*) FROM ' + name).fetchone()[0]
            except Exception:
                n = "n/a"
            console.print(f"{name:16} {n}")
        console.print("")
        console.print("[bold]team_matches by source:[/bold]")
        for src, n in con.execute(
            "SELECT source, COUNT(*) FROM team_matches GROUP BY source ORDER BY 2 DESC"
        ).fetchall():
            console.print(f"  {src or 'null':24} {n}")


@app.command()
def import_results(file: str = typer.Argument(...)):
    """Legacy CSV import: event_id,competition,home_team,away_team,home_goals,away_goals,kickoff_utc."""
    import csv
    n = 0
    with open(file, newline="", encoding="utf-8-sig") as f, connect() as con:
        for r in csv.DictReader(f):
            con.execute(
                "INSERT OR REPLACE INTO team_matches(event_id,competition,home_team,away_team,home_goals,away_goals,kickoff_utc,source) VALUES(?,?,?,?,?,?,?,'csv_import')",
                (
                    r["event_id"], r.get("competition", ""),
                    r["home_team"], r["away_team"],
                    int(r["home_goals"]), int(r["away_goals"]),
                    r["kickoff_utc"],
                ),
            )
            n += 1
    console.print(f"Imported {n} completed matches.")


# Private expansion commands: intentionally no changes to model, booking,
# existing analyse-matches, or automatic selection/Telegram entry points.
@app.command("validate-leagues")
def validate_leagues():
    """Screen the fixed candidate league/market shortlist on stored evidence."""
    try:
        from league_research import run_expansion
        run_expansion(preview=False)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        console.print("[red]League validation stopped:[/red]", str(exc))
        raise typer.Exit(1)


@app.command("analyse-expanded")
def analyse_expanded():
    """Private read-only analysis of the existing model plus provisional new leagues."""
    try:
        from league_research import run_expansion
        run_expansion(preview=True)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        console.print("[red]Expanded analysis stopped:[/red]", str(exc))
        raise typer.Exit(1)


if __name__ == "__main__":
    app()