"""Policy simulation — what-if replay.

Before a risk officer activates a policy change, replay recorded traffic
against the candidate and report the delta: "this change would have denied 14
payments totalling $2.1M and held 3 more." Activating a cap change blind is how
a control either does nothing or halts the business, and neither is discovered
until it has already happened.

The replay is honest about its bounds. It re-runs policy conditions, spend caps,
per-MCC ceilings, velocity and the risk model against the recorded request
stream, rebuilding counterparty history as it goes. It does not re-run the
emergency stop or revocations, because those were operator decisions at the
time, not properties of the policy under test.
"""
from __future__ import annotations

import time
from typing import Optional

import policy_engine
import risk as risk_mod
from fx import FXTable
from models import (ActionRequest, EventType, GovernanceConfig, Outcome, Policy)
from risk import CounterpartyStats
from spend import SpendTracker


def _outcome_of(record) -> str:
    return record.outcome.value if hasattr(record.outcome, "value") else record.outcome


def simulate_policy(*, audit, candidate: Policy, config: GovernanceConfig,
                    fleet_daily_cap: float, since: Optional[float] = None,
                    fx: Optional[FXTable] = None, now: Optional[float] = None) -> dict:
    """Replay every recorded decision for `candidate.agent_id` through the
    candidate policy. Returns per-outcome counts, the transitions between the
    recorded outcome and the simulated one, and the sampled examples an operator
    needs to judge the change."""
    now = now or time.time()
    since = since if since is not None else now - 7 * 86_400
    fx = fx or FXTable()
    agent_id = candidate.agent_id

    records = [r for r in audit.query(since=since, agent_id=agent_id,
                                      event_type=EventType.DECISION.value)]
    spend = SpendTracker(fleet_daily_cap)          # fresh counters, no store
    counterparties: dict[str, CounterpartyStats] = {}

    counts = {"ALLOW": 0, "DENY": 0, "HOLD": 0}
    transitions: dict[str, int] = {}
    newly_denied_total = 0.0
    examples: list[dict] = []

    for rec in records:
        req = ActionRequest(agent_id=agent_id, action=rec.action, amount=rec.amount,
                            currency=rec.currency, counterparty=rec.counterparty,
                            mcc=rec.mcc)
        at = rec.timestamp
        amount_usd = rec.amount_usd or fx.to_usd(rec.amount, rec.currency)
        spend.record_attempt(agent_id, at)

        ok, reason, _ = policy_engine.evaluate(candidate, req, at, amount_usd)
        velocity = None
        rule = policy_engine.find_rule(candidate, rec.action)
        if rule:
            velocity = rule.conditions.velocity
        if ok:
            ok, reason, _ = spend.check(agent_id, amount_usd, rec.mcc, candidate.caps,
                                        velocity, at)

        if not ok:
            simulated = "DENY"
        else:
            vcount = spend.snapshot(agent_id, velocity, at)["velocity_count"]
            score, _ = risk_mod.score(
                req, candidate.caps, counterparties.get(rec.counterparty or ""),
                vcount, velocity.max_count if velocity else 0, at, config, amount_usd)
            simulated = ("HOLD" if config.hitl_enabled and score >= config.risk_threshold
                         else "ALLOW")
            if simulated == "ALLOW":
                spend.reserve(agent_id, amount_usd, rec.mcc, at)
                if rec.counterparty:
                    st = counterparties.setdefault(
                        rec.counterparty, CounterpartyStats(first_seen=at))
                    st.payment_count += 1
                    st.total_usd += amount_usd
                    st.last_seen = at

        counts[simulated] += 1
        actual = _outcome_of(rec)
        key = f"{actual}->{simulated}"
        transitions[key] = transitions.get(key, 0) + 1
        if actual == "ALLOW" and simulated != "ALLOW":
            newly_denied_total += amount_usd
            if len(examples) < 20:
                examples.append({
                    "seq": rec.seq, "at": rec.timestamp, "action": rec.action,
                    "amount_usd": amount_usd, "counterparty": rec.counterparty,
                    "mcc": rec.mcc, "was": actual, "would_be": simulated,
                    "reason": reason})

    changed = sum(n for k, n in transitions.items() if k.split("->")[0] != k.split("->")[1])
    return {
        "agent_id": agent_id,
        "candidate_version": candidate.version,
        "window_start": since,
        "window_end": now,
        "records_replayed": len(records),
        "simulated_counts": counts,
        "transitions": transitions,
        "changed": changed,
        "newly_blocked_usd": round(newly_denied_total, 2),
        "examples": examples,
        "summary": (
            f"Replayed {len(records)} recorded actions for {agent_id}. "
            f"{changed} would change outcome; "
            f"{transitions.get('ALLOW->DENY', 0)} previously-allowed actions would be "
            f"denied and {transitions.get('ALLOW->HOLD', 0)} held, "
            f"totalling {newly_denied_total:,.0f} USD."),
        "caveats": [
            "Emergency stop and revocations are not replayed: they were operator "
            "decisions at the time, not properties of the policy under test.",
            "Counterparty history is rebuilt from the replayed window only, so "
            "relationships older than the window read as novel.",
        ],
    }
