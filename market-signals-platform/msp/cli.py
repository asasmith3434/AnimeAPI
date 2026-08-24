"""Command-line interface.

Usage (from market-signals-platform/):
    python -m msp.cli init-db
    python -m msp.cli load-companies
    python -m msp.cli ingest-form4 --days-back 5 [--limit 200]
    python -m msp.cli detect-clusters --window 14
    python -m msp.cli report
"""

from datetime import date, timedelta

import click

from . import db, entities
from .ingest import form4, regsho
from .signals import insider_cluster, short_pressure


@click.group()
def cli():
    """Market Signals Platform CLI."""


@cli.command("init-db")
def init_db_cmd():
    db.init_db()
    click.echo("Database initialized.")


@cli.command("load-companies")
def load_companies_cmd():
    db.init_db()
    added = entities.load_companies()
    click.echo(f"Companies loaded ({added} new).")


@cli.command("ingest-form4")
@click.option("--date", "date_str", default=None, help="Single day, YYYY-MM-DD.")
@click.option("--days-back", default=1, show_default=True,
              help="Ingest the last N calendar days ending today (skips weekends/holidays).")
@click.option("--limit", default=None, type=int, help="Max filings per day (for testing).")
def ingest_form4_cmd(date_str, days_back, limit):
    db.init_db()
    if date_str:
        days = [date.fromisoformat(date_str)]
    else:
        today = date.today()
        days = [today - timedelta(days=i) for i in range(days_back)]

    failures = 0
    for day in sorted(days):
        try:
            stats = form4.ingest_day(day, limit=limit)
        except Exception as exc:  # one bad day shouldn't kill a backfill
            failures += 1
            click.echo(f"{day}: FAILED ({exc})", err=True)
            continue
        click.echo(f"{day}: {stats}")
    if failures:
        raise SystemExit(1)


@cli.command("detect-clusters")
@click.option("--window", default=14, show_default=True, help="Lookback window in days.")
@click.option("--min-buyers", default=2, show_default=True)
@click.option("--min-value", default=50_000.0, show_default=True,
              help="Minimum combined purchase value in USD.")
def detect_clusters_cmd(window, min_buyers, min_value):
    clusters = insider_cluster.find_cluster_buys(
        as_of=date.today(), window_days=window,
        min_buyers=min_buyers, min_total_value=min_value,
    )
    new = insider_cluster.store_signals(clusters)
    click.echo(f"Found {len(clusters)} cluster buys ({new} new signals stored).")


@cli.command("ingest-regsho")
@click.option("--days-back", default=45, show_default=True,
              help="Ingest FINRA daily short volume for the last N calendar days.")
def ingest_regsho_cmd(days_back):
    db.init_db()
    import requests

    http = requests.Session()
    today = date.today()
    total_rows = 0
    for i in range(days_back - 1, -1, -1):
        day = today - timedelta(days=i)
        if day.weekday() >= 5:
            continue
        stats = regsho.ingest_day(day, session_http=http)
        total_rows += stats["rows"]
        if stats["rows"] or stats["skipped_existing"]:
            state = "cached" if stats["skipped_existing"] else f"{stats['rows']} rows"
            click.echo(f"{day}: {state}")
    click.echo(f"Done ({total_rows} new rows).")


@cli.command("short-report")
@click.argument("symbols", nargs=-1, required=True)
def short_report_cmd(symbols):
    """Short-pressure readout for one or more tickers."""
    for symbol in symbols:
        p = short_pressure.compute_pressure(symbol.upper())
        if p is None:
            click.echo(f"{symbol.upper()}: insufficient data (thin trading or short history)")
            continue
        direction = "HEAVY" if p.zscore >= 2 else "LIGHT" if p.zscore <= -2 else "normal"
        click.echo(
            f"\n{p.symbol}  (as of {p.as_of})\n"
            f"  latest short-volume ratio:   {p.latest_ratio:.1%}\n"
            f"  5-day avg ratio:             {p.recent_avg_ratio:.1%}\n"
            f"  baseline ({p.n_baseline_days}d mean +/- std): {p.baseline_mean:.1%} +/- {p.baseline_std:.1%}\n"
            f"  z-score:                     {p.zscore:+.2f}  [{direction}]"
        )


@cli.command("detect-short-pressure")
@click.option("--min-z", default=2.5, show_default=True)
def detect_short_pressure_cmd(min_z):
    """Scan all symbols for abnormal short pressure and store signals."""
    anomalies = short_pressure.detect_anomalies(min_abs_z=min_z)
    from sqlalchemy import select

    with db.get_session() as session:
        cik_by_ticker = {
            ticker: cik
            for cik, ticker in session.execute(
                select(db.Company.cik, db.Company.ticker).where(db.Company.ticker.is_not(None))
            )
        }
    stored = short_pressure.store_signals(anomalies, cik_by_ticker)
    click.echo(f"{len(anomalies)} anomalies (|z| >= {min_z}), {stored} new signals stored.")
    for p in anomalies[:15]:
        click.echo(f"  {p.symbol:<6} z={p.zscore:+.2f}  recent {p.recent_avg_ratio:.1%} vs baseline {p.baseline_mean:.1%}")


@cli.command("report")
@click.option("--window", default=14, show_default=True)
@click.option("--min-buyers", default=2, show_default=True)
@click.option("--min-value", default=50_000.0, show_default=True)
def report_cmd(window, min_buyers, min_value):
    """Print current insider cluster buys, strongest first."""
    clusters = insider_cluster.find_cluster_buys(
        as_of=date.today(), window_days=window,
        min_buyers=min_buyers, min_total_value=min_value,
    )
    if not clusters:
        click.echo("No insider cluster buys in the window.")
        return

    click.echo(f"\nInsider cluster buys (last {window} days)\n" + "=" * 60)
    for c in clusters:
        ticker = c.issuer_ticker or "?"
        click.echo(
            f"\n{c.issuer_name} ({ticker})\n"
            f"  {c.n_buyers} distinct buyers, "
            f"{c.total_shares:,.0f} shares, ~${c.total_value:,.0f}\n"
            f"  window: {c.first_buy} -> {c.last_buy}\n"
            f"  buyers: {', '.join(c.buyer_names)}"
        )
    click.echo()


if __name__ == "__main__":
    cli()
