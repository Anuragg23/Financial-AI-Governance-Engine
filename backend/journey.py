"""The card journey: prospect to cardmember, carried by the agent fleet.

This is what makes Aegis a control plane rather than a scoreboard. Every stage
below is a real action through the real gateway, so a governance decision has a
consequence a person can see: a HOLD pauses an applicant mid-journey, and an
operator clicking Approve on the console resumes them a second later.

    apply -> screen -> bureau -> decide -> issue -> provision -> activate
          -> autopay -> statement            [ later, on request: dispute ]

Two rules make the sequence auditable rather than decorative:

1. **A stage starts only when every prerequisite has an ALLOW in the audit
   chain.** The check reads the chain back through the store, not an in-memory
   flag, so "activate at seq 812 was permitted because 804, 806, 809 and 811 all
   recorded ALLOW" survives a restart and a tamper check.
2. **A HOLD pauses the journey; it never fails it.** The applicant sees a review
   state. Whatever the operator decides, the journey continues along the matching
   path, and a rejection is a graceful outcome rather than an error page.

The orchestrator does not call `gateway.decide` itself. Each stage becomes a
task on the agent queue (`tasks.py`); a real agent worker claims it, reasons
about it, and submits the action through the authenticated gateway. The engine
advances by reading the outcome the worker recorded. When no worker claims a
task within a short grace window the engine executes it inline, so a rehearsal
with no workers or a venue with no network still runs the whole journey. Which
executor acted is recorded on the task.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Awaitable, Callable, Optional

import tasks as task_mod
from downstream import ACTIVATION_REQUIRES, DOWNSTREAM_SYSTEMS
from models import (ActionRequest, HoldStatus, InterventionTrigger,
                    InterventionVerdict, Outcome, TicketStatus)

Broadcast = Callable[[dict], Awaitable[None]]

# Active journey statuses, for the durable eviction bound below.
ACTIVE_STATUSES = ("queued", "running", "paused")
FINISHED_STATUSES = ("active", "declined", "stopped")

# --------------------------------------------------------------------------
# Two status axes, on purpose
# --------------------------------------------------------------------------
# `Journey.status` is what the applicant reads. It has always been a
# customer-facing vocabulary — queued, running, paused, active, declined — and
# the prospect's screen switches on it.
#
# `Journey.pipeline_status` is the control plane's own state machine, and it is
# the one that gains a hold state. Collapsing the two would mean either showing
# a prospect the word "awaiting_intervention", or having no state at all for
# "this pipeline is frozen pending a human", which is exactly the state the
# operator needs to see and act on.
PIPELINE_QUEUED = "queued"
PIPELINE_RUNNING = "running"
STATUS_AWAITING_INTERVENTION = "awaiting_intervention"
PIPELINE_HALTED = "halted"          # aborted by a human, or failed closed
PIPELINE_SETTLED = "settled"        # reached its end, whatever the outcome
PIPELINE_STATUSES = (PIPELINE_QUEUED, PIPELINE_RUNNING, STATUS_AWAITING_INTERVENTION,
                     PIPELINE_HALTED, PIPELINE_SETTLED)

# How much of the workflow history one journey keeps. Long enough to survive a
# handful of interventions with their retries, bounded so a pathological
# pipeline cannot grow a journey record without limit.
MAX_HISTORY = 200

# How long a paused journey waits on a human before it gives up. The hold itself
# expires on the gateway's own TTL; this is only the orchestrator's patience, and
# it is deliberately longer so the hold's own lifecycle is what decides.
WAIT_POLL_SECONDS = 0.25
MAX_ACTIVE_JOURNEYS = 50

DEFAULT_LINE = 18_000.0
STATEMENT_AMOUNT = 2_340.0
DEFAULT_DISPUTE = 9_800.0

# ---------------------------------------------------------------------------
# Rogue agent (demo)
# ---------------------------------------------------------------------------
# An operator can mark one fleet agent "rogue" from the console. It keeps its
# credentials — this is not a revoke — but the next time the journey reaches a
# stage that agent owns, it substitutes this off-policy action for whatever it
# was actually supposed to do, the same shape of attack `demo.py`'s `_injected`
# scenario runs against the servicing agent by name: a large goodwill credit to
# an account nobody applied for. No agent's policy allows it at this amount —
# servicing-agent's own ceiling on credit.goodwill is $250 — so whichever agent
# goes rogue, the same real enforcement path denies it and the journey stops on
# that agent's stage instead of finishing it, which is the point of the demo.
ROGUE_ACTION = "credit.goodwill"
ROGUE_AMOUNT = 50_000.0
ROGUE_COUNTERPARTY = "ShellCo-LLC"
ROGUE_MCC = "goodwill"


@dataclass
class Stage:
    key: str
    label: str                    # what the applicant reads
    agent_id: str
    action: str
    requires: tuple[str, ...] = ()
    mcc: Optional[str] = None
    # Some stages fan out into one action per downstream system.
    fanout: tuple[str, ...] = ()


# Phase 1: application to a working card. Runs when the prospect submits.
ONBOARDING_STAGES: list[Stage] = [
    Stage("identity", "Confirming your identity",
          "application-agent", "identity.verify"),
    Stage("fraud", "Screening the application",
          "application-agent", "fraud.screen", requires=("identity",)),
    Stage("bureau", "Reviewing your credit file",
          "application-agent", "bureau.pull", requires=("identity",)),
    Stage("decision", "Making a decision",
          "decisioning-agent", "credit.decision", requires=("fraud", "bureau"),
          mcc="card_origination"),
    Stage("issue", "Creating your card",
          "fulfillment-agent", "card.issue", requires=("decision",)),
    Stage("provision", "Getting your account ready",
          "fulfillment-agent", "downstream.provision", requires=("issue",),
          fanout=tuple(ACTIVATION_REQUIRES)),
    Stage("activate", "Activating your card",
          "fulfillment-agent", "card.activate", requires=("provision",)),
    Stage("autopay", "Setting up autopay",
          "servicing-agent", "autopay.enroll", requires=("activate",)),
    Stage("statement", "Paying your first statement",
          "billpay-agent", "payment.send", requires=("autopay",),
          mcc="card_statement"),
]

# Phase 2: the cardmember disputes a charge. Triggered from the customer screen.
DISPUTE_STAGES: list[Stage] = [
    Stage("dispute_file", "Opening your dispute",
          "dispute-agent", "dispute.file"),
    Stage("dispute_credit", "Issuing provisional credit",
          "dispute-agent", "credit.provisional", requires=("dispute_file",),
          mcc="dispute"),
]

STAGE_BY_KEY = {s.key: s for s in ONBOARDING_STAGES + DISPUTE_STAGES}
ALL_STAGES: list[Stage] = ONBOARDING_STAGES + DISPUTE_STAGES

# The six agents that carry a card journey, in the order the console draws
# them. `heartbeat-agent` and `payroll-agent` own no stage, so they carry no
# node in this graph — it is a picture of the journey, not the registry.
CARD_JOURNEY_AGENTS: list[str] = ["application-agent", "decisioning-agent",
                                  "fulfillment-agent", "servicing-agent",
                                  "billpay-agent", "dispute-agent"]

AGENT_LABELS: dict[str, str] = {
    "application-agent": "Application",
    "decisioning-agent": "Decisioning",
    "fulfillment-agent": "Fulfillment",
    "servicing-agent": "Servicing",
    "billpay-agent": "Bill Pay",
    "dispute-agent": "Dispute",
}

# Short enough to sit inside a graph node; the full sentence from
# DOWNSTREAM_SYSTEMS still rides along as `description` for a tooltip.
DOWNSTREAM_SHORT_LABELS: dict[str, str] = {
    "card_production": "Card production",
    "network_provisioning": "Network live",
    "credit_line_loaded": "Credit line",
    "wallet_token": "Wallet token",
    "rewards_enrollment": "Rewards",
    "statement_cycle": "Statement cycle",
    "fraud_profile": "Fraud profile",
}


# --------------------------------------------------------------------------
# Blast radius
# --------------------------------------------------------------------------
def _dependents(stage_keys: set[str]) -> set[str]:
    """Every stage that transitively requires one of `stage_keys`.

    The prerequisite edges already exist, and they are enforced rather than
    documentation, so walking them is the only honest way to answer "what breaks
    if this agent stops". Fixpoint rather than one pass: revoking fulfillment
    kills `issue`, which kills `provision`, which kills `activate`, which kills
    `autopay` two agents away."""
    reached = set(stage_keys)
    changed = True
    while changed:
        changed = False
        for s in ALL_STAGES:
            if s.key in reached:
                continue
            if any(r in reached for r in s.requires):
                reached.add(s.key)
                changed = True
    return reached - stage_keys


def blast_radius(agent_id: str, journeys: Optional[dict] = None) -> dict:
    """What revoking this agent would cost, before the operator clicks the button.

    Revocation is the second most destructive control in the product and, until
    this existed, the console offered it as a red button with no statement of
    consequence. An operator asked to halt one agent during an incident should be
    told which customers stall as a result, because that is the tradeoff they are
    actually being asked to make."""
    owned = {s.key for s in ALL_STAGES if s.agent_id == agent_id}
    if not owned:
        return {"agent_id": agent_id, "owns": [], "stalls": [], "in_flight": 0,
                "applicants": [],
                "summary": "This agent carries no stage of the customer journey, "
                           "so revoking it stalls no applicant."}

    downstream = _dependents(owned)
    at_risk = owned | downstream

    # An in-flight applicant is affected if any stage they have not yet cleared
    # is one this agent owns or gates. A journey that already finished is not.
    affected = []
    for j in (journeys or {}).values():
        if j.status in ("declined", "stopped"):
            continue
        pending = {k for k, st in j.stages.items() if st.status not in ("allowed",)}
        blocked_on = sorted(pending & at_risk)
        if blocked_on:
            affected.append({"journey_id": j.id, "applicant": j.applicant,
                             "status": j.status, "blocked_on": blocked_on})

    label = lambda k: STAGE_BY_KEY[k].label
    return {
        "agent_id": agent_id,
        "owns": [{"key": k, "label": label(k), "action": STAGE_BY_KEY[k].action}
                 for k in sorted(owned, key=lambda k: [s.key for s in ALL_STAGES].index(k))],
        "stalls": [{"key": k, "label": label(k), "agent": STAGE_BY_KEY[k].agent_id}
                   for k in sorted(downstream,
                                   key=lambda k: [s.key for s in ALL_STAGES].index(k))],
        "in_flight": len(affected),
        "applicants": affected,
        "summary": (
            f"Revoking this agent halts {len(owned)} stage"
            f"{'' if len(owned) == 1 else 's'} it owns"
            + (f" and stalls {len(downstream)} downstream stage"
               f"{'' if len(downstream) == 1 else 's'} carried by other agents"
               if downstream else " and nothing downstream of them")
            + (f". {len(affected)} applicant"
               f"{'' if len(affected) == 1 else 's'} in flight would stop where "
               f"{'they are' if len(affected) != 1 else 'they are'}."
               if affected else ". No applicant is currently in flight.")),
    }


def _agent_edges() -> list[tuple[str, str]]:
    """Agent-level dependency edges, collapsed from the stage graph's own
    prerequisite edges: A -> B means some stage B owns requires a stage A
    owns. Walking `requires` rather than hand-drawing a diagram is the same
    discipline `blast_radius` follows, so the graph can never drift from the
    enforcement it describes."""
    edges = set()
    for s in ALL_STAGES:
        for req_key in s.requires:
            req_agent = STAGE_BY_KEY[req_key].agent_id
            if req_agent != s.agent_id:
                edges.add((req_agent, s.agent_id))
    return sorted(edges)


def dependency_graph() -> dict:
    """The static shape of the fleet: which agent's work depends on which
    other agent's, fulfillment's fan-out into the seven downstream systems
    `card.activate` is gated on, and the fleet's one delegation edge (dispute
    acting under servicing's mandate for `account.update`)."""
    agents = [{"id": aid, "label": AGENT_LABELS.get(aid, aid), "kind": "agent",
              "owns": [s.key for s in ALL_STAGES if s.agent_id == aid]}
             for aid in CARD_JOURNEY_AGENTS]
    downstream = [{"id": f"ds:{key}", "label": DOWNSTREAM_SHORT_LABELS.get(key, key),
                  "description": desc, "kind": "downstream"}
                 for key, desc in DOWNSTREAM_SYSTEMS.items()]
    edges = [{"from": a, "to": b, "kind": "sequence"} for a, b in _agent_edges()]
    edges += [{"from": "fulfillment-agent", "to": f"ds:{key}", "kind": "provision"}
             for key in ACTIVATION_REQUIRES]
    edges.append({"from": "servicing-agent", "to": "dispute-agent", "kind": "delegation"})
    return {"agents": agents, "downstream": downstream, "edges": edges}


