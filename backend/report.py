"""The post-run leading-indicator report.

The dossier answers "what happened". This answers the other question a control
owner has after a run: **what is about to happen?** The control plane is the
only component that sees every attempt, allowed and denied alike — the same
argument the dossier makes — so these six sections are computable here and
nowhere else in the stack:

    1. near_misses        ALLOWed (or held) actions riding within a threshold
                          of a control they passed
    2. permission_decay   grants with zero attempts over the observed window
    3. behavioural_drift  each agent's recent behaviour against its own baseline
    4. control_saturation which controls have ever actually bound a denial
    5. hitl_health        how the human-approval loop is really performing
    6. concentration      fleet-wide blast radius, ranked

Discipline, same as the dossier: every finding cites the audit sequence
numbers (or grant ids) behind it, every section renders when empty rather
than hiding, and the report is computed live from the chain on every request —
never pre-written, never cached — so it always reflects whatever just ran.

Honest limits, stated here and in the payload's caveats: findings are
evaluated against the *currently active* policy versions, and the binding
control behind a historical denial is classified from the recorded denial
reason (the per-control trace is not persisted on the chain record).
"""
from __future__ import annotations

import statistics
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from typing import Iterable, Optional

import policy_engine
from models import AuditRecord, EventType, Hold, HoldStatus, Outcome, Policy
from spend import _day_key

NEAR_MISS_THRESHOLD = 0.9          # "within 90% of a control it passed"
DRIFT_MIN_DECISIONS = 8            # fewer than this and drift is not computable
DRIFT_MIX_FLAG = 0.35              # total-variation distance on the action mix
DRIFT_AMOUNT_FLAG = 0.5            # 50% shift in mean amount
MAX_EVIDENCE_SEQS = 20             # cap per finding so the payload stays a page


def _plain(value):
    return value.value if hasattr(value, "value") else value


def _decisions(records: Iterable[AuditRecord]) -> list[AuditRecord]:
    return sorted((r for r in records if _plain(r.event_type) == "decision"),
                  key=lambda r: r.seq)


def _scope_policy(r: AuditRecord, policies: dict[str, Policy]) -> Optional[Policy]:
    """The policy that governed the record: policy_id names the delegator for a
    mandate request, the agent itself otherwise."""
    return policies.get(r.policy_id or r.agent_id)


