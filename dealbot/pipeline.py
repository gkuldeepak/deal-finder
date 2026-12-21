"""One execution: restore state -> discover -> price -> verify -> qualify -> dedupe -> revalidate -> notify ->
persist."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from dataclasses import dataclass
from pathlib import Path

from . import state as state_mod
from .categories import normalize_category
from .config import GROUPS, Config
from .db import Database
from .dedupe import canonical_key, collapse_best, in_cooldown
from .history import compute_stats
from .http import HttpClient, MerchantUnavailable
from .leads import MK_PREVIEW, MK_RESOLVE, SUMMARY_NAME as LEADS_NAME, LeadReader
from .merchants import REGISTRY, UNSUPPORTED, AdapterContext, MerchantAdapter
from .models import Deal, ProductSnapshot
from .normalize import canonical_id, clean_url
from .offers import compute_price, config_offers_for, offers_from_config
from .qualify import REJECT_INVALID, REJECT_OOS, qualify
from .scheduling import decide, next_interval
from .summary import RunSummary
from .telegram import TelegramNotifier, chat_ref, format_message
from .timeutil import DAY, Deadline, now_ts, to_ist
from .verify import discount_pct, reference_price

log = logging.getLogger("dealbot")
_KEEP_PARAMS = ("variant", "pid", "tag", "affid")


@dataclass
class Evaluation:
    deal: Deal | None
    reason: str
    interval: int


class Pipeline:
    def __init__(self, cfg: Config, state_dir: Path, *, only: set[str] | None = None, manual: bool = False):
        self.cfg = cfg
        self.state_dir = state_dir
        self.only = only
        self.manual = manual
        self.now = now_ts()
        self.deadline = Deadline(cfg.app.max_runtime_seconds)
        self.summary = RunSummary(started_at=self.now, dry_run=cfg.app.dry_run)
        self.cfg_offers = offers_from_config(cfg.offers)
        self.candidates: dict[int, Deal] = {}
        self.adapters: list[MerchantAdapter] = []
        self.by_mk: dict[str, MerchantAdapter] = {}
        self.db: Database | None = None

    # ------------------------------------------------------------------------------------------
    async def run(self) -> RunSummary:
        work, how = state_mod.restore(self.state_dir, self.cfg.storage.db_file)
        self.summary.state = how
        self.db = db = Database(work)
        if not db.integrity_ok():
            raise RuntimeError("working database failed integrity check")
        try:
            decision = decide(db, self.cfg.budget, self.cfg.scan, self.now, forced=self.manual)
            self.summary.budget = decision.reason
            log.info("budget: %s (used %d min this month)", decision.reason, decision.used_minutes)
            if not decision.run:
                self.summary.mode = "skipped"
                return self.summary
            await self._full_run()
            self._maintenance()
            return self.summary
        finally:
            self._finish()

    async def _full_run(self) -> None:
        cfg = self.cfg
        http = HttpClient(self.db, user_agent=cfg.user_agent(), timeout=cfg.scan.request_timeout_seconds,
                          max_retries=cfg.scan.max_retries, max_concurrency=cfg.scan.max_concurrency,
                          default_rate=cfg.scan.default_rate_limit_per_second,
                          breaker_threshold=cfg.scan.circuit_breaker_threshold,
                          breaker_cooldown_s=cfg.scan.circuit_breaker_cooldown_minutes * 60,
                          respect_robots=cfg.scan.respect_robots_txt)
        self.http = http
        try:
            self._build_adapters(http)
            self.db.begin()
            await asyncio.gather(*(self._discover(a) for a in self.adapters), self._leads(http))
            self.db.commit()
            self.db.begin()
            await asyncio.gather(*(self._refresh_due(a) for a in self.adapters if not a.refresh_via_discovery))
            self.db.commit()
            await self._notify()
        finally:
            self.db.commit()
            for mk, st in http.stats.items():
                ms = self.summary.m(self._mname(mk))
                ms.requests += st.requests
                ms.ok += st.ok
                ms.failures += st.failures
                ms.blocked += st.blocked
                if http.is_open(mk):
                    ms.status = "circuit open"
                elif st.rate_limited:
                    ms.status = "rate limited"
                    ms.note = "HTTP 429 - resumes next run"
                if st.errors and not ms.note:
                    ms.note = "; ".join(dict.fromkeys(st.errors))[:200]
            # active merchants that were not due this run: show them as waiting, not missing
            for a in self.adapters:
                for mk in a.merchant_keys():
                    if mk in http.stats:
                        continue
                    ms = self.summary.m(self._mname(mk))
                    nxt = self.db.source_get(mk).get("next_scan") or 0
                    if http.is_open(mk):
                        ms.status, ms.note = "circuit open", "paused after repeated failures"
                    elif nxt > self.now:
                        ms.status, ms.note = "waiting", f"not due; next scan after {to_ist(nxt)}"
                    else:
                        ms.status, ms.note = "waiting", "due - queued for the next run (time budget or rate limit)"
            await http.aclose()
            await self._admin_alert()

    async def _admin_alert(self) -> None:
        """Operational problems go only to the optional ADMIN_CHAT_ID, never to the shopping groups
        (at most one alert every 6 hours)."""
        cfg, sm = self.cfg, self.summary
        token = os.environ.get(cfg.telegram.bot_token_env, "").strip()
        admin = os.environ.get(cfg.telegram.admin_chat_id_env, "").strip()
        if not token or not admin or cfg.app.dry_run:
            return
        problems = [f"{n}: {m.status} {m.note[:120]}" for n, m in sm.merchants.items()
                    if m.status == "circuit open" or m.blocked]
        problems += sm.errors[:5]
        if sm.send_failed:
            problems.append(f"{sm.send_failed} Telegram send failure(s)")
        last = int(self.db.meta_get("last_admin_alert") or 0)
        if not problems or now_ts() - last < 6 * 3600:
            return
        n = TelegramNotifier(token)
        try:
            text = "⚠️ Deal finder issues\n" + "\n".join(f"• {p}" for p in problems[:10])
            res = await n.send(admin, text.replace("<", "‹").replace(">", "›"))
            if res.ok:
                self.db.meta_set("last_admin_alert", str(now_ts()))
        finally:
            await n.aclose()

    # ---- adapters -----------------------------------------------------------------------------
    def _build_adapters(self, http: HttpClient) -> None:
        ctx = AdapterContext(self.cfg, http, self.db, self.deadline, self.now)
        for key, mcfg in self.cfg.merchants.items():
            if self.only and key not in self.only:
                continue
            enabled = bool(mcfg.get("enabled", False))
            if key in UNSUPPORTED:
                ms = self.summary.m(UNSUPPORTED[key]["name"])
                ms.status, ms.note = "unsupported", UNSUPPORTED[key]["reason"][:200]
                if enabled:
                    log.warning("%s cannot be enabled: %s", key, UNSUPPORTED[key]["reason"])
                continue
            cls = REGISTRY.get(key)
            if not enabled:
                if cls is not None:
                    ms = self.summary.m(cls.display_name)
                    probs = cls.config_problems(mcfg)
                    ms.status = "disabled"
                    ms.note = ("enable in config/config.yaml" +
                               ("; needs secrets: " + ", ".join(p.split(": ")[-1] for p in probs) if probs else ""))[:200]
                continue
            if cls is None:
                self.summary.errors.append(f"merchants.{key}: no adapter registered with this key")
                continue
            problems = cls.config_problems(mcfg)
            if problems:
                ms = self.summary.m(cls.display_name)
                ms.status, ms.note = "disabled", "; ".join(problems)[:200]
                log.warning("%s disabled: %s", key, "; ".join(problems))
                continue
            try:
                a = cls(ctx, mcfg)
            except Exception as e:  # bad merchant config must not stop the others
                self.summary.errors.append(f"{key}: {type(e).__name__}: {e}")
                continue
            a.configure_rate_limits()
            self.adapters.append(a)
            for mk in a.merchant_keys():
                self.by_mk[mk] = a
        log.info("active adapters: %s", ", ".join(a.key for a in self.adapters) or "none")

    def _mname(self, mk: str) -> str:
        if mk in (MK_PREVIEW, MK_RESOLVE):
            return LEADS_NAME
        a = self.by_mk.get(mk)
        if a is None:
            return mk
        if a.key == "shopify":
            store = getattr(a, "_by_key", {}).get(mk)
            return f"{store['name']} (Shopify)" if store else mk
        return a.display_name

    async def _discover(self, a: MerchantAdapter) -> None:
        budget = self.deadline.remaining() - 60
        if budget <= 0:
            return
        try:
            await asyncio.wait_for(a.discover(self._emit), timeout=budget)
        except asyncio.TimeoutError:
            log.warning("%s: discovery stopped at the execution time budget", a.key)
        except MerchantUnavailable as e:
            log.warning("%s", e)
            self.summary.m(a.display_name).note = str(e)[:200]
        except Exception as e:  # isolate merchant failures
            log.exception("%s discovery failed", a.key)
            self.summary.errors.append(f"{a.key}: {type(e).__name__}: {e}")
        finally:
            self.db.commit()
            self.db.begin()

    async def _leads(self, http: HttpClient) -> None:
        lc = self.cfg.leads
        if not lc.enabled or (self.only and "leads" not in self.only):
            return
        try:
            reader = LeadReader(lc, http, self.db, self.now, self.deadline, self.adapters, self._emit, self.summary)
            await asyncio.wait_for(reader.run(), timeout=max(1, self.deadline.remaining() - 60))
        except asyncio.TimeoutError:
            log.warning("leads: stopped at the execution time budget")
        except Exception as e:
            log.exception("lead reader failed")
            self.summary.errors.append(f"leads: {type(e).__name__}: {e}")

    async def _refresh_due(self, a: MerchantAdapter) -> None:
        limit = int(a.mcfg.get("refresh_per_run", 50))
        for mk in a.merchant_keys():
            rows = self.db.products_due(mk, self.now, limit)
            if not rows:
                continue
            try:
                await asyncio.wait_for(a.refresh_many(rows, self._emit), timeout=max(1, self.deadline.remaining() - 60))
            except asyncio.TimeoutError:
                log.warning("%s: refresh stopped at the execution time budget", a.key)
            except MerchantUnavailable as e:
                log.warning("%s", e)
            except Exception as e:
                log.exception("%s refresh failed", a.key)
                self.summary.errors.append(f"{a.key} refresh: {type(e).__name__}: {e}")

    # ---- per-product processing ---------------------------------------------------------------
    def _emit(self, snap: ProductSnapshot) -> int:
        try:
            ev = self._evaluate(snap, record=True)
        except Exception as e:
            log.debug("invalid snapshot from %s: %s", snap.merchant_key, e, exc_info=True)
            self.summary.invalid_rejected += 1
            return self.cfg.scan.product_check_max_minutes * 60
        return ev.interval

    def _evaluate(self, snap: ProductSnapshot, *, record: bool, history_before: int | None = None) -> Evaluation:
        cfg, db, now, sm = self.cfg, self.db, now_ts(), self.summary
        if snap.selling_price <= 0 or not snap.name or not snap.url.startswith("http"):
            sm.invalid_rejected += 1
            return Evaluation(None, REJECT_INVALID, cfg.scan.product_check_max_minutes * 60)
        category = normalize_category(snap.category_raw, snap.name, snap.extra.get("category_hint"))
        if not cfg.category_enabled(category):
            sm.category_filtered += 1
            return Evaluation(None, "category_disabled", cfg.scan.product_check_max_minutes * 60)
        cfg_offers = config_offers_for(snap, category, self.cfg_offers)
        if record and not snap.offers and not cfg_offers and not snap.extra.get("lead"):
            fast = self._fast_path(snap, now)
            if fast is not None:
                return fast
        url = clean_url(snap.url, keep=_KEEP_PARAMS)
        canon = canonical_id(gtin=snap.gtin, asin=snap.asin, brand=snap.brand, model=snap.model, name=snap.name,
                             variant_text=snap.variant_title or "", fallback=snap.product_key)
        pid, is_new = db.upsert_product(snap, canon, category, url, now)
        snap.url = url
        if record:
            ms = sm.m(self._mname(snap.merchant_key))
            ms.scanned += 1
            sm.scanned += 1
            if is_new:
                ms.new += 1
                sm.discovered_new += 1

        offers = list(snap.offers) + cfg_offers
        pb = compute_price(snap, offers, now, cfg.deals.count_cashback_in_effective_price)
        q = snap.extra.get("price_qualifier")
        if q:  # whole price is conditional (e.g. Prime-exclusive deal)
            pb.conditional_price, pb.conditional_qualifier = pb.effective_price, q

        since = now - 400 * DAY
        rows, daily = db.history(pid, since)
        if history_before is not None:
            rows = [r for r in rows if r.recorded_at < history_before]
        stats = compute_stats(rows, daily, now, cfg.deals.verification.reference_window_days)
        market = db.market_prices(canon, snap.group, snap.merchant_key, now)
        ref = reference_price(snap.listed_price, stats, market, cfg.deals.verification)
        ckey = canonical_key(canon, snap.group, snap.location_id)
        deal, reason = qualify(snap, pb, stats, ref, cfg.deals, product_id=pid, canonical_key=ckey, category=category)
        if record:
            changed = db.record_observation(pid, snap, pb, discount_pct(ref.price, pb.effective_price), now)
            if snap.offers:
                db.record_offers(pid, snap.offers, now)
            if changed and not is_new:
                sm.price_changes += 1
            row = db.get_product_by_id(pid)
            db.mark_evaluated(pid, now)
            interval = next_interval(row["check_interval"], changed and not is_new, deal is not None, cfg.scan)
            db.set_schedule(pid, interval, now + interval, now + 6 * 3600 if deal else None)
            if deal is not None:
                prev = self.candidates.get(pid)
                if prev is None:
                    sm.qualifying += 1
                    sm.deal_types[deal.deal_type] += 1
                    sm.m(self._mname(snap.merchant_key)).deals += 1
                self.candidates[pid] = deal
            elif reason == REJECT_OOS:
                sm.out_of_stock_rejected += 1
            elif reason == REJECT_INVALID:
                sm.invalid_rejected += 1
        else:
            interval = 0
        return Evaluation(deal, reason, interval)

    _FULL_EVAL_EVERY = 6 * 3600

    def _fast_path(self, snap: ProductSnapshot, now: int) -> Evaluation | None:
        """Price, listed price and stock identical to the last observation, no active deal and evaluated
        recently: an unchanged price cannot be a new low, so just extend the history interval."""
        row = self.db.get_product(snap.product_key)
        if row is None or row["last_price"] is None:
            return None
        same = (abs(row["last_price"] - snap.selling_price) <= 0.005
                and ((row["last_listed"] is None and snap.listed_price is None) or
                     (row["last_listed"] is not None and snap.listed_price is not None
                      and abs(row["last_listed"] - snap.listed_price) <= 0.005))
                and bool(row["available"]) == snap.in_stock)
        stale = (row["evaluated_at"] or 0) < now - self._FULL_EVAL_EVERY - (row["id"] % 7200)  # jittered
        if not same or (row["deal_active_until"] or 0) > now or stale:
            return None
        self.db.touch(row["id"], now)
        interval = next_interval(row["check_interval"], False, False, self.cfg.scan)
        self.db.set_schedule(row["id"], interval, now + interval)
        sm = self.summary
        sm.scanned += 1
        sm.m(self._mname(snap.merchant_key)).scanned += 1
        return Evaluation(None, "unchanged", interval)

    # ---- notifications ------------------------------------------------------------------------
    async def _notify(self) -> None:
        cfg, db, sm = self.cfg, self.db, self.summary
        deals, collapsed = collapse_best(list(self.candidates.values()))
        sm.duplicates_prevented += collapsed
        fresh = []
        for d in deals:
            if in_cooldown(db, d, self.now, cfg.deals.cooldown_minutes):
                sm.cooldown_skipped += 1
            else:
                fresh.append(d)
        fresh.sort(key=lambda d: d.score, reverse=True)
        if not fresh:
            log.info("no new deals to notify")
            return

        token = os.environ.get(cfg.telegram.bot_token_env, "").strip()
        chats = {}
        for g in GROUPS:
            gc = cfg.telegram.groups.get(g)
            cid = os.environ.get(gc.chat_id_env, "").strip() if gc and gc.enabled else ""
            if cid:
                chats[g] = cid
        notifier = TelegramNotifier(token, send_interval=cfg.telegram.send_interval_seconds,
                                    disable_preview=cfg.telegram.disable_web_page_preview) if token else None
        if not cfg.app.dry_run and notifier is None:
            log.error("%s is not set: cannot send notifications", cfg.telegram.bot_token_env)
            sm.errors.append("Telegram bot token missing")

        sent_total = 0
        per_merchant: dict[str, int] = {}
        try:
            for d in fresh:
                if sent_total >= cfg.deals.max_notifications_per_run:
                    sm.capped += 1
                    continue
                mk = d.snapshot.merchant_key
                if per_merchant.get(mk, 0) >= cfg.deals.max_notifications_per_merchant_per_run:
                    sm.capped += 1
                    continue
                if self.deadline.expired(reserve=20):
                    sm.capped += 1
                    continue
                final = await self._revalidate(d)
                if final is None:
                    sm.revalidation_rejected += 1
                    continue
                if in_cooldown(db, final, now_ts(), cfg.deals.cooldown_minutes):
                    sm.cooldown_skipped += 1
                    continue
                loc = cfg.location(final.location_id) if final.location_id else None
                text = format_message(final, loc.label if loc else None)
                group = final.snapshot.group
                chat = chats.get(group)
                if cfg.app.dry_run:
                    log.info("[dry-run] would send to %s:\n%s", group, text)
                    status, mid, err = "dry_run", None, None
                elif notifier is None or not chat:
                    log.warning("no chat configured for group %s; skipping %s", group, final.snapshot.name[:60])
                    continue
                else:
                    res = await notifier.send(chat, text)
                    status, mid, err = ("delivered" if res.ok else "failed"), res.message_id, res.error
                    if not res.ok:
                        log.error("Telegram send failed (%s): %s", group, err)
                        sm.send_failed += 1
                db.add_notification(canonical_key=final.canonical_key, product_key=final.snapshot.product_key,
                                    product_id=final.product_id, group=group, chat_ref=chat_ref(chat) if chat else "",
                                    merchant=final.snapshot.merchant_name, location_id=final.location_id,
                                    now=now_ts(), price=final.price, deal_type=final.deal_type, status=status,
                                    message_id=mid, error=err)
                db.commit()   # persist immediately so a crash cannot cause a resend
                if status in ("delivered", "dry_run"):
                    sent_total += 1
                    per_merchant[mk] = per_merchant.get(mk, 0) + 1
                    if status == "delivered":
                        sm.sent += 1
                        sm.m(self._mname(mk)).sent += 1
                    log.info("%s %s deal: %s @ ₹%.0f (%s, ref %s ₹%s)", status, final.deal_type,
                             final.snapshot.display_name[:70], final.price, final.snapshot.merchant_name,
                             final.reference_kind, final.reference_price)
        finally:
            if notifier:
                await notifier.aclose()

    async def _revalidate(self, d: Deal) -> Deal | None:
        """Re-fetch price, stock and offers right before sending; the deal must still qualify."""
        a = self.by_mk.get(d.snapshot.merchant_key)
        row = self.db.get_product_by_id(d.product_id)
        if a is None or row is None:
            return None
        try:
            fresh = await a.refresh(row)
        except MerchantUnavailable:
            return None
        except Exception as e:
            log.warning("revalidation error for %s: %s", d.snapshot.name[:60], e)
            return None
        if fresh is None or not fresh.in_stock:
            if fresh is None:
                self.db.mark_unavailable(d.product_id, now_ts())
            self.summary.out_of_stock_rejected += 1
            return None
        # keep listing-derived context that single-product endpoints may not return
        fresh.location_id = fresh.location_id or d.snapshot.location_id
        fresh.offers = fresh.offers or d.snapshot.offers
        if fresh.listed_price is None:
            fresh.listed_price = d.snapshot.listed_price
        if not fresh.category_raw:
            fresh.category_raw = d.snapshot.category_raw
        fresh.extra = {**d.snapshot.extra, **fresh.extra}
        self.db.begin()
        ev = self._evaluate(fresh, record=False, history_before=self.now)
        self.db.commit()
        if ev.deal is None:
            return None
        if ev.deal.price > d.price * 1.01:
            return None   # price went up since discovery
        return ev.deal

    # ---- housekeeping -------------------------------------------------------------------------
    def _maintenance(self) -> None:
        db, st = self.db, self.cfg.storage
        last = int(db.meta_get("last_maintenance") or 0)
        if self.now - last >= 6 * 3600:
            res = db.maintenance(self.now, st.raw_history_days, st.keep_run_summaries, st.keep_notifications_days)
            db.meta_set("last_maintenance", str(self.now))
            log.info("maintenance: %s", res)
        runs = int(db.meta_get("runs_since_vacuum") or 0) + 1
        if runs >= st.vacuum_every_runs:
            db.vacuum()
            runs = 0
        db.meta_set("runs_since_vacuum", str(runs))

    def _finish(self) -> None:
        sm = self.summary
        sm.duration_s = round(self.deadline.elapsed(), 1)
        billed = max(1, math.ceil((sm.duration_s + self.cfg.budget.overhead_seconds_per_run) / 60))
        if self.db is not None:
            try:
                self.db.commit()
                self.db.add_run(sm.started_at, now_ts(), sm.duration_s, billed, sm.mode, sm.to_dict())
                self.db.close()
            except Exception as e:
                log.error("could not record run: %s", e)
        try:
            work = state_mod.work_path(self.state_dir, self.cfg.storage.db_file)
            sm.db_size_bytes = state_mod.save(work, self.state_dir)
        except Exception as e:
            log.error("STATE NOT SAVED: %s", e)
            sm.errors.append(f"state save failed: {e}")
            raise
        self._write_reports()

    def _write_reports(self) -> None:
        sm = self.summary
        md = sm.to_markdown()
        log.info("run summary: scanned=%d new=%d deals=%d sent=%d dup_prevented=%d duration=%.1fs",
                 sm.scanned, sm.discovered_new, sm.qualifying, sm.sent,
                 sm.duplicates_prevented + sm.cooldown_skipped, sm.duration_s)
        path = os.environ.get("GITHUB_STEP_SUMMARY")
        if path:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(md)
        jl = self.state_dir / "runs.jsonl"
        lines = jl.read_text(encoding="utf-8").splitlines()[-499:] if jl.exists() else []
        lines.append(json.dumps(sm.to_dict(), separators=(",", ":"), default=str))
        jl.write_text("\n".join(lines) + "\n", encoding="utf-8")
        (self.state_dir / "last_run.md").write_text(md, encoding="utf-8")
