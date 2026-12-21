"""Vijay Sales - electronics & appliances.

Discovery: the public product sitemap (``/products-sitemap.xml``, ~5k products) feeds a URL watchlist, and
configured deal / landing pages are scanned for product links which get higher priority. Product data comes
from the schema.org JSON-LD published on each product page. robots.txt allows all of these paths.
Pages are large, so only ``pages_per_run`` product pages are fetched per execution (incremental discovery).
"""
from __future__ import annotations

import asyncio
import re
import sqlite3

from ..http import MerchantUnavailable
from ..models import ProductSnapshot
from ..normalize import strict_url
from ..timeutil import DAY, HOUR
from .base import Emit, MerchantAdapter, register
from . import jsonld

BASE = "https://www.vijaysales.com"
_LINK = re.compile(r'href="((?:https://www\.vijaysales\.com)?/p/[^"#?]+)"')
_PID = re.compile(r"/p/(?:P?\d+/)?(\d+)/")


@register
class VijaySalesAdapter(MerchantAdapter):
    key = "vijaysales"
    display_name = "Vijay Sales"
    refresh_via_discovery = True

    def __init__(self, ctx, mcfg):
        super().__init__(ctx, mcfg)
        self.sitemaps = mcfg.get("sitemaps", [f"{BASE}/products-sitemap.xml"])
        self.listing_pages = mcfg.get("listing_pages", [f"{BASE}/"])
        self.pages_per_run = int(mcfg.get("pages_per_run", 40))
        self.sitemap_hours = float(mcfg.get("sitemap_refresh_hours", 24))
        self.listing_minutes = float(mcfg.get("listing_refresh_minutes", 120))
        self.base_recheck_hours = float(mcfg.get("product_recheck_hours", 24))

    async def discover(self, emit: Emit) -> None:
        db, now = self.ctx.db, self.ctx.now
        for sm in self.sitemaps:
            skey = f"vijaysales:sitemap:{sm}"
            if self.source_due(skey):
                r = await self.ctx.http.get(sm, self.key)
                if r is not None:
                    urls = [u for u in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", r.text) if "/p/" in u]
                    db.queue_urls(self.key, urls, 0, now)
                    self.log.info("sitemap: %d product URLs", len(urls))
                self.source_done(skey, True, self.sitemap_hours * 60)
        for page in self.listing_pages:
            skey = f"vijaysales:listing:{page}"
            if self.source_due(skey) and not self.ctx.deadline.expired(reserve=120):
                r = await self.ctx.http.get(page, self.key)
                if r is not None:
                    links = {BASE + l if l.startswith("/") else l for l in _LINK.findall(r.text)}
                    db.queue_urls(self.key, links, 5, now)
                self.source_done(skey, True, self.listing_minutes)

        sem = asyncio.Semaphore(int(self.mcfg.get("concurrency", 3)))  # the rate limiter still caps requests/s

        stop = asyncio.Event()

        async def one(url: str) -> None:
            async with sem:
                if stop.is_set() or self.ctx.deadline.expired(reserve=90):
                    return
                try:
                    snap, ok = await self._fetch(url)
                except MerchantUnavailable as e:   # rate limited / blocked: stop for this run
                    if not stop.is_set():
                        self.log.warning("%s", e)
                    stop.set()
                    return
                except Exception as e:  # malformed page: skip, retry later
                    self.log.debug("page failed %s: %s", url, e)
                    snap, ok = None, False
            if snap is None:
                db.url_fetched(url, now, now + (7 * DAY if ok else 2 * DAY), ok)
                return
            interval = emit(snap)
            nxt = min(interval, int(self.base_recheck_hours * HOUR)) if interval else int(self.base_recheck_hours * HOUR)
            db.url_fetched(url, now, now + max(nxt, 15 * 60), True)

        await asyncio.gather(*(one(u) for u in db.due_urls(self.key, now, self.pages_per_run)))

    async def _fetch(self, url: str) -> tuple[ProductSnapshot | None, bool]:
        r = await self.ctx.http.get(url, self.key)
        if r is None:
            return None, True
        lds = [x for x in jsonld.products(r.text) if x.price]
        if not lds:
            return None, False
        ld = lds[0]
        m = _PID.search(url) or _PID.search(ld.url or "")
        pid = ld.sku or (m.group(1) if m else url)
        clean = strict_url(ld.url if ld.url and "/p/" in ld.url else url, ())
        return ProductSnapshot(
            merchant_key=self.key, merchant_name="Vijay Sales", group=self.group, merchant_product_id=str(pid),
            name=ld.name, url=clean, selling_price=ld.price, listed_price=ld.listed,
            in_stock=ld.in_stock is True, brand=ld.brand, category_raw=ld.category, gtin=ld.gtin,
            model=ld.mpn, sku=ld.sku, refresh_ref=clean), True

    def lead_hosts(self) -> set[str]:
        return {"vijaysales.com"}

    async def lead(self, url: str) -> list[ProductSnapshot]:
        if "/p/" not in url:
            return []
        snap, _ = await self._fetch(strict_url(url, ()))
        return [snap] if snap else []

    async def refresh(self, row: sqlite3.Row) -> ProductSnapshot | None:
        snap, _ = await self._fetch(row["refresh_ref"] or row["url"])
        return snap
