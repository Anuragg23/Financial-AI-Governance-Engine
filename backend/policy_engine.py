"""Policy Decision Point (PDP) — the granular per-agent permission model.

Declarative, Cedar/OPA-inspired: for a given agent (principal) attempting an
action on a resource under some context, decide allow/deny. The `evaluate`
signature is deliberately engine-agnostic so OPA or Cedar can be dropped in
behind it in production without touching the gateway.

Enforcement is DEFAULT-DENY: an action is allowed only if a matching allow rule
exists and all of its conditions pass. Every control in here fails closed —
including the time window, which previously swallowed malformed input and
returned True, silently disabling itself on a typo in the policy editor.
"""
from __future__ import annotations

import time
from typing import Optional

import downstream
from models import (ActionRequest, AllowRule, CheckResult, Conditions, Policy)

# Separation-of-duties: actions that must not be held by the same agent.
# If an agent is granted one side and attempts the other, deny. The pairs are
# also enforced at policy-write time, so a policy holding both sides can never
# be stored in the first place.
SOD_PAIRS: set[tuple[str, str]] = {
    ("payee.create", "payment.approve"),
    ("payment.initiate", "payment.approve"),
    # The agent that screens an applicant cannot be the agent that grants them
    # credit. Without this, one compromised agent approves its own fraudulent
    # application end to end and every individual action looks legitimate.
    ("fraud.screen", "credit.decision"),
    # The agent that opens a dispute cannot be the one that rules on it.
    ("dispute.file", "dispute.approve"),
}


def sod_conflict(allowed_actions: set[str], action: str) -> Optional[str]:
    """Return the conflicting action if `action` violates SoD given the agent's
    other granted actions, else None."""
    for a, b in SOD_PAIRS:
        if action == a and b in allowed_actions:
            return b
        if action == b and a in allowed_actions:
            return a
    return None


def sod_violations(allowed_actions: set[str]) -> list[tuple[str, str]]:
    """Every conflicting pair the agent would hold simultaneously. Used to reject
    a policy on write rather than discovering the conflict at request time."""
    return [(a, b) for a, b in sorted(SOD_PAIRS)
            if a in allowed_actions and b in allowed_actions]


def validate_policy(policy: Policy) -> list[str]:
    """Structural problems that must block a policy write. Returns human-readable
    errors; an empty list means the policy is storable."""
    errors: list[str] = []
    for a, b in sod_violations(policy.allowed_actions()):
        errors.append(f"separation of duties: an agent cannot hold both '{a}' and '{b}'")
    for rule in policy.allow:
        cond = rule.conditions
        if cond.time_window is not None and parse_window(cond.time_window) is None:
            errors.append(f"rule '{rule.action}': time_window '{cond.time_window}' is malformed")
        if cond.requires_ready:
            unknown = downstream.unknown_systems(cond.requires_ready)
            if unknown:
                errors.append(
                    f"rule '{rule.action}': unknown downstream system(s) {sorted(unknown)}; "
                    f"known systems are {sorted(downstream.DOWNSTREAM_SYSTEMS)}")
        if (cond.counterparty_allowlist is not None and cond.counterparty_denylist
                and set(cond.counterparty_allowlist) & set(cond.counterparty_denylist)):
            both = sorted(set(cond.counterparty_allowlist) & set(cond.counterparty_denylist))
            errors.append(f"rule '{rule.action}': counterparty both allowed and denied: {both}")
        if (cond.max_amount is not None and policy.caps.per_txn is not None
                and cond.max_amount > policy.caps.per_txn):
            errors.append(
                f"rule '{rule.action}': max_amount {cond.max_amount:,.0f} exceeds the "
                f"agent per-transaction cap {policy.caps.per_txn:,.0f}")
    if (policy.caps.per_txn is not None and policy.caps.daily is not None
            and policy.caps.per_txn > policy.caps.daily):
        errors.append("caps: per_txn cannot exceed daily")
    return errors


def parse_window(window: str) -> Optional[tuple[int, int]]:
    """Parse 'HH:MM-HH:MM' into minute offsets, or None if it is not valid.
    Returning None (rather than raising or defaulting) is what lets every caller
    treat a malformed window as a failed control instead of an absent one."""
    if not isinstance(window, str):
        return None
    parts = window.split("-")
    if len(parts) != 2:
        return None
    out: list[int] = []
    for part in parts:
        hm = part.strip().split(":")
        if len(hm) != 2:
            return None
        h, m = hm
        if not (h.isdigit() and m.isdigit()):
            return None
        hi, mi = int(h), int(m)
        if not (0 <= hi <= 23 and 0 <= mi <= 59):
            return None
        out.append(hi * 60 + mi)
    return out[0], out[1]


