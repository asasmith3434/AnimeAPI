from datetime import date, timedelta

import pytest

from msp import db
from msp.db import RawEvent, ShortVolume, get_session
from msp.ingest.regsho import parse_file
from msp.signals.short_pressure import compute_pressure

SAMPLE_FILE = """Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market
20260821|A|509558.83|0|997736.86|B,Q,N
20260821|AA|902607.35|537|1955260.54|B,Q,N
badline
20260821|ZZZ|0|0|0|Q
"""


def test_parse_file():
    rows = parse_file(SAMPLE_FILE)
    assert len(rows) == 3
    assert rows[0].symbol == "A"
    assert rows[0].trade_date == date(2026, 8, 21)
    assert rows[0].short_volume == pytest.approx(509558.83)
    assert rows[0].total_volume == pytest.approx(997736.86)
    assert rows[1].short_exempt_volume == 537


@pytest.fixture(autouse=True)
def clean_db():
    db.init_db()
    with get_session() as session:
        session.query(ShortVolume).delete()
        session.query(RawEvent).delete()
        session.commit()
    yield


def seed_history(symbol, baseline_ratio, recent_ratio, n_days=30, recent_days=5,
                 volume=1_000_000):
    """Seed n_days of trading history; the last recent_days use recent_ratio."""
    start = date(2026, 7, 1)
    with get_session() as session:
        raw = RawEvent(source_id="test", source_native_id=f"sv-{symbol}", payload={})
        session.add(raw)
        session.flush()
        day, added = start, 0
        while added < n_days:
            if day.weekday() < 5:
                ratio = recent_ratio if added >= n_days - recent_days else baseline_ratio
                session.add(ShortVolume(
                    raw_event_id=raw.id, symbol=symbol, trade_date=day,
                    short_volume=volume * ratio, short_exempt_volume=0,
                    total_volume=volume, markets="Q",
                ))
                added += 1
            day += timedelta(days=1)
        session.commit()


def test_spike_detected():
    seed_history("SPKE", baseline_ratio=0.45, recent_ratio=0.70)
    p = compute_pressure("SPKE")
    assert p is not None
    assert p.recent_avg_ratio == pytest.approx(0.70)
    assert p.baseline_mean == pytest.approx(0.45)
    # std floors at 0.02, so z = (0.70-0.45)/0.02 = 12.5
    assert p.zscore == pytest.approx(12.5)


def test_stable_ratio_is_not_a_signal():
    seed_history("FLAT", baseline_ratio=0.55, recent_ratio=0.55)
    p = compute_pressure("FLAT")
    assert p is not None
    assert abs(p.zscore) < 0.5


def test_thin_names_and_short_history_return_none():
    seed_history("THIN", baseline_ratio=0.5, recent_ratio=0.9, volume=1_000)
    assert compute_pressure("THIN") is None

    seed_history("NEWB", baseline_ratio=0.5, recent_ratio=0.9, n_days=6)
    assert compute_pressure("NEWB") is None
