"""Deal qualification (Condition A: verified discount >= threshold; Condition B: new tracked low; optional
lower tier: verified discount >= deals.lower_tier_min_discount_percent)."""
from __future__ import annotations

from .config import DealsCfg
from .history import PriceStats
from .models import DEAL_DISCOUNT, DEAL_DISCOUNT_LOWER, DEAL_TRACKED_LOW, Deal, PriceBreakdown, ProductSnapshot
from .verify import Reference, discount_pct

REJECT_OOS = "out_of_stock"      # would qualify, but not in stock
REJECT_INVALID = "invalid"
REJECT_NONE = "not_a_deal"


def qualify(snap: ProductSnapshot, pb: PriceBreakdown, stats: PriceStats, ref: Reference, cfg: DealsCfg, *,
            product_id: int, canonical_key: str, category: str) -> tuple[Deal | None, str]:
    if pb.effective_price <= 0:
        return None, REJECT_INVALID
    if pb.effective_price < cfg.min_effective_price:
        return None, REJECT_NONE     # too cheap to be worth a notification
    if snap.listed_price and snap.selling_price > snap.listed_price * 1.5:
        return None, REJECT_INVALID  # inconsistent merchant data
    deal = _evaluate(snap, pb, stats, ref, cfg, product_id, canonical_key, category)
    if deal is None:
        return None, REJECT_NONE
    if not snap.in_stock:
        return None, REJECT_OOS
    return deal, "ok"


def _evaluate(snap, pb, stats, ref, cfg, product_id, canonical_key, category) -> Deal | None:
    whole_price_conditional = snap.extra.get("price_qualifier")
    base = dict(snapshot=snap, product_id=product_id, canonical_key=canonical_key, category=category,
                advertised_discount=snap.advertised_discount, reference_price=ref.price, reference_kind=ref.kind,
                previous_low=stats.lowest, tracking_days=stats.tracking_days)

    # ---- Condition A (and the optional lower tier, used only if neither A nor B qualifies) ----
    lower: Deal | None = None
    lower_min = cfg.lower_tier_min_discount_percent or 0
    if ref.price:
        options = [] if whole_price_conditional else [(pb.effective_price, False, "")]
        if cfg.include_conditional_offers and pb.conditional_price is not None:
            options.append((pb.conditional_price, True, pb.conditional_qualifier or "conditional offer"))
        for price, cond, qual in options:
            vd = discount_pct(ref.price, price)
            if vd is None:
                continue
            if ref.kind == "listed_unverified" and vd > cfg.verification.max_unverified_discount_percent:
                continue  # implausible without corroboration
            if vd >= cfg.min_discount_percent:
                d = Deal(deal_type=DEAL_DISCOUNT, price=price, conditional=cond, qualifier=qual,
                         verified_discount=vd, **base)
                d.score = vd + (0 if cond else 5)
                return d
            if lower is None and lower_min and vd >= lower_min:
                lower = Deal(deal_type=DEAL_DISCOUNT_LOWER, price=price, conditional=cond, qualifier=qual,
                             verified_discount=vd, **base)
                lower.score = vd - 20 + (0 if cond else 5)   # always ranks below the main tiers

    # ---- Condition B (prices available to everyone only) -------------------------------
    h = cfg.historical_low
    if h.enabled and not whole_price_conditional and stats.lowest is not None \
            and stats.tracking_days >= h.min_tracking_days and stats.observations >= h.min_observations:
        threshold = stats.lowest * (1 - h.min_drop_percent / 100.0)
        if pb.effective_price <= threshold:
            vd = discount_pct(ref.price, pb.effective_price)
            drop = discount_pct(stats.lowest, pb.effective_price) or 0
            d = Deal(deal_type=DEAL_TRACKED_LOW, price=pb.effective_price, conditional=False, qualifier="",
                     verified_discount=vd, **base)
            d.score = 20 + drop + (vd or 0) / 2
            return d
    return lower