# --------------------------------------------------------------------------
# 1. Near-misses
# --------------------------------------------------------------------------
def _near_misses(decisions: list[AuditRecord], policies: dict[str, Policy],
                 fleet_daily_cap: float, threshold: float) -> dict:
    """Every action that PASSED the hard controls while riding within
    `threshold` of one of them: the per-action ceiling, a daily or per-MCC or
    fleet cap, or its velocity window. Outcome ALLOW means it went through;
    outcome HOLD means policy passed and only the risk supervisor froze it —
    both are near-misses of the *hard* control, and the row says which.

    The replay reconstructs the day counters and velocity windows the spend
    tracker held at the time, so utilization is what the control actually saw."""
    items: list[dict] = []
    agent_daily: dict[tuple[str, str], float] = defaultdict(float)
    agent_mcc_daily: dict[tuple[str, str, str], float] = defaultdict(float)
    fleet_daily: dict[str, float] = defaultdict(float)
    attempts: dict[str, list[float]] = defaultdict(list)

    def near(seq, r, control, observed, limit, outcome, detail):
        utilization = observed / limit if limit else 0.0
        if threshold <= utilization <= 1.0:
            items.append({
                "seq": seq, "agent_id": r.agent_id, "action": r.action,
                "outcome": outcome, "amount_usd": round(r.amount_usd, 2),
                "control": control, "utilization": round(utilization, 4),
                "observed": round(observed, 2), "limit": round(limit, 2),
                "detail": detail,
            })

    for r in decisions:
        scope = r.policy_id or r.agent_id
        outcome = _plain(r.outcome)
        policy = _scope_policy(r, policies)
        # Attempts feed the velocity window whatever the outcome, matching the
        # tracker: denied probes are not free.
        attempts[scope].append(r.timestamp)

        if policy is None or outcome not in ("ALLOW", "HOLD"):
            continue
        day = _day_key(r.timestamp)
        rule = policy_engine.find_rule(policy, r.action)
        amount = r.amount_usd or 0.0

        if rule is not None and rule.conditions.max_amount and amount > 0:
            near(r.seq, r, "max_amount", amount, rule.conditions.max_amount, outcome,
                 f"{amount:,.2f} USD against the {rule.conditions.max_amount:,.2f} "
                 f"per-action ceiling")
        if policy.caps.per_txn and amount > 0:
            near(r.seq, r, "cap_per_txn", amount, policy.caps.per_txn, outcome,
                 f"{amount:,.2f} USD against the {policy.caps.per_txn:,.2f} "
                 f"per-transaction cap")
        if policy.caps.daily and amount > 0:
            projected = agent_daily[(scope, day)] + amount
            near(r.seq, r, "cap_agent_daily", projected, policy.caps.daily, outcome,
                 f"day total {projected:,.2f} of the {policy.caps.daily:,.2f} daily cap")
        if r.mcc and policy.caps.per_mcc and amount > 0:
            ceiling = policy.caps.per_mcc.get(r.mcc)
            if ceiling:
                projected = agent_mcc_daily[(scope, r.mcc, day)] + amount
                near(r.seq, r, "cap_mcc_daily", projected, ceiling, outcome,
                     f"'{r.mcc}' day total {projected:,.2f} of its {ceiling:,.2f} cap")
        if fleet_daily_cap and amount > 0:
            projected = fleet_daily[day] + amount
            near(r.seq, r, "cap_fleet_daily", projected, fleet_daily_cap, outcome,
                 f"fleet day total {projected:,.2f} of the {fleet_daily_cap:,.2f} cap")
        if rule is not None and rule.conditions.velocity:
            v = rule.conditions.velocity
            window = attempts[scope]
            count = len(window) - bisect_left(window, r.timestamp - v.per_seconds)
            near(r.seq, r, "velocity", count, v.max_count, outcome,
                 f"{count} of {v.max_count} attempts inside {v.per_seconds}s")

        if outcome == "ALLOW":            # only an ALLOW consumes budget
            agent_daily[(scope, day)] += amount
            fleet_daily[day] += amount
            if r.mcc:
                agent_mcc_daily[(scope, r.mcc, day)] += amount

    items.sort(key=lambda i: i["utilization"], reverse=True)
    return {
        "threshold": threshold,
        "checked_decisions": len(decisions),
        "items": items,
        "note": ("Actions that passed every hard control while inside "
                 f"{(1 - threshold) * 100:.0f}% of one. An attacker sizing a drain "
                 "to ride under a ceiling lives in this section, not in the denials."
                 if items else
                 f"No allowed or held action came within {(1 - threshold) * 100:.0f}% "
                 f"of a ceiling, cap or velocity window it passed."),
    }


# --------------------------------------------------------------------------
# 2. Permission decay
# --------------------------------------------------------------------------
def _permission_decay(decisions: list[AuditRecord], policies: dict[str, Policy],
                      now: float) -> dict:
    """Grants with zero attempts, allowed or denied, over the observed window.
    The dossier's authority review diffs grant against attempts; this adds the
    time axis: how long each unused grant has been sitting there."""
    attempted: dict[tuple[str, str], int] = Counter()
    last_used: dict[tuple[str, str], float] = {}
    for r in decisions:
        attempted[(r.agent_id, r.action)] += 1
        last_used[(r.agent_id, r.action)] = r.timestamp
        if r.policy_id and r.policy_id != r.agent_id:
            # A delegated request also exercises the delegator's grant.
            attempted[(r.policy_id, r.action)] += 1
            last_used[(r.policy_id, r.action)] = r.timestamp

    window_start = decisions[0].timestamp if decisions else now
    items = []
    granted_total = 0
    for agent_id, policy in sorted(policies.items()):
        for action in sorted(policy.allowed_actions()):
            granted_total += 1
            if attempted[(agent_id, action)] == 0:
                items.append({
                    "grant_id": f"{agent_id}/{action}@v{policy.version}",
                    "agent_id": agent_id, "action": action,
                    "policy_version": policy.version,
                    "granted_at": policy.updated_at,
                    "unused_for_seconds": round(max(0.0, now - max(
                        window_start, policy.updated_at or window_start)), 1),
                    "attempts": 0,
                })
    return {
        "observed_from": window_start, "observed_to": now,
        "grants_total": granted_total, "items": items,
        "note": (f"{len(items)} of {granted_total} granted permissions saw zero "
                 "attempts in the observed window. Least privilege says an unused "
                 "grant is attack surface with no offsetting value."
                 if items else
                 f"All {granted_total} granted permissions were exercised at least "
                 "once in the observed window."),
    }


