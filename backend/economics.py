"""Fleet economics: what each agent is worth, what it costs, and what governance
is costing you.

Everything else in Aegis answers "was this action allowed, and why". That is the
safety question, and it is the one every panel on the console is a view onto.
It is not the question a bank actually has to answer about a fleet, which is:
*should this agent exist, with this authority, at this cost?* Nothing else in the
stack can answer that, because the control plane is the only component that sees
every action by every agent, allowed and denied alike. A cost dashboard sees the
allowed ones. A model-ops tool sees one agent. The PEP sees all of it.

**Where the numbers come from, stated once, plainly.** Unit economics are
*modeled assumptions*, declared in `PROFILES` below with the reasoning attached
to each one. Counts are *real*: they are decisions taken by this gateway and
written to the hash chain. So every figure here is a stated assumption
multiplied by a measured count, and the console labels it that way. This is a
hackathon prototype and none of these figures is a claim about anyone's book.

Two derived signals, which are the whole point of the module:

* **Blocked value.** A DENY has a price. It is the only number in the product
  that argues *against* tightening a control, which is exactly why it belongs
  in a governance tool. Governance that can only tighten is a tax nobody can
  measure; this prices it.
* **Cost per success.** Cost is incurred on every attempt; value is delivered
  only on an ALLOW. An agent that is denied most of the time therefore burns
  budget per useful outcome, and that ratio is derived entirely from real
  counts. It is the honest version of "this agent is slow and expensive": we
  do not model agent runtime, because we do not measure agent runtime.
"""
from __future__ import annotations

import time
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Iterable, Optional

from models import AuditRecord, CheckResult, EventType, Outcome

# --------------------------------------------------------------------------
# The modeled unit economics
# --------------------------------------------------------------------------
# Each agent's value is booked per ALLOWed action; cost is incurred per attempt,
# because a denied model call still bills. `basis` is what an operator sees when
# they ask where a number came from, and it is deliberately written as an
# assumption rather than a fact.


@dataclass(frozen=True)
class Profile:
    agent_id: str
    value_per_success_usd: float
    cost_per_action_usd: float
    basis: str


PROFILES: dict[str, Profile] = {p.agent_id: p for p in [
    Profile("application-agent", 12.0, 0.04,
            "Assumed cost avoided per screening step handled without a human "
            "reviewer. Cost is a bureau/KYC vendor call plus model tokens."),
    Profile("decisioning-agent", 1_850.0, 0.35,
            "Assumed 3-year contribution of one approved and activated card. "
            "This is the single largest assumption in the model and the one to "
            "challenge first. Cost is a long-context underwriting call."),
    Profile("fulfillment-agent", 40.0, 0.02,
            "Assumed cost avoided per provisioning step against seven "
            "downstream systems. Cost is orchestration, not inference."),
    Profile("servicing-agent", 6.0, 0.31,
            "Assumed value of one servicing interaction deflected from a "
            "contact centre. Cost is high because every inbound support ticket "
            "is a long-context call whether or not it ends in an action."),
    Profile("billpay-agent", 4.0, 0.01,
            "Assumed cost avoided per statement payment executed without "
            "manual handling."),
    Profile("dispute-agent", 120.0, 0.18,
            "Assumed retention value of one dispute resolved inside SLA, net "
            "of provisional credit risk."),
    Profile("payroll-agent", 25.0, 0.02,
            "Assumed cost avoided per corporate payroll disbursement."),
    Profile("heartbeat-agent", 0.0, 0.0,
            "Benchmark instrument, not a business agent. Deliberately valued "
            "at zero so load testing cannot inflate the fleet's numbers."),
]}

DEFAULT_PROFILE = Profile("", 0.0, 0.0, "No economic profile declared for this agent.")

# --------------------------------------------------------------------------
# Flag thresholds
# --------------------------------------------------------------------------
# Flag 1: a high-value agent is being over-blocked. Denominated in dollars
# rather than a denial count, because six denied $12 screenings is noise and one
# denied application is not.
BLOCKED_VALUE_ALERT_USD = 5_000.0
# Flag 2: an agent is consuming a disproportionate share of fleet cost for a
# negligible share of fleet value. Both shares, plus a floor on attempts, so a
# single action cannot trip it.
COST_SHARE_ALERT = 0.20
VALUE_SHARE_CEILING = 0.10
MIN_ATTEMPTS_FOR_WASTE_FLAG = 15


