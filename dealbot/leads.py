"""Deal-channel leads.

Reads the public web previews of configured Telegram deal channels (https://t.me/s/<channel>: no login, no
Telegram account, t.me publishes no robots.txt restrictions), extracts the links in new posts and resolves
link shorteners / affiliate redirects WITHOUT fetching the retailer page. A lead whose final URL belongs to a
merchant with an active adapter is re-fetched from that adapter's own permitted source (Shopify storefront
JSON, Croma / Vijay Sales product pages, Amazon / Flipkart affiliate APIs) and goes through the normal
history-based verification. Nothing from the channel (text, prices, claimed discounts, affiliate tags) is
used or reposted: a lead only says "check this product now".

Leads to merchants that cannot be verified (Myntra, AJIO, ... or Amazon / Flipkart without API keys) are
counted in the run summary and dropped.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections import Counter
from dataclasses import dataclass
from html import unescape
from urllib.parse import parse_qs, urljoin, urlsplit

from .db import Database
from .http import HttpClient, MerchantUnavailable, RateLimited
from .merchants import MerchantAdapter
from .merchants.base import Emit
from .merchants.jsonld import _Parser
from .config import LeadsCfg
from .summary import RunSummary
from .timeutil import Deadline, parse_iso

log = logging.getLogger("dealbot.leads")

MK_PREVIEW = "telegram_preview"
MK_RESOLVE = "link_resolver"
SUMMARY_NAME = "Deal channel leads"

# Retailers whose pages are never fetched while resolving (resolution stops as soon as one is reached).
_RETAILERS = {
    "amazon.in": "Amazon", "amzn.in": "Amazon", "flipkart.com": "Flipkart", "dl.flipkart.com": "Flipkart",
    "shopsy.in": "Shopsy", "myntra.com": "Myntra", "ajio.com": "AJIO", "nykaa.com": "Nykaa",
    "nykaafashion.com": "Nykaa", "meesho.com": "Meesho", "tatacliq.com": "Tata CLiQ", "jiomart.com": "JioMart",
    "reliancedigital.in": "Reliance Digital", "croma.com": "Croma", "vijaysales.com": "Vijay Sales",
    "zeptonow.com": "Zepto", "blinkit.com": "Blinkit", "swiggy.com": "Swiggy", "bigbasket.com": "BigBasket",
    "firstcry.com": "FirstCry", "snapdeal.com": "Snapdeal", "lenskart.com": "Lenskart",
    "pharmeasy.in": "PharmEasy", "1mg.com": "Tata 1mg", "netmeds.com": "Netmeds",
}
_SKIP_HOSTS = ("t.me", "telegram.me", "telegram.org", "whatsapp.com", "wa.me", "youtube.com", "youtu.be",
               "instagram.com", "facebook.com", "twitter.com", "x.com", "play.google.com", "apps.apple.com")
_DEST_PARAMS = ("dl", "url", "u", "ued", "redirect", "redirect_url", "redirectUrl", "target", "dest",
                "destination", "link", "r")
_JS_REDIRECT = re.compile(
    r"""(?:http-equiv=["']?refresh["']?[^>]*?url=|window\.location(?:\.href)?\s*=\s*["']|location\.replace\(\s*["'])"""
    r"""(https?://[^"'<>\s]+)""", re.I)
_MAX_HOPS = 6


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().removeprefix("www.").removeprefix("m.")
    except ValueError:
        return ""


def _match(host: str, table) -> str | None:
    """Exact host or any parent domain present in `table`."""
    parts = host.split(".")
    for i in range(len(parts) - 1):
        cand = ".".join(parts[i:])
        if cand in table:
            return cand
    return None


@dataclass
class Post:
    channel: str
    post_id: int
    posted_at: int | None
    links: list[str]


class LeadReader:
    def __init__(self, cfg: LeadsCfg, http: HttpClient, db: Database, now: int, deadline: Deadline,
                 adapters: list[MerchantAdapter], emit: Emit, summary: RunSummary):
        self.cfg, self.http, self.db, self.now, self.deadline = cfg, http, db, now, deadline
        self.emit, self.summary = emit, summary
        self.routes: dict[str, MerchantAdapter] = {}
        for a in adapters:
            for h in a.lead_hosts():
                self.routes[h.lower().removeprefix("www.")] = a
        self.outcomes: Counter = Counter()
        self.unverifiable: Counter = Counter()

    # ------------------------------------------------------------------------------------------
    async def run(self) -> None:
        if not self.cfg.enabled or not self.cfg.channels:
            return
        self.http.set_rate(MK_PREVIEW, self.cfg.rate_limit_per_second)
        self.http.set_rate(MK_RESOLVE, 2.0)
        ms = self.summary.m(SUMMARY_NAME)
        posts: list[Post] = []
        for ch in self.cfg.channels:
            if self.deadline.expired(reserve=120):
                break
            try:
                posts += await self._channel(ch)
            except MerchantUnavailable as e:
                log.warning("%s", e)
                break
        todo: dict[str, tuple[str, Post]] = {}
        for p in sorted(posts, key=lambda x: -(x.posted_at or 0)):      # newest first
            for link in p.links:
                h = hashlib.sha1(link.encode()).hexdigest()
                if h not in todo and not self.db.lead_seen(h):
                    todo[h] = (link, p)
        sem = asyncio.Semaphore(3)

        async def one(h: str, link: str, p: Post) -> None:
            async with sem:
                if self.deadline.expired(reserve=90):
                    return
                await self._lead(h, link, p)

        items = list(todo.items())[: self.cfg.max_links_per_run]
        await asyncio.gather(*(one(h, link, p) for h, (link, p) in items))
        ms.scanned = sum(self.outcomes.values())
        parts = [f"{k} {v}" for k, v in self.outcomes.most_common()]
        if self.unverifiable:
            parts.append("unverifiable: " + ", ".join(f"{k} {v}" for k, v in self.unverifiable.most_common(5)))
        ms.note = ("; ".join(parts) or f"no new posts in {len(self.cfg.channels)} channels")[:200]

    # ---- channel previews ---------------------------------------------------------------------
    async def _channel(self, ch: str) -> list[Post]:
        skey = f"lead:ch:{ch.lower()}"
        st = self.db.source_get(skey)
        if (st.get("next_scan") or 0) > self.now:
            return []
        r = await self.http.get(f"https://t.me/s/{ch}", MK_PREVIEW)
        last = int(st.get("cursor") or 0)
        posts: list[Post] = []
        if r is not None:
            posts = [p for p in self._parse(ch, r.text) if p.post_id > last]
        newest = max([last] + [p.post_id for p in posts])
        first_time = last == 0
        min_ts = self.now - int(self.cfg.max_post_age_hours * 3600)
        fresh = [] if first_time else [p for p in posts if (p.posted_at or self.now) >= min_ts]
        # quiet channels are checked less often (up to 4x the base interval)
        streak = 0 if fresh else int(st.get("unchanged_streak") or 0) + 1
        interval = int(self.cfg.scan_interval_minutes * 60 * min(4, 1 + streak * 0.5))
        st.update(cursor=str(newest), last_scan=self.now, next_scan=self.now + interval - 30,
                  interval_s=interval, unchanged_streak=streak)
        self.db.source_put(st)
        return fresh    # first sighting only records the position: older posts are not leads

    @staticmethod
    def _parse(ch: str, html: str) -> list[Post]:
        out: list[Post] = []
        tree = _Parser(html)
        for msg in tree.css("div.tgme_widget_message[data-post]"):
            ref = msg.attributes.get("data-post") or ""
            try:
                pid = int(ref.rsplit("/", 1)[1])
            except (IndexError, ValueError):
                continue
            t = msg.css_first("time[datetime]")
            links = []
            for a in msg.css("a[href]"):
                href = unescape(a.attributes.get("href") or "").strip()
                if not href.startswith(("http://", "https://")):
                    continue
                if _match(_host(href), _SKIP_HOSTS):
                    continue
                if href not in links:
                    links.append(href)
            out.append(Post(ch, pid, parse_iso(t.attributes.get("datetime")) if t else None, links[:6]))
        return out

    # ---- per lead -----------------------------------------------------------------------------
    async def _lead(self, h: str, link: str, p: Post) -> None:
        final = await self._resolve(link)
        if final is None:
            return self._done(h, p, None, None, "unresolved")
        host = _host(final)
        route = _match(host, self.routes)
        if route is None:
            retailer = _match(host, _RETAILERS)
            name = _RETAILERS[retailer] if retailer else host or "unknown"
            self.unverifiable[name] += 1
            return self._done(h, p, final, name, "unverifiable")
        a = self.routes[route]
        try:
            snaps = await a.lead(final)
        except RateLimited:
            self.outcomes["deferred (rate limited)"] += 1    # not recorded: retried next cycle
            return
        except MerchantUnavailable as e:
            log.info("lead %s: %s", final, e)
            return self._done(h, p, final, a.key, "merchant unavailable")
        except Exception as e:   # a bad lead must never break the run
            log.warning("lead %s failed: %s: %s", final, type(e).__name__, e)
            return self._done(h, p, final, a.key, "error")
        if not snaps:
            return self._done(h, p, final, a.key, "not a product page")
        for s in snaps:
            s.extra["lead"] = p.channel      # forces a full evaluation (bypasses the unchanged fast path)
            self.emit(s)
        self._done(h, p, final, a.key, "checked")

    def _done(self, h: str, p: Post, final: str | None, merchant: str | None, status: str) -> None:
        self.outcomes[status] += 1
        self.db.add_lead(h, p.channel, p.post_id, self.now, final, merchant, status)

    async def _resolve(self, url: str) -> str | None:
        for _ in range(_MAX_HOPS):
            host = _host(url)
            if not host:
                return None
            if _match(host, self.routes) or _match(host, _RETAILERS):
                return url
            # many affiliate redirectors carry the destination in a query parameter: no request needed
            q = parse_qs(urlsplit(url).query)
            dest = next((v[0] for k in _DEST_PARAMS for v in [q.get(k)] if v and v[0].startswith("http")), None)
            if dest:
                url = dest
                continue
            res = await self.http.peek(url, MK_RESOLVE)
            if res is None:
                return None
            status, location, body = res
            if 300 <= status < 400 and location:
                url = urljoin(url, location)
                continue
            m = _JS_REDIRECT.search(body) if status == 200 else None
            if m:
                url = unescape(m.group(1))
                continue
            return url
        return url
