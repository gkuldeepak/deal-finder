"""Flipkart via the official Flipkart Affiliate API (product feeds per category, product lookup by id).

Requirements: a Flipkart Affiliate account (Affiliate ID + API token from affiliate.flipkart.com > API).
Scraping flipkart.com is not an option: it serves CAPTCHA pages to automated clients. Without credentials
this adapter stays disabled. Verify your token on Flipkart's API status page before enabling.

Docs: https://affiliate.flipkart.com/api-docs/af_prod_ref.html
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from urllib.parse import parse_qs, urlsplit

from ..http import MerchantUnavailable
from ..models import ProductSnapshot
from ..normalize import strict_url, to_price
from .base import Emit, MerchantAdapter, register

API = "https://affiliate-api.flipkart.net/affiliate"


def _amount(obj) -> float | None:
    return to_price(obj.get("amount")) if isinstance(obj, dict) else to_price(obj)


@register
class FlipkartAdapter(MerchantAdapter):
    key = "flipkart"
    display_name = "Flipkart"
    refresh_via_discovery = False

    def __init__(self, ctx, mcfg):
        super().__init__(ctx, mcfg)
        env = mcfg.get("credential_env", {})
        self.aff_id = os.environ.get(env.get("affiliate_id", "FLIPKART_AFFILIATE_ID"), "")
        self.token = os.environ.get(env.get("affiliate_token", "FLIPKART_AFFILIATE_TOKEN"), "")
        self.categories = mcfg.get("categories", [])
        self.pages_per_run = int(mcfg.get("pages_per_category_per_run", 2))
        self.keep_affid = bool(mcfg.get("append_affiliate_id", True))
        self.refresh_per_run = int(mcfg.get("refresh_per_run", 40))

    @property
    def _headers(self) -> dict[str, str]:
        return {"Fk-Affiliate-Id": self.aff_id, "Fk-Affiliate-Token": self.token}

    async def _get(self, url: str):
        r = await self.ctx.http.get(url, self.key, headers=self._headers, check_robots=False)
        if r is None:
            return None
        try:
            return r.json()
        except ValueError:
            return None

    async def _listing(self) -> dict[str, str]:
        data = await self._get(f"{API}/api/{self.aff_id}.json")
        if not data:
            raise MerchantUnavailable("flipkart: feed listing unavailable (check affiliate credentials)")
        listings = (((data.get("apiGroups") or {}).get("affiliate") or {}).get("apiListings") or {})
        out = {}
        for cat, v in listings.items():
            variants = (v or {}).get("availableVariants") or {}
            var = variants.get("v1.1.0") or next(iter(variants.values()), None)
            if var and var.get("get"):
                out[cat] = var["get"]
        return out

    async def discover(self, emit: Emit) -> None:
        if not self.categories:
            return
        listing = None
        for cat in self.categories:
            if self.ctx.deadline.expired(reserve=90):
                return
            skey = f"flipkart:feed:{cat}"
            st = self.ctx.db.source_get(skey)
            url = st.get("cursor")
            # signed feed URLs expire after ~10 hours: restart from a fresh listing after that
            if not url or (st.get("last_scan") or 0) < self.ctx.now - 9 * 3600:
                if listing is None:
                    listing = await self._listing()
                url = listing.get(cat)
                if not url:
                    self.log.warning("flipkart: category '%s' not in your feed listing", cat)
                    continue
                url += ("&" if "?" in url else "?") + "inStock=1"
            for _ in range(self.pages_per_run):
                data = await self._get(url)
                if not data:
                    url = None
                    break
                for item in data.get("products") or data.get("productInfoList") or []:
                    snap = self._snapshot(item)
                    if snap:
                        emit(snap)
                url = data.get("nextUrl")
                if not url:
                    break
            st = self.ctx.db.source_get(skey)
            st["cursor"] = url
            st["last_scan"] = self.ctx.now if url else 0
            self.ctx.db.source_put(st)

    async def refresh_many(self, rows: list[sqlite3.Row], emit: Emit) -> None:
        for row in rows[: self.refresh_per_run]:
            if self.ctx.deadline.expired(reserve=90):
                return
            snap = await self.refresh(row)
            if snap:
                emit(snap)
            else:
                self.ctx.db.mark_unavailable(row["id"], self.ctx.now)

    def lead_hosts(self) -> set[str]:
        return {"flipkart.com", "dl.flipkart.com"}

    async def lead(self, url: str) -> list[ProductSnapshot]:
        pid = (parse_qs(urlsplit(url).query).get("pid") or [""])[0]
        if not re.fullmatch(r"[A-Z0-9]{8,20}", pid):
            return []
        snap = await self.refresh({"merchant_product_id": pid})
        return [snap] if snap else []

    async def refresh(self, row: sqlite3.Row) -> ProductSnapshot | None:
        data = await self._get(f"{API}/1.0/product.json?id={row['merchant_product_id']}")
        if not data:
            return None
        if "productBaseInfoV1" not in data and data.get("products"):
            data = data["products"][0]
        return self._snapshot(data)

    def _snapshot(self, item: dict) -> ProductSnapshot | None:
        b = item.get("productBaseInfoV1") or {}
        pid, title = b.get("productId"), b.get("title")
        if not pid or not title:
            return None
        special = _amount(b.get("flipkartSpecialPrice"))
        selling = _amount(b.get("flipkartSellingPrice"))
        price = special or selling
        if price is None:
            return None
        mrp = _amount(b.get("maximumRetailPrice"))
        attrs = b.get("attributes") or {}
        variant = " ".join(str(attrs[k]) for k in ("storage", "size", "color") if attrs.get(k))
        cat = b.get("categoryPath") or ""
        if isinstance(cat, str) and cat.startswith("["):
            try:
                cat = " > ".join(n.get("node_name", "") for path in json.loads(cat) for n in path
                                 if n.get("node_name") != "FLIPKART_TREE")
            except (ValueError, AttributeError, TypeError):
                pass
        url = b.get("productUrl") or f"https://www.flipkart.com/product/p/itm?pid={pid}"
        url = strict_url(url, ("pid", "affid") if self.keep_affid else ("pid",))
        offers = [o for o in (b.get("offers") or []) if o]
        return ProductSnapshot(
            merchant_key=self.key, merchant_name="Flipkart", group=self.group, merchant_product_id=str(pid),
            name=str(title).strip(), variant_title=variant or None, url=url, selling_price=price,
            listed_price=mrp if mrp and mrp > price else None, in_stock=bool(b.get("inStock")),
            brand=b.get("productBrand"), category_raw=str(cat), refresh_ref=str(pid),
            extra={"offers_text": offers[:3]} if offers else {})
