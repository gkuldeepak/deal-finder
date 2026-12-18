"""Telegram Bot API notifier (groups and channels), with rate limiting and retry_after handling."""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import time
from dataclasses import dataclass

import httpx

from .models import Deal

log = logging.getLogger(__name__)
API = "https://api.telegram.org/bot{token}/{method}"


@dataclass
class SendResult:
    ok: bool
    message_id: int | None = None
    error: str | None = None


def chat_ref(chat_id: str) -> str:
    """Non-reversible reference stored in the (possibly public) state DB instead of the raw chat id."""
    return hashlib.sha256(chat_id.encode()).hexdigest()[:12]


def format_message(deal: Deal, location_label: str | None = None) -> str:
    s = deal.snapshot
    name = s.display_name
    if len(name) > 180:
        name = name[:177].rstrip() + "…"
    if deal.conditional and deal.qualifier:
        name = f"{name} (offer price: {deal.qualifier})"
    merchant = s.merchant_name + (f" ({location_label})" if location_label else "")
    e = html.escape
    return (f"🛍️ <b>Product:</b> {e(name)}\n"
            f"📂 <b>Category:</b> {e(deal.category)}\n"
            f"🏪 <b>Merchant:</b> {e(merchant)}\n"
            f"🔗 <b>URL:</b> {e(s.url, quote=False)}")


class TelegramNotifier:
    def __init__(self, token: str, *, send_interval: float = 3.5, disable_preview: bool = False,
                 timeout: float = 20.0):
        self.token = token
        self.send_interval = send_interval
        self.disable_preview = disable_preview
        self._last_sent: dict[str, float] = {}
        self.client = httpx.AsyncClient(timeout=timeout)

    async def aclose(self) -> None:
        await self.client.aclose()

    async def _call(self, method: str, payload: dict, attempts: int = 4) -> dict:
        url = API.format(token=self.token, method=method)
        last_err = "unknown error"
        for attempt in range(attempts):
            try:
                r = await self.client.post(url, json=payload)
            except httpx.HTTPError as e:
                last_err = type(e).__name__
                await asyncio.sleep(2 ** attempt)
                continue
            try:
                data = r.json()
            except ValueError:
                data = {"ok": False, "description": f"HTTP {r.status_code}"}
            if data.get("ok"):
                return data
            if r.status_code == 429:
                wait = float((data.get("parameters") or {}).get("retry_after", 5))
                log.warning("Telegram rate limit: retrying after %.0fs", wait)
                await asyncio.sleep(min(wait + 0.5, 120))
                continue
            if r.status_code >= 500:
                last_err = f"HTTP {r.status_code}"
                await asyncio.sleep(2 ** attempt)
                continue
            # 400 / 401 / 403: permanent (bad chat id, bot not admin, kicked, bad token)
            return data
        return {"ok": False, "description": last_err}

    async def send(self, chat_id: str, text: str) -> SendResult:
        gap = self.send_interval - (time.monotonic() - self._last_sent.get(chat_id, 0))
        if gap > 0:
            await asyncio.sleep(gap)
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                   "link_preview_options": {"is_disabled": self.disable_preview}}
        data = await self._call("sendMessage", payload)
        self._last_sent[chat_id] = time.monotonic()
        if data.get("ok"):
            return SendResult(True, (data.get("result") or {}).get("message_id"))
        return SendResult(False, None, str(data.get("description", "send failed"))[:200])

    async def get_me(self) -> dict:
        return await self._call("getMe", {}, attempts=2)

    async def get_chat(self, chat_id: str) -> dict:
        return await self._call("getChat", {"chat_id": chat_id}, attempts=2)

    async def get_updates(self) -> dict:
        return await self._call("getUpdates", {"allowed_updates": ["message", "channel_post", "my_chat_member"]},
                                attempts=2)
