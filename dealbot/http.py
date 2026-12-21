"""Polite async HTTP: connection pooling, global concurrency limit, per-merchant rate limiting, exponential
backoff with Retry-After support, conditional requests (ETag / Last-Modified), robots.txt compliance and
per-merchant circuit breakers persisted across runs.

Access-control responses (401/403/CAPTCHA/bot challenges) are never retried or worked around: they count as
failures and eventually open the merchant's circuit breaker.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from .db import Database
from .timeutil import now_ts

log = logging.getLogger(__name__)

RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504, 520, 522, 524}
BLOCK_STATUSES = {401, 403, 451}


class MerchantUnavailable(Exception):
    """Raised when a merchant's circuit is open or it is blocking automated access."""


class RateLimited(MerchantUnavailable):
    """HTTP 429 persisted after honouring Retry-After: stop for this run and resume next run."""


@dataclass
class FetchResult:
    status: int
    text: str
    url: str
    headers: dict[str, str]
    not_modified: bool = False
    unchanged: bool = False          # body hash equal to the previous fetch of the same cache key

    def json(self):
        import json
        return json.loads(self.text)


@dataclass
class MerchantStats:
    requests: int = 0
    ok: int = 0
    failures: int = 0
    blocked: int = 0
    retries: int = 0
    not_modified: int = 0
    robots_denied: int = 0
    rate_limited: int = 0
    errors: list[str] = field(default_factory=list)


class _RateLimiter:
    def __init__(self, per_second: float):
        self.interval = 1.0 / per_second if per_second > 0 else 0.0
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        if not self.interval:
            return
        async with self._lock:
            now = time.monotonic()
            delay = self._next - now
            self._next = max(now, self._next) + self.interval
        if delay > 0:
            await asyncio.sleep(delay)


