"""Per-action risk scoring (0-100).

A transparent, weighted model — no black box, so the operator can see exactly
why an action scored what it did. When a policy-clean action still scores above
the configured threshold, it is HELD for human approval rather than executed.
This is the human-in-the-loop escalation layer.

The counterparty factor is the one that was attackable. Novelty used to be
"have I seen this string before", and the set was populated from allows, so a
$1 warm-up payment made a $248,000 transfer to the same counterparty look
familiar and dropped it under the HOLD threshold. Two requests defeated
human-in-the-loop. A counterparty is now established only after enough payments,
enough value, and enough elapsed time — all three, from durable history.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

from models import ActionRequest, Caps, GovernanceConfig

# Merchant categories a bank would treat as elevated risk for an agent.
HIGH_RISK_MCC = {"gambling", "crypto", "wire_intl", "cash_advance", "money_transfer"}


@dataclass
class RiskFactor:
    name: str
    points: int
    detail: str


@dataclass
class CounterpartyStats:
    """Durable relationship history with one counterparty, for one agent."""

    payment_count: int = 0
    total_usd: float = 0.0
    first_seen: float = 0.0
    last_seen: float = 0.0

    def is_established(self, cfg: GovernanceConfig, now: float) -> tuple[bool, str]:
        if self.payment_count < cfg.novelty_min_payments:
            return False, (f"only {self.payment_count} prior payment(s), "
                           f"{cfg.novelty_min_payments} required")
        if self.total_usd < cfg.novelty_min_total_usd:
            return False, (f"prior volume {self.total_usd:,.0f} USD below the "
                           f"{cfg.novelty_min_total_usd:,.0f} floor")
        age = now - self.first_seen
        if age < cfg.novelty_min_age_seconds:
            return False, (f"relationship is {age/3600:.1f}h old, "
                           f"{cfg.novelty_min_age_seconds/3600:.0f}h required")
        return True, (f"{self.payment_count} prior payments, {self.total_usd:,.0f} USD, "
                      f"{age/86400:.1f} days old")


def score(req: ActionRequest, caps: Caps, counterparty: Optional[CounterpartyStats],
          velocity_count: int, velocity_max: int, now: float | None = None,
          config: Optional[GovernanceConfig] = None, amount_usd: Optional[float] = None
          ) -> tuple[int, list[RiskFactor]]:
    now = now or time.time()
    cfg = config or GovernanceConfig()
    amount_usd = req.amount if amount_usd is None else amount_usd
    factors: list[RiskFactor] = []

    # Amount relative to this agent's per-txn ceiling (0-45 pts).
    if caps.per_txn:
        ratio = min(amount_usd / caps.per_txn, 1.0)
        pts = int(ratio * 45)
        if pts:
            factors.append(RiskFactor("amount_ratio", pts,
                f"{amount_usd:,.0f} USD is {ratio*100:.0f}% of per-txn cap"))

    # Large absolute transfer (0 or 15 pts).
    if amount_usd >= 200_000:
        factors.append(RiskFactor("large_transfer", 15,
            f"absolute amount {amount_usd:,.0f} USD >= 200,000"))

    # Counterparty relationship (0 or 25 pts). Established requires count, value
    # and age together, so a token warm-up payment cannot buy familiarity.
    if req.counterparty:
        stats = counterparty or CounterpartyStats()
        established, detail = stats.is_established(cfg, now)
        if not established:
            factors.append(RiskFactor("novel_counterparty", 25,
                f"'{req.counterparty}' is not an established counterparty: {detail}"))

    # Velocity pressure (0-20 pts).
    if velocity_max:
        vratio = min(velocity_count / velocity_max, 1.0)
        pts = int(vratio * 20)
        if pts:
            factors.append(RiskFactor("velocity_pressure", pts,
                f"{velocity_count}/{velocity_max} of velocity budget used"))

    # High-risk merchant category (0 or 20 pts).
    if req.mcc in HIGH_RISK_MCC:
        factors.append(RiskFactor("high_risk_mcc", 20,
            f"mcc '{req.mcc}' is high-risk"))

    # Off-hours (0 or 10 pts). Derived from the passed clock, never a hidden
    # call to now(), so a 3pm rehearsal and an 8pm stage slot behave the same.
    hour = time.localtime(now).tm_hour
    if hour < 6 or hour >= 20:
        factors.append(RiskFactor("off_hours", 10, f"action at {hour:02d}:00 local"))

    total = min(sum(f.points for f in factors), 100)
    return total, factors
