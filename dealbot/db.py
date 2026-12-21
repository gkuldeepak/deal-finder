"""SQLite persistence: products, change-based price history, daily aggregates, offers, notifications,
per-source scan state, circuit breakers and run summaries."""
from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from .history import DailyRow, HistRow
from .models import Offer, PriceBreakdown, ProductSnapshot
from .timeutil import DAY, month_start_ts

log = logging.getLogger(__name__)
SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY,
  product_key TEXT NOT NULL UNIQUE,
  canonical_id TEXT NOT NULL,
  merchant_key TEXT NOT NULL,
  merchant_name TEXT NOT NULL,
  tg_group TEXT NOT NULL,
  merchant_product_id TEXT NOT NULL,
  variant_id TEXT,
  name TEXT NOT NULL,
  brand TEXT,
  category TEXT,
  url TEXT NOT NULL,
  variant TEXT,
  location_id TEXT,
  gtin TEXT, asin TEXT, sku TEXT,
  refresh_ref TEXT,
  available INTEGER NOT NULL DEFAULT 1,
  first_seen INTEGER NOT NULL,
  last_checked INTEGER NOT NULL,
  last_changed INTEGER,
  next_check INTEGER NOT NULL DEFAULT 0,
  check_interval INTEGER NOT NULL DEFAULT 900,
  last_price REAL, last_effective REAL, last_listed REAL,
  lowest_effective REAL, lowest_at INTEGER, highest_effective REAL,
  obs_count INTEGER NOT NULL DEFAULT 0,
  change_count INTEGER NOT NULL DEFAULT 0,
  deal_active_until INTEGER,
  evaluated_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_products_canon ON products(canonical_id, tg_group);
