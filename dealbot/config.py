"""Centralised, validated configuration loaded from YAML with environment-variable overrides.

Secrets are never read from YAML; only the *names* of environment variables (GitHub Secrets) are configured.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, get_args, get_origin, get_type_hints

import yaml

GROUP_ONLINE = "online"
GROUP_QUICK = "quick_commerce"
GROUPS = (GROUP_ONLINE, GROUP_QUICK)


class ConfigError(ValueError):
    pass


@dataclass
class AppCfg:
    dry_run: bool = False
    log_level: str = "INFO"
    max_runtime_seconds: int = 780
    reporting_timezone: str = "Asia/Kolkata"
    user_agent: str = "DealFinderBot/1.0 (+https://github.com/{repository})"


@dataclass
class HistoricalLowCfg:
    enabled: bool = True
    min_tracking_days: float = 7
    min_observations: int = 4
    min_drop_percent: float = 1.0


@dataclass
class VerificationCfg:
    reference_window_days: int = 30
    min_history_hours: float = 48
    min_history_points: int = 3
    use_cross_merchant_reference: bool = True
    trust_listed_price_without_history: bool = False
    max_unverified_discount_percent: float = 75
    max_listed_to_market_ratio: float = 1.6


@dataclass
class DealsCfg:
    min_discount_percent: float = 50
    lower_tier_min_discount_percent: float = 0   # 0 = off; e.g. 30 also posts verified 30-49% drops
    cooldown_minutes: int = 180
    include_conditional_offers: bool = True
    count_cashback_in_effective_price: bool = False
    min_effective_price: float = 49
    max_notifications_per_run: int = 15
    max_notifications_per_merchant_per_run: int = 5
    historical_low: HistoricalLowCfg = field(default_factory=HistoricalLowCfg)
    verification: VerificationCfg = field(default_factory=VerificationCfg)


@dataclass
class CategoriesCfg:
    enabled: list[str] = field(default_factory=lambda: ["all"])
    disabled: list[str] = field(default_factory=list)


@dataclass
class ScanCfg:
    interval_minutes: int = 15
    request_timeout_seconds: float = 20
    max_retries: int = 3
    max_concurrency: int = 8
    default_rate_limit_per_second: float = 1.0
    product_check_min_minutes: int = 15
    product_check_max_minutes: int = 720
    source_max_interval_minutes: int = 240
    circuit_breaker_threshold: int = 5
    circuit_breaker_cooldown_minutes: int = 60
    respect_robots_txt: bool = True


@dataclass
class BudgetCfg:
    repository_visibility: str = "public"  # public | private
    monthly_minutes_limit: int = 2000
    safety_margin_percent: float = 15
    overhead_seconds_per_run: int = 40


@dataclass
class StorageCfg:
    state_dir: str = "state"
    db_file: str = "deals.db"
    raw_history_days: int = 120
    keep_run_summaries: int = 2000
    keep_notifications_days: int = 120
    vacuum_every_runs: int = 96


@dataclass
class TelegramGroupCfg:
    chat_id_env: str = ""
    enabled: bool = True


@dataclass
class TelegramCfg:
    bot_token_env: str = "TELEGRAM_BOT_TOKEN"
    admin_chat_id_env: str = "ADMIN_CHAT_ID"
    send_interval_seconds: float = 3.5
    disable_web_page_preview: bool = False
    groups: dict[str, TelegramGroupCfg] = field(default_factory=lambda: {
        GROUP_ONLINE: TelegramGroupCfg(chat_id_env="ONLINE_SHOPPING_CHAT_ID"),
        GROUP_QUICK: TelegramGroupCfg(chat_id_env="QUICK_COMMERCE_CHAT_ID"),
    })


@dataclass
class LocationCfg:
    id: str
    city: str
    pincode: str = ""
    locality: str = ""
    enabled: bool = True
    merchant_ids: dict[str, Any] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return f"{self.locality}, {self.city}" if self.locality else self.city


@dataclass
class OfferCfg:
    """A manually configured offer (e.g. a published bank offer) applied to matching products."""
    id: str
    merchant: str
    kind: str
    title: str = ""
    percent: float | None = None
    flat: float | None = None
    max_discount: float | None = None
    min_order_value: float | None = None
    coupon_code: str | None = None
    bank: str | None = None
    card_type: str | None = None
    emi_only: bool = False
    new_user_only: bool = False
    membership: str | None = None
    locations: list[str] | None = None
    starts_at: str | None = None
    expires_at: str | None = None
    exclusive_group: str | None = None
    match_brand: list[str] | None = None
    match_category: list[str] | None = None
    match_name_contains: list[str] | None = None
    enabled: bool = True


@dataclass
class LeadsCfg:
    """Public deal channels used as LEADS only: every product is re-fetched from the merchant's own permitted
    source and must pass the normal verification before anything is posted."""
    enabled: bool = False
    channels: list[str] = field(default_factory=list)
    scan_interval_minutes: float = 4
    max_links_per_run: int = 40
    max_post_age_hours: float = 12
    rate_limit_per_second: float = 0.5


@dataclass
class Config:
    app: AppCfg = field(default_factory=AppCfg)
    deals: DealsCfg = field(default_factory=DealsCfg)
    categories: CategoriesCfg = field(default_factory=CategoriesCfg)
    scan: ScanCfg = field(default_factory=ScanCfg)
    budget: BudgetCfg = field(default_factory=BudgetCfg)
    storage: StorageCfg = field(default_factory=StorageCfg)
    telegram: TelegramCfg = field(default_factory=TelegramCfg)
    locations: list[LocationCfg] = field(default_factory=list)
    offers: list[OfferCfg] = field(default_factory=list)
    leads: LeadsCfg = field(default_factory=LeadsCfg)
    merchants: dict[str, dict[str, Any]] = field(default_factory=dict)
    source_path: str = ""

    # ---- convenience -------------------------------------------------
    def enabled_locations(self) -> list[LocationCfg]:
        return [l for l in self.locations if l.enabled]

    def location(self, loc_id: str) -> LocationCfg | None:
        return next((l for l in self.locations if l.id == loc_id), None)

    def category_enabled(self, category: str) -> bool:
        if category in self.categories.disabled:
            return False
        en = self.categories.enabled
        return not en or "all" in en or category in en

    def user_agent(self) -> str:
        repo = os.environ.get("GITHUB_REPOSITORY", "")
        return self.app.user_agent.replace("{repository}", repo or "dealbot")


# ---------------------------------------------------------------------------
def _coerce(tp: Any, value: Any, path: str) -> Any:
    origin = get_origin(tp)
    args = get_args(tp)
    if value is None:
        if type(None) in args or tp is Any:
            return None
        raise ConfigError(f"{path}: value must not be null")
    if origin is list or tp is list:
        if not isinstance(value, list):
            raise ConfigError(f"{path}: expected a list")
        inner = args[0] if args else Any
        return [_coerce(inner, v, f"{path}[{i}]") for i, v in enumerate(value)]
    if origin is dict or tp is dict:
        if not isinstance(value, dict):
            raise ConfigError(f"{path}: expected a mapping")
        inner = args[1] if len(args) == 2 else Any
        return {str(k): _coerce(inner, v, f"{path}.{k}") for k, v in value.items()}
    if args and type(None) in args:  # Optional[X]
        non_none = [a for a in args if a is not type(None)]
        return _coerce(non_none[0], value, path)
    if is_dataclass(tp):
        return _build(tp, value, path)
    if tp is Any:
        return value
    if tp is bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("true", "false", "1", "0", "yes", "no"):
            return value.lower() in ("true", "1", "yes")
        raise ConfigError(f"{path}: expected true/false")
    if tp in (int, float):
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ConfigError(f"{path}: expected a number")
        try:
            return tp(value)
        except ValueError as e:
            raise ConfigError(f"{path}: expected a number") from e
    if tp is str:
        return str(value)
    return value


def _build(cls: type, data: Any, path: str) -> Any:
    if not isinstance(data, dict):
        raise ConfigError(f"{path or 'config'}: expected a mapping")
    hints = get_type_hints(cls)
    known = {f.name for f in fields(cls)}
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"{path or 'config'}: unknown key(s): {', '.join(sorted(unknown))}")
    kwargs = {k: _coerce(hints[k], v, f"{path}.{k}" if path else k) for k, v in data.items()}
    try:
        return cls(**kwargs)
    except TypeError as e:
        raise ConfigError(f"{path or 'config'}: {e}") from e


def _env_bool(name: str) -> bool | None:
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return None
    return v.strip().lower() in ("1", "true", "yes", "on")


def load_config(path: str | Path) -> Config:
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"config file not found: {p}")
    with p.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    # Locations may contain private addresses: allow them to come from a secret instead of the public repo.
    loc_env = os.environ.get("DEALBOT_LOCATIONS_JSON", "").strip()
    if loc_env:
        try:
            data["locations"] = json.loads(loc_env)
        except json.JSONDecodeError as e:
            raise ConfigError(f"DEALBOT_LOCATIONS_JSON is not valid JSON: {e}") from e
    if "telegram" in data and "groups" in data["telegram"]:
        # merge user groups over defaults so partial overrides work
        defaults = {GROUP_ONLINE: {"chat_id_env": "ONLINE_SHOPPING_CHAT_ID"},
                    GROUP_QUICK: {"chat_id_env": "QUICK_COMMERCE_CHAT_ID"}}
        for g, v in (data["telegram"]["groups"] or {}).items():
            defaults.setdefault(g, {}).update(v or {})
        data["telegram"]["groups"] = defaults
    cfg = _build(Config, data, "")
    cfg.source_path = str(p)

    dry = _env_bool("DEALBOT_DRY_RUN")
    if dry is not None:
        cfg.app.dry_run = dry
    vis = os.environ.get("DEALBOT_REPO_VISIBILITY", "").strip().lower()
    if vis in ("public", "private", "internal"):
        # detected by the workflow from the GitHub API: overrides budget.repository_visibility
        cfg.budget.repository_visibility = "public" if vis == "public" else "private"
    lvl = os.environ.get("DEALBOT_LOG_LEVEL", "").strip()
    if lvl:
        cfg.app.log_level = lvl
    validate(cfg)
    return cfg


def validate(cfg: Config) -> None:
    errs: list[str] = []
    d = cfg.deals
    if not 1 <= d.min_discount_percent <= 95:
        errs.append("deals.min_discount_percent must be between 1 and 95")
    if d.lower_tier_min_discount_percent and not 1 <= d.lower_tier_min_discount_percent < d.min_discount_percent:
        errs.append("deals.lower_tier_min_discount_percent must be 0 (off) or between 1 and min_discount_percent")
    if d.cooldown_minutes < 1:
        errs.append("deals.cooldown_minutes must be >= 1")
    if d.max_notifications_per_run < 0:
        errs.append("deals.max_notifications_per_run must be >= 0")
    if cfg.scan.interval_minutes < 2:
        errs.append("scan.interval_minutes must be >= 2")
    if cfg.scan.max_concurrency < 1 or cfg.scan.max_concurrency > 64:
        errs.append("scan.max_concurrency must be 1..64")
    if cfg.budget.repository_visibility not in ("public", "private"):
        errs.append("budget.repository_visibility must be 'public' or 'private'")
    if cfg.app.log_level.upper() not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        errs.append("app.log_level must be DEBUG, INFO, WARNING or ERROR")
    for g in cfg.telegram.groups:
        if g not in GROUPS:
            errs.append(f"telegram.groups.{g}: unknown group (use {GROUPS})")
    ids = [l.id for l in cfg.locations]
    if len(ids) != len(set(ids)):
        errs.append("locations: duplicate location ids")
    from .models import OFFER_KINDS  # local import to avoid cycle
    oids = set()
    for o in cfg.offers:
        if o.kind not in OFFER_KINDS:
            errs.append(f"offers.{o.id}: kind must be one of {sorted(OFFER_KINDS)}")
        if o.percent is None and o.flat is None:
            errs.append(f"offers.{o.id}: needs percent or flat")
        if o.percent is not None and not 0 < o.percent < 100:
            errs.append(f"offers.{o.id}: percent must be between 0 and 100")
        if o.id in oids:
            errs.append(f"offers.{o.id}: duplicate id")
        oids.add(o.id)
    import re as _re
    for ch in cfg.leads.channels:
        if not _re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", str(ch)):
            errs.append(f"leads.channels: '{ch}' is not a public channel username")
    for key, m in cfg.merchants.items():
        if not isinstance(m, dict):
            errs.append(f"merchants.{key}: expected a mapping")
            continue
        grp = m.get("group", GROUP_ONLINE)
        if grp not in GROUPS:
            errs.append(f"merchants.{key}.group must be one of {GROUPS}")
    if errs:
        raise ConfigError("Invalid configuration:\n  - " + "\n  - ".join(errs))