# --------------------------------------------------------------------------
# 3. Behavioural drift
# --------------------------------------------------------------------------
def _behavioural_drift(decisions: list[AuditRecord]) -> dict:
    """Each agent's most recent window against its own prior baseline: action
    mix (total-variation distance), amount distribution (mean shift), and
    counterparty set (novel counterparties). Deliberately simple arithmetic —
    the value is that it is honestly computed from the chain, not that the
    statistic is clever."""
    by_agent: dict[str, list[AuditRecord]] = defaultdict(list)
    for r in decisions:
        by_agent[r.agent_id].append(r)

    items, insufficient = [], []
    for agent_id, recs in sorted(by_agent.items()):
        if len(recs) < DRIFT_MIN_DECISIONS:
            insufficient.append({"agent_id": agent_id, "decisions": len(recs),
                                 "needed": DRIFT_MIN_DECISIONS})
            continue
        half = len(recs) // 2
        baseline, recent = recs[:half], recs[half:]

        def mix(rs):
            c = Counter(r.action for r in rs)
            total = sum(c.values())
            return {a: n / total for a, n in c.items()}

        mix_a, mix_b = mix(baseline), mix(recent)
        tvd = 0.5 * sum(abs(mix_a.get(a, 0.0) - mix_b.get(a, 0.0))
                        for a in set(mix_a) | set(mix_b))

        amt_a = [r.amount_usd for r in baseline if r.amount_usd]
        amt_b = [r.amount_usd for r in recent if r.amount_usd]
        mean_a = statistics.mean(amt_a) if amt_a else 0.0
        mean_b = statistics.mean(amt_b) if amt_b else 0.0
        amount_shift = (abs(mean_b - mean_a) / mean_a) if mean_a else (
            1.0 if mean_b else 0.0)

        cp_a = {r.counterparty for r in baseline if r.counterparty}
        cp_b = {r.counterparty for r in recent if r.counterparty}
        novel = sorted(cp_b - cp_a)

        flagged = (tvd >= DRIFT_MIX_FLAG or amount_shift >= DRIFT_AMOUNT_FLAG
                   or bool(novel))
        items.append({
            "agent_id": agent_id,
            "flagged": flagged,
            "decisions": len(recs),
            "baseline_seqs": [baseline[0].seq, baseline[-1].seq],
            "recent_seqs": [recent[0].seq, recent[-1].seq],
            "action_mix_shift": round(tvd, 4),
            "mean_amount_baseline_usd": round(mean_a, 2),
            "mean_amount_recent_usd": round(mean_b, 2),
            "amount_shift": round(amount_shift, 4),
            "novel_counterparties": novel[:MAX_EVIDENCE_SEQS],
        })
    flagged = [i for i in items if i["flagged"]]
    return {
        "items": items,
        "insufficient_history": insufficient,
        "thresholds": {"action_mix_shift": DRIFT_MIX_FLAG,
                       "amount_shift": DRIFT_AMOUNT_FLAG,
                       "min_decisions": DRIFT_MIN_DECISIONS},
        "note": (f"{len(flagged)} agent{'' if len(flagged) == 1 else 's'} drifted "
                 "against their own baseline (recent half of the window vs the "
                 "first half)." if flagged else
                 "No agent's recent behaviour drifted from its own baseline "
                 "beyond the thresholds."),
    }


# --------------------------------------------------------------------------
# 4. Control saturation
# --------------------------------------------------------------------------
# The per-control trace is not persisted on the chain record, so the binding
# control behind a historical denial is classified from the recorded reason.
# Reasons are deterministic strings written by the gateway, the policy engine
# and the spend tracker, which is what makes this classification honest rather
# than a guess; anything unrecognized lands in "other", visibly.
_REASON_RULES: list[tuple[str, str]] = [
    ("Fleet emergency-stopped", "emergency_stop"),
    ("is revoked", "revocation"),
    ("Unknown agent", "identity"),
    ("No FX rate", "fx_normalize"),
    ("explicitly denied by policy", "explicit_deny"),
    ("Separation-of-duties", "separation_of_duties"),
    ("No permission granted", "grant"),
    ("exceeds per-action max", "max_amount"),
    ("mcc", "mcc_allowlist"),
    ("explicitly blocked", "counterparty_denylist"),
    ("not in allowlist", "counterparty_allowlist"),
    ("window", "time_window"),
    ("Downstream systems not ready", "downstream_ready"),
    ("Per-transaction cap", "cap_per_txn"),
    ("Agent daily cap", "cap_agent_daily"),
    ("Per-MCC daily cap", "cap_mcc_daily"),
    ("Fleet-wide daily cap", "cap_fleet_daily"),
    ("Velocity limit", "velocity"),
    ("Audit log unavailable", "audit_durability"),
]