@dataclass
class AgentTally:
    """Live per-agent counters. Rebuilt from the audit chain at startup, so a
    restart is not a free reset of the economics the same way it is not a free
    reset of the velocity windows."""
    agent_id: str
    allow: int = 0
    deny: int = 0
    hold: int = 0
    value_usd: float = 0.0
    blocked_usd: float = 0.0
    cost_usd: float = 0.0
    # Measured token cost, accumulated from agent-reported usage. When any is
    # present it supersedes the modeled cost_per_action for this agent, and the
    # dossier says so. Kept separate so the two never silently mix.
    measured_cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    measured_actions: int = 0
    # Distinct actions seen, split by whether the agent ever got one through.
    attempted_actions: Counter = field(default_factory=Counter)
    allowed_actions: Counter = field(default_factory=Counter)
    # Which control actually bound on each denial: the first check that failed.
    binding_controls: Counter = field(default_factory=Counter)
    # Enforcement overhead for this agent's decisions. Real, measured, and
    # explicitly not a claim about how long the agent itself took to think.
    latencies: deque = field(default_factory=lambda: deque(maxlen=2000))
    last_decision_at: Optional[float] = None

    @property
    def attempts(self) -> int:
        return self.allow + self.deny + self.hold

    @property
    def effective_cost_usd(self) -> float:
        """Measured token cost once the agent has reported any usage; the modeled
        assumption until then. Never a blend of the two."""
        return self.measured_cost_usd if self.measured_actions else self.cost_usd

    @property
    def cost_basis(self) -> str:
        return "measured" if self.measured_actions else "modeled"

    def percentiles(self) -> dict:
        if not self.latencies:
            return {"p50": 0.0, "p95": 0.0, "n": 0}
        s = sorted(self.latencies)
        at = lambda q: s[min(len(s) - 1, int(q * (len(s) - 1)))]
        return {"p50": round(at(0.50), 4), "p95": round(at(0.95), 4), "n": len(s)}


def binding_control(checks: Iterable[CheckResult]) -> str:
    """The control that actually denied the action: the first one that failed.

    Everything after it never ran, which is the same fail-closed ordering the
    decision drawer renders. Reading the *last* check would name whichever
    control happened to be last in the list and would be wrong roughly as often
    as it was right."""
    for c in checks or []:
        if not c.passed:
            return c.name
    return "unknown"


