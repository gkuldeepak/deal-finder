"""Domain models shared by adapters and the processing pipeline."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Offer kinds
#   coupon       - coupon code anyone can apply
#   auto_coupon  - coupon/discount automatically applied at checkout for everyone
#   promo        - merchant promotional discount (e.g. "extra 10% off on cart")
#   bank         - bank / card instant discount (conditional on the card)
#   cashback     - cashback credited later (tracked separately, never part of instant price by default)
OFFER_KINDS = {"coupon", "auto_coupon", "promo", "bank", "cashback"}

DEAL_DISCOUNT = "DISCOUNT"          # Condition A: verified effective discount >= threshold
DEAL_TRACKED_LOW = "TRACKED_LOW"    # Condition B: lowest price since tracking began
DEAL_DISCOUNT_LOWER = "DISCOUNT_LOWER"  # optional lower tier: verified discount between the two thresholds


@dataclass
class Offer:
    offer_id: str
    kind: str
    title: str = ""
    percent: float | None = None
    flat: float | None = None
    max_discount: float | None = None
    min_order_value: float | None = None
    coupon_code: str | None = None
    bank: str | None = None
    card_type: str | None = None          # credit | debit | any
    emi_only: bool = False
    new_user_only: bool = False
    membership: str | None = None
    locations: tuple[str, ...] | None = None
    starts_at: int | None = None
    expires_at: int | None = None
    exclusive_group: str | None = None
    verified: bool = True                 # came from an authoritative source (API / config)

    @property
    def is_cashback(self) -> bool:
        return self.kind == "cashback"

    @property
    def is_conditional(self) -> bool:
        return bool(self.kind == "bank" or self.bank or self.card_type or self.emi_only
                    or self.new_user_only or self.membership)

    def discount_on(self, amount: float) -> float:
        if amount <= 0:
            return 0.0
        if self.min_order_value and amount < self.min_order_value:
            return 0.0
        d = 0.0
        if self.percent:
            d = amount * self.percent / 100.0
        if self.flat:
            d = max(d, self.flat) if self.percent else self.flat
        if self.max_discount is not None:
            d = min(d, self.max_discount)
        return round(min(d, amount), 2)

    def qualifier(self) -> str:
        parts: list[str] = []
        if self.bank or self.card_type:
            card = f"{self.card_type} card" if self.card_type and self.card_type != "any" else "card"
            parts.append(f"{self.bank} {card}".strip() if self.bank else card)
        if self.emi_only:
            parts.append("EMI")
        if self.new_user_only:
            parts.append("new users")
        if self.membership:
            parts.append(f"{self.membership} members")
        if self.min_order_value:
            parts.append(f"min ₹{self.min_order_value:,.0f}")
        return ", ".join(parts)


@dataclass
class ProductSnapshot:
    """One observation of a product (one variant at one location) as returned by a merchant adapter."""
    merchant_key: str                     # adapter instance key, e.g. "shopify:boat" or "croma"
    merchant_name: str                    # display name, e.g. "boAt"
    group: str                            # telegram group: online | quick_commerce
    merchant_product_id: str
    name: str
    url: str
    selling_price: float
    in_stock: bool
    variant_id: str | None = None
    variant_title: str | None = None
    listed_price: float | None = None     # MRP / compare-at / list price as advertised
    brand: str | None = None
    category_raw: str | None = None
    location_id: str | None = None
    gtin: str | None = None
    asin: str | None = None
    model: str | None = None
    sku: str | None = None
    offers: list[Offer] = field(default_factory=list)
    deal_label: str | None = None         # e.g. LIGHTNING_DEAL
    refresh_ref: str | None = None        # adapter-specific locator for revalidation
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def product_key(self) -> str:
        return "|".join([self.merchant_key, self.location_id or "-", self.merchant_product_id, self.variant_id or "-"])

    @property
    def display_name(self) -> str:
        if self.variant_title and self.variant_title.lower() not in ("default title", "default") \
                and self.variant_title.lower() not in self.name.lower():
            return f"{self.name} ({self.variant_title})"
        return self.name

    @property
    def advertised_discount(self) -> float | None:
        if self.listed_price and self.listed_price > self.selling_price > 0:
            return round((self.listed_price - self.selling_price) / self.listed_price * 100, 2)
        return None


@dataclass
class PriceBreakdown:
    selling_price: float
    effective_price: float                # price available to everyone after instant, verified offers
    coupon_discount: float = 0.0
    promo_discount: float = 0.0
    bank_discount: float = 0.0            # only part of conditional price
    cashback: float = 0.0
    conditional_price: float | None = None
    conditional_qualifier: str = ""
    applied: list[str] = field(default_factory=list)
    conditional_applied: list[str] = field(default_factory=list)


@dataclass
class Deal:
    snapshot: ProductSnapshot
    product_id: int
    canonical_key: str
    category: str
    deal_type: str
    price: float                          # the price that qualified (may be conditional)
    conditional: bool
    qualifier: str
    verified_discount: float | None
    advertised_discount: float | None
    reference_price: float | None
    reference_kind: str
    previous_low: float | None
    tracking_days: float
    score: float = 0.0

    @property
    def location_id(self) -> str | None:
        return self.snapshot.location_id
