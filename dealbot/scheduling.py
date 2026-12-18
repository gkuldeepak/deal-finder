"""Adaptive product scanning and execution-budget control (GitHub Actions free tier)."""
from __future__ import annotations

import math
from dataclasses import dataclass

from .config import BudgetCfg, ScanCfg
from .db import Database
from .timeutil import month_bounds


def next_interval(prev_s: int, changed: bool, has_deal: bool, scan: ScanCfg) -> int:
    """Volatile products / active deals are re-checked at the minimum interval; stable products back off."""
    lo = scan.product_check_min_minutes * 60
    hi = scan.product_check_max_minutes * 60
    if changed or has_deal:
        return lo
    return int(min(hi, max(lo, (prev_s or lo) * 1.6)))


@dataclass
class BudgetDecision:
    run: bool
    reason: str
    used_minutes: int
    projected_minutes: float
    limit_minutes: float


def decide(db: Database, budget: BudgetCfg, scan: ScanCfg, now: int, forced: bool = False) -> BudgetDecision:
    used, runs = db.month_usage(now)
    start, end = month_bounds(now)
    elapsed = max(1, now - start)
    projected = used * (end - start) / elapsed
    if budget.repository_visibility == "public":
        # Standard GitHub-hosted runners are free for public repositories.
        return BudgetDecision(True, "public repository: standard runners are free", used, projected, math.inf)
    limit = budget.monthly_minutes_limit * (1 - budget.safety_margin_percent / 100.0)
    if used >= limit:
        return BudgetDecision(False, f"monthly budget exhausted ({used}/{limit:.0f} min)", used, projected, limit)
    if forced:
        return BudgetDecision(True, "manual run", used, projected, limit)
    remaining = limit - used
    per_run = db.avg_billed_minutes() + 1  # +1: every skipped run still bills ~1 minute
    slots_left = max(1.0, (end - now) / (scan.interval_minutes * 60))
    affordable = remaining / per_run
    if affordable >= slots_left:
        return BudgetDecision(True, "within budget", used, projected, limit)
    # stretch the effective interval so the remaining budget lasts until month end
    stretch = slots_left / max(affordable, 0.1)
    last = db.last_full_run() or 0
    min_gap = scan.interval_minutes * 60 * stretch
    if now - last >= min_gap - 60:
        return BudgetDecision(True, f"budget throttled: effective interval {min_gap / 60:.0f} min", used, projected,
                              limit)
    return BudgetDecision(False, f"budget throttled: skipping (effective interval {min_gap / 60:.0f} min)", used,
                          projected, limit)
