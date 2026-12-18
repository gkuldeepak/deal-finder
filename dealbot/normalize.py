"""Product normalisation: canonical URLs, identifiers, variant attributes and cross-merchant keys."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Query parameters that only track the visitor and never change which product is shown.
_TRACKING_PREFIXES = ("utm_", "pf_rd_", "pd_rd_", "affextparam", "_branch", "mc_", "hsa_", "ga_")
_TRACKING_PARAMS = {
    "ref", "ref_", "tag", "affid", "aff_id", "affiliate", "fbclid", "gclid", "gbraid", "wbraid", "dclid", "msclkid",
    "srsltid", "_pos", "_sid", "_ss", "_psq", "_v", "sid", "spm", "psc", "th", "linkcode", "camp", "creative",
    "creativeasin", "ascsubtag", "otracker", "otracker1", "lid", "marketplace", "store", "srno", "iid", "ssid",
    "qh", "requestid", "cid", "source", "campaign", "medium", "trk", "trackingid", "clickid", "igshid", "si",
}


def clean_url(url: str, keep: tuple[str, ...] = ()) -> str:
    """Strip tracking parameters and fragments. Parameters in `keep` are always preserved."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url
    keep_l = {k.lower() for k in keep}
    q = []
    for k, v in parse_qsl(parts.query, keep_blank_values=False):
        kl = k.lower()
        if kl in keep_l:
            q.append((k, v))
            continue
        if kl in _TRACKING_PARAMS or kl.startswith(_TRACKING_PREFIXES):
            continue
        q.append((k, v))
    scheme = "https" if parts.scheme in ("http", "https", "") else parts.scheme
    return urlunsplit((scheme, parts.netloc.lower(), parts.path, urlencode(q), ""))


def strict_url(url: str, keep: tuple[str, ...]) -> str:
    """Keep only the listed parameters (used where the product is fully identified by path + a few params)."""
    parts = urlsplit(url.strip())
    keep_l = {k.lower() for k in keep}
    q = [(k, v) for k, v in parse_qsl(parts.query) if k.lower() in keep_l]
    return urlunsplit(("https", parts.netloc.lower(), parts.path, urlencode(q), ""))


def valid_gtin(code: str | None) -> str | None:
    """Return a normalised GTIN (8/12/13/14 digits with a valid check digit) or None."""
    if not code:
        return None
    digits = re.sub(r"\D", "", str(code))
    if len(digits) not in (8, 12, 13, 14) or len(set(digits)) == 1:
        return None
    body, check = digits[:-1], int(digits[-1])
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    if (10 - total % 10) % 10 != check:
        return None
    return digits.zfill(14)


_UNIT_ALIASES = {
    "gm": "g", "gms": "g", "gram": "g", "grams": "g", "g": "g", "kg": "kg", "kgs": "kg",
    "ml": "ml", "l": "l", "ltr": "l", "ltrs": "l", "litre": "l", "litres": "l", "liter": "l", "liters": "l",
}


def variant_attributes(text: str) -> dict[str, str]:
    """Extract materially-distinguishing attributes (storage, RAM, pack size, net quantity, size)."""
    t = " " + (text or "").lower().replace("|", " ").replace("｜", " ") + " "
    attrs: dict[str, str] = {}
    mem = re.findall(r"(\d{1,4})\s?(gb|tb)\b", t)
    if mem:
        ram = re.search(r"(\d{1,3})\s?gb\s?(?:ram|\+)", t)
        if ram:
            attrs["ram"] = ram.group(1) + "gb"
        sizes = [int(n) * (1024 if u == "tb" else 1) for n, u in mem]
        attrs["storage"] = f"{max(sizes)}gb"
    pack = re.search(r"(?:pack of|set of|combo of)\s?(\d{1,3})|\b(\d{1,3})\s?(?:x|pcs|pieces|pack)\b", t)
    if pack:
        attrs["pack"] = pack.group(1) or pack.group(2)
    qty = re.search(r"(\d+(?:\.\d+)?)\s?(kgs?|gms?|grams?|g|ml|ltrs?|litres?|liters?|l)\b", t)
    if qty:
        n, unit = float(qty.group(1)), _UNIT_ALIASES.get(qty.group(2), qty.group(2))
        if unit == "kg":
            n, unit = n * 1000, "g"
        if unit == "l":
            n, unit = n * 1000, "ml"
        attrs["qty"] = f"{n:g}{unit}"
    size = re.search(r"\b(?:size|uk|ind|eu)[\s:-]?(\d{1,2}(?:\.\d)?|xxs|xs|s|m|l|xl|xxl|xxxl|[2-6]xl)\b", t)
    if size:
        attrs["size"] = size.group(1)
    screen = re.search(r"(\d{2,3}(?:\.\d)?)\s?(?:cm|inch|inches|\")", t)
    if screen:
        attrs["screen"] = screen.group(1)
    return attrs


_STOP = {"with", "and", "for", "the", "of", "in", "by", "new", "latest", "edition", "a", "an", "&", "-", "+"}


def normalize_name(name: str) -> str:
    n = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    n = re.sub(r"[^a-z0-9.]+", " ", n)
    toks = [t for t in n.split() if t not in _STOP]
    return " ".join(toks)


def canonical_id(*, gtin: str | None, asin: str | None, brand: str | None, model: str | None,
                 name: str, variant_text: str = "", fallback: str) -> str:
    """Cross-merchant product identity.

    Strongest identifier wins: GTIN, then ASIN, then brand+model(+variant attributes), then a hash of the
    normalised brand+name+variant attributes. Different pack sizes / storage capacities always produce
    different ids because the extracted attributes are part of every non-GTIN key.
    """
    g = valid_gtin(gtin)
    if g:
        return f"gtin:{g}"
    if asin:
        return f"asin:{asin.upper()}"
    attrs = variant_attributes(f"{name} {variant_text}")
    attr_s = ",".join(f"{k}={v}" for k, v in sorted(attrs.items()))
    if brand and model and len(model) >= 4:
        return "model:" + hashlib.sha1(f"{normalize_name(brand)}|{model.lower()}|{attr_s}".encode()).hexdigest()[:20]
    base = normalize_name(f"{brand or ''} {name} {variant_text}")
    if len(base) < 6:
        return f"m:{fallback}"
    return "name:" + hashlib.sha1(f"{base}|{attr_s}".encode()).hexdigest()[:20]


def to_price(value) -> float | None:
    """Parse prices like '₹1,23,999.00', 1299, '1299.0' -> float; None for invalid / non-positive values."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
    else:
        s = re.sub(r"[^\d.]", "", str(value))
        if s.count(".") > 1:
            s = s.replace(".", "", s.count(".") - 1)
        try:
            v = float(s) if s else None
        except ValueError:
            return None
    if v is None or v <= 0 or v > 50_000_000:
        return None
    return round(v, 2)
