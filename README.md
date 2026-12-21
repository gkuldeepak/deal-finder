# Deal Finder: automated Indian shopping deals to Telegram

Deal Finder scans Indian online stores in a cycle every 2 minutes and keeps a price history for every product it sees. It posts genuine deals to two Telegram groups or channels:

| Telegram group | What goes there |
|---|---|
| **Group 1: Online Shopping Deals** | e-commerce deals: brand stores (boAt, Noise, Mamaearth, Snitch …), Croma, Vijay Sales, plus Amazon and Flipkart once you add their official API credentials |
| **Group 2: Quick-Commerce Deals** | Zepto, Blinkit, Swiggy Instamart, BigBasket … (**currently none can be integrated legally for free**, see [limitations](#merchant-integration-limitations)) |

It runs entirely on **GitHub Actions** with **SQLite** stored in a git branch. There is no server, no paid API and no paid database.

A product is posted when **either** condition holds:

* **A: 50%+ verified discount.** The effective price is at least 50% below a reference price the bot has *verified* itself. The merchant's MRP is never taken on trust: a product that always sells at ₹999 with a "₹4,990 MRP" is not a deal.
* **B: lowest price since tracking began.** The product hits a new low after at least 7 days of tracking. A product's first sighting never counts.
* **Lower tier (optional, on by default): 30–49% verified discount.** Same verification as A, posted to the same group but ranked below A and B when the per-run cap applies. Set `deals.lower_tier_min_discount_percent: 0` to turn it off.

It also reads ~15 popular public **deal channels as leads** (see [Deal-channel leads](#deal-channel-leads)). A lead only tells the bot which product to check right now; the product is re-fetched from the merchant's own source and must pass the same verification. Nothing is copied from those channels.

Each product is posted at most **once per 3 hours**, measured from the last *successfully delivered* message. This holds even if the price drops again or a new coupon appears.

Each message contains only:

```
🛍️ Product: boAt Airdopes 141 (offer price: HDFC Bank credit card, min ₹5,000)
📂 Category: Electronics
🏪 Merchant: boAt
🔗 URL: https://boat-lifestyle.com/products/airdopes-141
```

(The text in brackets appears only when the price needs a bank card, membership or similar condition.)

---

## Contents

1. [Architecture](#architecture)
2. [Technology stack](#technology-stack)
3. [Supported merchants](#supported-merchants)
4. [Merchant integration limitations](#merchant-integration-limitations)
5. [How deals are verified](#how-deals-are-verified)
6. [Set-up guide (step by step, no coding needed)](#set-up-guide)
7. [Location configuration](#location-configuration)
8. [Scheduling configuration](#scheduling-configuration)
9. [Deal-channel leads](#deal-channel-leads)
10. [Database persistence](#database-persistence)
11. [Free-tier usage and limits](#free-tier-usage-and-limits)
12. [Manual execution](#manual-execution)
13. [Local installation](#local-installation)
14. [Adding a new merchant](#adding-a-new-merchant)
15. [Configuration reference](#configuration-reference)
16. [Troubleshooting](#troubleshooting)

---

## Architecture

```
GitHub Actions (cron every 30 min starts an always-on job, concurrency-locked)
 │  scripts/run_loop.sh: one cycle every 2 min for ~5h45m (public repos; private repos: 1 cycle per trigger)
 │
 ├─ restore state  ── git branch "state" ──► deals.db.gz (SQLite, compressed)
 │
 ├─ python -m dealbot run
 │    ├─ budget check (free-tier guard)                       scheduling.py
 │    ├─ merchant adapters (concurrent, isolated failures)    merchants/*.py
 │    │     discover() → ProductSnapshot per product/variant/location
 │    ├─ deal-channel leads → re-fetched via the adapters      leads.py
 │    ├─ normalisation: category, canonical id, clean URL     categories.py, normalize.py
 │    ├─ offers: validity, min order, caps, exclusivity       offers.py
 │    ├─ history stats (7/30/90/180/365-day lows, avg …)      history.py
 │    ├─ genuine-discount verification (reference price)      verify.py
 │    ├─ qualification (A: ≥50 %, B: tracked low, lower 30 %) qualify.py
 │    ├─ dedupe: best merchant per product + 3 h cooldown     dedupe.py
 │    ├─ revalidation (fresh price + stock right before send) pipeline.py
 │    ├─ Telegram (rate limited, retry_after aware)           telegram.py
 │    └─ price history, notification log, run summary         db.py, summary.py
 │
 └─ save state (every 10 min, after any notification, and always at the end) ── single orphan commit
```

HTTP access goes through one polite client (`http.py`). It provides connection pooling, a global concurrency limit and per-merchant rate limits. Retries use exponential backoff and honour `Retry-After`. It also handles conditional requests, robots.txt checks and **per-merchant circuit breakers** that persist across runs. Access-control responses (401/403, CAPTCHA, bot challenges) are **never** retried or worked around. They count as failures and eventually switch that merchant off for a cool-down period.

```
dealbot/
  __main__.py        CLI: run | validate | chat-ids | stats
  config.py          typed, validated YAML config + env overrides
  pipeline.py        orchestration of one execution (cycle)
  leads.py           public deal-channel previews as leads (verified via the adapters)
  merchants/         one module per merchant + registry + unsupported list
  db.py state.py     SQLite schema/queries, compressed persistence with backup
  http.py            rate limiting, retries, robots.txt, circuit breakers
  offers.py verify.py qualify.py history.py dedupe.py categories.py normalize.py
  telegram.py summary.py scheduling.py logging_setup.py timeutil.py
config/config.yaml   all settings
scripts/             state branch restore/save, always-on loop (run_loop.sh)
.github/workflows/deal-finder.yml
```

## Technology stack

| Need | Choice | Why |
|---|---|---|
| Language | Python 3.12 | async I/O, rich stdlib |
| HTTP | httpx (async, pooled) | lightweight; no browser needed |
| HTML | selectolax (lexbor) | very fast; only used to read schema.org JSON-LD |
| Storage | SQLite (stdlib), gzip | zero cost, single file, indexes, transactions |
| Config | YAML (PyYAML) | readable by non-developers |
| Scheduler | GitHub Actions cron + `workflow_dispatch` | free for public repos |
| Notifications | Telegram Bot API | free |
| Secrets | GitHub Secrets | never stored in the repo |

There are only four dependencies (`httpx`, `PyYAML`, `selectolax`, `tzdata`). Playwright and other browser automation are deliberately **not** used: no merchant here needs them through a permitted route.

## Supported merchants

Every working merchant below was checked with live requests in December 2026 using the bot's honest User-Agent.

| Merchant | Group | Status | Source used | Notes |
|---|---|---|---|---|
| **94 Shopify D2C brand stores**, e.g. boAt, Noise, Boult, Fire-Boltt, pTron, Ambrane, Portronics, Zebronics, SUGAR, Mamaearth, Plum, mCaffeine, Minimalist, Pilgrim, The Derma Co, Beardo, Bombay Shaving Co, Bella Vita, Snitch, Libas, Rare Rabbit, XYXX, Mokobara, Campus, Neeman's, The Sleep Company, Wonderchef, Milton, AGARO, Farmley, True Elements, Yogabar, Open Secret, Slurrp Farm, Sleepy Owl, Blue Tokai, Rage Coffee, Dot & Key, Foxtale, Atomberg, Duroflex, Happilo, Nicobar, Hidesign, Red Tape … (full list in `config/config.yaml`) | 1 | ✅ enabled | Shopify storefront `/products.json` + `/products/<handle>.js` | public storefront catalogue endpoints, allowed by robots.txt; the original 37 stores carry ~36,000 products. Add any other Shopify store with 1 line of config |
| **Croma** | 1 | ✅ enabled | Croma's public catalogue listing service (used by its own category pages) + product page JSON-LD | prices are PIN-code specific (configurable) |
| **Vijay Sales** | 1 | ✅ enabled | public product sitemap (~5,200 products) + deal pages + product page JSON-LD | crawled incrementally (40 pages per run by default) |
| **Amazon India** | 1 | ⚙️ needs credentials | official **Creators API** (successor of PA-API 5, which now returns 403) | needs an Amazon Associates account with **10 qualifying sales in 30 days** |
| **Flipkart** | 1 | ⚙️ needs credentials | official **Flipkart Affiliate API** (category product feeds, product lookup) | needs Flipkart Affiliate ID + API token |
| Myntra, AJIO, Nykaa, Reliance Digital, Tata CLiQ, Samsung India | 1 | ❌ not possible | none | see below |
| Zepto, Blinkit, Swiggy Instamart, BigBasket / BB Now, JioMart, Flipkart Minutes | 2 | ❌ not possible | none | see below |

## Merchant integration limitations

The brief requires that the bot never bypasses CAPTCHAs, logins, access controls or anti-bot protection, and uses only free, permitted sources. These merchants offer **no** such source today:

| Merchant | Finding |
|---|---|
| Myntra | Requests from automated clients time out or are dropped (bot protection). No public product API or affiliate feed. |
| AJIO | HTTP 403 (Akamai) for automated clients, even for robots.txt. No public API. |
| Nykaa | HTTP 403 (bot protection). No public API. |
| Reliance Digital | HTTP 403 (bot protection). No public API. |
| Tata CLiQ | Client-rendered app. Prices come only from private, undocumented app APIs. No feed or priced structured data. |
| Samsung India | Product pages publish schema.org data **without prices**. Prices are loaded by scripts from private APIs. |
| Zepto | Empty HTTP 202 bot challenge for automated clients. Location pricing only via the private app API. No partner API. |
| Blinkit | HTTP 403 Cloudflare challenge, even for robots.txt. No public API. |
| Swiggy Instamart | Empty HTTP 202 bot challenge. robots.txt disallows `/product`. No public API. |
| BigBasket / BB Now | HTTP 403. robots.txt disallows `/product/`, `/p/`, `/ps/` and data endpoints. No public API. |
| JioMart | robots.txt disallows `/api/` and search. Grocery products are not in its public sitemaps. |
| Flipkart Minutes | App-only. flipkart.com serves CAPTCHA pages to bots, and the Affiliate API does not cover Minutes. |
| Amazon (without credentials) | Scraping is prohibited by Amazon's Conditions of Use. Only the official API is used. |
| Flipkart (without credentials) | The website serves CAPTCHA pages to bots. Only the official Affiliate API is used. |

**What this means for Group 2:** out of the box, the quick-commerce group receives **no messages**. The location-aware architecture is fully implemented: per-location products, pricing history and cooldowns, plus location labels in messages. A quick-commerce source plugs in as soon as a permitted one exists, for example a partner API you get access to, or a local store's Shopify site, which can be routed to Group 2 with `group: quick_commerce` on that store. These entries stay listed in `config.yaml` so every run summary documents the reason. Enabling them has no effect.

Also note:

* **Coupons and bank offers.** None of the free sources publish bank/card offers in a structured way. The full offer engine is built: validity dates, minimum order, maximum discount, eligible bank and card type, EMI, new-user and membership rules, location restrictions and mutually exclusive offers. It is fed by offer data from APIs (e.g. Amazon Prime-exclusive deals) and by **offers you add in `config.yaml`** (`offers:` section) when a bank promotion is announced.
* **External price history.** No free, permitted historical-price source exists for Indian stores (Keepa is paid; PriceHistory/BuyHatke have no public API). The bot therefore relies only on its own history and never claims an "all-time low". Condition B means "lowest price since tracking began", and only after `min_tracking_days`.
* Unofficial endpoints (Shopify storefront JSON, Croma's listing service) can change without notice. If a merchant changes its site or starts blocking the bot, the circuit breaker disables it automatically and the run summary shows why.

## How deals are verified

1. **Effective price**: selling price minus all valid, compatible *instant* offers. The price for everyone and the conditional price (bank card, membership, new users, EMI) are calculated separately. Mutually exclusive offers are never combined. Cashback is stored separately and is not counted unless `count_cashback_in_effective_price: true`.
2. **Reference price** (`verify.py`), i.e. what the product really sells for:
   * the **time-weighted median selling price over the last 30 days** once at least 48 hours and 3 observations exist, capped by an honest MRP and by other merchants' prices for the same product;
   * otherwise the **median price at other merchants** for the same product (matched by GTIN/ASIN/model);
   * otherwise **no Condition-A claim** (unless you opt in to `trust_listed_price_without_history`). An MRP raised during the window, or one far above the market, is flagged as inflated and ignored.
3. **Verified discount** = (reference − effective) / reference. The advertised discount is stored too, for comparison.
4. **Qualification**: A when the verified discount ≥ `min_discount_percent`; the lower tier when it is ≥ `lower_tier_min_discount_percent` (and neither A nor B applies); B when the effective price beats the previous in-stock low by ≥ `min_drop_percent` after `min_tracking_days`.
5. **Dedupe**: one candidate per canonical product (GTIN > ASIN > brand+model+variant > normalised name+variant attributes). Different storage sizes, pack sizes and quantities are separate products. Clothing/shoe *sizes* are folded together because they are not materially different. When several merchants have the same product, the best verified price wins. The 3-hour cooldown is keyed by canonical product **and** merchant product, per group (and per location for quick-commerce).
6. **Revalidation**: price, stock and offers are fetched again just before sending. If the product is now out of stock, more expensive or no longer qualifying, it is not sent.

Every price observation goes into the history (change-based storage). For each product the bot tracks the current, listed and effective prices, previous and all-time-tracked lowest, highest, time-weighted average, and the 7/30/90/180/365-day lows.

---

## Set-up guide

You need a free GitHub account and the Telegram app. Allow about 20 minutes.

### Step 1: Create the Telegram bot (BotFather)

1. In Telegram, open **@BotFather** (blue tick) and send `/newbot`.
2. Choose a display name (e.g. *Deal Finder*) and a username ending in `bot` (e.g. `my_deals_finder_bot`).
3. BotFather replies with a **token** like `7234567890:AAH…`. Keep it secret: this is `TELEGRAM_BOT_TOKEN`.

### Step 2: Create the two groups or channels

You can use **groups** (members can chat) or **channels** (only admins post). Either works.

1. Create **Group/Channel 1** (e.g. *Online Shopping Deals*) and **Group/Channel 2** (e.g. *Quick Commerce Deals*).
2. Add your bot to each:
   * **Channel**: Channel info → Administrators → Add Admin → search your bot → keep **Post Messages** on → Save.
   * **Group**: Group info → Add Members → your bot. Then Administrators → Add Admin → your bot. The only permission it needs is to send messages; you can switch off all others.
3. (Optional) Create a private group just for yourself to receive technical alerts (`ADMIN_CHAT_ID`). Shopping groups never get technical messages.

### Step 3: Find the chat IDs

1. Post any message in each group or channel. In a group, send `/start@your_bot_username` so the bot is allowed to see it.
2. Open this address in a browser, with your token in place of `<TOKEN>`:
   `https://api.telegram.org/bot<TOKEN>/getUpdates`
3. Find `"chat":{"id":-100…`. Groups and channels have negative ids, usually starting with `-100`. Copy the full number including the minus sign.

   *Alternative (local install):* `TELEGRAM_BOT_TOKEN=… python -m dealbot chat-ids`.

If the result is empty, post another message and reload. If you previously connected the bot to a webhook, `getUpdates` stays empty. Fix that by opening `https://api.telegram.org/bot<TOKEN>/deleteWebhook` once.

### Step 4: Create the GitHub repository

1. On github.com click **New repository**. Choose a name and select **Public** (free unlimited Actions minutes, see [free tier](#free-tier-usage-and-limits)). Create it.
2. Upload this project: **Add file → Upload files**, drag in all files and folders (including `.github`), then **Commit**.
   With git instead: `git init && git add . && git commit -m "Deal finder" && git branch -M main && git remote add origin https://github.com/<you>/<repo>.git && git push -u origin main`

> Public repository? The code, `config.yaml` and the `state` branch (prices, hashed chat references) are public. Your token and chat ids are **not**: they live in Secrets. Do not put a home address in `config.yaml`. Use the `DEALBOT_LOCATIONS_JSON` secret for that.

### Step 5: Add GitHub Secrets

Repository → **Settings → Secrets and variables → Actions → New repository secret**. Add:

| Secret | Required | Value |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | ✅ | token from BotFather |
| `ONLINE_SHOPPING_CHAT_ID` | ✅ | chat id of Group 1 |
| `QUICK_COMMERCE_CHAT_ID` | optional | chat id of Group 2 |
| `ADMIN_CHAT_ID` | optional | your private alerts chat |
| `AMAZON_CREATORS_CREDENTIAL_ID`, `AMAZON_CREATORS_CREDENTIAL_SECRET`, `AMAZON_PARTNER_TAG` | optional | Amazon Creators API (Associates Central → Tools → Creators API) |
| `FLIPKART_AFFILIATE_ID`, `FLIPKART_AFFILIATE_TOKEN` | optional | affiliate.flipkart.com → API |
| `DEALBOT_LOCATIONS_JSON` | optional | private location list (JSON, same fields as `locations:`) |

To enable Amazon or Flipkart, also set `enabled: true` under `merchants.amazon` / `merchants.flipkart` in `config/config.yaml`.

### Step 6: Enable and test GitHub Actions

1. Open the **Actions** tab. If asked, click **I understand my workflows, go ahead and enable them**.
2. Click **Deal Finder → Run workflow**, tick **Dry run**, then **Run workflow**. After 2–3 minutes, open the run: the job summary shows products scanned per merchant.
3. Run it again **without** dry run. In a public repository this starts the always-on loop (a cycle every 2 minutes), which keeps restarting itself.

**Expect a quiet first week.** On day one the bot has no history, so it cannot yet verify discounts (that needs 48 hours of observations). It cannot report "lowest since tracking" until 7 days have passed. Deals start appearing after about 2 days and increase as the history grows. This is deliberate: it prevents fake "90% off" posts.

---

## Location configuration

Quick-commerce prices and stock depend on location. Each enabled location is scanned separately and has its own price history and cooldown. The location is shown in the merchant field (e.g. `Zepto (Indiranagar, Bengaluru)`).

```yaml
locations:
  - id: bengaluru-indiranagar      # stable id stored in the database
    city: Bengaluru
    pincode: "560038"
    locality: Indiranagar
    enabled: true
    merchant_ids: {}                # merchant-specific store / location ids, if an adapter needs them
```

Turn a location on or off with `enabled`. For privacy in a public repository, put the list in the `DEALBOT_LOCATIONS_JSON` secret instead, for example `[{"id":"home","city":"Pune","pincode":"411001","locality":"Camp"}]`. It replaces the YAML list.

Croma prices are PIN-code specific too: set `merchants.croma.pincode`.

## Scheduling configuration

GitHub cannot schedule workflows more often than every 5 minutes, so the 2-minute cadence comes from an **always-on job**:

* A job runs `scripts/run_loop.sh`. It is started by **Run workflow** (manual), by the job before it, or by the cron (`*/30 * * * *`) as a fallback. GitHub's scheduler is often hours late for frequent schedules, so a loop that runs its full time starts the next loop itself. The loop runs one cycle (`python -m dealbot run`) every `CYCLE_SECONDS` (120), or straight after a cycle that took longer, for ~5 h 45 min. GitHub stops jobs at 6 hours.
* While a loop runs, the newest scheduled trigger waits in the concurrency queue and starts the moment the loop ends, so there is no gap. Older queued triggers show as **cancelled** in the Actions tab; that is expected.
* The state is pushed every 10 minutes, right after any cycle that sent a notification, and at the end (also when the job is cancelled).
* The loop only runs in **public** repositories (free runners). The workflow detects the visibility itself; in a private repository each trigger runs a single cycle and the minute budget applies (see [Free-tier usage](#free-tier-usage-and-limits)).
* **Run workflow** (manual) starts the loop. Dry runs and merchant-filtered runs do a single cycle. A manual run waits until the running loop ends; cancel the running loop in the Actions tab to start it sooner.
* Faster cycles do not mean hammering the stores. Each store's full catalogue is still re-read at most every 30 minutes (`scan_interval_minutes`). Cycles pick up whichever stores, pages, products and channel posts are due.
* **Adaptive scanning** inside each cycle:
  * Stores whose catalogue is unchanged are re-scanned less often (`scan_interval_minutes` grows up to `source_max_interval_minutes`).
  * Products with price changes or active deals are re-checked at `product_check_min_minutes`. Stable products back off up to `product_check_max_minutes`.
  * Unchanged products skip re-evaluation and get a full re-check every 6 hours.
* **Shopify rate limits**: Shopify limits requests per client IP across *all* its stores, and GitHub runner IPs are shared. All stores therefore share one request rate (`global_rate_limit_per_second`). A store that answers HTTP 429 backs off (5, 10, 20 … minutes, max 4 h) and later resumes at the refused page. When two or more stores are limited in the same cycle, all Shopify scanning pauses until the next cycle.
* Each cycle has a soft time budget (`app.max_runtime_seconds`, 4.5 min). Unfinished work continues in the next cycle.
* Logs use UTC timestamps. Run summaries show Asia/Kolkata time.

## Deal-channel leads

Many Indian deal channels repost each other's finds. The bot uses ~15 of the most active public ones (`leads.channels`) as **leads**:

1. It reads each channel's public web preview, `https://t.me/s/<channel>`. No Telegram account or login is needed, and t.me does not restrict this in robots.txt. Quiet channels are checked less often.
2. It takes the links from posts it hasn't seen yet. The first time it sees a channel, it only records the position, so old posts are never leads.
3. It resolves shorteners and affiliate redirects (`amzn.to`, `fkrt.cc`, `bitli.in`, …). Many of them carry the destination in the URL. Resolution stops as soon as a retailer domain is reached, and **retailer pages are never fetched by the resolver**.
4. If the merchant has an active adapter, the product is fetched from **that adapter's own permitted source** (Shopify storefront JSON, Croma or Vijay Sales product pages, Amazon or Flipkart APIs). It then goes through the normal verification, cooldown and revalidation.

The channel's text, prices, claimed discounts and affiliate tags are never used or reposted. A lead only means "check this product now".

**Today, most leads point to Amazon, Flipkart, Myntra and AJIO.** In a sample of 120 lead links, 31 were Amazon, 25 Flipkart, 44 Myntra and 13 AJIO. None of these can be verified yet, so the run summary's **Deal channel leads** row counts them as `unverifiable`. Adding the Amazon or Flipkart API keys makes about half of all leads verifiable at once. Myntra and AJIO block automated access, so their leads are always dropped.

To change the channels, edit `leads.channels`. Use only public channels whose preview page opens in a browser. Set `leads.enabled: false` to turn the feature off.

## Database persistence

* SQLite tables: `products`, `price_history` (change-based: a new row only when price/stock changes), `price_daily` (old history aggregated per day), `offers`, `notifications`, `source_state`, `discovery`, `circuit`, `runs`, `meta`, with indexes for every lookup.
* After every run, even a failed or cancelled one, the database is snapshotted with SQLite's backup API, integrity-checked and gzip-compressed. It is pushed to the **`state` branch** as a single orphan commit, so the repository does not grow with every run. The previous version is kept as `deals.db.gz.bak`, and a corrupted file is recovered from it automatically.
* The restore step **fails the run** instead of starting empty if GitHub cannot be reached, so history is never overwritten by an empty database.
* GitHub Actions *cache* is **not** used for state, because caches can be evicted.
* While the always-on loop runs, cycles share the local database and the state branch is updated every 10 minutes (immediately after any notification), so a cancelled or crashed job loses at most a few minutes of price observations, never a sent-notification record.
* Expected size: about 6 MB compressed per ~36,000 products. Raw price changes older than `raw_history_days` (120) are aggregated into daily rows. Products not seen for 400 days are removed. You'll get a warning above 80 MB (GitHub's file limit is 100 MB).
* `state/runs.jsonl` keeps the last 500 run summaries. Full logs are uploaded as a workflow artifact (kept 3 days).

To **reset** all history, delete the `state` branch on GitHub.

## Free-tier usage and limits

| Repository | GitHub-hosted runner minutes | Recommended schedule |
|---|---|---|
| **Public** (recommended) | standard runners are **free and unlimited** | always-on loop, a cycle every 2 min (automatic) |
| Private (GitHub Free) | 2,000 min / month; every job is rounded **up** to whole minutes | one cycle per trigger: change the cron to **hourly** (`0 * * * *`) |

The maths for private repositories: a run takes about 1–3 minutes including setup. At every 5 minutes that is about 8,900 runs (every 15 minutes, about 2,976), i.e. well over 9,000 minutes a month, which is far above 2,000. Even every 30 minutes (about 1,488 runs, roughly 3,000 minutes) is too much. Hourly (about 744 runs, roughly 1,500 minutes) fits.

Built-in guards (the workflow detects private repositories automatically):

* The bot records the billed minutes of every run. When the projected monthly usage would exceed `monthly_minutes_limit` minus `safety_margin_percent`, it **automatically stretches the interval**: some runs exit immediately. At the hard limit it **stops scanning** until next month.
* Nothing billable is ever enabled automatically. If you have never set a spending limit or payment method, GitHub simply stops running Actions at the quota; it does not charge you.
* Other limits: scheduled workflows in public repositories are disabled after 60 days without repository activity, so every scheduled job re-enables the workflow first, which resets that timer. Artifacts are small and kept 3 days. Telegram allows about 20 messages per minute per group; the bot sends at most 15 per cycle, spaced 3.5 s apart, and honours `retry_after`.

## Manual execution

* **GitHub:** Actions → Deal Finder → **Run workflow**. Optional inputs: *Dry run* (log messages, send nothing) and *merchants* (e.g. `croma,vijaysales`). Manual runs bypass the soft budget throttle (not the hard limit).
* **Locally:** see below.

## Local installation

```bash
git clone https://github.com/<you>/<repo>.git && cd <repo>
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python -m dealbot validate         # checks config, secrets and Telegram access
python -m dealbot run --dry-run    # full run, logs the messages it would send
python -m dealbot stats            # database summary and recent notifications
```

Secrets are read from environment variables (`export TELEGRAM_BOT_TOKEN=…`, `$env:TELEGRAM_BOT_TOKEN="…"` on PowerShell). Local state goes to `./state` (git-ignored).

## Adding a new merchant

**Another Shopify store:** add one line under `merchants.shopify.stores`:

```yaml
- {id: mybrand, name: My Brand, domain: www.mybrand.in, category: Electronics}
```

Check first that `https://www.mybrand.in/products.json` opens in a browser. Optional per store: `group: quick_commerce`, `collapse_options: [size]`, `scan_interval_minutes`.

**A new kind of merchant:** create `dealbot/merchants/mymerchant.py`:

```python
from .base import MerchantAdapter, register
from ..models import ProductSnapshot

@register
class MyMerchant(MerchantAdapter):
    key = "mymerchant"              # config key under merchants:
    display_name = "My Merchant"

    async def discover(self, emit):
        r = await self.ctx.http.get("https://example.in/deals.json", self.key)
        for item in r.json()["items"] if r else []:
            emit(ProductSnapshot(merchant_key=self.key, merchant_name="My Merchant", group=self.group,
                                 merchant_product_id=item["id"], name=item["title"], url=item["url"],
                                 selling_price=item["price"], listed_price=item.get("mrp"),
                                 in_stock=item["in_stock"], brand=item.get("brand"),
                                 category_raw=item.get("category"), location_id=None))

    async def refresh(self, row):     # re-fetch one product for revalidation; None = gone
        ...
```

Then import it in `dealbot/merchants/__init__.py` and add `mymerchant: {enabled: true, group: online}` to the config. Pricing, verification, deduplication, cooldowns, history and notifications all work automatically. For location-dependent merchants, emit one snapshot per enabled location (`self.ctx.cfg.enabled_locations()`) with `location_id` set. Always use `self.ctx.http` so rate limits, robots.txt and circuit breakers apply.

## Configuration reference

Everything lives in `config/config.yaml`, and each key is commented there. The most important ones:

| Key | Default | Meaning |
|---|---|---|
| `deals.min_discount_percent` | 50 | Condition A threshold (verified) |
| `deals.lower_tier_min_discount_percent` | 30 | lower tier (verified, same group); 0 = off |
| `deals.cooldown_minutes` | 180 | no repeat notification within this window |
| `deals.max_notifications_per_run` | 15 | cap per execution |
| `deals.include_conditional_offers` | true | allow bank/membership prices (labelled) |
| `deals.historical_low.*` | 7 days / 4 obs / 1 % | Condition B rules |
| `deals.verification.*` | 30-day window, 48 h min history | reference price rules |
| `categories.enabled` / `disabled` | all | category filter |
| `scan.interval_minutes` | 2 | cycle cadence (budget guard for private repos) |
| `scan.request_timeout_seconds`, `max_retries`, `max_concurrency` | 20 / 3 / 8 | HTTP behaviour |
| `merchants.<key>.rate_limit_per_second` | 1.0 | per-merchant politeness |
| `budget.repository_visibility` | public | overridden by the visibility the workflow detects |
| `leads.enabled`, `leads.channels` | true, 15 channels | deal-channel leads |
| `app.dry_run` | false | log instead of send (env `DEALBOT_DRY_RUN=true` overrides) |
| `app.log_level` | INFO | env `DEALBOT_LOG_LEVEL` overrides |

Invalid configuration (unknown keys, wrong types, impossible values) is rejected with a clear message before anything runs.

## Troubleshooting

| Symptom | Fix |
|---|---|
| No messages in the first days | Expected: discounts need 48 h of history, tracked lows need 7 days. Check the run summary: "Products scanned" should be in the thousands. |
| `Telegram send failed: chat not found` | Wrong chat id (include the minus sign and `-100`), or the bot is not a member/admin of that chat. |
| `Forbidden: bot is not a member of the channel chat` | Add the bot as a channel **administrator** with *Post Messages*. |
| `TELEGRAM_BOT_TOKEN is not set` | Secret missing or misspelled (names are case-sensitive). |
| Run summary shows `circuit open` for a merchant | The merchant failed 5 times in a row (site change, outage or blocking). It is retried automatically after the cool-down (60 min, doubling up to 24 h). |
| `blocked` requests for a merchant | The merchant blocks automated access. The bot will not bypass this; disable the merchant or store. |
| Amazon/Flipkart show `disabled: missing environment variable` | Add the secrets, or keep them disabled. |
| `Could not query the remote repository` in *Restore* | Temporary GitHub problem; the next run retries. History is safe. |
| Workflow stopped running | Actions tab → Deal Finder → **Enable workflow**. In private repos, check the monthly minutes in Settings → Billing. |
| `State DB is larger than 80 MB` warning | Lower `storage.raw_history_days`, reduce `max_pages_per_store`, or remove very large stores. |
| Many cancelled runs in the Actions tab | Expected: queued triggers replaced by newer ones while the always-on loop runs. |
| `Deal channel leads` shows only `unverifiable` | Expected until Amazon or Flipkart API keys are added (see [Deal-channel leads](#deal-channel-leads)). |
| Too many / too few deals | Tune `min_discount_percent`, `lower_tier_min_discount_percent`, `categories`, `historical_low.min_drop_percent`, `max_notifications_per_run`. |
| Want to inspect the data | Download `deals.db.gz` from the `state` branch, unzip, open with any SQLite browser, or run `python -m dealbot stats`. |
