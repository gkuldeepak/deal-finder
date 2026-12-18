"""Duplicate-notification prevention.

* Identity: products are keyed by canonical id (GTIN > ASIN > brand+model+variant > normalised name+variant
  attributes), never by URL, so tracking parameters and overlapping discovery sources cannot create
  duplicates. Different pack sizes / storage variants have different keys.
* Within a run: candidates sharing a canonical key in the same Telegram group (and location for
  quick-commerce) are collapsed to the best verified effective price.
* Across runs: a product is skipped while a *successfully delivered* notification for the same canonical key
  (same group) or the same merchant product exists within the cooldown window - regardless of further price
  drops, new coupons or stock changes.
"""
from __future__ import annotations

from .config import GROUP_QUICK
from .db import Database
from .models import Deal


def canonical_key(canonical_id: str, group: str, location_id: str | None) -> str:
    return f"{canonical_id}@{location_id}" if (group == GROUP_QUICK and location_id) else canonical_id


def collapse_best(deals: list[Deal]) -> tuple[list[Deal], int]:
    best: dict[tuple[str, str], Deal] = {}
    for d in deals:
        k = (d.snapshot.group, d.canonical_key)
        cur = best.get(k)
        if cur is None or _better(d, cur):
            best[k] = d
    return list(best.values()), len(deals) - len(best)


def _better(a: Deal, b: Deal) -> bool:
    # unconditional prices beat conditional ones unless the conditional one is clearly (>=3%) cheaper
    pa = a.price * (1.03 if a.conditional else 1.0)
    pb = b.price * (1.03 if b.conditional else 1.0)
    if abs(pa - pb) > 0.005:
        return pa < pb
    return a.score > b.score


def in_cooldown(db: Database, deal: Deal, now: int, cooldown_minutes: int) -> bool:
    since = now - cooldown_minutes * 60
    return db.last_delivered(deal.snapshot.group, deal.canonical_key, deal.snapshot.product_key, since) is not None
