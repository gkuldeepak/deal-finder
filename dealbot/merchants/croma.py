"""Croma (Tata Digital) - consumer electronics.

Discovery: Croma's public, unauthenticated catalogue listing service (``api.croma.com/searchservices``) that
its own category pages use. It returns product code, name, selling price, MRP and per-PIN-code price/stock.
api.croma.com publishes no robots.txt restrictions. Revalidation: the public product page's schema.org data.
Requests are rate limited conservatively; if Croma ever blocks the bot the circuit breaker disables it.
"""
from __future__ import annotations

import re
import sqlite3
from urllib.parse import urlsplit

from ..models import ProductSnapshot
from ..normalize import strict_url, to_price
from .base import Emit, MerchantAdapter, register
from . import jsonld

LIST_URL = ("https://api.croma.com/searchservices/v1/category/{cat}?currentPage={page}&query={sort}"
            "&fields=FULL&channel=WEB&channelCode={pincode}")


@register
class CromaAdapter(MerchantAdapter):
    key = "croma"
    display_name = "Croma"
    refresh_via_discovery = True

    def __init__(self, ctx, mcfg):
        super().__init__(ctx, mcfg)
        self.categories = [str(c) for c in mcfg.get("categories", ["1", "3", "5", "7", "8", "392"])]
        self.sorts = mcfg.get("sorts", [":relevance"])
        self.pincode = str(mcfg.get("pincode", "400049"))
        self.fixed_pages = int(mcfg.get("fixed_pages_per_category", 2))
        self.rotating_pages = int(mcfg.get("rotating_pages_per_category", 2))
        self.scan_minutes = float(mcfg.get("scan_interval_minutes", 30))

    async def discover(self, emit: Emit) -> None:
        if not self.source_due(self.key):
            return
        changed_any = False
        for cat in self.categories:
            for sort in self.sorts:
                if self.ctx.deadline.expired(reserve=90):
                    return
                skey = f"croma:cat:{cat}:{sort}"
                st = self.ctx.db.source_get(skey)
                cursor = int(st.get("cursor") or self.fixed_pages)
                pages = list(range(self.fixed_pages))
                total_pages = None
                for page in pages + [cursor + i for i in range(self.rotating_pages)]:
                    if total_pages is not None and page >= total_pages:
                        continue
                    r = await self.ctx.http.get(LIST_URL.format(cat=cat, page=page, sort=sort, pincode=self.pincode),
                                                self.key)
                    if r is None:
                        break
                    data = r.json()
                    total_pages = int((data.get("pagination") or {}).get("totalPages") or 0)
                    crumbs = data.get("categoryBreadcrumb") or []
                    cat_name = " > ".join(c.get("name", "") for c in crumbs if isinstance(c, dict))
                    for p in data.get("products") or []:
                        snap = self._snapshot(p, cat_name)
                        if snap:
                            emit(snap)
                            changed_any = True
                nxt = cursor + self.rotating_pages
                st = self.ctx.db.source_get(skey)
                st["cursor"] = str(nxt if total_pages and nxt < total_pages else self.fixed_pages)
                st["last_scan"] = self.ctx.now
                self.ctx.db.source_put(st)
        self.source_done(self.key, changed_any, self.scan_minutes)

    def _snapshot(self, p: dict, cat_name: str) -> ProductSnapshot | None:
        price = to_price((p.get("pincodePrice") or {}).get("value")) or to_price((p.get("price") or {}).get("value"))
        if price is None or not p.get("code") or not p.get("url"):
            return None
        listed = to_price((p.get("mrp") or {}).get("value"))
        name = (p.get("name") or "").strip()
        if name.lower().startswith("refurbished") or p.get("demoFlag"):
            return None   # refurbished / demo units are different products; skip to avoid misleading deals
        return ProductSnapshot(
            merchant_key=self.key, merchant_name="Croma", group=self.group, merchant_product_id=str(p["code"]),
            name=name, url=strict_url("https://www.croma.com" + p["url"], ()), selling_price=price,
            listed_price=listed if listed and listed > price else None, in_stock=bool(p.get("stockFlag")),
            brand=p.get("manufacturer"), category_raw=cat_name, sku=str(p["code"]),
            refresh_ref=p["url"], extra={"message": p.get("productMessage")})

    def lead_hosts(self) -> set[str]:
        return {"croma.com"}

    async def lead(self, url: str) -> list[ProductSnapshot]:
        m = re.search(r"/p/(\d+)", urlsplit(url).path)
        if not m:
            return []
        row = self.known_row(self.key, m.group(1))
        if row is not None:
            snap = await self.refresh(row)
            return [snap] if snap else []
        clean = strict_url(url, ())
        r = await self.ctx.http.get(clean, self.key)
        if r is None:
            return []
        lds = [x for x in jsonld.products(r.text) if x.price and x.name]
        if not lds:
            return []
        ld, html = lds[0], r.text
        if ld.name.lower().startswith("refurbished"):
            return []
        oos = ("Notify Me" in html) or ("Out of Stock" in html) or ("Currently Unavailable" in html)
        return [ProductSnapshot(
            merchant_key=self.key, merchant_name="Croma", group=self.group, merchant_product_id=m.group(1),
            name=ld.name, url=clean, selling_price=ld.price, listed_price=None,
            in_stock=(ld.in_stock is not False) and not oos, brand=ld.brand, category_raw=ld.category,
            sku=m.group(1), refresh_ref=urlsplit(clean).path)]

    async def refresh(self, row: sqlite3.Row) -> ProductSnapshot | None:
        r = await self.ctx.http.get(row["url"], self.key)
        if r is None:
            return None
        lds = [x for x in jsonld.products(r.text) if x.price]
        if not lds:
            return None
        ld = lds[0]
        html = r.text
        oos = ("Notify Me" in html) or ("Out of Stock" in html) or ("Currently Unavailable" in html)
        return ProductSnapshot(
            merchant_key=self.key, merchant_name="Croma", group=self.group,
            merchant_product_id=row["merchant_product_id"], name=row["name"], url=row["url"],
            selling_price=ld.price, listed_price=None, in_stock=(ld.in_stock is not False) and not oos,
            brand=ld.brand or row["brand"], category_raw=row["category"], sku=row["sku"],
            refresh_ref=row["refresh_ref"])