class HttpClient:
    def __init__(self, db: Database, *, user_agent: str, timeout: float, max_retries: int, max_concurrency: int,
                 default_rate: float, breaker_threshold: int, breaker_cooldown_s: int, respect_robots: bool):
        self.db = db
        self.user_agent = user_agent
        self.max_retries = max_retries
        self.default_rate = default_rate
        self.breaker_threshold = breaker_threshold
        self.breaker_cooldown_s = breaker_cooldown_s
        self.respect_robots = respect_robots
        self._sem = asyncio.Semaphore(max_concurrency)
        self._limiters: dict[str, _RateLimiter] = {}
        self._robots: dict[str, RobotFileParser | None] = {}
        self._robots_lock = asyncio.Lock()
        self._consecutive: dict[str, int] = {}
        self._open: set[str] = set()
        self.stats: dict[str, MerchantStats] = {}
        self.client = httpx.AsyncClient(
            headers={"User-Agent": user_agent, "Accept-Language": "en-IN,en;q=0.9"},
            timeout=httpx.Timeout(timeout, connect=min(10.0, timeout)),
            limits=httpx.Limits(max_connections=max_concurrency * 2, max_keepalive_connections=max_concurrency),
            follow_redirects=True,
        )

    async def aclose(self) -> None:
        await self.client.aclose()

    # ---- configuration ------------------------------------------------------------------
    def set_rate(self, merchant: str, per_second: float) -> None:
        self._limiters[merchant] = _RateLimiter(per_second)

    def share_rate(self, merchants: list[str], per_second: float) -> None:
        """One limiter for several merchant keys hosted on the same platform (e.g. all Shopify stores,
        which Shopify rate-limits per client IP across every store)."""
        lim = _RateLimiter(per_second)
        for m in merchants:
            self._limiters[m] = lim

    def _limiter(self, merchant: str) -> _RateLimiter:
        if merchant not in self._limiters:
            self._limiters[merchant] = _RateLimiter(self.default_rate)
        return self._limiters[merchant]

    def stat(self, merchant: str) -> MerchantStats:
        return self.stats.setdefault(merchant, MerchantStats())

    # ---- circuit breaker ----------------------------------------------------------------
    def is_open(self, merchant: str) -> bool:
        if merchant in self._open:
            return True
        st = self.db.circuit_get(merchant)
        if st["open_until"] and st["open_until"] > now_ts():
            self._open.add(merchant)
            return True
        return False

    def _record(self, merchant: str, success: bool, reason: str = "") -> None:
        st = self.db.circuit_get(merchant)
        if success:
            self._consecutive[merchant] = 0
            if st["failures"] or st["open_until"]:
                st.update(failures=0, open_until=0, trips=0)
                self.db.circuit_put(st)
            return
        n = self._consecutive.get(merchant, 0) + 1
        self._consecutive[merchant] = n
        st["failures"] = st["failures"] + 1
        if n >= self.breaker_threshold:
            st["trips"] = st["trips"] + 1
            cooldown = min(self.breaker_cooldown_s * (2 ** (st["trips"] - 1)), 24 * 3600)
            st["open_until"] = now_ts() + cooldown
            self._open.add(merchant)
            log.warning("circuit OPEN for %s for %d min after %d consecutive failures (%s)",
                        merchant, cooldown // 60, n, reason)
        self.db.circuit_put(st)

    # ---- robots.txt -----------------------------------------------------------------------
    async def allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        async with self._robots_lock:
            if origin not in self._robots:
                rp: RobotFileParser | None
                try:
                    r = await self.client.get(origin + "/robots.txt", timeout=15)
                    if r.status_code >= 500:
                        rp = None          # RFC 9309: server error -> assume full disallow
                    elif r.status_code >= 400:
                        rp = RobotFileParser()
                        rp.parse([])       # unavailable -> no restrictions
                    else:
                        rp = RobotFileParser()
                        rp.parse(r.text.splitlines())
                except httpx.HTTPError:
                    rp = None
                self._robots[origin] = rp
        rp = self._robots[origin]
        if rp is None:
            return False
        return rp.can_fetch(self.user_agent, url)

    # ---- requests -------------------------------------------------------------------------
    async def peek(self, url: str, merchant: str, max_bytes: int = 20000) -> tuple[int, str | None, str] | None:
        """One GET hop WITHOUT following redirects (used to resolve link shorteners).
        Returns (status, Location header, first max_bytes of the body) or None (robots denied / network error)."""
        if self.is_open(merchant):
            raise MerchantUnavailable(f"{merchant}: circuit open")
        st = self.stat(merchant)
        if not await self.allowed(url):
            st.robots_denied += 1
            return None
        await self._limiter(merchant).wait()
        st.requests += 1
        try:
            async with self._sem:
                async with self.client.stream("GET", url, follow_redirects=False) as resp:
                    body = b""
                    if not resp.is_redirect:
                        async for chunk in resp.aiter_bytes():
                            body += chunk
                            if len(body) >= max_bytes:
                                break
                    st.ok += 1
                    return resp.status_code, resp.headers.get("location"), body[:max_bytes].decode("utf-8", "replace")
        except httpx.HTTPError as e:
            st.failures += 1
            if type(e).__name__ not in st.errors:
                st.errors.append(type(e).__name__)
            return None

    async def request(self, method: str, url: str, merchant: str, *, cache_key: str | None = None,
                      headers: dict[str, str] | None = None, json_body=None, data=None,
                      check_robots: bool = True, allow_404: bool = True) -> FetchResult | None:
        """Returns FetchResult, or None for a 404/410 or robots-denied URL. Raises MerchantUnavailable if the
        merchant's circuit is open or the merchant blocks us."""
        if self.is_open(merchant):
            raise MerchantUnavailable(f"{merchant}: circuit open")
        st = self.stat(merchant)
        if check_robots and method == "GET" and not await self.allowed(url):
            st.robots_denied += 1
            log.info("robots.txt disallows %s", url)
            return None
        hdrs = dict(headers or {})
        src = None
        if cache_key:
            src = self.db.source_get(cache_key)
            if src.get("etag"):
                hdrs["If-None-Match"] = src["etag"]
            if src.get("last_modified"):
                hdrs["If-Modified-Since"] = src["last_modified"]

        attempt = 0
        while True:
            await self._limiter(merchant).wait()
            st.requests += 1
            try:
                async with self._sem:
                    resp = await self.client.request(method, url, headers=hdrs, json=json_body, data=data)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                err = f"{type(e).__name__}"
                if attempt < self.max_retries:
                    attempt += 1
                    st.retries += 1
                    await asyncio.sleep(self._backoff(attempt))
                    continue
                st.failures += 1
                st.errors.append(err)
                self._record(merchant, False, err)
                return None

            code = resp.status_code
            if code == 429:
                # Rate limited: honour Retry-After once, then stop for this run instead of hammering the
                # server. Not counted towards the circuit breaker (the merchant is up, we are just early).
                if attempt == 0:
                    attempt += 1
                    st.retries += 1
                    await asyncio.sleep(self._retry_after(resp) or 10.0)
                    continue
                st.rate_limited += 1
                if "HTTP 429" not in st.errors:
                    st.errors.append("HTTP 429")
                raise RateLimited(f"{merchant}: HTTP 429 rate limited - resuming next run")
            if code in RETRY_STATUSES and attempt < self.max_retries:
                attempt += 1
                st.retries += 1
                await asyncio.sleep(self._retry_after(resp) or self._backoff(attempt))
                continue
            if code == 304:
                st.ok += 1
                st.not_modified += 1
                self._record(merchant, True)
                return FetchResult(304, "", str(resp.url), dict(resp.headers), not_modified=True, unchanged=True)
            if code in (404, 410) and allow_404:
                st.ok += 1
                self._record(merchant, True)
                return None
            if code in BLOCK_STATUSES or (code == 202 and not resp.content):
                st.blocked += 1
                st.failures += 1
                st.errors.append(f"HTTP {code} (access blocked)")
                self._record(merchant, False, f"HTTP {code}")
                raise MerchantUnavailable(f"{merchant}: HTTP {code} - automated access blocked")
            if code >= 400:
                st.failures += 1
                st.errors.append(f"HTTP {code}")
                self._record(merchant, False, f"HTTP {code}")
                return None
            text = resp.text
            low = text[:4000].lower()
            if "captcha" in low and ("robot" in low or "verify" in low):
                st.blocked += 1
                st.failures += 1
                self._record(merchant, False, "captcha")
                raise MerchantUnavailable(f"{merchant}: CAPTCHA page returned - not bypassing")
            st.ok += 1
            self._record(merchant, True)
            res = FetchResult(code, text, str(resp.url), dict(resp.headers))
            if cache_key and src is not None:
                h = hashlib.sha1(resp.content).hexdigest()
                res.unchanged = h == src.get("body_hash")
                src.update(etag=resp.headers.get("etag"), last_modified=resp.headers.get("last-modified"),
                           body_hash=h)
                self.db.source_put(src)
            return res

    async def get(self, url: str, merchant: str, **kw) -> FetchResult | None:
        return await self.request("GET", url, merchant, **kw)

    async def post_json(self, url: str, merchant: str, body, headers: dict[str, str] | None = None) -> FetchResult | None:
        return await self.request("POST", url, merchant, json_body=body, headers=headers, check_robots=False,
                                  allow_404=False)

    @staticmethod
    def _backoff(attempt: int) -> float:
        return min(30.0, (2 ** attempt) * 0.75) + random.uniform(0, 0.5)

    @staticmethod
    def _retry_after(resp: httpx.Response) -> float | None:
        v = resp.headers.get("retry-after")
        if not v:
            return None
        try:
            return min(30.0, max(0.5, float(v)))
        except ValueError:
            return None