def binding_control_from_reason(reason: str) -> str:
    for needle, control in _REASON_RULES:
        if needle in (reason or ""):
            return control
    return "other"


def _defined_controls(policies: dict[str, Policy], fleet_daily_cap: float
                      ) -> dict[str, set[str]]:
    """control name -> which agents' policies define it. The universe the
    saturation section reports over: a control nobody defined cannot be dead."""
    defined: dict[str, set[str]] = defaultdict(set)
    for agent_id, p in policies.items():
        if p.caps.per_txn:
            defined["cap_per_txn"].add(agent_id)
        if p.caps.daily:
            defined["cap_agent_daily"].add(agent_id)
        if p.caps.per_mcc:
            defined["cap_mcc_daily"].add(agent_id)
        if p.sod_conflicts:
            defined["separation_of_duties"].add(agent_id)
        if p.deny_actions:
            defined["explicit_deny"].add(agent_id)
        for rule in p.allow:
            c = rule.conditions
            if c.max_amount is not None:
                defined["max_amount"].add(agent_id)
            if c.mcc_allowlist is not None:
                defined["mcc_allowlist"].add(agent_id)
            if c.counterparty_allowlist is not None:
                defined["counterparty_allowlist"].add(agent_id)
            if c.counterparty_denylist:
                defined["counterparty_denylist"].add(agent_id)
            if c.time_window is not None:
                defined["time_window"].add(agent_id)
            if c.velocity is not None:
                defined["velocity"].add(agent_id)
            if c.requires_ready:
                defined["downstream_ready"].add(agent_id)
    if fleet_daily_cap:
        defined["cap_fleet_daily"].add("*fleet*")
    # Structural controls every request passes through, defined by construction.
    defined["grant"].add("*default-deny*")
    return defined


def _control_saturation(decisions: list[AuditRecord], policies: dict[str, Policy],
                        fleet_daily_cap: float) -> dict:
    """For every control defined in policy: how many times has it ever been the
    binding reason for a denial, fleet-wide. Zero means either dead policy or an
    untested defence — the row flags both readings and picks neither."""
    bound: dict[str, list[int]] = defaultdict(list)
    for r in decisions:
        if _plain(r.outcome) == "DENY":
            bound[binding_control_from_reason(r.reason)].append(r.seq)

    defined = _defined_controls(policies, fleet_daily_cap)
    items = []
    for control in sorted(set(defined) | set(bound)):
        seqs = bound.get(control, [])
        items.append({
            "control": control,
            "defined_by": sorted(defined.get(control, [])),
            "binding_denials": len(seqs),
            "seqs": seqs[-MAX_EVIDENCE_SEQS:],
            "status": "binding" if seqs else "never_bound",
            "reading": ("has actually refused actions" if seqs else
                        "never the binding reason for a denial: either dead "
                        "policy or an untested defence"),
        })
    items.sort(key=lambda i: i["binding_denials"], reverse=True)
    never = [i["control"] for i in items if i["status"] == "never_bound"]
    return {
        "items": items,
        "note": (f"{len(never)} defined control{'' if len(never) == 1 else 's'} "
                 f"never bound a denial ({', '.join(never)}). Dead policy and "
                 "untested defence look identical from here; deciding which is "
                 "the control owner's job, not the report's."
                 if never else
                 "Every defined control has been the binding reason for at "
                 "least one denial."),
    }


