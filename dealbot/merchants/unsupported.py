"""Merchants that cannot currently be integrated through a free *and* permitted source.

Findings come from probing each site with the bot's honest User-Agent (December 2026) and reviewing the
official partner programmes. These adapters stay disabled; enabling one in config only logs the reason.
"""
from __future__ import annotations

UNSUPPORTED: dict[str, dict[str, str]] = {
    "myntra": {"name": "Myntra", "group": "online",
               "reason": "Requests time out / are dropped for automated clients (bot protection). No public product "
                         "API or affiliate product feed is available."},
    "ajio": {"name": "AJIO", "group": "online",
             "reason": "Returns HTTP 403 (Akamai bot protection) to automated clients, including robots.txt. No public "
                       "product API."},
    "nykaa": {"name": "Nykaa", "group": "online",
              "reason": "Returns HTTP 403 (bot protection) to automated clients. No public product API."},
    "reliance_digital": {"name": "Reliance Digital", "group": "online",
                         "reason": "Returns HTTP 403 (bot protection) to automated clients. No public product API."},
    "tata_cliq": {"name": "Tata CLiQ", "group": "online",
                  "reason": "Client-rendered single page app: product prices are only available through private, "
                            "undocumented app APIs. No public feed or structured data with prices."},
    "samsung_india": {"name": "Samsung India", "group": "online",
                      "reason": "Product pages expose schema.org data without prices; prices are loaded by browser "
                                "scripts from private APIs. Would require browser automation of a private API."},
    "zepto": {"name": "Zepto", "group": "quick_commerce",
              "reason": "Web endpoints answer automated clients with an empty HTTP 202 bot challenge; catalogue and "
                        "location pricing only via the private app API. No partner/affiliate API."},
    "blinkit": {"name": "Blinkit", "group": "quick_commerce",
                "reason": "Returns HTTP 403 (Cloudflare challenge) to automated clients, even for robots.txt. No "
                          "public API."},
    "swiggy_instamart": {"name": "Swiggy Instamart", "group": "quick_commerce",
                         "reason": "Instamart endpoints answer automated clients with an empty HTTP 202 bot challenge; "
                                   "robots.txt disallows /product paths. No public API."},
    "bigbasket": {"name": "BigBasket / BB Now", "group": "quick_commerce",
                  "reason": "Returns HTTP 403 (bot protection); robots.txt disallows /product/, /p/, /ps/ and the "
                            "site's data endpoints (/_next/data/). No public API."},
    "jiomart": {"name": "JioMart", "group": "quick_commerce",
                "reason": "robots.txt disallows /api/ and search; grocery products are not in its public sitemaps, "
                          "and location pricing requires the private API."},
    "flipkart_minutes": {"name": "Flipkart Minutes", "group": "quick_commerce",
                         "reason": "App-only quick-commerce service; Flipkart's website serves CAPTCHA pages to bots "
                                   "and the Affiliate API does not cover Minutes inventory."},
}
