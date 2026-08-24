"""FINRA Reg SHO daily short sale volume connector.

Free, no-auth, pipe-delimited daily files covering ~12,000 NMS symbols:
https://cdn.finra.org/equity/regsho/daily/CNMSshvol{YYYYMMDD}.txt

Format: Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market

Note: daily short volume is a noisy proxy for bearish positioning (much
market-making flow is marked short), so downstream signals are always
baseline-relative per symbol, never absolute.
"""

from dataclasses import dataclass
from datetime import date, datetime

import requests
from sqlalchemy import insert, select

from ..db import RawEvent, ShortVolume, get_session

SOURCE_ID = "finra_regsho_cnms"
FILE_URL = "https://cdn.finra.org/equity/regsho/daily/CNMSshvol{day:%Y%m%d}.txt"


@dataclass
class ShortVolumeRow:
    trade_date: date
    symbol: str
    short_volume: float
    short_exempt_volume: float
    total_volume: float
    markets: str


def parse_file(text: str) -> list[ShortVolumeRow]:
    rows = []
    for line in text.splitlines():
        parts = line.strip().split("|")
        if len(parts) < 6 or parts[0] == "Date":
            continue
        try:
            rows.append(
                ShortVolumeRow(
                    trade_date=datetime.strptime(parts[0], "%Y%m%d").date(),
                    symbol=parts[1],
                    short_volume=float(parts[2]),
                    short_exempt_volume=float(parts[3]),
                    total_volume=float(parts[4]),
                    markets=parts[5],
                )
            )
        except ValueError:
            continue
    return rows


def fetch_day(day: date, session_http: requests.Session | None = None) -> list[ShortVolumeRow]:
    """Rows for one trading day; empty on weekends/holidays (403/404)."""
    http = session_http or requests.Session()
    response = http.get(FILE_URL.format(day=day), timeout=60)
    if response.status_code in (403, 404):
        return []
    response.raise_for_status()
    return parse_file(response.text)


def ingest_day(day: date, session_http: requests.Session | None = None) -> dict:
    """Idempotent ingest of one day's file. One raw event per file (the
    payload stores file metadata; per-row provenance links to it)."""
    native_id = f"CNMSshvol{day:%Y%m%d}"
    stats = {"rows": 0, "skipped_existing": False}

    with get_session() as session:
        exists = session.scalar(
            select(RawEvent.id).where(
                RawEvent.source_id == SOURCE_ID, RawEvent.source_native_id == native_id
            )
        )
        if exists:
            stats["skipped_existing"] = True
            return stats

        rows = fetch_day(day, session_http)
        if not rows:
            return stats

        raw = RawEvent(
            source_id=SOURCE_ID,
            source_native_id=native_id,
            event_time=datetime.combine(day, datetime.min.time()),
            document_url=FILE_URL.format(day=day),
            payload={"row_count": len(rows)},
        )
        session.add(raw)
        session.flush()

        session.execute(
            insert(ShortVolume),
            [
                {
                    "raw_event_id": raw.id,
                    "symbol": r.symbol,
                    "trade_date": r.trade_date,
                    "short_volume": r.short_volume,
                    "short_exempt_volume": r.short_exempt_volume,
                    "total_volume": r.total_volume,
                    "markets": r.markets,
                }
                for r in rows
            ],
        )
        session.commit()
        stats["rows"] = len(rows)

    return stats