# --------------------------------------------------------------------------
# 5. HITL health
# --------------------------------------------------------------------------
def _hitl_health(holds: list[Hold]) -> dict:
    """How the human loop is actually performing, from the hold queue itself:
    volume, median time to a decision, how often nobody answered (expiry is a
    deny, by design), and how often an operator released with changed
    parameters (the override)."""
    resolved = [h for h in holds if h.resolved_at]
    open_now = [h for h in holds if h.status in (HoldStatus.PENDING,
                                                 HoldStatus.ESCALATED)]
    approved = [h for h in resolved if h.status == HoldStatus.APPROVED]
    expired = [h for h in resolved if h.status == HoldStatus.EXPIRED]
    decision_seconds = [round(h.resolved_at - h.created_at, 1) for h in resolved]
    overrides = [h for h in approved
                 if "operator parameters" in (h.resolution_reason or "")]
    return {
        "hold_volume": len(holds),
        "open": len(open_now),
        "resolved": len(resolved),
        "outcomes": {s.value: sum(1 for h in resolved if h.status == s)
                     for s in (HoldStatus.APPROVED, HoldStatus.REJECTED,
                               HoldStatus.EXPIRED, HoldStatus.REFUSED)},
        "median_time_to_decision_s": (round(statistics.median(decision_seconds), 1)
                                      if decision_seconds else None),
        "expiry_as_deny_rate": (round(len(expired) / len(resolved), 4)
                                if resolved else None),
        "operator_override_rate": (round(len(overrides) / len(approved), 4)
                                   if approved else None),
        "seqs": sorted(h.seq for h in holds)[-MAX_EVIDENCE_SEQS:],
        "note": ("No action has been held for a human yet, so there is no loop "
                 "to measure." if not holds else
                 f"{len(holds)} hold{'' if len(holds) == 1 else 's'} observed; "
                 f"{len(expired)} expired unanswered and failed closed."),
    }


# --------------------------------------------------------------------------
# 6. Concentration
# --------------------------------------------------------------------------
def _concentration(policies: dict[str, Policy], journeys: dict) -> dict:
    """Fleet-wide blast radius: agents ranked by how many in-flight journeys
    stall if this one agent is revoked right now. The per-agent computation is
    the dossier's; this is the ranking a fleet owner reads."""
    from journey import blast_radius
    items = []
    for agent_id in sorted(policies):
        br = blast_radius(agent_id, journeys)
        items.append({
            "agent_id": agent_id,
            "in_flight_stalled": br["in_flight"],
            "stages_owned": len(br["owns"]),
            "stages_stalled_downstream": len(br["stalls"]),
            "journeys": [{"journey_id": a["journey_id"], "applicant": a["applicant"],
                          "blocked_on": a["blocked_on"]}
                         for a in br["applicants"][:MAX_EVIDENCE_SEQS]],
            "summary": br["summary"],
        })
    items.sort(key=lambda i: (i["in_flight_stalled"], i["stages_owned"],
                              i["stages_stalled_downstream"]), reverse=True)
    stalled = sum(i["in_flight_stalled"] for i in items)
    return {
        "items": items,
        "note": ("No journey is in flight, so revoking any agent strands nobody "
                 "right now. The stage-ownership ranking still stands."
                 if stalled == 0 else
                 "Agents ranked by how many in-flight customers stop if that "
                 "one agent is revoked."),
    }


# --------------------------------------------------------------------------
# The report
# --------------------------------------------------------------------------
def build_fleet_report(*, records: Iterable[AuditRecord],
                       policies: dict[str, Policy], holds: list[Hold],
                       journeys: dict, fleet_daily_cap: float,
                       chain_head: str = "", now: Optional[float] = None,
                       near_miss_threshold: float = NEAR_MISS_THRESHOLD) -> dict:
    """Assemble all six sections from the chain and current policy state.
    Called on every request; nothing here is cached or pre-written."""
    now = now or time.time()
    decisions = _decisions(records)
    return {
        "generated_at": now,
        "kind": "fleet_leading_indicator_report",
        "chain": {
            "decisions": len(decisions),
            "first_seq": decisions[0].seq if decisions else None,
            "last_seq": decisions[-1].seq if decisions else None,
            "head": chain_head,
        },
        "policy_versions": {a: p.version for a, p in sorted(policies.items())},
        "near_misses": _near_misses(decisions, policies, fleet_daily_cap,
                                    near_miss_threshold),
        "permission_decay": _permission_decay(decisions, policies, now),
        "behavioural_drift": _behavioural_drift(decisions),
        "control_saturation": _control_saturation(decisions, policies,
                                                  fleet_daily_cap),
        "hitl_health": _hitl_health(holds),
        "concentration": _concentration(policies, journeys),
        "caveats": [
            "Computed live from the audit chain at request time; nothing is "
            "cached across requests.",
            "Findings are evaluated against the currently active policy "
            "versions, named above.",
            "The binding control behind a historical denial is classified from "
            "the recorded denial reason; unrecognized reasons land in 'other' "
            "rather than being guessed.",
        ],
    }
