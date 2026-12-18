"""schema.org JSON-LD extraction (publicly published structured data intended for machine consumption)."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Iterator

try:  # selectolax >= 0.3.21 ships the maintained lexbor backend; the old modest backend is removed in 1.0
    from selectolax.lexbor import LexborHTMLParser as _Parser
except ImportError:  # pragma: no cover
    from selectolax.parser import HTMLParser as _Parser

from ..normalize import to_price, valid_gtin

_DECODER = json.JSONDecoder(strict=False)


def _blocks(html: str) -> Iterator[Any]:
    tree = _Parser(html)
    for node in tree.css('script[type="application/ld+json"]'):
        raw = (node.text() or "").strip()
        if not raw:
            continue
        raw = re.sub(r"^\s*<!--|-->\s*$", "", raw)
        try:
            data, _ = _DECODER.raw_decode(raw)   # tolerant of trailing junk some sites append
        except ValueError:
            continue
        yield data


def _walk(obj: Any) -> Iterator[dict]:
    if isinstance(obj, list):
        for o in obj:
            yield from _walk(o)
    elif isinstance(obj, dict):
        yield obj
        for k in ("@graph", "mainEntity", "itemListElement", "item"):
            if k in obj:
                yield from _walk(obj[k])


def _is(obj: dict, typ: str) -> bool:
    t = obj.get("@type")
    return t == typ or (isinstance(t, list) and typ in t)


def _first(v: Any) -> Any:
    return v[0] if isinstance(v, list) and v else v


@dataclass
class LdProduct:
    name: str
    price: float | None
    listed: float | None
    in_stock: bool | None
    sku: str | None
    gtin: str | None
    mpn: str | None
    brand: str | None
    category: str | None
    url: str | None


def _availability(v: Any) -> bool | None:
    if not v:
        return None
    s = str(v).lower()
    if any(k in s for k in ("outofstock", "soldout", "discontinued", "preorder")):
        return False
    if any(k in s for k in ("instock", "limitedavailability", "onlineonly", "instoreonly")):
        return True
    return None


def products(html: str) -> list[LdProduct]:
    out: list[LdProduct] = []
    for block in _blocks(html):
        for obj in _walk(block):
            if not _is(obj, "Product"):
                continue
            offers = obj.get("offers")
            offer = _first(offers) if isinstance(offers, list) else offers
            price = listed = None
            avail = None
            if isinstance(offer, dict):
                price = to_price(offer.get("price")) or to_price(offer.get("lowPrice"))
                avail = _availability(offer.get("availability"))
                spec = offer.get("priceSpecification")
                for ps in (spec if isinstance(spec, list) else [spec] if spec else []):
                    if isinstance(ps, dict) and "ListPrice" in str(ps.get("priceType", "")):
                        listed = to_price(ps.get("price"))
                    elif isinstance(ps, dict) and price is None:
                        price = to_price(ps.get("price"))
                cur = str(offer.get("priceCurrency") or "INR").upper()
                if cur != "INR":
                    continue
            brand = obj.get("brand")
            if isinstance(brand, dict):
                brand = brand.get("name")
            gtin = None
            for k in ("gtin13", "gtin", "gtin14", "gtin12", "gtin8", "ean"):
                gtin = valid_gtin(obj.get(k))
                if gtin:
                    break
            name = str(obj.get("name") or "").strip()
            if not name:
                continue
            out.append(LdProduct(name=name, price=price, listed=listed if listed and price and listed > price else None,
                                 in_stock=avail, sku=str(obj.get("sku") or "") or None, gtin=gtin,
                                 mpn=str(obj.get("mpn") or "") or None,
                                 brand=str(brand) if brand else None,
                                 category=str(_first(obj.get("category")) or "") or None,
                                 url=obj.get("url") if isinstance(obj.get("url"), str) else None))
    return out
