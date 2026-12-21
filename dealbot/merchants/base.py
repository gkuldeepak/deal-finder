"""Merchant adapter contract and registry.

Adding a merchant = one new module with a ``@register``-decorated ``MerchantAdapter`` subclass plus a config
block under ``merchants:``. The core pipeline never needs to change.
"""
from __future__ import annotations

import abc
import logging
import os
import sqlite3
from dataclasses import dataclass
from typing import Callable, ClassVar

from ..config import GROUP_ONLINE, Config
from ..db import Database
from ..http import HttpClient
from ..models import ProductSnapshot
from ..timeutil import Deadline

log = logging.getLogger(__name__)

# emit(snapshot) -> suggested seconds until this product should be checked again
Emit = Callable[[ProductSnapshot], int]


@dataclass
class AdapterContext:
    cfg: Config
    http: HttpClient
    db: Database
    deadline: Deadline
    now: int


class MerchantAdapter(abc.ABC):
    key: ClassVar[str] = ""
    display_name: ClassVar[str] = ""
    default_group: ClassVar[str] = GROUP_ONLINE
    # True when discover() already re-reads every known product (full feeds), so no separate refresh loop.
    refresh_via_discovery: ClassVar[bool] = True
    required_env: ClassVar[tuple[str, ...]] = ()

    def __init__(self, ctx: AdapterContext, mcfg: dict):
        self.ctx = ctx
        self.mcfg = mcfg
        self.group: str = mcfg.get("group", self.default_group)
        self.log = logging.getLogger(f"dealbot.merchant.{self.key}")

    # ---- capability / configuration checks ----------------------------------------------
    @classmethod
    def config_problems(cls, mcfg: dict) -> list[str]:
        missing = [e for e in mcfg.get("credential_env", {}).values() if not os.environ.get(e)] if \
            isinstance(mcfg.get("credential_env"), dict) else []
        missing += [e for e in cls.required_env if not os.environ.get(e)]
        return [f"missing environment variable / GitHub Secret: {m}" for m in dict.fromkeys(missing)]

    def merchant_keys(self) -> list[str]:
        """Circuit-breaker / rate-limit keys used by this adapter (one per store for multi-store adapters)."""
        return [self.key]

    def configure_rate_limits(self) -> None:
        rate = float(self.mcfg.get("rate_limit_per_second", self.ctx.cfg.scan.default_rate_limit_per_second))
        for k in self.merchant_keys():
            self.ctx.http.set_rate(k, rate)

    # ---- work ---------------------------------------------------------------------------
    @abc.abstractmethod
    async def discover(self, emit: Emit) -> None:
        """Find products/deals from permitted sources and emit one snapshot per product variant/location."""

    @abc.abstractmethod
    async def refresh(self, row: sqlite3.Row) -> ProductSnapshot | None:
        """Re-fetch one known product for revalidation. None = product no longer available."""

    async def refresh_many(self, rows: list[sqlite3.Row], emit: Emit) -> None:
        for row in rows:
            if self.ctx.deadline.expired(reserve=60):
                return
            snap = await self.refresh(row)
            if snap is not None:
                emit(snap)

    # ---- deal-channel leads ---------------------------------------------------------------------
    def lead_hosts(self) -> set[str]:
        """Hostnames (without "www.") whose product URLs this adapter can verify through its own source."""
        return set()

    async def lead(self, url: str) -> list[ProductSnapshot]:
        """Fetch the product behind a lead URL from this adapter's own permitted source. [] = not a product URL."""
        return []

    def known_row(self, merchant_key: str, merchant_product_id: str) -> sqlite3.Row | None:
        return self.ctx.db.conn.execute(
            "SELECT * FROM products WHERE merchant_key=? AND merchant_product_id=? ORDER BY id LIMIT 1",
            (merchant_key, merchant_product_id)).fetchone()

    # ---- adaptive source scheduling -----------------------------------------------------------
    def source_due(self, skey: str) -> bool:
        st = self.ctx.db.source_get(skey)
        return (st.get("next_scan") or 0) <= self.ctx.now

    def source_done(self, skey: str, changed: bool, base_minutes: float) -> None:
        db, now = self.ctx.db, self.ctx.now
        st = db.source_get(skey)
        base = max(60, int(base_minutes * 60))
        streak = 0 if changed else int(st.get("unchanged_streak") or 0) + 1
        interval = base if changed else min(int(base * (1.5 ** streak)), self.ctx.cfg.scan.source_max_interval_minutes * 60)
        st.update(last_scan=now, next_scan=now + interval - 120, interval_s=interval, unchanged_streak=streak)
        db.source_put(st)


REGISTRY: dict[str, type[MerchantAdapter]] = {}


def register(cls: type[MerchantAdapter]) -> type[MerchantAdapter]:
    if not cls.key:
        raise ValueError("adapter needs a key")
    REGISTRY[cls.key] = cls
    return cls