CREATE INDEX IF NOT EXISTS idx_products_due ON products(merchant_key, next_check);
CREATE TABLE IF NOT EXISTS price_history(
  id INTEGER PRIMARY KEY,
  product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  listed REAL, selling REAL NOT NULL, coupon_disc REAL, bank_disc REAL, cashback REAL,
  effective REAL NOT NULL, conditional REAL, adv_disc REAL, ver_disc REAL,
  in_stock INTEGER NOT NULL, recorded_at INTEGER NOT NULL, last_seen_at INTEGER NOT NULL,
  observations INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_hist_product ON price_history(product_id, recorded_at);
CREATE TABLE IF NOT EXISTS price_daily(
  product_id INTEGER NOT NULL, day INTEGER NOT NULL, min_eff REAL, max_eff REAL, avg_eff REAL, avg_sell REAL,
  in_stock INTEGER, observations INTEGER, PRIMARY KEY(product_id, day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS offers(
  offer_id TEXT NOT NULL, product_id INTEGER NOT NULL, kind TEXT, title TEXT, coupon_code TEXT, bank TEXT,
  card_type TEXT, percent REAL, flat REAL, min_order REAL, max_discount REAL, conditions TEXT,
  expires_at INTEGER, last_seen INTEGER, PRIMARY KEY(offer_id, product_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS notifications(
  id INTEGER PRIMARY KEY,
  canonical_key TEXT NOT NULL, product_key TEXT NOT NULL, product_id INTEGER, tg_group TEXT NOT NULL,
  chat_ref TEXT, merchant TEXT, location_id TEXT, notified_at INTEGER NOT NULL, effective_price REAL,
  deal_type TEXT, status TEXT NOT NULL, message_id INTEGER, error TEXT
);
CREATE INDEX IF NOT EXISTS idx_notif_canon ON notifications(tg_group, canonical_key, notified_at);
CREATE INDEX IF NOT EXISTS idx_notif_pkey ON notifications(product_key, notified_at);
CREATE TABLE IF NOT EXISTS source_state(
  source_key TEXT PRIMARY KEY, last_scan INTEGER, next_scan INTEGER, interval_s INTEGER, etag TEXT,
  last_modified TEXT, body_hash TEXT, unchanged_streak INTEGER DEFAULT 0, cursor TEXT
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS circuit(
  merchant_key TEXT PRIMARY KEY, failures INTEGER DEFAULT 0, open_until INTEGER DEFAULT 0, trips INTEGER DEFAULT 0
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS discovery(
  url TEXT PRIMARY KEY, merchant_key TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0,
  first_seen INTEGER, last_fetched INTEGER, next_fetch INTEGER NOT NULL DEFAULT 0, failures INTEGER DEFAULT 0
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_discovery_due ON discovery(merchant_key, next_fetch);
CREATE TABLE IF NOT EXISTS leads(
  url_hash TEXT PRIMARY KEY, channel TEXT, post_id INTEGER, seen_at INTEGER NOT NULL,
  final_url TEXT, merchant TEXT, status TEXT
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, started_at INTEGER, finished_at INTEGER, duration_s REAL, billed_minutes INTEGER,
  mode TEXT, summary TEXT
);
"""


def _diff(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return (a is None) != (b is None)
    return abs(a - b) > 0.005


class Database:
    def __init__(self, path: Path):
        self.path = path
        self.conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=DELETE")   # single file -> safe to compress & persist
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA temp_store=MEMORY")
        self.conn.executescript(_SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(products)")}
        if "evaluated_at" not in cols:  # forward migration for databases created by older versions
            self.conn.execute("ALTER TABLE products ADD COLUMN evaluated_at INTEGER")
        if self.meta_get("schema_version") is None:
            self.meta_set("schema_version", str(SCHEMA_VERSION))
        self._in_tx = False

    def touch(self, pid: int, now: int) -> None:
        """Unchanged observation: extend the latest history interval without re-evaluating."""
        self.conn.execute("UPDATE price_history SET last_seen_at=?, observations=observations+1 WHERE id="
                          "(SELECT id FROM price_history WHERE product_id=? ORDER BY recorded_at DESC LIMIT 1)",
                          (now, pid))
        self.conn.execute("UPDATE products SET last_checked=?, obs_count=obs_count+1 WHERE id=?", (now, pid))

    def mark_evaluated(self, pid: int, now: int) -> None:
        self.conn.execute("UPDATE products SET evaluated_at=? WHERE id=?", (now, pid))

    # ---- transactions ---------------------------------------------------------------
    def begin(self) -> None:
        if not self._in_tx:
            self.conn.execute("BEGIN")
            self._in_tx = True

    def commit(self) -> None:
        if self._in_tx:
            self.conn.execute("COMMIT")
            self._in_tx = False

    def rollback(self) -> None:
        if self._in_tx:
            self.conn.execute("ROLLBACK")
            self._in_tx = False

    def close(self) -> None:
        self.commit()
        self.conn.close()

    def integrity_ok(self) -> bool:
        try:
            return self.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        except sqlite3.DatabaseError:
            return False

    # ---- meta -------------------------------------------------------------------------
    def meta_get(self, key: str) -> str | None:
        r = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    def meta_set(self, key: str, value: str) -> None:
        self.conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (key, value))

    # ---- products -------------------------------------------------------------------------
    def get_product(self, product_key: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM products WHERE product_key=?", (product_key,)).fetchone()

    def get_product_by_id(self, pid: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()

    def upsert_product(self, s: ProductSnapshot, canonical: str, category: str, url: str, now: int) -> tuple[int, bool]:
        row = self.get_product(s.product_key)
        if row is None:
            cur = self.conn.execute(
                """INSERT INTO products(product_key, canonical_id, merchant_key, merchant_name, tg_group,
                   merchant_product_id, variant_id, name, brand, category, url, variant, location_id, gtin, asin, sku,
                   refresh_ref, available, first_seen, last_checked, next_check)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (s.product_key, canonical, s.merchant_key, s.merchant_name, s.group, s.merchant_product_id,
                 s.variant_id, s.display_name, s.brand, category, url, s.variant_title, s.location_id, s.gtin, s.asin,
                 s.sku, s.refresh_ref, int(s.in_stock), now, now, now))
            return int(cur.lastrowid), True
        self.conn.execute(
            """UPDATE products SET canonical_id=?, merchant_name=?, tg_group=?, name=?, brand=COALESCE(?,brand),
               category=?, url=?, variant=?, gtin=COALESCE(?,gtin), asin=COALESCE(?,asin), sku=COALESCE(?,sku),
               refresh_ref=COALESCE(?,refresh_ref), available=?, last_checked=? WHERE id=?""",
            (canonical, s.merchant_name, s.group, s.display_name, s.brand, category, url, s.variant_title, s.gtin,
             s.asin, s.sku, s.refresh_ref, int(s.in_stock), now, row["id"]))
        return int(row["id"]), False

    def set_schedule(self, pid: int, interval_s: int, next_check: int, deal_active_until: int | None = None) -> None:
        self.conn.execute("UPDATE products SET check_interval=?, next_check=?, "
                          "deal_active_until=COALESCE(?, deal_active_until) WHERE id=?",
                          (interval_s, next_check, deal_active_until, pid))

    def mark_unavailable(self, pid: int, now: int) -> None:
        self.conn.execute("UPDATE products SET available=0, last_checked=? WHERE id=?", (now, pid))

    def products_due(self, merchant_key: str, now: int, limit: int) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            """SELECT * FROM products WHERE merchant_key=? AND next_check<=?
               ORDER BY (COALESCE(deal_active_until,0) > ?) DESC, change_count DESC, next_check ASC LIMIT ?""",
            (merchant_key, now, now, limit)))

    def market_prices(self, canonical: str, group: str, exclude_merchant: str, now: int,
                      max_age_s: int = 2 * DAY) -> list[float]:
        if canonical.startswith("m:"):
            return []
        rows = self.conn.execute(
            """SELECT last_effective FROM products WHERE canonical_id=? AND tg_group=? AND merchant_key!=?
               AND available=1 AND last_checked>=? AND last_effective IS NOT NULL""",
            (canonical, group, exclude_merchant, now - max_age_s))
        return [r[0] for r in rows]

    # ---- price history ------------------------------------------------------------------
    def history(self, pid: int, since: int) -> tuple[list[HistRow], list[DailyRow]]:
        rows = [HistRow(r["recorded_at"], r["last_seen_at"], r["selling"], r["effective"], r["listed"],
                        bool(r["in_stock"]), r["observations"])
                for r in self.conn.execute(
                    "SELECT * FROM price_history WHERE product_id=? AND last_seen_at>=? ORDER BY recorded_at",
                    (pid, since))]
        daily = [DailyRow(r["day"], r["min_eff"], r["max_eff"], r["avg_eff"], r["avg_sell"], bool(r["in_stock"]),
                          r["observations"])
                 for r in self.conn.execute("SELECT * FROM price_daily WHERE product_id=? AND day>=? ORDER BY day",
                                            (pid, since))]
        return rows, daily

    def record_observation(self, pid: int, s: ProductSnapshot, pb: PriceBreakdown, ver_disc: float | None,
                           now: int) -> bool:
        """Change-based storage. Returns True when price or stock changed."""
        last = self.conn.execute("SELECT * FROM price_history WHERE product_id=? ORDER BY recorded_at DESC LIMIT 1",
                                 (pid,)).fetchone()
        changed = (last is None or _diff(last["selling"], s.selling_price) or _diff(last["listed"], s.listed_price)
                   or _diff(last["effective"], pb.effective_price) or _diff(last["conditional"], pb.conditional_price)
                   or bool(last["in_stock"]) != s.in_stock)
        if changed:
            self.conn.execute(
                """INSERT INTO price_history(product_id, listed, selling, coupon_disc, bank_disc, cashback, effective,
                   conditional, adv_disc, ver_disc, in_stock, recorded_at, last_seen_at, observations)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1)""",
                (pid, s.listed_price, s.selling_price, pb.coupon_discount + pb.promo_discount, pb.bank_discount,
                 pb.cashback, pb.effective_price, pb.conditional_price, s.advertised_discount, ver_disc,
                 int(s.in_stock), now, now))
        else:
            self.conn.execute("UPDATE price_history SET last_seen_at=?, observations=observations+1, ver_disc=? "
                              "WHERE id=?", (now, ver_disc, last["id"]))
        if s.in_stock:
            self.conn.execute(
                """UPDATE products SET lowest_at=CASE WHEN lowest_effective IS NULL OR ?<lowest_effective THEN ?
                   ELSE lowest_at END, lowest_effective=MIN(COALESCE(lowest_effective, ?), ?),
                   highest_effective=MAX(COALESCE(highest_effective, ?), ?) WHERE id=?""",
                (pb.effective_price, now, pb.effective_price, pb.effective_price, pb.effective_price,
                 pb.effective_price, pid))
        self.conn.execute(
            """UPDATE products SET last_price=?, last_effective=?, last_listed=?, obs_count=obs_count+1,
               change_count=change_count+?, last_changed=CASE WHEN ? THEN ? ELSE last_changed END WHERE id=?""",
            (s.selling_price, pb.effective_price, s.listed_price, int(changed and last is not None),
             int(changed), now, pid))
        return changed

    def record_offers(self, pid: int, offers: Iterable[Offer], now: int) -> None:
        for o in offers:
            cond = {k: v for k, v in (("emi_only", o.emi_only), ("new_user_only", o.new_user_only),
                                      ("membership", o.membership), ("locations", o.locations)) if v}
            self.conn.execute(
                """INSERT INTO offers(offer_id, product_id, kind, title, coupon_code, bank, card_type, percent, flat,
                   min_order, max_discount, conditions, expires_at, last_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(offer_id, product_id) DO UPDATE SET title=excluded.title, percent=excluded.percent,
                   flat=excluded.flat, min_order=excluded.min_order, max_discount=excluded.max_discount,
                   conditions=excluded.conditions, expires_at=excluded.expires_at, last_seen=excluded.last_seen""",
                (o.offer_id, pid, o.kind, o.title, o.coupon_code, o.bank, o.card_type, o.percent, o.flat,
                 o.min_order_value, o.max_discount, json.dumps(cond) if cond else None, o.expires_at, now))

    # ---- notifications ------------------------------------------------------------------
    def last_delivered(self, group: str, canonical_key: str, product_key: str, since: int) -> sqlite3.Row | None:
        return self.conn.execute(
            """SELECT * FROM notifications WHERE status='delivered' AND notified_at>=? AND
               ((tg_group=? AND canonical_key=?) OR product_key=?) ORDER BY notified_at DESC LIMIT 1""",
            (since, group, canonical_key, product_key)).fetchone()

    def add_notification(self, *, canonical_key: str, product_key: str, product_id: int, group: str,
                         chat_ref: str, merchant: str, location_id: str | None, now: int, price: float,
                         deal_type: str, status: str, message_id: int | None, error: str | None) -> None:
        self.conn.execute(
            """INSERT INTO notifications(canonical_key, product_key, product_id, tg_group, chat_ref, merchant,
               location_id, notified_at, effective_price, deal_type, status, message_id, error)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (canonical_key, product_key, product_id, group, chat_ref, merchant, location_id, now, price, deal_type,
             status, message_id, (error or "")[:300] or None))

    # ---- source state / circuit breaker -------------------------------------------------
    def source_get(self, key: str) -> dict[str, Any]:
        r = self.conn.execute("SELECT * FROM source_state WHERE source_key=?", (key,)).fetchone()
        return dict(r) if r else {"source_key": key, "last_scan": None, "next_scan": 0, "interval_s": None,
                                  "etag": None, "last_modified": None, "body_hash": None, "unchanged_streak": 0,
                                  "cursor": None}

    def source_put(self, st: dict[str, Any]) -> None:
        self.conn.execute(
            """INSERT INTO source_state(source_key, last_scan, next_scan, interval_s, etag, last_modified, body_hash,
               unchanged_streak, cursor) VALUES(:source_key,:last_scan,:next_scan,:interval_s,:etag,:last_modified,
               :body_hash,:unchanged_streak,:cursor)
               ON CONFLICT(source_key) DO UPDATE SET last_scan=excluded.last_scan, next_scan=excluded.next_scan,
               interval_s=excluded.interval_s, etag=excluded.etag, last_modified=excluded.last_modified,
               body_hash=excluded.body_hash, unchanged_streak=excluded.unchanged_streak, cursor=excluded.cursor""",
            st)

    def circuit_get(self, key: str) -> dict[str, int]:
        r = self.conn.execute("SELECT * FROM circuit WHERE merchant_key=?", (key,)).fetchone()
        return dict(r) if r else {"merchant_key": key, "failures": 0, "open_until": 0, "trips": 0}

    def circuit_put(self, st: dict[str, int]) -> None:
        self.conn.execute(
            """INSERT INTO circuit(merchant_key, failures, open_until, trips) VALUES(:merchant_key,:failures,
               :open_until,:trips) ON CONFLICT(merchant_key) DO UPDATE SET failures=excluded.failures,
               open_until=excluded.open_until, trips=excluded.trips""", st)

    # ---- discovery queue (URL watchlist for sitemap / listing based merchants) -----------
    def queue_urls(self, merchant_key: str, urls: Iterable[str], priority: int, now: int) -> int:
        n = 0
        for u in urls:
            cur = self.conn.execute(
                """INSERT INTO discovery(url, merchant_key, priority, first_seen, next_fetch) VALUES(?,?,?,?,?)
                   ON CONFLICT(url) DO UPDATE SET priority=MAX(priority, excluded.priority),
                   next_fetch=CASE WHEN excluded.priority>priority THEN MIN(next_fetch, excluded.next_fetch)
                   ELSE next_fetch END""",
                (u, merchant_key, priority, now, now))
            n += cur.rowcount
        return n

    def due_urls(self, merchant_key: str, now: int, limit: int) -> list[str]:
        return [r[0] for r in self.conn.execute(
            "SELECT url FROM discovery WHERE merchant_key=? AND next_fetch<=? AND failures<5 "
            "ORDER BY priority DESC, next_fetch ASC LIMIT ?", (merchant_key, now, limit))]

    def url_fetched(self, url: str, now: int, next_fetch: int, ok: bool, priority: int | None = None) -> None:
        self.conn.execute(
            "UPDATE discovery SET last_fetched=?, next_fetch=?, failures=CASE WHEN ? THEN 0 ELSE failures+1 END, "
            "priority=COALESCE(?, priority) WHERE url=?", (now, next_fetch, int(ok), priority, url))

    def discovery_count(self, merchant_key: str) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM discovery WHERE merchant_key=?", (merchant_key,)).fetchone()[0]

    # ---- runs / budget ------------------------------------------------------------------
    def lead_seen(self, url_hash: str) -> bool:
        return self.conn.execute("SELECT 1 FROM leads WHERE url_hash=?", (url_hash,)).fetchone() is not None

    def add_lead(self, url_hash: str, channel: str, post_id: int, now: int, final_url: str | None,
                 merchant: str | None, status: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO leads(url_hash, channel, post_id, seen_at, final_url, merchant, status) "
                          "VALUES(?,?,?,?,?,?,?)", (url_hash, channel, post_id, now, final_url, merchant, status))

    def add_run(self, started: int, finished: int, duration: float, billed: int, mode: str, summary: dict) -> None:
        self.conn.execute("INSERT INTO runs(started_at, finished_at, duration_s, billed_minutes, mode, summary) "
                          "VALUES(?,?,?,?,?,?)", (started, finished, duration, billed, mode,
                                                  json.dumps(summary, separators=(",", ":"))))

    def month_usage(self, now: int) -> tuple[int, int]:
        r = self.conn.execute("SELECT COALESCE(SUM(billed_minutes),0), COUNT(*) FROM runs WHERE started_at>=?",
                              (month_start_ts(now),)).fetchone()
        return int(r[0]), int(r[1])

    def last_full_run(self) -> int | None:
        r = self.conn.execute("SELECT MAX(started_at) FROM runs WHERE mode='full'").fetchone()
        return r[0] if r and r[0] else None

    def avg_billed_minutes(self, n: int = 50) -> float:
        r = self.conn.execute("SELECT AVG(billed_minutes) FROM (SELECT billed_minutes FROM runs WHERE mode='full' "
                              "ORDER BY id DESC LIMIT ?)", (n,)).fetchone()
        return float(r[0]) if r and r[0] else 2.0

    def counts(self) -> dict[str, int]:
        out = {}
        for t in ("products", "price_history", "price_daily", "offers", "notifications", "runs"):
            out[t] = self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        return out

    # ---- maintenance ----------------------------------------------------------------------
    def maintenance(self, now: int, raw_days: int, keep_runs: int, keep_notif_days: int) -> dict[str, int]:
        """Aggregate old raw history into daily rows, prune stale data."""
        cutoff = now - raw_days * DAY
        self.begin()
        try:
            latest_ids = "SELECT MAX(id) FROM price_history GROUP BY product_id"
            self.conn.execute(
                f"""INSERT INTO price_daily(product_id, day, min_eff, max_eff, avg_eff, avg_sell, in_stock, observations)
                   SELECT product_id, (recorded_at/86400)*86400 AS day, MIN(effective), MAX(effective), AVG(effective),
                          AVG(selling), MAX(in_stock), SUM(observations)
                   FROM price_history WHERE last_seen_at<? AND id NOT IN ({latest_ids})
                   GROUP BY product_id, day
                   ON CONFLICT(product_id, day) DO UPDATE SET min_eff=MIN(min_eff, excluded.min_eff),
                   max_eff=MAX(max_eff, excluded.max_eff), avg_eff=(avg_eff+excluded.avg_eff)/2,
                   avg_sell=(avg_sell+excluded.avg_sell)/2, in_stock=MAX(in_stock, excluded.in_stock),
                   observations=observations+excluded.observations""", (cutoff,))
            aggregated = self.conn.execute(
                f"DELETE FROM price_history WHERE last_seen_at<? AND id NOT IN ({latest_ids})", (cutoff,)).rowcount
            dropped_daily = self.conn.execute("DELETE FROM price_daily WHERE day<?", (now - 400 * DAY,)).rowcount
            stale_products = self.conn.execute("DELETE FROM products WHERE last_checked<?", (now - 400 * DAY,)).rowcount
            self.conn.execute("DELETE FROM price_daily WHERE product_id NOT IN (SELECT id FROM products)")
            self.conn.execute("DELETE FROM offers WHERE (expires_at IS NOT NULL AND expires_at<?) OR last_seen<?",
                              (now, now - 7 * DAY))
            self.conn.execute("DELETE FROM notifications WHERE notified_at<?", (now - keep_notif_days * DAY,))
            self.conn.execute("DELETE FROM leads WHERE seen_at<?", (now - 14 * DAY,))
            self.conn.execute("DELETE FROM runs WHERE id NOT IN (SELECT id FROM runs ORDER BY id DESC LIMIT ?)",
                              (keep_runs,))
            self.commit()
        except Exception:
            self.rollback()
            raise
        return {"aggregated_rows": aggregated, "dropped_daily": dropped_daily, "stale_products": stale_products}

    def vacuum(self) -> None:
        self.commit()
        self.conn.execute("VACUUM")
