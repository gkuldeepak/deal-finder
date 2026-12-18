"""Offer validation and effective-price calculation.

Rules implemented:
* expired / not-yet-started / wrong-location offers are discarded;
* minimum order value and maximum discount are enforced per offer (single-unit cart);
* offers sharing an ``exclusive_group`` are mutually exclusive (only the best one applies). By default
  every coupon shares the group "coupon" (one code per order) and every bank offer shares "bank";
* unconditional instant offers (promo, auto coupon, public coupon) give the price available to everyone;
* conditional offers (bank/card, EMI, new users, membership) give a separate *conditional* price, labelled
  with a short qualifier so notifications never mislead;
* cashback is credited later and is tracked separately, never folded into the instant price unless
  explicitly configured.
"""
from __future__ import annotations

import itertools
from typing import Iterable

from .config import OfferCfg
from .models import Offer, PriceBreakdown, ProductSnapshot
from .timeutil import parse_iso

_DEFAULT_GROUP = {"coupon": "coupon", "auto_coupon": "coupon", "bank": "bank", "cashback": "cashback", "promo": "promo"}
_ORDER = {"promo": 0, "auto_coupon": 1, "coupon": 1, "bank": 2, "cashback": 3}


def offers_from_config(cfgs: Iterable[OfferCfg]) -> list[tuple[OfferCfg, Offer]]:
    out = []
    for c in cfgs:
        if not c.enabled:
            continue
        out.append((c, Offer(
            offer_id=f"cfg:{c.id}", kind=c.kind, title=c.title, percent=c.percent, flat=c.flat,
            max_discount=c.max_discount, min_order_value=c.min_order_value, coupon_code=c.coupon_code,
            bank=c.bank, card_type=c.card_type, emi_only=c.emi_only, new_user_only=c.new_user_only,
            membership=c.membership, locations=tuple(c.locations) if c.locations else None,
            starts_at=parse_iso(c.starts_at), expires_at=parse_iso(c.expires_at),
            exclusive_group=c.exclusive_group, verified=True)))
    return out


def config_offers_for(snapshot: ProductSnapshot, category: str,
                      configured: list[tuple[OfferCfg, Offer]]) -> list[Offer]:
    res = []
    for c, o in configured:
        if c.merchant not in (snapshot.merchant_key, snapshot.merchant_key.split(":")[0], snapshot.merchant_name, "*"):
            continue
        if c.match_brand and (snapshot.brand or "").lower() not in {b.lower() for b in c.match_brand}:
            continue
        if c.match_category and category not in c.match_category:
            continue
        if c.match_name_contains and not any(s.lower() in snapshot.name.lower() for s in c.match_name_contains):
            continue
        res.append(o)
    return res


def valid_offers(offers: Iterable[Offer], now: int, location_id: str | None) -> list[Offer]:
    out = []
    seen = set()
    for o in offers:
        if o.offer_id in seen or not o.verified:
            continue
        if o.expires_at is not None and o.expires_at <= now:
            continue
        if o.starts_at is not None and o.starts_at > now:
            continue
        if o.locations and (location_id is None or location_id not in o.locations):
            continue
        if not o.percent and not o.flat:
            continue
        seen.add(o.offer_id)
        out.append(o)
    return out


def _best_combo(price: float, offers: list[Offer]) -> tuple[float, list[Offer]]:
    """Choose at most one offer per exclusivity group maximising the total discount (offers applied in a
    deterministic order: promo -> coupon -> bank, each on the running price)."""
    groups: dict[str, list[Offer]] = {}
    for o in offers:
        groups.setdefault(o.exclusive_group or _DEFAULT_GROUP.get(o.kind, o.kind), []).append(o)
    choices = [[None] + g for g in groups.values()]
    best_price, best_set = price, []
    # bounded: offers per product are few; cap combinations defensively
    for combo in itertools.islice(itertools.product(*choices), 5000):
        chosen = sorted([o for o in combo if o is not None], key=lambda o: _ORDER.get(o.kind, 9))
        running = price
        for o in chosen:
            running -= o.discount_on(running)
        if running < best_price - 0.005:
            best_price, best_set = running, chosen
    return round(best_price, 2), best_set


def compute_price(snapshot: ProductSnapshot, offers: list[Offer], now: int,
                  count_cashback: bool = False) -> PriceBreakdown:
    price = snapshot.selling_price
    usable = valid_offers(offers, now, snapshot.location_id)
    instant_uncond = [o for o in usable if not o.is_cashback and not o.is_conditional]
    instant_cond = [o for o in usable if not o.is_cashback and o.is_conditional]
    cashbacks = [o for o in usable if o.is_cashback]

    eff, applied = _best_combo(price, instant_uncond)
    pb = PriceBreakdown(selling_price=price, effective_price=eff, applied=[o.offer_id for o in applied])
    running = price
    for o in applied:
        d = o.discount_on(running)
        running -= d
        if o.kind in ("coupon", "auto_coupon"):
            pb.coupon_discount += d
        else:
            pb.promo_discount += d

    if instant_cond:
        cond_price, cond_set = _best_combo(price, instant_uncond + instant_cond)
        cond_only = [o for o in cond_set if o.is_conditional]
        if cond_only and cond_price < eff - 0.005:
            pb.conditional_price = cond_price
            pb.conditional_applied = [o.offer_id for o in cond_set]
            pb.bank_discount = round(eff - cond_price, 2)
            quals = [o.qualifier() for o in cond_only if o.qualifier()]
            pb.conditional_qualifier = "; ".join(dict.fromkeys(quals))

    if cashbacks:
        best_cb = max(cashbacks, key=lambda o: o.discount_on(eff))
        pb.cashback = best_cb.discount_on(eff)
        if count_cashback and pb.cashback and not best_cb.is_conditional:
            pb.effective_price = round(eff - pb.cashback, 2)
    pb.coupon_discount = round(pb.coupon_discount, 2)
    pb.promo_discount = round(pb.promo_discount, 2)
    return pb
