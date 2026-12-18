"""Command line interface.

    python -m dealbot run       [--config PATH] [--state-dir DIR] [--dry-run] [--merchants a,b] [--manual]
    python -m dealbot validate  [--config PATH]        # config, secrets, adapters and Telegram checks
    python -m dealbot chat-ids                         # list chats the bot has seen (to find chat ids)
    python -m dealbot stats     [--state-dir DIR]      # database summary
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from . import __version__
from .config import GROUPS, ConfigError, load_config
from .logging_setup import setup_logging


def _args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="dealbot", description="Indian shopping deal finder -> Telegram")
    p.add_argument("command", choices=["run", "validate", "chat-ids", "stats"])
    p.add_argument("--config", default=os.environ.get("DEALBOT_CONFIG", "config/config.yaml"))
    p.add_argument("--state-dir", default=None)
    p.add_argument("--dry-run", action="store_true", help="evaluate and log messages without sending")
    p.add_argument("--merchants", default="", help="comma separated merchant keys to run (default: all enabled)")
    p.add_argument("--manual", action="store_true", help="manual run (bypasses budget throttling, not hard limit)")
    p.add_argument("--max-runtime", type=int, default=None, help="override app.max_runtime_seconds")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    a = _args(sys.argv[1:] if argv is None else argv)
    if a.command == "chat-ids":
        setup_logging("INFO")
        return asyncio.run(_chat_ids())
    try:
        cfg = load_config(a.config)
    except ConfigError as e:
        setup_logging("INFO")
        logging.getLogger("dealbot").error("%s", e)
        return 2
    if a.dry_run:
        cfg.app.dry_run = True
    if a.max_runtime:
        cfg.app.max_runtime_seconds = a.max_runtime
    state_dir = Path(a.state_dir or cfg.storage.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(cfg.app.log_level, state_dir / "logs" / "dealbot.log" if a.command == "run" else None)
    log = logging.getLogger("dealbot")
    log.info("dealbot %s - %s", __version__, a.command)

    if a.command == "validate":
        return asyncio.run(_validate(cfg))
    if a.command == "stats":
        return _stats(cfg, state_dir)

    from .pipeline import Pipeline
    only = {m.strip() for m in a.merchants.split(",") if m.strip()} or None
    manual = a.manual or os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    try:
        summary = asyncio.run(Pipeline(cfg, state_dir, only=only, manual=manual).run())
    except Exception:
        log.exception("run failed")
        return 1
    return 0 if not any(e.startswith("state save failed") for e in summary.errors) else 1


async def _validate(cfg) -> int:
    from .merchants import REGISTRY, UNSUPPORTED
    from .telegram import TelegramNotifier
    log = logging.getLogger("dealbot.validate")
    ok = True
    log.info("configuration OK: %s", cfg.source_path)
    log.info("deal rules: min discount %.0f%%, cooldown %d min, max %d notifications/run, dry_run=%s",
             cfg.deals.min_discount_percent, cfg.deals.cooldown_minutes, cfg.deals.max_notifications_per_run,
             cfg.app.dry_run)
    for key, m in cfg.merchants.items():
        en = m.get("enabled", False)
        if key in UNSUPPORTED:
            log.info("  %-18s unsupported%s: %s", key, " (enabled in config - will be ignored)" if en else "",
                     UNSUPPORTED[key]["reason"][:110])
            continue
        cls = REGISTRY.get(key)
        if cls is None:
            log.error("  %-18s no adapter with this key", key)
            ok = False
            continue
        probs = cls.config_problems(m)
        state = "enabled" if en and not probs else ("enabled but NOT READY" if en else "disabled")
        extra = f" ({len(m.get('stores', []))} stores)" if key == "shopify" else ""
        log.info("  %-18s %s%s%s", key, state, extra, f": {'; '.join(probs)}" if probs else "")
    locs = cfg.enabled_locations()
    log.info("locations enabled: %s", ", ".join(f"{l.id} ({l.label})" for l in locs) or "none")

    token = os.environ.get(cfg.telegram.bot_token_env, "").strip()
    if not token:
        log.warning("%s not set - notifications cannot be sent (dry-run still works)", cfg.telegram.bot_token_env)
        return 0 if ok else 1
    n = TelegramNotifier(token)
    try:
        me = await n.get_me()
        if not me.get("ok"):
            log.error("Telegram token rejected: %s", me.get("description"))
            return 1
        log.info("Telegram bot OK: @%s", me["result"].get("username"))
        for g in GROUPS:
            gc = cfg.telegram.groups.get(g)
            cid = os.environ.get(gc.chat_id_env, "").strip() if gc else ""
            if not cid:
                log.warning("  group %-15s %s not set", g, gc.chat_id_env if gc else "?")
                continue
            info = await n.get_chat(cid)
            if info.get("ok"):
                r = info["result"]
                log.info("  group %-15s OK: %s (%s)", g, r.get("title") or r.get("username"), r.get("type"))
            else:
                ok = False
                log.error("  group %-15s cannot access chat: %s", g, info.get("description"))
    finally:
        await n.aclose()
    return 0 if ok else 1


async def _chat_ids() -> int:
    from .telegram import TelegramNotifier
    log = logging.getLogger("dealbot")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        log.error("set TELEGRAM_BOT_TOKEN first")
        return 2
    n = TelegramNotifier(token)
    try:
        data = await n.get_updates()
    finally:
        await n.aclose()
    if not data.get("ok"):
        log.error("getUpdates failed: %s", data.get("description"))
        return 1
    seen = {}
    for u in data.get("result", []):
        for k in ("message", "channel_post", "my_chat_member"):
            chat = (u.get(k) or {}).get("chat")
            if chat:
                seen[chat["id"]] = (chat.get("title") or chat.get("username") or "", chat.get("type"))
    if not seen:
        print("No chats found. Add the bot to your group/channel, post a message there, then run this again.")
    for cid, (title, typ) in seen.items():
        print(f"{cid}\t{typ}\t{title}")
    return 0


def _stats(cfg, state_dir: Path) -> int:
    from . import state as st
    from .db import Database
    from .timeutil import to_ist
    work, how = st.restore(state_dir, cfg.storage.db_file)
    if how.startswith("fresh"):
        print("no saved state yet")
        return 0
    db = Database(work)
    print("tables:", db.counts())
    used, runs = db.month_usage(int(__import__("time").time()))
    print(f"runs this month: {runs}, billed minutes (estimated): {used}")
    print("\nlast notifications:")
    for r in db.conn.execute("SELECT n.notified_at, n.tg_group, n.deal_type, n.status, n.effective_price, p.name, "
                             "n.merchant FROM notifications n LEFT JOIN products p ON p.id=n.product_id "
                             "ORDER BY n.id DESC LIMIT 15"):
        print(f"  {to_ist(r[0])} {r[1]:<14} {r[2]:<11} {r[3]:<9} ₹{r[4] or 0:>9,.0f}  {(r[5] or '')[:60]} ({r[6]})")
    print("\nproducts per merchant:")
    for r in db.conn.execute("SELECT merchant_name, COUNT(*), SUM(available) FROM products GROUP BY merchant_name "
                             "ORDER BY 2 DESC"):
        print(f"  {r[0]:<28} {r[1]:>6} ({r[2]} in stock)")
    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
