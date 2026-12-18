"""Merchant adapters. Importing this package registers every adapter in ``base.REGISTRY``."""
from . import amazon, croma, flipkart, shopify, vijaysales  # noqa: F401  (registration side effects)
from .base import REGISTRY, AdapterContext, MerchantAdapter
from .unsupported import UNSUPPORTED

__all__ = ["REGISTRY", "UNSUPPORTED", "AdapterContext", "MerchantAdapter"]
