"""Execution summary (operational reporting, never sent to the shopping groups)."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field

from .timeutil import to_ist


@dataclass
class MerchantSummary:
    scanned: int = 0
    new: int = 0
    deals: int = 0
    sent: int = 0
    requests: int = 0
    ok: int = 0
    failures: int = 0
    blocked: int = 0
    status: str = "ok"
    note: str = ""


@dataclass
class RunSummary:
    started_at: int
    mode: str = "full"
    dry_run: bool = False
    state: str = ""
    budget: str = ""
    discovered_new: int = 0
    scanned: int = 0
    price_changes: int = 0
    qualifying: int = 0
    sent: int = 0
    send_failed: int = 0
    duplicates_prevented: int = 0
    cooldown_skipped: int = 0
    out_of_stock_rejected: int = 0
    invalid_rejected: int = 0
    revalidation_rejected: int = 0
    category_filtered: int = 0
    capped: int = 0
    deal_types: Counter = field(default_factory=Counter)
    merchants: dict[str, MerchantSummary] = field(default_factory=dict)
    duration_s: float = 0.0
    db_size_bytes: int = 0
    errors: list[str] = field(default_factory=list)

    def m(self, name: str) -> MerchantSummary:
        return self.merchants.setdefault(name, MerchantSummary())

    def to_dict(self) -> dict:
        d = asdict(self)
        d["deal_types"] = dict(self.deal_types)
        d["errors"] = self.errors[:20]
        return d

    def to_markdown(self) -> str:
        lines = [
            f"## Deal finder run - {to_ist(self.started_at)}",
            "",
            f"Mode: **{self.mode}**{' (dry run)' if self.dry_run else ''} | state: {self.state} | budget: {self.budget}",
            "",
            "| Metric | Value |", "|---|---|",
            f"| Products discovered (new) | {self.discovered_new} |",
            f"| Products scanned | {self.scanned} |",
            f"| Price/stock changes | {self.price_changes} |",
            f"| Qualifying deals | {self.qualifying} ({', '.join(f'{k}: {v}' for k, v in self.deal_types.items()) or '-'}) |",
            f"| Notifications sent | {self.sent} |",
            f"| Notification failures | {self.send_failed} |",
            f"| Duplicates prevented (cooldown + cross-merchant) | {self.duplicates_prevented + self.cooldown_skipped} |",
            f"| Out-of-stock deals rejected | {self.out_of_stock_rejected} |",
            f"| Invalid deals rejected | {self.invalid_rejected} |",
            f"| Rejected at revalidation | {self.revalidation_rejected} |",
            f"| Held back by per-run caps | {self.capped} |",
            f"| Duration | {self.duration_s:.1f}s |",
            f"| Database size (compressed) | {self.db_size_bytes / 1024:.0f} KiB |",
            "", "| Merchant | Status | Scanned | New | Deals | Sent | Requests (ok/fail/blocked) | Note |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for name, m in sorted(self.merchants.items()):
            lines.append(f"| {name} | {m.status} | {m.scanned} | {m.new} | {m.deals} | {m.sent} | "
                         f"{m.requests} ({m.ok}/{m.failures}/{m.blocked}) | {m.note[:80]} |")
        if self.errors:
            lines += ["", "### Errors", *[f"- {e}" for e in self.errors[:20]]]
        return "\n".join(lines) + "\n"
