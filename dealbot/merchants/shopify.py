"""Shopify storefronts (many Indian D2C brands: boAt, Noise, Mamaearth, Snitch, ...).

Source: the public storefront catalogue endpoints ``/products.json`` (paged, all products with variant prices,
compare-at prices and availability) and ``/products/<handle>.js`` for single-product revalidation. These are
standard, unauthenticated Shopify storefront endpoints that are not disallowed by Shopify's robots.txt.
Each configured store is an independent merchant (own circuit breaker), but all stores share one request rate
because Shopify rate-limits per client IP across every storefront. On HTTP 429 the scan pauses all stores for
the rest of the run and resumes from the refused page next run.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
import sqlite3
from urllib.parse import urlsplit

from ..http import MerchantUnavailable, RateLimited
from ..models import ProductSnapshot
from ..normalize import to_price, valid_gtin
from .base import Emit, MerchantAdapter, register

_PRODUCT_PATH = re.compile(r"/products/([A-Za-z0-9%._~-]+)")


@register
class ShopifyAdapter(MerchantAdapter):
    key = "shopify"
    display_name = "Shopify D2C stores"
    refresh_via_discovery = True

    def __init__(self, ctx, mcfg):
        super().__init__(ctx, mcfg)
        self.stores = [s for s in mcfg.get("stores", []) if s.get("enabled", True)]
        self.page_size = min(250, int(mcfg.get("page_size", 250)))
        self.max_pages = int(mcfg.get("max_pages_per_store", 8))
        self.scan_minutes = float(mcfg.get("scan_interval_minutes", 30))
        self.store_concurrency = int(mcfg.get("store_concurrency", 2))
        self._by_key = {f"shopify:{s['id']}": s for s in self.stores}

    @classmethod
    def config_problems(cls, mcfg: dict) -> list[str]:
        probs = []
        for i, s in enumerate(mcfg.get("stores", [])):
            for k in ("id", "name", "domain"):
                if not s.get(k):
                    probs.append(f"stores[{i}] missing '{k}'")
        return probs

    def merchant_keys(self) -> list[str]:
        return list(self._by_key)

    def configure_rate_limits(self) -> None:
        # Shopify rate-limits per client IP across ALL storefronts, so every store shares one limiter.
        # (GitHub runners share IPs with other users, so this must be conservative.)
        rate = float(self.mcfg.get("global_rate_limit_per_second", 0.7))
        self.ctx.http.share_rate(self.merchant_keys(), rate)

    async def discover(self, emit: Emit) -> None:
        sem = asyncio.Semaphore(self.store_concurrency)
        throttled = asyncio.Event()
        limited: set[str] = set()
        # most overdue first, so stores cut short by throttling get the next turn
        due = sorted(((self.ctx.db.source_get(mk).get("next_scan") or 0, mk) for mk in self._by_key))

        async def one(mk: str) -> None:
            store = self._by_key[mk]
            async with sem:
                if throttled.is_set() or self.ctx.deadline.expired(reserve=90) or not self.source_due(mk):
                    return
                try:
                    await self._scan_store(mk, store, emit)
                except RateLimited as e:
                    # One store answering 429 may be that store's own bot protection: back off that store only.
                    # Two or more in one run means Shopify's IP-wide limit: stop starting stores until next run.
                    limited.add(mk)
                    self._backoff(mk)
                    if len(limited) >= 2:
                        throttled.set()
                        self.log.warning("%s - several stores rate limited: pausing Shopify until the next run", e)
                    else:
                        self.log.warning("%s - backing off this store", e)
                except MerchantUnavailable as e:
                    self.log.warning("%s", e)
                except Exception as e:  # one store must never break the others
                    self.log.exception("store %s failed: %s", store["domain"], e)
                    self.ctx.http.stat(mk).errors.append(f"{type(e).__name__}: {e}")

        await asyncio.gather(*(one(mk) for _, mk in due))

    def _backoff(self, mk: str) -> None:
        """Rate-limited store: retry after 5, 10, 20 ... minutes (max 4 h), resuming at the refused page."""
        db, now = self.ctx.db, self.ctx.now
        rs = db.source_get(f"{mk}:resume")
        streak = int(rs.get("unchanged_streak") or 0) + 1
        rs["unchanged_streak"] = streak
        db.source_put(rs)
        st = db.source_get(mk)
        st["next_scan"] = now + min(4 * 3600, 300 * 2 ** (streak - 1))
        db.source_put(st)

    async def _scan_store(self, mk: str, store: dict, emit: Emit) -> None:
        domain = store["domain"].strip().strip("/")
        db = self.ctx.db
        resume_key = f"{mk}:resume"
        rs = db.source_get(resume_key)
        start = int(rs.get("cursor") or 1)
        digest = hashlib.sha1()
        complete = True
        count = 0
        page = start
        try:
            for page in range(start, self.max_pages + 1):
                if self.ctx.deadline.expired(reserve=90):
                    complete = False
                    break
                r = await self.ctx.http.get(f"https://{domain}/products.json?limit={self.page_size}&page={page}", mk)
                if r is None:
                    complete = page > 1
                    if page == 1:   # 404 / robots-denied: the catalogue feed is closed - retry in 6 h
                        st = db.source_get(mk)
                        st["next_scan"] = self.ctx.now + 6 * 3600
                        db.source_put(st)
                        if "feed unavailable" not in self.ctx.http.stat(mk).errors:
                            self.ctx.http.stat(mk).errors.append("feed unavailable")
                    break
                try:
                    products = r.json().get("products", [])
                except ValueError:
                    self.ctx.http.stat(mk).errors.append("non-JSON products feed")
                    complete = False
                    break
                if not products:
                    break
                digest.update(r.text.encode())
                for p in products:
                    for snap in self._snapshots(mk, store, domain, p):
                        emit(snap)
                        count += 1
                if len(products) < self.page_size:
                    break
        except RateLimited:
            rs["cursor"] = str(page)           # resume at the page that was refused
            db.source_put(rs)
            self.log.info("%s: %d variants scanned before rate limit (resume at page %d)", store["name"], count, page)
            raise
        if complete:
            rs["cursor"] = None
            rs["unchanged_streak"] = 0        # 429 back-off streak
            db.source_put(rs)
            key = f"{mk}:feed"
            st = db.source_get(key)
            h = digest.hexdigest()
            # a resumed scan only hashed part of the catalogue: treat as changed
            changed = start > 1 or st.get("body_hash") != h
            st["body_hash"] = h
            db.source_put(st)
            self.source_done(mk, changed, float(store.get("scan_interval_minutes", self.scan_minutes)))
        else:
            rs["cursor"] = str(page)
            db.source_put(rs)
        self.log.info("%s: %d variants scanned", store["name"], count)

    # ---- variant handling ------------------------------------------------------------------
    def _collapse_positions(self, store: dict, options) -> list[int]:
        """Option positions (1-3) that are NOT materially different (clothing/shoe sizes by default)."""
        words = [w.lower() for w in store.get("collapse_options", self.mcfg.get("collapse_options", ["size"]))]
        pos = []
        for i, o in enumerate(options or [], start=1):
            name = (o.get("name") if isinstance(o, dict) else str(o) or "").lower()
            if any(w in name for w in words):
                pos.append(i)
        return pos

    def _groups(self, variants: list[dict], collapse: list[int]) -> dict[str, list[dict]]:
        groups: dict[str, list[dict]] = {}
        for v in variants:
            if collapse:
                kept = [str(v.get(f"option{i}") or "") for i in (1, 2, 3) if i not in collapse and v.get(f"option{i}")]
                key = "o:" + "/".join(kept) if kept else "o:all"
            else:
                key = str(v["id"])
            groups.setdefault(key, []).append(v)
        return groups

    def _build(self, mk: str, store: dict, domain: str, p: dict, key: str, vs: list[dict], total_variants: int,
               cat_raw: str, cents: bool) -> ProductSnapshot | None:
        def price_of(v, field):
            raw = v.get(field)
            if cents:
                return round(raw / 100.0, 2) if isinstance(raw, (int, float)) and raw > 0 else None
            return to_price(raw)

        avail = [v for v in vs if v.get("available", True)]
        pool = avail or vs
        priced = [(price_of(v, "price"), v) for v in pool]
        priced = [(pr, v) for pr, v in priced if pr]
        if not priced:
            return None
        price, rep = min(priced, key=lambda t: t[0])
        listed = price_of(rep, "compare_at_price")
        handle = p.get("handle")
        if key.startswith("o:"):
            kept = key[2:]
            vt = None if kept == "all" else kept
            variant_id = key
        else:
            vt = (rep.get("title") or "").strip()
            vt = None if vt.lower() == "default title" else vt
            variant_id = str(rep["id"])
        url = f"https://{domain}/products/{handle}" + (f"?variant={rep['id']}" if total_variants > 1 else "")
        return ProductSnapshot(
            merchant_key=mk, merchant_name=store["name"], group=store.get("group", self.group),
            merchant_product_id=str(p["id"]), variant_id=variant_id, variant_title=vt,
            name=(p.get("title") or "").strip(), url=url, selling_price=price,
            listed_price=listed if listed and listed > price else None, in_stock=bool(avail),
            brand=p.get("vendor") or store["name"], category_raw=cat_raw, sku=rep.get("sku") or None,
            gtin=(valid_gtin(rep.get("barcode")) or valid_gtin(rep.get("sku"))) if len(vs) == 1 else None,
            refresh_ref=handle, extra={"category_hint": store.get("category")})

    def _snapshots(self, mk: str, store: dict, domain: str, p: dict, cents: bool = False) -> list[ProductSnapshot]:
        variants = p.get("variants") or []
        if not p.get("handle") or (p.get("published_at") is None and "published_at" in p):
            return []
        tags = p.get("tags") or []
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",")]
        cat_raw = " ".join(filter(None, [p.get("product_type") or p.get("type") or "", " ".join(tags[:15])]))
        collapse = self._collapse_positions(store, p.get("options"))
        out = []
        for key, vs in self._groups(variants, collapse).items():
            snap = self._build(mk, store, domain, p, key, vs, len(variants), cat_raw, cents)
            if snap:
                out.append(snap)
        return out

    def _host(self, domain: str) -> str:
        return domain.strip().strip("/").lower().removeprefix("www.")

    def lead_hosts(self) -> set[str]:
        return {self._host(s["domain"]) for s in self.stores}

    async def lead(self, url: str) -> list[ProductSnapshot]:
        parts = urlsplit(url)
        m = _PRODUCT_PATH.search(parts.path)
        host = self._host(parts.hostname or "")
        mk = next((k for k, s in self._by_key.items() if self._host(s["domain"]) == host), None)
        if not m or mk is None:
            return []
        store = self._by_key[mk]
        domain = store["domain"].strip().strip("/")
        r = await self.ctx.http.get(f"https://{domain}/products/{m.group(1)}.js", mk)
        if r is None:
            return []
        try:
            p = r.json()
        except ValueError:
            return []
        return list(self._snapshots(mk, store, domain, p, cents=True))

    async def refresh(self, row: sqlite3.Row) -> ProductSnapshot | None:
        mk = row["merchant_key"]
        store = self._by_key.get(mk)
        if not store or not row["refresh_ref"]:
            return None
        domain = store["domain"].strip().strip("/")
        r = await self.ctx.http.get(f"https://{domain}/products/{row['refresh_ref']}.js", mk)
        if r is None:
            return None
        try:
            p = r.json()   # .js format: prices are integers in paise, options are plain names
        except ValueError:
            return None
        for snap in self._snapshots(mk, store, domain, p, cents=True):
            if snap.variant_id == row["variant_id"]:
                return snap
        return None