def _within_window(window: str, now: float) -> bool:
    """window is 'HH:MM-HH:MM' in local time. A window that does not parse is a
    FAILED check, not a skipped one."""
    parsed = parse_window(window)
    if parsed is None:
        return False
    start, end = parsed
    lt = time.localtime(now)
    cur = lt.tm_hour * 60 + lt.tm_min
    return start <= cur <= end if start <= end else (cur >= start or cur <= end)


def _check_conditions(cond: Conditions, req: ActionRequest, amount_usd: float,
                      now: float) -> list[CheckResult]:
    checks: list[CheckResult] = []

    if cond.max_amount is not None:
        ok = amount_usd <= cond.max_amount
        checks.append(CheckResult(
            name="max_amount", passed=ok,
            detail=f"{amount_usd:,.2f} USD <= {cond.max_amount:,.2f}" if ok
            else f"{amount_usd:,.2f} USD exceeds per-action max {cond.max_amount:,.2f}"))

    if cond.mcc_allowlist is not None:
        ok = req.mcc in cond.mcc_allowlist
        checks.append(CheckResult(
            name="mcc_allowlist", passed=ok,
            detail=f"mcc '{req.mcc}' allowed" if ok
            else f"mcc '{req.mcc}' not in allowlist {cond.mcc_allowlist}"))

    if cond.counterparty_denylist and req.counterparty in cond.counterparty_denylist:
        checks.append(CheckResult(
            name="counterparty_denylist", passed=False,
            detail=f"counterparty '{req.counterparty}' is explicitly blocked"))

    if cond.counterparty_allowlist is not None:
        ok = req.counterparty in cond.counterparty_allowlist
        checks.append(CheckResult(
            name="counterparty_allowlist", passed=ok,
            detail=f"counterparty '{req.counterparty}' allowed" if ok
            else f"counterparty '{req.counterparty}' not in allowlist"))

    if cond.time_window is not None:
        ok = _within_window(cond.time_window, now)
        checks.append(CheckResult(
            name="time_window", passed=ok,
            detail=f"within {cond.time_window}" if ok
            else f"outside allowed window {cond.time_window}"))

    return checks


def find_rule(policy: Policy, action: str) -> Optional[AllowRule]:
    """Single place that resolves an action to its rule. Duplicate actions are
    rejected at write time, so first match is the only match."""
    return next((r for r in policy.allow if r.action == action), None)


def evaluate(policy: Policy, req: ActionRequest, now: Optional[float] = None,
             amount_usd: Optional[float] = None) -> tuple[bool, str, list[CheckResult]]:
    """Return (allowed, reason, checks). Velocity and spend caps are enforced
    separately in the spend tracker (they need historical state).

    `amount_usd` is the FX-normalized figure. Conditions are always compared
    against it, never the raw amount, so a foreign-currency payment cannot walk
    past a USD ceiling.
    """
    now = now or time.time()
    amount_usd = req.amount if amount_usd is None else amount_usd
    checks: list[CheckResult] = []

    # Explicit deny wins.
    if req.action in policy.deny_actions:
        checks.append(CheckResult(name="explicit_deny", passed=False,
                                  detail=f"action '{req.action}' is explicitly denied"))
        return False, f"Action '{req.action}' explicitly denied by policy", checks

    # Separation of duties.
    conflict = sod_conflict(policy.allowed_actions(), req.action)
    if conflict:
        checks.append(CheckResult(name="separation_of_duties", passed=False,
                                  detail=f"'{req.action}' conflicts with granted '{conflict}'"))
        return (False,
                f"Separation-of-duties violation: '{req.action}' cannot be held with '{conflict}'",
                checks)

    # Default-deny: need a matching allow rule.
    rule = find_rule(policy, req.action)
    if rule is None:
        checks.append(CheckResult(name="grant", passed=False,
                                  detail=f"no allow rule for '{req.action}' (default-deny)"))
        return False, f"No permission granted for action '{req.action}' (default-deny)", checks

    checks.append(CheckResult(name="grant", passed=True,
                              detail=f"allow rule matched for '{req.action}'"))
    cond_checks = _check_conditions(rule.conditions, req, amount_usd, now)
    checks.extend(cond_checks)

    failed = [c for c in cond_checks if not c.passed]
    if failed:
        return False, f"Policy condition failed: {failed[0].detail}", checks
    return True, "Policy conditions satisfied", checks
