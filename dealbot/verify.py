"""Genuine-discount verification.

The merchant's MRP / "compare at" price is never trusted on its own. The reference price used to compute
the *verified* discount is, in order of preference:

1. the time-weighted median selling price over the reference window (what the product actually sold for),
   capped by the listed price when that listed price looks honest, and by the price at other merchants;
2. without enough own history: the median current price of the same product at other merchants;
3. optionally (off by default) the listed price, but only when it has not been recently inflated and is
   not far above the market, and with a cap on the discount it can justify.

When none applies, no Condition-A claim is made for the product (it can still become a tracked-low deal
once it has history).
"""
from __future__ import annotations

from dataclasses import dataclass
from statistics import median

from .config import VerificationCfg
from .history import PriceStats


@dataclass
class Reference:
    price: float | None
    kind: str                      # history_median | cross_merchant | listed_unverified | insufficient_data
    listed_inflated: bool = False


def reference_price(listed: float | None, stats: PriceStats, market_prices: list[float],
                    cfg: VerificationCfg) -> Reference:
    market = median(market_prices) if (cfg.use_cross_merchant_reference and market_prices) else None
    inflated = False
    if listed:
        if stats.listed_values and listed > max(stats.listed_values) * 1.10:
            inflated = True       # MRP raised during the reference window: classic fake-discount pattern
        if market and listed > market * cfg.max_listed_to_market_ratio:
            inflated = True
    has_history = (stats.median_selling is not None and stats.reference_span_hours >= cfg.min_history_hours
                   and stats.reference_points >= cfg.min_history_points)
    if has_history:
        ref = stats.median_selling
        if listed and not inflated:
            ref = min(ref, listed)
        if market:
            ref = min(ref, market)
        return Reference(round(ref, 2), "history_median", inflated)
    if market:
        ref = min(market, listed) if (listed and not inflated) else market
        return Reference(round(ref, 2), "cross_merchant", inflated)
    if cfg.trust_listed_price_without_history and listed and not inflated:
        return Reference(listed, "listed_unverified", inflated)
    return Reference(None, "insufficient_data", inflated)


def discount_pct(reference: float | None, price: float) -> float | None:
    if not reference or reference <= 0:
        return None
    return round((reference - price) / reference * 100, 2)