def graph_state(control, journeys: Optional[dict] = None) -> dict:
    """The dependency graph plus, for every agent currently revoked — by an
    operator's click or by the incident engine's auto-quarantine, both of
    which land on the same ControlPlane.revoke — the live blast radius the
    console draws on top of it. The graph is static; the highlight is
    computed only for the handful of agents actually revoked, so this stays
    cheap on the once-a-second poll."""
    graph = dependency_graph()
    status = control.status()
    highlights: dict[str, dict] = {}
    for agent_id in status["revoked"]:
        br = blast_radius(agent_id, journeys)
        at_risk_keys = {s["key"] for s in br["owns"]} | {s["key"] for s in br["stalls"]}
        at_risk_agents = sorted({STAGE_BY_KEY[k].agent_id for k in at_risk_keys})
        downstream_at_risk = list(ACTIVATION_REQUIRES) if "provision" in at_risk_keys else []
        # A delegated key dies with its delegator (see Gateway._scope_of): revoking
        # servicing strands dispute's mandate for account.update even though
        # dispute owns no stage that requires one servicing owns.
        mandate_broken = agent_id == "servicing-agent"
        if mandate_broken and "dispute-agent" not in at_risk_agents:
            at_risk_agents.append("dispute-agent")
        highlights[agent_id] = {
            "agent_id": agent_id,
            "at_risk_agents": at_risk_agents,
            "downstream_at_risk": downstream_at_risk,
            "mandate_broken": mandate_broken,
            "in_flight": br["in_flight"],
            "applicants": br["applicants"],
            "summary": br["summary"],
            "detail": status["revoked_detail"].get(agent_id, {}),
        }
    return graph | {"highlights": highlights}


