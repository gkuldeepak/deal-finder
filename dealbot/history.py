"""Historical price analysis.

Price history is stored change-based: a new row is written only when price/stock changes, and an
unchanged observation just extends ``last_seen_at`` of the latest row. Each row therefore represents a
time interval, and all averages / medians here are *time-weighted* so that a price that held for a week
counts more than a price that held for an hour. Rows older than the raw-retention window are aggregated
into daily rows (min / max / avg) which still feed the long-window lows.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .timeutil import DAY, HOUR

WINDOWS = (7, 30, 90, 180, 365)
_MIN_WEIGHT = 15 * 60  # a single observation represents at least one scan interval


@dataclass
class HistRow:
    recorded_at: int
    last_seen_at: int
    selling: float
    effective: float
    listed: float | None
    in_stock: bool
    observations: int = 1


@dataclass
class DailyRow:
    day: int
    min_eff: float
    max_eff: float
    avg_eff: float
    avg_sell: float
    in_stock: bool
    observations: int


@dataclass
class PriceStats:
    observations: int = 0
    first_seen: int | None = None
    tracking_days: float = 0.0
    lowest: float | None = None            # lowest in-stock effective price ever recorded
    lowest_at: int | None = None
    highest: float | None = None
    average: float | None = None           # time-weighted average effective price (in stock)
    lows: dict[int, float | None] = field(default_factory=dict)
    median_selling: float | None = None    # time-weighted median selling price over reference window
    median_effective: float | None = None
    reference_span_hours: float = 0.0
    reference_points: int = 0
    listed_values: list[float] = field(default_factory=list)
    last_effective: float | None = None
    last_in_stock: bool | None = None

    def as_dict(self) -> dict:
        return {
            "observations": self.observations, "tracking_days": round(self.tracking_days, 2),
            "lowest": self.lowest, "highest": self.highest, "average": self.average,
            **{f"low_{d}d": v for d, v in self.lows.items()},
            "median_selling": self.median_selling,
        }


def _weighted_median(pairs: list[tuple[float, float]]) -> float | None:
    pairs = [(v, w) for v, w in pairs if w > 0]
    if not pairs:
        return None
    pairs.sort()
    total = sum(w for _, w in pairs)
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= total / 2:
            return v
    return pairs[-1][0]


def compute_stats(rows: list[HistRow], daily: list[DailyRow], now: int, reference_window_days: int) -> PriceStats:
    """Stats over *past* observations (call before recording the current observation)."""
    st = PriceStats()
    if not rows and not daily:
        return st
    rows = sorted(rows, key=lambda r: r.recorded_at)
    segs: list[tuple[int, int, HistRow]] = []
    for i, r in enumerate(rows):
        end = rows[i + 1].recorded_at if i + 1 < len(rows) else max(r.last_seen_at, r.recorded_at)
        segs.append((r.recorded_at, max(end, r.recorded_at + _MIN_WEIGHT), r))

    st.observations = sum(r.observations for r in rows) + sum(d.observations for d in daily)
    firsts = [r.recorded_at for r in rows] + [d.day for d in daily]
    st.first_seen = min(firsts)
    st.tracking_days = max(0.0, (now - st.first_seen) / DAY)
    st.last_effective = rows[-1].effective if rows else None
    st.last_in_stock = rows[-1].in_stock if rows else None

    # lows / highs (only in-stock prices are meaningful)
    cand: list[tuple[float, int]] = [(r.effective, r.recorded_at) for r in rows if r.in_stock]
    cand += [(d.min_eff, d.day) for d in daily if d.in_stock]
    if cand:
        st.lowest, st.lowest_at = min(cand)
        highs = [r.effective for r in rows if r.in_stock] + [d.max_eff for d in daily if d.in_stock]
        st.highest = max(highs)
    for w in WINDOWS:
        since = now - w * DAY
        vals = [r.effective for s, e, r in segs if r.in_stock and e >= since]
        vals += [d.min_eff for d in daily if d.in_stock and d.day + DAY >= since]
        st.lows[w] = min(vals) if vals else None

    wsum = wtot = 0.0
    for s, e, r in segs:
        if r.in_stock:
            wsum += r.effective * (e - s)
            wtot += e - s
    for d in daily:
        if d.in_stock:
            wsum += d.avg_eff * DAY
            wtot += DAY
    st.average = round(wsum / wtot, 2) if wtot else None

    # reference window (time-weighted medians)
    since = now - reference_window_days * DAY
    sell_pairs, eff_pairs = [], []
    span_start = None
    pts = 0
    for s, e, r in segs:
        if e < since or not r.in_stock:
            continue
        s2 = max(s, since)
        w = e - s2
        sell_pairs.append((r.selling, w))
        eff_pairs.append((r.effective, w))
        span_start = s2 if span_start is None else min(span_start, s2)
        pts += r.observations
        if r.listed:
            st.listed_values.append(r.listed)
    for d in daily:
        if d.day + DAY < since or not d.in_stock:
            continue
        sell_pairs.append((d.avg_sell, DAY))
        eff_pairs.append((d.avg_eff, DAY))
        span_start = d.day if span_start is None else min(span_start, d.day)
        pts += d.observations
    st.median_selling = _weighted_median(sell_pairs)
    st.median_effective = _weighted_median(eff_pairs)
    st.reference_points = pts
    st.reference_span_hours = (now - span_start) / HOUR if span_start is not None else 0.0
    return st
