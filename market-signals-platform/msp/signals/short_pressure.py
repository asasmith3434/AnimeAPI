"""Short-selling pressure signals from Reg SHO daily short volume.

The absolute short-volume ratio is meaningless across symbols (market-maker
flow is routinely marked short, so 40-60% is normal). The signal is a
symbol's *own* recent ratio versus its trailing baseline, expressed as a
z-score. Positive z = unusually heavy short-selling pressure; negative z =
unusually light (shorts stepping away).
"""

import statistics
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select

from ..db import ShortVolume, Signal, get_session

SIGNAL_FAMILY = "short_interest"
SIGNAL_TYPE = "short_volume_ratio_spike"

# Ratios are bounded [0,1]; tiny stds on quiet names would otherwise
# manufacture huge z-scores out of noise.
STD_FLOOR = 0.02


@dataclass
class ShortPressure:
    symbol: str
    as_of: date
    latest_ratio: float
    baseline_mean: float
    baseline_std: float
    zscore: float
    recent_avg_ratio: float  # mean over the recent window (smoother than 1 day)
    n_baseline_days: int
    raw_event_ids: list[int]


def _ratio_history(session, symbol: str) -> list[ShortVolume]:
    return session.scalars(
        select(ShortVolume)
        .where(ShortVolume.symbol == symbol, ShortVolume.total_volume > 0)
        .order_by(ShortVolume.trade_date)
    ).all()


def compute_pressure(
    symbol: str,
    recent_days: int = 5,
    baseline_days: int = 20,
    min_avg_volume: float = 50_000,
) -> ShortPressure | None:
    """Short pressure for one symbol: recent window vs. prior baseline.

    Returns None when there isn't enough history or the name trades too
    thinly for the ratio to mean anything.
    """
    with get_session() as session:
        rows = _ratio_history(session, symbol)

    if len(rows) < recent_days + max(baseline_days // 2, 5):
        return None

    recent = rows[-recent_days:]
    baseline = rows[-(recent_days + baseline_days):-recent_days]
    if len(baseline) < 5:
        return None

    if statistics.fmean(r.total_volume for r in rows) < min_avg_volume:
        return None

    baseline_ratios = [r.short_ratio for r in baseline]
    mean = statistics.fmean(baseline_ratios)
    std = max(statistics.pstdev(baseline_ratios), STD_FLOOR)
    latest = recent[-1].short_ratio
    recent_avg = statistics.fmean(r.short_ratio for r in recent)

    return ShortPressure(
        symbol=symbol,
        as_of=recent[-1].trade_date,
        latest_ratio=latest,
        baseline_mean=mean,
        baseline_std=std,
        zscore=(recent_avg - mean) / std,
        recent_avg_ratio=recent_avg,
        n_baseline_days=len(baseline),
        raw_event_ids=sorted({r.raw_event_id for r in recent}),
    )


def detect_anomalies(
    min_abs_z: float = 2.5,
    recent_days: int = 5,
    baseline_days: int = 20,
) -> list[ShortPressure]:
    """Scan all symbols and return those with abnormal short pressure."""
    with get_session() as session:
        symbols = session.scalars(select(ShortVolume.symbol).distinct()).all()

    anomalies = []
    for symbol in symbols:
        pressure = compute_pressure(symbol, recent_days, baseline_days)
        if pressure and abs(pressure.zscore) >= min_abs_z:
            anomalies.append(pressure)
    anomalies.sort(key=lambda p: abs(p.zscore), reverse=True)
    return anomalies


def store_signals(anomalies: list[ShortPressure], cik_by_ticker: dict[str, int]) -> int:
    """Store anomalies for symbols we can resolve to a company."""
    stored = 0
    with get_session() as session:
        for p in anomalies:
            cik = cik_by_ticker.get(p.symbol)
            if cik is None:
                continue
            existing = session.scalar(
                select(Signal).where(
                    Signal.signal_family == SIGNAL_FAMILY,
                    Signal.signal_type == SIGNAL_TYPE,
                    Signal.company_cik == cik,
                    Signal.event_date == p.as_of,
                )
            )
            details = {
                "symbol": p.symbol,
                "latest_ratio": round(p.latest_ratio, 4),
                "recent_avg_ratio": round(p.recent_avg_ratio, 4),
                "baseline_mean": round(p.baseline_mean, 4),
                "baseline_std": round(p.baseline_std, 4),
                "n_baseline_days": p.n_baseline_days,
            }
            if existing:
                existing.value = p.zscore
                existing.details = details
                existing.raw_event_ids = p.raw_event_ids
            else:
                session.add(
                    Signal(
                        company_cik=cik,
                        signal_family=SIGNAL_FAMILY,
                        signal_type=SIGNAL_TYPE,
                        event_date=p.as_of,
                        value=p.zscore,
                        details=details,
                        raw_event_ids=p.raw_event_ids,
                    )
                )
                stored += 1
        session.commit()
    return stored