class EconomicsEngine:
    """Observes every decision and answers per-agent economic questions.

    Deliberately an in-process observer on the decision path rather than a query
    over the audit table: `/admin/state` polls once a second, and an aggregate
    that rescans the chain per agent per poll is a self-inflicted performance
    problem in a product whose headline number is enforcement latency."""

    def __init__(self, profiles: Optional[dict[str, Profile]] = None) -> None:
        self.profiles = profiles if profiles is not None else PROFILES
        self.tallies: dict[str, AgentTally] = {}

    # ---- ingest ----------------------------------------------------------
    def profile(self, agent_id: str) -> Profile:
        return self.profiles.get(agent_id, DEFAULT_PROFILE)

    def _tally(self, agent_id: str) -> AgentTally:
        t = self.tallies.get(agent_id)
        if t is None:
            t = self.tallies[agent_id] = AgentTally(agent_id)
        return t

    def record(self, agent_id: str, action: str, outcome: Outcome,
               *, latency_ms: float = 0.0, checks: Optional[list[CheckResult]] = None,
               now: Optional[float] = None, token_cost_usd: float = 0.0,
               input_tokens: int = 0, output_tokens: int = 0) -> None:
        prof = self.profile(agent_id)
        t = self._tally(agent_id)
        t.attempted_actions[action] += 1
        t.cost_usd += prof.cost_per_action_usd
        if token_cost_usd or input_tokens or output_tokens:
            t.measured_cost_usd += token_cost_usd
            t.input_tokens += input_tokens
            t.output_tokens += output_tokens
            t.measured_actions += 1
        t.last_decision_at = now or time.time()
        if latency_ms:
            t.latencies.append(latency_ms)

        outcome = Outcome(outcome) if not isinstance(outcome, Outcome) else outcome
        if outcome == Outcome.ALLOW:
            t.allow += 1
            t.allowed_actions[action] += 1
            t.value_usd += prof.value_per_success_usd
        elif outcome == Outcome.DENY:
            t.deny += 1
            t.blocked_usd += prof.value_per_success_usd
            t.binding_controls[binding_control(checks or [])] += 1
        else:
            t.hold += 1

    def resolve_hold(self, agent_id: str, action: str, outcome: Outcome,
                     *, checks: Optional[list[CheckResult]] = None,
                     now: Optional[float] = None) -> None:
        """A held action was approved, rejected or refused at release.

        Deliberately not `record`: a held-then-approved action is *one* agent
        attempt that the gateway evaluated twice, so it must move from the hold
        column into allow or deny without billing a second model call. Counting
        it as a fresh attempt would inflate cost for exactly the agents whose
        actions are risky enough to reach a human, which is backwards."""
        t = self._tally(agent_id)
        prof = self.profile(agent_id)
        if t.hold:
            t.hold -= 1
        t.last_decision_at = now or time.time()
        outcome = Outcome(outcome) if not isinstance(outcome, Outcome) else outcome
        if outcome == Outcome.ALLOW:
            t.allow += 1
            t.allowed_actions[action] += 1
            t.value_usd += prof.value_per_success_usd
        else:
            t.deny += 1
            t.blocked_usd += prof.value_per_success_usd
            t.binding_controls[binding_control(checks or [])] += 1

    def rebuild(self, records: Iterable[AuditRecord]) -> None:
        """Replay the chain at startup. The per-control trace is not persisted
        on the record, so a rebuilt tally carries counts and money but attributes
        its denials to `unknown` until the process sees a live denial. Named here
        rather than hidden, because a binding-control histogram that silently
        lost its history would be worse than one that says so."""
        self.tallies.clear()
        for r in records:
            if r.event_type == EventType.DECISION:
                self.record(r.agent_id, r.action, r.outcome, now=r.timestamp,
                            token_cost_usd=getattr(r, "token_cost_usd", 0.0) or 0.0,
                            input_tokens=getattr(r, "input_tokens", 0) or 0,
                            output_tokens=getattr(r, "output_tokens", 0) or 0)
            elif r.event_type == EventType.APPROVAL and r.outcome != Outcome.HOLD:
                # A release, a rejection or a timeout auto-deny. An escalation is
                # also an APPROVAL event but keeps outcome HOLD, and must not
                # resolve the hold it is escalating.
                self.resolve_hold(r.agent_id, r.action, r.outcome, now=r.timestamp)

    def reset(self) -> None:
        self.tallies.clear()

    # ---- reads -----------------------------------------------------------
    def fleet_totals(self) -> dict:
        value = sum(t.value_usd for t in self.tallies.values())
        cost = sum(t.effective_cost_usd for t in self.tallies.values())
        blocked = sum(t.blocked_usd for t in self.tallies.values())
        measured = sum(t.measured_actions for t in self.tallies.values())
        return {"value_usd": round(value, 2), "cost_usd": round(cost, 4),
                "blocked_usd": round(blocked, 2),
                "net_usd": round(value - cost, 2),
                "attempts": sum(t.attempts for t in self.tallies.values()),
                "measured_actions": measured,
                "input_tokens": sum(t.input_tokens for t in self.tallies.values()),
                "output_tokens": sum(t.output_tokens for t in self.tallies.values())}

    def agent_economics(self, agent_id: str) -> dict:
        t = self.tallies.get(agent_id) or AgentTally(agent_id)
        prof = self.profile(agent_id)
        totals = self.fleet_totals()
        cost = t.effective_cost_usd
        cost_share = (cost / totals["cost_usd"]) if totals["cost_usd"] else 0.0
        value_share = (t.value_usd / totals["value_usd"]) if totals["value_usd"] else 0.0
        return {
            "agent_id": agent_id,
            "value_usd": round(t.value_usd, 2),
            "cost_usd": round(cost, 4),
            "blocked_usd": round(t.blocked_usd, 2),
            "net_usd": round(t.value_usd - cost, 2),
            "cost_share": round(cost_share, 4),
            "value_share": round(value_share, 4),
            # Cost per useful outcome. None rather than zero when nothing has
            # succeeded, because "no successes yet" and "free" are opposites and
            # rendering both as 0.00 would invert the meaning.
            "cost_per_success_usd": round(cost / t.allow, 4) if t.allow else None,
            "allow": t.allow, "deny": t.deny, "hold": t.hold, "attempts": t.attempts,
            "value_per_success_usd": prof.value_per_success_usd,
            "cost_per_action_usd": prof.cost_per_action_usd,
            # Cost is measured from real token usage once the agent has reported
            # any, and modeled from the profile assumption until then.
            "cost_basis": t.cost_basis,
            "measured_cost_usd": round(t.measured_cost_usd, 6),
            "input_tokens": t.input_tokens,
            "output_tokens": t.output_tokens,
            "basis": prof.basis,
            "latency_ms": t.percentiles(),
            "binding_controls": [{"control": c, "count": n}
                                 for c, n in t.binding_controls.most_common()],
            "last_decision_at": t.last_decision_at,
            "modeled": True,
        }

    def summary(self, agent_ids: Iterable[str]) -> list[dict]:
        return [self.agent_economics(a) for a in agent_ids]

    # ---- the two flags ---------------------------------------------------
    def flags(self, policies: Optional[dict] = None) -> list[dict]:
        """The two conditions worth interrupting an operator for.

        These are governance alerts, not security incidents, and the console
        renders them differently for that reason: neither one means anything is
        wrong with the fleet. One means a control is costing more than it is
        saving; the other means an agent is not paying for itself. Both are
        arguments an operator has to settle, and both are actionable from the
        same policy editor that enforces everything else."""
        out: list[dict] = []
        totals = self.fleet_totals()

        for agent_id, t in self.tallies.items():
            econ = self.agent_economics(agent_id)
            name = (policies or {}).get(agent_id).name if (policies or {}).get(agent_id) \
                else agent_id

            # Flag 1: high-value work is being blocked.
            if t.blocked_usd >= BLOCKED_VALUE_ALERT_USD and t.deny:
                top = t.binding_controls.most_common(1)
                control, hits = top[0] if top else ("unknown", t.deny)
                out.append({
                    "kind": "blocked_value",
                    "agent_id": agent_id,
                    "agent_name": name,
                    "headline": f"Blocked value {econ['blocked_usd']:,.0f} USD",
                    "detail": (f"{t.deny} denied action{'' if t.deny == 1 else 's'}, "
                               f"{hits} of them bound by `{control}`. Modeled value "
                               f"per success {econ['value_per_success_usd']:,.0f} USD."),
                    "binding_control": control,
                    "amount_usd": econ["blocked_usd"],
                    "remedy": "Review the binding control in the policy editor. "
                              "Simulate before applying.",
                })

            # Flag 2: an agent is consuming the fleet's budget without earning it.
            if (t.attempts >= MIN_ATTEMPTS_FOR_WASTE_FLAG
                    and totals["cost_usd"] > 0
                    and econ["cost_share"] >= COST_SHARE_ALERT
                    and econ["value_share"] <= VALUE_SHARE_CEILING):
                cps = econ["cost_per_success_usd"]
                out.append({
                    "kind": "low_value_cost",
                    "agent_id": agent_id,
                    "agent_name": name,
                    "headline": (f"{econ['cost_share'] * 100:.0f}% of fleet cost, "
                                 f"{econ['value_share'] * 100:.0f}% of fleet value"),
                    "detail": (f"{t.attempts} attempts, {t.allow} succeeded. "
                               + (f"{cps:,.2f} USD of spend per success."
                                  if cps is not None
                                  else "No successful action yet, so every dollar "
                                       "spent bought nothing.")),
                    "binding_control": None,
                    "amount_usd": econ["cost_usd"],
                    "remedy": "Throttle its velocity or narrow its grant in the "
                              "policy editor. Same engine, pointed at waste.",
                })

        out.sort(key=lambda f: f["amount_usd"], reverse=True)
        return out

    # ---- least privilege -------------------------------------------------
    def authority_review(self, policy) -> dict:
        """Diff the grant against the chain: which permissions has this agent
        never actually used?

        This is the least-privilege finding a bank's second line asks for at
        every review and normally answers with a spreadsheet and a quarter's
        delay. It is a two-line computation here only because the control plane
        already sees every attempt, which is the argument for having one."""
        t = self.tallies.get(policy.agent_id) or AgentTally(policy.agent_id)
        granted = sorted(policy.allowed_actions())
        rows = []
        for action in granted:
            attempted = t.attempted_actions.get(action, 0)
            allowed = t.allowed_actions.get(action, 0)
            rows.append({
                "action": action,
                "attempted": attempted,
                "allowed": allowed,
                # Never exercised: the agent holds authority it has not used.
                "unused": attempted == 0,
                # Attempted but never once succeeded, which is the more
                # interesting case: the grant exists, the agent wants it, and
                # some other control refuses it every time. Either the grant is
                # wrong or the control is.
                "always_blocked": attempted > 0 and allowed == 0,
            })
        unused = [r["action"] for r in rows if r["unused"]]
        blocked = [r["action"] for r in rows if r["always_blocked"]]
        return {
            "granted": rows,
            "unused": unused,
            "always_blocked": blocked,
            "decisions_observed": t.attempts,
            "verdict": _authority_verdict(unused, blocked, t.attempts),
        }


def _authority_verdict(unused: list[str], blocked: list[str], observed: int) -> str:
    if observed == 0:
        return ("No decisions observed yet, so this grant has not been exercised "
                "at all. Run the fleet before reading anything into it.")
    parts = []
    if unused:
        parts.append(f"{len(unused)} granted action"
                     f"{'' if len(unused) == 1 else 's'} never used "
                     f"({', '.join(unused)}). Least privilege says remove "
                     f"{'it' if len(unused) == 1 else 'them'}.")
    if blocked:
        parts.append(f"{len(blocked)} granted action"
                     f"{'' if len(blocked) == 1 else 's'} attempted and never "
                     f"once allowed ({', '.join(blocked)}). Either the grant is "
                     f"wrong or a downstream control is.")
    if not parts:
        return (f"Every granted action has been exercised successfully across "
                f"{observed} decisions. Nothing to trim.")
    return " ".join(parts)