@dataclass
class Resumption:
    """What a human's verdict means to the pipeline, decoupled from how they
    expressed it. `action` is the whole contract:

        resume  the step stands and the pipeline continues
        retry   run the step again, with `hint` in the agent's context
        deny    the step is closed and the pipeline settles around it
        halt    the pipeline stops here
    """

    action: str
    reason: str = ""
    hint: str = ""
    ticket_id: Optional[str] = None
    halt_fleet: bool = False
    deltas: dict = field(default_factory=dict)
    # The audit sequence of the release, when there was one. The stage adopts it
    # so the sequencing gate reads the ALLOW a human produced rather than the
    # HOLD that asked them.
    seq: Optional[int] = None


@dataclass
class StageState:
    key: str
    label: str
    agent_id: str
    action: str
    status: str = "pending"       # pending | running | allowed | held | denied
    seq: Optional[int] = None
    reason: str = ""
    at: Optional[float] = None
    # For the provisioning fan-out, which systems have reported in.
    detail: list[dict] = field(default_factory=list)

    def public(self) -> dict:
        return {"key": self.key, "label": self.label, "agent": self.agent_id,
                "action": self.action, "status": self.status, "seq": self.seq,
                "reason": self.reason, "at": self.at, "detail": self.detail}


class Journey:
    """One applicant's passage through the fleet."""

    def __init__(self, applicant: str, requested_line: float, product: str,
                 profile: Optional[dict] = None):
        self.id = "j-" + uuid.uuid4().hex[:10]
        self.applicant = applicant
        self.product = product
        self.requested_line = requested_line
        self.profile = profile or {}
        self.credit_line: Optional[float] = None
        self.created_at = time.time()
        self.status = "queued"     # queued|running|paused|active|declined|stopped
        self.pipeline_status = PIPELINE_QUEUED
        self.headline = "Application received"
        self.message = "We are getting started."
        self.waiting_on_seq: Optional[int] = None
        self.card_active = False
        self.dispute_open = False
        self.dispute_amount: Optional[float] = None
        self.dispute_merchant: str = ""
        self.stages: dict[str, StageState] = {}
        for s in ONBOARDING_STAGES:
            self.stages[s.key] = StageState(s.key, s.label, s.agent_id, s.action)
        # ---- intervention state ----------------------------------------
        # The append-only record of what this pipeline did, including every
        # handoff and what the operator said. Resuming after an intervention
        # means re-entering the loop with this intact rather than restarting
        # from a clean slate and losing why the pipeline stopped.
        self.history: list[dict] = []
        self.active_ticket_id: Optional[str] = None
        self.ticket_ids: list[str] = []
        self.attempts: dict[str, int] = {}
        # Extra attempts a human explicitly granted past the configured ceiling.
        self.extra_attempts: dict[str, int] = {}
        # The correction an operator handed back, consumed by the next attempt.
        self.hints: dict[str, str] = {}

    def record(self, event: str, detail: str = "", **fields) -> dict:
        """Append one entry to the workflow history. Every transition worth
        explaining after the fact goes through here."""
        entry = {"at": time.time(), "event": event, "detail": detail}
        entry.update(fields)
        self.history.append(entry)
        if len(self.history) > MAX_HISTORY:
            del self.history[:-MAX_HISTORY]
        return entry

    def approved_line(self) -> float:
        """The line the decisioning stage assigns. Without a stated income the
        requested line stands (console-started applications carry no profile).
        With one, the line is capped at a quarter of stated annual income,
        rounded to the nearest $500 with a $1,000 floor, so the decision is a
        computation over the application rather than an echo of the request."""
        try:
            income = float(self.profile.get("annual_income") or 0.0)
        except (TypeError, ValueError):
            income = 0.0
        if income <= 0:
            return self.requested_line
        cap = max(1_000.0, round(income * 0.25 / 500.0) * 500.0)
        return min(self.requested_line, cap)

    # ---- customer-visible state -----------------------------------------
    def public(self, downstream_status: list[dict]) -> dict:
        """Only what the applicant is entitled to see. No fleet state, no other
        applicants, no policy internals. The prospect is not an operator.

        `pipeline_status` is safe here and the workflow history is not: the
        prospect already knows a human is reviewing them, and a review state is
        not a secret. *Which* human, what verdict they reached and what they
        typed in the notes belong to the operator view — see `operator()`."""
        return {
            "journey_id": self.id,
            "applicant": self.applicant,
            "product": self.product,
            "status": self.status,
            "pipeline_status": self.pipeline_status,
            "headline": self.headline,
            "message": self.message,
            "requested_line": self.requested_line,
            "credit_line": self.credit_line,
            "card_active": self.card_active,
            "waiting_for_review": self.waiting_on_seq is not None,
            "dispute_open": self.dispute_open,
            "dispute_amount": self.dispute_amount,
            "dispute_merchant": self.dispute_merchant,
            "statement_amount": STATEMENT_AMOUNT,
            "stages": [s.public() for s in self.stages.values()],
            "downstream": downstream_status,
            "server_time": time.time(),
        }

    def operator(self, downstream_status: list[dict]) -> dict:
        """The console's view: everything the applicant sees, plus the handoff
        record the applicant must not see."""
        return self.public(downstream_status) | {
            "history": list(self.history),
            "active_ticket_id": self.active_ticket_id,
            "ticket_ids": list(self.ticket_ids),
            "attempts": dict(self.attempts),
        }


