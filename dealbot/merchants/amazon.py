"""Amazon India via the official Amazon Creators API (successor of PA-API 5, which now returns 403).

Requirements (Amazon's rules, not ours): an Amazon Associates India account with at least 10 qualifying sales
in the last 30 days, Creators API registration in Associates Central and generated credentials
(Credential ID / Secret, version 3.2 = EU region which covers India). Scraping amazon.in is prohibited by
Amazon's Conditions of Use, so without credentials this adapter stays disabled.

Docs: https://affiliate-program.amazon.com/creatorsapi/docs/en-us/introduction
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
from urllib.parse import urlsplit

from ..http import MerchantUnavailable
from ..models import ProductSnapshot
from ..normalize import to_price, valid_gtin
from .base import Emit, MerchantAdapter, register

TOKEN_URL = "https://api.amazon.co.uk/auth/o2/token"     # EU region (v3.2) - includes IN
API = "https://creatorsapi.amazon/catalog/v1"
RESOURCES = [
    "itemInfo.title", "itemInfo.byLineInfo", "itemInfo.externalIds", "itemInfo.classifications",
    "itemInfo.manufactureInfo", "browseNodeInfo.browseNodes",
    "offersV2.listings.price", "offersV2.listings.availability", "offersV2.listings.condition",
    "offersV2.listings.dealDetails", "offersV2.listings.isBuyBoxWinner", "offersV2.listings.merchantInfo",
]
_IN_STOCK = {"IN_STOCK", "IN_STOCK_SCARCE"}


def _dv(obj, *path):
    for p in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(p) if p in obj else obj.get(p[:1].upper() + p[1:])
    return obj


@register
class AmazonAdapter(MerchantAdapter):
    key = "amazon"
    display_name = "Amazon India"
    refresh_via_discovery = False

    def __init__(self, ctx, mcfg):
        super().__init__(ctx, mcfg)
        env = mcfg.get("credential_env", {})
        self.cred_id = os.environ.get(env.get("credential_id", "AMAZON_CREATORS_CREDENTIAL_ID"), "")
        self.cred_secret = os.environ.get(env.get("credential_secret", "AMAZON_CREATORS_CREDENTIAL_SECRET"), "")
        self.partner_tag = os.environ.get(env.get("partner_tag", "AMAZON_PARTNER_TAG"), "")
        self.marketplace = mcfg.get("marketplace", "www.amazon.in")
        self.searches = mcfg.get("searches", [])
        self.pages = int(mcfg.get("pages_per_search", 2))
        self.searches_per_run = int(mcfg.get("searches_per_run", 8))
        self.append_tag = bool(mcfg.get("append_partner_tag", True))
        self.refresh_per_run = int(mcfg.get("refresh_per_run", 50))
        self._token: str | None = None
        self._token_exp = 0.0

    async def _auth(self) -> dict[str, str]:
        if not self._token or time.time() > self._token_exp - 120:
            r = await self.ctx.http.post_json(TOKEN_URL, self.key, {
                "grant_type": "client_credentials", "client_id": self.cred_id, "client_secret": self.cred_secret,
                "scope": "creatorsapi::default"})
            if r is None:
                raise MerchantUnavailable("amazon: token request failed")
            data = r.json()
            self._token = data["access_token"]
            self._token_exp = time.time() + int(data.get("expires_in", 3600))
        return {"Authorization": f"Bearer {self._token}", "x-marketplace": self.marketplace}

    async def _call(self, op: str, body: dict) -> dict | None:
        body = {"partnerTag": self.partner_tag, "marketplace": self.marketplace, "resources": RESOURCES,
                "languagesOfPreference": ["en_IN"], "currencyOfPreference": "INR", **body}
        r = await self.ctx.http.post_json(f"{API}/{op}", self.key, body, headers=await self._auth())
        if r is None:
            return None
        data = r.json()
        for e in data.get("errors") or []:
            self.log.info("Creators API %s: %s %s", op, e.get("code"), e.get("message"))
        return data

    async def discover(self, emit: Emit) -> None:
        if not self.searches:
            return
        st = self.ctx.db.source_get("amazon:searches")
        start = int(st.get("cursor") or 0) % len(self.searches)
        order = (self.searches[start:] + self.searches[:start])[: self.searches_per_run]
        for s in order:
            for page in range(1, self.pages + 1):
                if self.ctx.deadline.expired(reserve=90):
                    break
                body = {"keywords": s["keywords"], "searchIndex": s.get("search_index", "All"), "itemCount": 10,
                        "itemPage": page, "availability": "Available", "condition": "New"}
                if s.get("min_saving_percent"):
                    body["minSavingPercent"] = int(s["min_saving_percent"])
                data = await self._call("searchItems", body)
                items = ((data or {}).get("searchResult") or {}).get("items") or []
                for it in items:
                    snap = self._snapshot(it)
                    if snap:
                        emit(snap)
                if len(items) < 10:
                    break
        st["cursor"] = str((start + len(order)) % len(self.searches))
        st["last_scan"] = self.ctx.now
        self.ctx.db.source_put(st)

    async def refresh_many(self, rows: list[sqlite3.Row], emit: Emit) -> None:
        rows = rows[: self.refresh_per_run]
        for i in range(0, len(rows), 10):
            if self.ctx.deadline.expired(reserve=90):
                return
            batch = rows[i:i + 10]
            data = await self._call("getItems", {"itemIds": [r["merchant_product_id"] for r in batch],
                                                 "itemIdType": "ASIN"})
            res = (data or {}).get("itemsResult") or (data or {}).get("itemResults") or {}
            found = set()
            for it in res.get("items") or []:
                snap = self._snapshot(it)
                if snap:
                    found.add(snap.merchant_product_id)
                    emit(snap)
            for r in batch:
                if r["merchant_product_id"] not in found and data is not None:
                    self.ctx.db.mark_unavailable(r["id"], self.ctx.now)

    def lead_hosts(self) -> set[str]:
        return {"amazon.in"}

    async def lead(self, url: str) -> list[ProductSnapshot]:
        m = re.search(r"/(?:dp|gp/product|gp/aw/d|d)/([A-Z0-9]{10})(?:[/?]|$)", urlsplit(url).path + "/")
        if not m:
            return []
        snap = await self.refresh({"merchant_product_id": m.group(1)})
        return [snap] if snap else []

    async def refresh(self, row: sqlite3.Row) -> ProductSnapshot | None:
        data = await self._call("getItems", {"itemIds": [row["merchant_product_id"]], "itemIdType": "ASIN"})
        res = (data or {}).get("itemsResult") or (data or {}).get("itemResults") or {}
        for it in res.get("items") or []:
            return self._snapshot(it)
        return None

    def _snapshot(self, it: dict) -> ProductSnapshot | None:
        asin = it.get("asin") or it.get("ASIN")
        info = it.get("itemInfo") or {}
        title = _dv(info, "title", "displayValue")
        listings = _dv(it, "offersV2", "listings") or []
        if not asin or not title or not listings:
            return None
        lst = next((l for l in listings if l.get("isBuyBoxWinner")), listings[0])
        if (_dv(lst, "condition", "value") or "New") != "New":
            return None
        price = to_price(_dv(lst, "price", "money", "amount"))
        if price is None:
            return None
        basis = to_price(_dv(lst, "price", "savingBasis", "money", "amount"))
        avail = _dv(lst, "availability", "type") or "UNKNOWN"
        deal = lst.get("dealDetails") or {}
        access = deal.get("accessType")
        extra = {}
        if access in ("PRIME_EXCLUSIVE", "PRIME_EARLY_ACCESS"):
            extra["price_qualifier"] = "Prime members"
        eans = _dv(info, "externalIds", "eans", "displayValues") or []
        nodes = _dv(it, "browseNodeInfo", "browseNodes") or []
        cat = " ".join(filter(None, [_dv(info, "classifications", "productGroup", "displayValue") or ""] +
                              [str(n.get("displayName") or n.get("DisplayName") or "") for n in nodes[:2]]))
        url = f"https://www.amazon.in/dp/{asin}"
        if self.append_tag and self.partner_tag:
            url += f"?tag={self.partner_tag}"
        return ProductSnapshot(
            merchant_key=self.key, merchant_name="Amazon", group=self.group, merchant_product_id=asin,
            name=str(title).strip(), url=url, selling_price=price,
            listed_price=basis if basis and basis > price else None, in_stock=avail in _IN_STOCK,
            brand=_dv(info, "byLineInfo", "brand", "displayValue"), category_raw=cat, asin=asin,
            gtin=next((g for g in (valid_gtin(e) for e in eans) if g), None),
            model=_dv(info, "manufactureInfo", "model", "displayValue"), deal_label=lst.get("type") or deal.get("badge"),
            refresh_ref=asin, extra=extra)
