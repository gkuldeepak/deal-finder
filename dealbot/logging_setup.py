"""Logging with automatic masking of secrets (bot token, chat ids, API credentials)."""
from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path

SECRET_ENV_NAMES = (
    "TELEGRAM_BOT_TOKEN", "ONLINE_SHOPPING_CHAT_ID", "QUICK_COMMERCE_CHAT_ID", "ADMIN_CHAT_ID",
    "AMAZON_CREATORS_CREDENTIAL_ID", "AMAZON_CREATORS_CREDENTIAL_SECRET", "AMAZON_PARTNER_TAG",
    "FLIPKART_AFFILIATE_ID", "FLIPKART_AFFILIATE_TOKEN", "DEALBOT_LOCATIONS_JSON", "GITHUB_TOKEN",
)
_TOKEN_RE = re.compile(r"bot\d{6,}:[A-Za-z0-9_-]{20,}")


class SecretMaskingFilter(logging.Filter):
    def __init__(self, extra_names: tuple[str, ...] = ()):
        super().__init__()
        vals = []
        for name in SECRET_ENV_NAMES + extra_names:
            v = os.environ.get(name, "").strip()
            if len(v) >= 4:
                vals.append(v)
        # longest first so substrings don't leave fragments
        self.secrets = sorted(set(vals), key=len, reverse=True)

    def mask(self, text: str) -> str:
        for s in self.secrets:
            text = text.replace(s, "***")
        return _TOKEN_RE.sub("bot***", text)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # pragma: no cover - malformed log call
            return True
        masked = self.mask(msg)
        if masked != msg:
            record.msg, record.args = masked, ()
        return True


def setup_logging(level: str, log_file: Path | None = None) -> SecretMaskingFilter:
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level.upper())
    mask = SecretMaskingFilter()
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%dT%H:%M:%SZ")
    import time as _t
    fmt.converter = _t.gmtime  # UTC in logs

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    sh.addFilter(mask)
    root.addHandler(sh)
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(fmt)
        fh.addFilter(mask)
        root.addHandler(fh)
    # httpx logs full URLs (which for Telegram contain the bot token) at INFO: keep them quiet.
    for noisy in ("httpx", "httpcore", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return mask