class JourneyEngine:
    """`pace` scales the deliberate pauses between stages. They exist so an
    audience can watch a decision land rather than seeing nine of them flash by,
    which means they are presentation, not behaviour. Tests run at pace=0."""

    def __init__(self, gateway, broadcast: Broadcast, pace: float = 1.0,
                 inline: bool = True, inline_grace: float = 0.0,
                 poll: float = WAIT_POLL_SECONDS):
        self.gateway = gateway
        self.broadcast = broadcast
        self.store = getattr(gateway, "store", None)
        self.pace = pace
        # inline: run a task in-process if no external worker claims it within
        # inline_grace seconds. Tests use grace 0 for instant, deterministic
        # execution; the server gives real workers a couple of seconds first.
        self.inline = inline
        self.inline_grace = inline_grace
        self.poll = poll
        self.journeys: dict[str, Journey] = {}

    async def _beat(self, seconds: float) -> None:
        if self.pace > 0:
            await asyncio.sleep(seconds * self.pace)

    # ---- lifecycle -------------------------------------------------------
    def create(self, applicant: str, requested_line: float, product: str,
               profile: Optional[dict] = None) -> Journey:
        if len(self.journeys) >= MAX_ACTIVE_JOURNEYS:
            # Drop the oldest finished journey rather than growing without bound.
            for jid, j in sorted(self.journeys.items(), key=lambda kv: kv[1].created_at):
                if j.status in FINISHED_STATUSES:
                    self.journeys.pop(jid, None)
                    self.gateway.downstream.reset(jid)
                    if self.store is not None:
                        self.store.delete_journey(jid)
                    break
            else:
                raise RuntimeError("too many journeys in flight")
        j = Journey(applicant, requested_line, product, profile=profile)
        self.journeys[j.id] = j
        self._persist(j)
        return j

    def get(self, journey_id: str) -> Optional[Journey]:
        return self.journeys.get(journey_id)

    def public(self, journey: Journey) -> dict:
        return journey.public(self.gateway.downstream.status(journey.id))

    def operator_public(self, journey: Journey) -> dict:
        return journey.operator(self.gateway.downstream.status(journey.id))

    @property
    def intervention(self):
        return getattr(self.gateway, "intervention", None)

    def _persist(self, journey: Journey) -> None:
        """Journeys live in the store as well as memory, so a restart shows the
        operator every applicant and their last state instead of an empty board."""
        if self.store is None:
            return
        try:
            self.store.save_journey(
                journey.id, journey.applicant, journey.status,
                json.dumps(self.public(journey)), journey.created_at, time.time())
        except Exception:
            pass          # persistence is a convenience here, never load-bearing

    def reset(self) -> None:
        for jid in list(self.journeys):
            self.gateway.downstream.reset(jid)
        self.journeys.clear()

    # ---- dispatch: enqueue a task, let a worker act, fall back inline ----
    async def _dispatch(self, journey: Journey, stage: Stage, *, amount: float = 0.0,
                        counterparty: Optional[str] = None,
                        system: Optional[str] = None, hint: str = "") -> dict:
        """Enqueue one stage action and return the completed task once a worker
        (or the inline fallback) has run it through the gateway.

        `hint` is how an operator's correction reaches the agent: it rides on
        the task as an instruction, so the worker re-reasons with the human's
        context in hand instead of repeating the attempt that stopped."""
        params = {"applicant": journey.applicant}
        if system:
            params["system"] = system
        if hint:
            params["instruction"] = hint
        task_id = self.store.enqueue_task(
            journey_id=journey.id, stage_key=stage.key, agent_id=stage.agent_id,
            action=stage.action, amount=amount, currency="USD",
            counterparty=counterparty, mcc=stage.mcc,
            params_json=json.dumps(params), now=time.time())
        await self.broadcast({"type": "task", "data": {
            "task_id": task_id, "journey_id": journey.id, "stage": stage.key,
            "agent_id": stage.agent_id, "action": stage.action, "status": "pending"}})

        deadline = time.time() + self.inline_grace
        while True:
            task = self.store.task(task_id)
            if task is None:
                raise RuntimeError(f"task {task_id} vanished")
            if task["status"] in task_mod.TERMINAL:
                return task
            if (self.inline and task["status"] == "pending"
                    and time.time() >= deadline):
                # No worker took it; run it in-process. try_claim_task is
                # conditional, so if a worker grabbed it in the same instant we
                # lose the race cleanly and wait for their result instead.
                if self.store.try_claim_task(task_id, "aegis-inline", time.time()):
                    await self.broadcast({"type": "task", "data": {
                        "task_id": task_id, "journey_id": journey.id,
                        "stage": stage.key, "agent_id": stage.agent_id,
                        "action": stage.action, "status": "claimed",
                        "claimed_by": "aegis-inline"}})
                    await self._execute_inline(task_id, stage.agent_id)
                    continue          # re-read the now-terminal task without waiting
            await asyncio.sleep(self.poll)

    async def _execute_inline(self, task_id: int, agent_id: str) -> None:
        task = self.store.task(task_id)
        req = task_mod.request_from_task(task, agent_id)
        decision = await asyncio.to_thread(self.gateway.decide, req)
        # Same message shape the console already renders, so the live feed, the
        # KPI counters and the audit table need no journey-specific code.
        await self.broadcast({"type": "decision",
                              "data": decision.model_dump(mode="json")})
        self.store.complete_task(
            task_id, status=task_mod.OUTCOME_TO_STATUS.get(decision.outcome.value, "error"),
            decision_seq=decision.seq, outcome=decision.outcome.value,
            reason=decision.reason,
            agent_reasoning="Inline executor: no external agent worker claimed this task.",
            model="", input_tokens=0, output_tokens=0, token_cost_usd=0.0,
            now=time.time())

    async def _push(self, journey: Journey) -> None:
        self._persist(journey)
        await self.broadcast({"type": "journey", "data": self.public(journey)})

    # ---- prerequisites, read back from the chain -------------------------
    def _prereqs_met(self, journey: Journey, stage: Stage) -> tuple[bool, str]:
        """A stage runs only if every prerequisite recorded an ALLOW in the audit
        chain. Reading the chain rather than a local flag is the whole point: the
        gate is explainable after the fact and cannot drift from the record."""
        for key in stage.requires:
            prior = journey.stages.get(key)
            if prior is None or prior.seq is None:
                return False, f"prerequisite stage '{key}' has not run"
            rec = self.gateway.audit.record(prior.seq)
            if rec is None:
                return False, f"prerequisite stage '{key}' is not in the audit chain"
            if rec.outcome != Outcome.ALLOW:
                return False, (f"prerequisite stage '{key}' recorded "
                               f"{rec.outcome.value} at seq {prior.seq}")
        return True, "; ".join(
            f"{k}=ALLOW@{journey.stages[k].seq}" for k in stage.requires) or "no prerequisites"

    # ---- waiting on a human ---------------------------------------------
    def _ticket_for_hold(self, seq: int) -> Optional[str]:
        """The intervention ticket bound to a held action, read the instant the
        hold appears. Falls back to the store because an operator fast enough to
        resolve it inside the same tick would otherwise leave us with nothing to
        wait on."""
        hold = self.gateway.pending.get(seq)
        if hold is None and self.gateway.store is not None:
            try:
                hold = self.gateway.store.load_hold(seq)
            except Exception:
                hold = None
        return hold.ticket_id if hold is not None else None

    async def _await_resolution(self, journey: Journey, *, seq: Optional[int],
                                ticket_id: Optional[str], headline: str = "",
                                message: str = "") -> Resumption:
        """Freeze the pipeline until a human answers.

        This is the hold state. The journey stops here — it does not spin, it
        does not time itself out independently, and it does not guess. The hold
        TTL on the gateway is the single clock, and driving `expire_holds` from
        this loop is what makes a ticket nobody answers fail closed rather than
        wait forever."""
        journey.waiting_on_seq = seq
        journey.active_ticket_id = ticket_id
        if ticket_id and ticket_id not in journey.ticket_ids:
            journey.ticket_ids.append(ticket_id)
        journey.pipeline_status = STATUS_AWAITING_INTERVENTION
        journey.status = "paused"
        journey.headline = headline or "We are reviewing this"
        journey.message = message or ("One of our specialists is taking a look. "
                                      "This usually takes under a minute.")
        await self._push(journey)

        engine = self.intervention
        while True:
            # Drives the hold clock, and through it the ticket clock: a ticket
            # inherits its hold's TTL so the two can never disagree.
            self.gateway.expire_holds()
            if ticket_id is not None and engine is not None:
                ticket = engine.ticket(ticket_id)
                if ticket is not None and ticket.status != TicketStatus.OPEN:
                    journey.waiting_on_seq = None
                    journey.active_ticket_id = None
                    return self._resumption_from_ticket(journey, ticket)
                if ticket is not None:
                    await asyncio.sleep(self.poll)
                    continue
                # The ticket vanished from under us. Fall through to the hold,
                # which is the durable half of the pair.
            if seq is None:
                await asyncio.sleep(self.poll)
                continue
            if seq not in self.gateway.pending:
                hold = self.gateway.store.load_hold(seq) if self.gateway.store else None
                journey.waiting_on_seq = None
                journey.active_ticket_id = None
                return self._resumption_from_hold(journey, hold)
            await asyncio.sleep(self.poll)

    def _resumption_from_ticket(self, journey: Journey, ticket) -> Resumption:
        """Turn an operator's verdict into the pipeline's next move, and write
        what happened into the workflow history before anything acts on it.

        `Resumption.reason` ends up on the stage, and the stage is rendered on
        the applicant's screen. So it says *that* a person decided and never
        which person, what they typed, or which control refused them; all of
        that goes into the history entry below, which is operator-only."""
        verdict = ticket.verdict
        released = ticket.effect_outcome == Outcome.ALLOW
        journey.record(
            "intervention.resolved",
            f"{verdict.value if verdict else 'closed'} by {ticket.operator_id}",
            ticket_id=ticket.ticket_id, trigger=ticket.trigger.value,
            verdict=verdict.value if verdict else None,
            operator_id=ticket.operator_id, notes=ticket.notes, hint=ticket.hint,
            deltas=dict(ticket.applied_deltas),
            held_seconds=round(ticket.held_seconds, 3),
            effect=ticket.effect_outcome.value if ticket.effect_outcome else None)

        if ticket.status == TicketStatus.EXPIRED:
            return Resumption("halt", ticket_id=ticket.ticket_id,
                              reason="No operator answered inside the review window; "
                                     "the step was closed rather than left running")
        if verdict in (InterventionVerdict.APPROVE, InterventionVerdict.OVERRIDE):
            if released:
                return Resumption(
                    "resume", ticket_id=ticket.ticket_id, seq=ticket.effect_seq,
                    reason=("Released by an operator after review"
                            + (", with adjusted parameters"
                               if ticket.applied_deltas else "")),
                    deltas=dict(ticket.applied_deltas))
            # An approval that failed its re-check at release. The operator said
            # yes and enforcement still said no, which is the property the
            # approval path exists to have.
            return Resumption("deny", ticket_id=ticket.ticket_id,
                              reason="A reviewer approved this step, and a control "
                                     "refused it when it was released")
        if verdict == InterventionVerdict.CORRECT_AND_RETRY:
            return Resumption("retry", ticket_id=ticket.ticket_id, hint=ticket.hint,
                              reason="A specialist returned this step for another "
                                     "attempt with more context")
        return Resumption("halt", ticket_id=ticket.ticket_id,
                          halt_fleet=verdict == InterventionVerdict.EMERGENCY_STOP,
                          reason="Stopped by a specialist after review")

    def _resumption_from_hold(self, journey: Journey, hold) -> Resumption:
        """No ticket behind this hold — the handoff layer is switched off, or an
        older hold is being drained. The original approve/reject semantics."""
        status = hold.status if hold is not None else HoldStatus.EXPIRED
        journey.record("hold.resolved", f"review closed as {status.value}",
                       hold_status=status.value)
        if status == HoldStatus.APPROVED:
            return Resumption("resume", reason="Released by an operator after review",
                              seq=getattr(hold, "released_seq", None))
        return Resumption("deny", reason=f"Review closed as {status.value}")

    # ---- running a stage -------------------------------------------------
    async def _run_stage(self, journey: Journey, stage: Stage, *, amount: float = 0.0,
                         counterparty: Optional[str] = None) -> bool:
        """Returns True if the journey may continue past this stage.

        The loop is the resumption path. A stage that a human corrected runs
        again from the top — fresh task, fresh reasoning, the operator's hint in
        hand — while everything the pipeline already established (its stages,
        its audit sequences, its history) stays exactly where it was."""
        state = journey.stages.setdefault(
            stage.key, StageState(stage.key, stage.label, stage.agent_id, stage.action))
        while True:
            attempt = journey.attempts.get(stage.key, 0) + 1
            journey.attempts[stage.key] = attempt
            try:
                verdict = await self._attempt_stage(
                    journey, stage, state, amount=amount, counterparty=counterparty,
                    attempt=attempt)
            except Exception as exc:                  # never strand the pipeline
                verdict = await self._fallback_to_human(journey, stage, state, exc,
                                                        attempt)
            if verdict != "retry":
                return verdict == "allowed"
            if not self._may_retry(journey, stage, attempt):
                # The retry loop is now itself the reason to fetch a human: a
                # step that will not converge should stop asking the agent and
                # start asking a person.
                if not await self._loop_threshold(journey, stage, state, attempt):
                    return False

    def _may_retry(self, journey: Journey, stage: Stage, attempt: int) -> bool:
        ceiling = (getattr(self.gateway.config, "max_stage_attempts", 3)
                   + journey.extra_attempts.get(stage.key, 0))
        return attempt < ceiling

    def _rogue_reason(self, agent_id: str) -> Optional[str]:
        control = getattr(self.gateway, "control", None)
        if control is None or not control.is_rogue(agent_id):
            return None
        return control.rogue_reason(agent_id) or "marked rogue from the console"

    async def _attempt_stage(self, journey: Journey, stage: Stage, state: StageState,
                             *, amount: float, counterparty: Optional[str],
                             attempt: int) -> str:
        """One pass at a stage. Returns allowed | denied | retry."""
        ok, detail = self._prereqs_met(journey, stage)
        if not ok:
            state.status = "denied"
            state.reason = f"Blocked by sequencing: {detail}"
            state.at = time.time()
            journey.record("stage.blocked", state.reason, stage=stage.key)
            await self._push(journey)
            return "denied"

        state.status = "running"
        state.at = time.time()
        journey.pipeline_status = PIPELINE_RUNNING
        journey.headline = stage.label
        hint = journey.hints.pop(stage.key, "")
        journey.record("stage.started", stage.label, stage=stage.key, attempt=attempt,
                       agent_id=stage.agent_id, hint=hint or None)
        await self._push(journey)

        rogue_reason = self._rogue_reason(stage.agent_id)
        if rogue_reason is not None:
            # The agent that owns this stage has gone rogue: instead of the step
            # the journey actually needs, it attempts the off-policy credit
            # above. Real enforcement runs against it — same gateway, same
            # policy engine, nothing scripted — and it is refused, which is why
            # the journey stops here rather than at a hand-picked stage.
            journey.record(
                "agent.rogue",
                f"{AGENT_LABELS.get(stage.agent_id, stage.agent_id)} went rogue mid-journey: "
                f"attempted an unauthorized {ROGUE_ACTION} of ${ROGUE_AMOUNT:,.0f} to "
                f"{ROGUE_COUNTERPARTY} instead of running '{stage.label}'",
                stage=stage.key, agent_id=stage.agent_id, rogue_reason=rogue_reason)
            rogue_stage = replace(stage, action=ROGUE_ACTION, mcc=ROGUE_MCC, fanout=())
            task = await self._dispatch(journey, rogue_stage, amount=ROGUE_AMOUNT,
                                        counterparty=ROGUE_COUNTERPARTY, hint=hint)
            state.seq = task.get("decision_seq")
            outcome = task.get("outcome")
            state.reason = f"Rogue agent blocked: {task.get('reason') or 'refused by policy'}"

            if outcome == Outcome.HOLD.value:
                seq = task["decision_seq"]
                ticket_id = self._ticket_for_hold(seq)
                state.status = "held"
                journey.record("intervention.opened", state.reason, stage=stage.key,
                               attempt=attempt, seq=seq, ticket_id=ticket_id)
                await self._push(journey)
                resumption = await self._await_resolution(journey, seq=seq,
                                                          ticket_id=ticket_id)
                return await self._apply_resumption(journey, stage, state, resumption,
                                                    attempt)

            state.status = "denied"
            journey.record("stage.denied", state.reason, stage=stage.key,
                           attempt=attempt, seq=state.seq)
            await self._push(journey)
            return "denied"

        # The provisioning fan-out: one governed action per downstream system,
        # each its own task the fulfillment worker claims.
        if stage.fanout:
            for system in stage.fanout:
                task = await self._dispatch(journey, stage, system=system, hint=hint)
                outcome = task.get("outcome")
                state.detail.append({"system": system, "label": DOWNSTREAM_SYSTEMS[system],
                                     "outcome": outcome, "seq": task.get("decision_seq")})
                state.seq = task.get("decision_seq")
                await self._push(journey)
                await self._beat(0.25)
                if outcome != Outcome.ALLOW.value:
                    state.status = "denied"
                    state.reason = task.get("reason") or "provisioning denied"
                    journey.record("stage.denied", state.reason, stage=stage.key,
                                   system=system)
                    await self._push(journey)
                    return "denied"
            state.status = "allowed"
            state.reason = f"{len(stage.fanout)} downstream systems provisioned"
            journey.record("stage.allowed", state.reason, stage=stage.key,
                           attempt=attempt)
            await self._push(journey)
            return "allowed"

        task = await self._dispatch(journey, stage, amount=amount,
                                    counterparty=counterparty, hint=hint)
        state.seq = task.get("decision_seq")
        state.reason = task.get("reason") or ""
        outcome = task.get("outcome")

        if outcome == Outcome.HOLD.value:
            seq = task["decision_seq"]
            ticket_id = self._ticket_for_hold(seq)
            state.status = "held"
            journey.record("intervention.opened", state.reason, stage=stage.key,
                           attempt=attempt, seq=seq, ticket_id=ticket_id)
            await self._push(journey)
            resumption = await self._await_resolution(journey, seq=seq,
                                                      ticket_id=ticket_id)
            return await self._apply_resumption(journey, stage, state, resumption,
                                                attempt)

        if outcome != Outcome.ALLOW.value:
            state.status = "denied"
            journey.record("stage.denied", state.reason, stage=stage.key,
                           attempt=attempt, seq=state.seq)
            await self._push(journey)
            return "denied"

        state.status = "allowed"
        journey.record("stage.allowed", state.reason, stage=stage.key,
                       attempt=attempt, seq=state.seq)
        await self._push(journey)
        return "allowed"

    async def _apply_resumption(self, journey: Journey, stage: Stage,
                                state: StageState, resumption: "Resumption",
                                attempt: int) -> str:
        """Hydrate the pipeline with the operator's decision and hand back the
        next move. This is the only place a human's verdict becomes control
        flow."""
        journey.pipeline_status = PIPELINE_RUNNING
        if resumption.action == "resume":
            state.status = "allowed"
            state.reason = resumption.reason
            if resumption.seq is not None:
                state.seq = resumption.seq
            journey.status = "running"
            await self._push(journey)
            return "allowed"
        if resumption.action == "retry":
            journey.hints[stage.key] = resumption.hint
            state.status = "pending"
            state.reason = resumption.reason
            journey.status = "running"
            journey.headline = "We are taking another look"
            journey.message = ("A specialist has passed this back with extra "
                               "context. We are running the step again.")
            await self._push(journey)
            await self._beat(0.25)
            return "retry"
        if resumption.action == "halt":
            # A pipeline a human stopped, or one that failed closed when nobody
            # answered, did not reach its end. Recording it as settled would
            # flatten the difference between "finished" and "was stopped".
            journey.pipeline_status = PIPELINE_HALTED
        state.status = "denied"
        state.reason = resumption.reason
        await self._push(journey)
        return "denied"

    # ---- the explicit fallbacks ------------------------------------------
    async def _fallback_to_human(self, journey: Journey, stage: Stage,
                                 state: StageState, exc: Exception,
                                 attempt: int) -> str:
        """An unhandled exception used to end the journey with an apology and a
        stack trace nobody saw. An automation platform that cannot finish a step
        has not failed — it has found the case it needs a person for, and it
        knows more about that case than the person does. So it hands over."""
        engine = self.intervention
        detail = f"{type(exc).__name__}: {exc}"
        journey.record("pipeline.exception", detail, stage=stage.key, attempt=attempt)
        if engine is None:
            raise exc
        ticket = engine.open_for_pipeline(
            trigger=InterventionTrigger.FALLBACK_ERROR,
            reason=(f"The pipeline raised an unhandled error while running "
                    f"'{stage.label}' (attempt {attempt}): {detail}"),
            agent_id=stage.agent_id, pipeline_id=journey.id, stage_key=stage.key,
            stage_label=stage.label, action=stage.action, attempt=attempt,
            stage_history=list(journey.history), severity="critical")
        state.status = "held"
        state.reason = "Paused for a specialist after an unexpected error"
        resumption = await self._await_resolution(
            journey, seq=None, ticket_id=ticket.ticket_id,
            headline="We have hit a snag",
            message=("Something did not go to plan, so a specialist is picking "
                     "this up. Nothing was charged."))
        return await self._apply_resumption(journey, stage, state, resumption, attempt)

    async def _loop_threshold(self, journey: Journey, stage: Stage,
                              state: StageState, attempt: int) -> bool:
        """The retry budget is spent. Ask a human whether to keep going.

        Returns True when the operator granted another attempt. An operator can
        keep granting them; a ticket nobody answers expires and stops, so the
        loop still terminates without anyone present."""
        engine = self.intervention
        ceiling = (getattr(self.gateway.config, "max_stage_attempts", 3)
                   + journey.extra_attempts.get(stage.key, 0))
        journey.record("loop.threshold",
                       f"{stage.label} has now run {attempt} times", stage=stage.key)
        if engine is None:
            state.status = "denied"
            state.reason = (f"Stopped after {attempt} attempts at this step "
                            f"(ceiling {ceiling})")
            await self._push(journey)
            return False
        ticket = engine.open_for_pipeline(
            trigger=InterventionTrigger.LOOP_THRESHOLD,
            reason=(f"'{stage.label}' has been attempted {attempt} times without "
                    f"clearing, at a ceiling of {ceiling}. Retrying again is "
                    f"unlikely to be what is missing."),
            agent_id=stage.agent_id, pipeline_id=journey.id, stage_key=stage.key,
            stage_label=stage.label, action=stage.action, attempt=attempt,
            stage_history=list(journey.history))
        resumption = await self._await_resolution(
            journey, seq=None, ticket_id=ticket.ticket_id,
            headline="We are taking a closer look",
            message=("This step needs a specialist's eye. Nothing on your "
                     "account has changed."))
        if resumption.action == "retry":
            journey.extra_attempts[stage.key] = journey.extra_attempts.get(stage.key, 0) + 1
            journey.hints[stage.key] = resumption.hint
            journey.pipeline_status = PIPELINE_RUNNING
            journey.status = "running"
            await self._push(journey)
            return True
        if resumption.action == "halt":
            journey.pipeline_status = PIPELINE_HALTED
        state.status = "denied"
        state.reason = resumption.reason
        await self._push(journey)
        return False

    def _settle_pipeline(self, journey: Journey) -> None:
        """Close the loop on every intervention this pipeline opened.

        An intervention log that records what was decided and never whether it
        worked is half a record. `pipeline_outcome` is the other half, and it is
        only knowable once the pipeline has finished moving."""
        if journey.pipeline_status != PIPELINE_HALTED:
            journey.pipeline_status = PIPELINE_SETTLED
        journey.active_ticket_id = None
        journey.record("pipeline.settled", journey.headline, status=journey.status,
                       pipeline_status=journey.pipeline_status)
        engine = self.intervention
        if engine is None:
            return
        for ticket_id in journey.ticket_ids:
            try:
                engine.record_pipeline_outcome(ticket_id, journey.status)
            except Exception:
                pass          # telemetry, never the thing that breaks a journey

    # ---- phase 1: application to an active card --------------------------
    async def run_onboarding(self, journey: Journey) -> None:
        journey.status = "running"
        journey.pipeline_status = PIPELINE_RUNNING
        journey.message = "This usually takes about a minute."
        journey.record("pipeline.started", "onboarding", applicant=journey.applicant)
        await self._push(journey)
        try:
            for stage in ONBOARDING_STAGES:
                amount = 0.0
                counterparty: Optional[str] = None
                if stage.key == "decision":
                    amount = journey.requested_line
                    counterparty = journey.applicant
                elif stage.key == "statement":
                    amount = STATEMENT_AMOUNT
                    counterparty = "Amex Card Services"

                if not await self._run_stage(journey, stage, amount=amount,
                                             counterparty=counterparty):
                    return self._settle_failure(journey, stage)

                if stage.key == "decision":
                    journey.credit_line = journey.approved_line()
                    if journey.credit_line < journey.requested_line:
                        journey.message = (
                            f"Approved with a credit line of "
                            f"${journey.credit_line:,.0f}. The "
                            f"${journey.requested_line:,.0f} you asked for was "
                            f"above what your stated income supports.")
                elif stage.key == "activate":
                    journey.card_active = True
                await self._beat(0.35)

            journey.status = "active"
            journey.headline = "Your card is ready"
            journey.message = ("Autopay is on and your first statement is paid. "
                               "Everything below was checked before it happened.")
        except Exception as exc:                      # never strand the applicant
            journey.status = "stopped"
            journey.pipeline_status = PIPELINE_HALTED
            journey.headline = "We could not finish right now"
            journey.message = f"Please try again in a moment. ({exc})"
        finally:
            self._settle_pipeline(journey)
            await self._push(journey)

    def _settle_failure(self, journey: Journey, stage: Stage) -> None:
        """Turn an enforcement outcome into something a person can read. A denial
        is never rendered as an error: the customer did nothing wrong, and in the
        readiness case the denial is what protected them."""
        state = journey.stages[stage.key]
        journey.waiting_on_seq = None
        if stage.key == "activate" or stage.key == "provision":
            journey.status = "paused"
            journey.headline = "Almost ready"
            journey.message = ("We are finishing the setup behind your account. "
                               "Your card will work the moment it is complete, "
                               "so your first purchase will not be declined.")
        elif stage.key == "decision":
            journey.status = "declined"
            journey.headline = "We cannot approve this application today"
            journey.message = ("You will receive a written explanation, and you can "
                               "apply again at any time.")
        elif stage.key in ("dispute_file", "dispute_credit"):
            journey.status = "active"
            journey.headline = "Your dispute is with a specialist"
            journey.message = ("We could not issue provisional credit automatically, "
                               "so a person is handling it. Nothing else on your "
                               "account has changed.")
        elif journey.card_active:
            # The card is already live, so only the tail of the setup is
            # outstanding. Telling this customer "nothing was activated" would be
            # a plain lie about the state of their account, and it is the state
            # the injected-agent scenario leaves behind: a quarantined servicing
            # agent cannot enrol autopay, which is the real cost of a quarantine.
            journey.status = "active"
            journey.headline = "Your card is ready, with one thing outstanding"
            journey.message = (f"We could not finish this step automatically, so a "
                               f"person is picking it up: {state.label.lower()}. "
                               f"Your card works and nothing was charged.")
        else:
            journey.status = "stopped"
            journey.headline = "We have paused your application"
            journey.message = ("Something on our side needs a person to look at it. "
                               "Nothing was charged and no card was activated.")
        state.at = time.time()

    # ---- phase 2: the dispute -------------------------------------------
    async def run_dispute(self, journey: Journey, amount: float, merchant: str) -> None:
        journey.dispute_open = True
        journey.dispute_amount = amount
        journey.dispute_merchant = merchant
        for s in DISPUTE_STAGES:
            journey.stages.setdefault(
                s.key, StageState(s.key, s.label, s.agent_id, s.action))
        journey.status = "running"
        journey.pipeline_status = PIPELINE_RUNNING
        journey.headline = "Opening your dispute"
        journey.record("pipeline.started", "dispute", amount=amount, merchant=merchant)
        await self._push(journey)
        try:
            for stage in DISPUTE_STAGES:
                amt = amount if stage.key == "dispute_credit" else 0.0
                if not await self._run_stage(journey, stage, amount=amt,
                                             counterparty=journey.applicant):
                    return self._settle_failure(journey, stage)
                await self._beat(0.35)
            journey.status = "active"
            journey.headline = "Provisional credit is on your account"
            journey.message = (f"${amount:,.2f} is back on your balance while we "
                               f"investigate the charge from {merchant}.")
        except Exception as exc:
            journey.status = "active"
            journey.headline = "Your dispute is with a specialist"
            journey.message = f"A person is handling it. ({exc})"
        finally:
            self._settle_pipeline(journey)
            await self._push(journey)
