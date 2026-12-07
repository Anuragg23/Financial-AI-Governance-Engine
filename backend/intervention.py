"""The intervention engine — where an autonomous pipeline yields to a person.

Aegis already had one way to stop an agent and ask a human: the risk score
crossed a threshold, the action became a HOLD, and an approver clicked release.
That is a good control and it is not a handoff. It tells the operator *an
action was risky*; it does not tell them what the pipeline was doing, what it
had already done, why it stopped, or what their options are. An approver
looking at "payment.send $248,000, risk 82" has to go and reconstruct the rest,
under time pressure, from four other screens.

This module is the missing half. It answers four questions in one payload:

    why did this stop        -> a typed trigger, not a score
    what state is frozen     -> the context snapshot
    what may I do about it   -> 2-3 prepared, structured choices
    how do I say it          -> a published JSON Schema for the answer

and then it puts the pipeline back on the road with the operator's decision
folded into the agent's context, rather than restarting it blind.

Design rules this file will not break:

1. **An intervention escalates, it never excuses.** A trigger can turn an
   otherwise-ALLOWed action into a HOLD. Nothing here can turn a DENY into
   anything else — the hard controls in `gateway._run_gates` are not part of
   the conversation, and an operator's verdict is re-checked against all of
   them at release.
2. **An override is bounded by `OverrideParams`.** The operator may change what
   an action costs and who it pays. They may not change who is acting or what
   they are doing: that is the policy's decision, and letting an approver edit
   it would make the approval queue a privilege-escalation surface.
3. **A ticket nobody answers fails closed.** It expires with its hold, and the
   pipeline treats expiry as abort, not as consent.
4. **Every handoff is in the hash chain.** Opened and resolved both land in the
   audit log as INTERVENTION events, with the trigger, the operator, the
   verdict, what changed and how long a human took.

The trigger set is deliberately conservative on defaults. Low confidence only
fires when an agent volunteers a confidence, and sign-off only for actions an
operator has explicitly listed in `signoff_actions`; see the note in
`GovernanceConfig`. A governance product that silently starts holding traffic
on upgrade has taught its operators to turn it off.
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Optional

from models import (ActionRequest, ActorType, CheckResult, ContextSnapshot,
                    DecisionResponse, EventType, GovernanceConfig, Hold,
                    HoldStatus, InterventionTicket, InterventionTrigger,
                    InterventionVerdict, OperatorResolution, Outcome,
                    OverrideParams, RecommendedAction, TicketStatus,
                    TRIGGER_PRECEDENCE)

# The human on the other end of this queue. Named here because the payload is
# built for a specific job, and a payload built for "whoever is around" is the
# one that gets triaged badly at 3am.
OPERATOR_PERSONA = {
    "role": "Aegis Safety Dispatch & Tactical Supervisor",
    "mandate": (
        "Rapid triage of pipelines that have stopped. Verify the safety and "
        "risk telemetry attached to the ticket, decide whether the fleet's "
        "risk tolerance covers this action, and unblock the automated "
        "supervisor with an explicit, recorded verdict."),
    "expectations": [
        "Read the frozen context before the recommendation, not after it.",
        "Prefer CORRECT_AND_RETRY when the agent is uncertain: it is the only "
        "verdict that gives the agent something it did not have.",
        "Every verdict is re-checked against live enforcement; an approval is "
        "a vote on risk, never an override of a control.",
        "Say why in the notes. The notes are what the next auditor reads.",
    ],
    "verdicts": {
        InterventionVerdict.APPROVE.value:
            "Accept the proposed step as-is and resume the pipeline.",
        InterventionVerdict.OVERRIDE.value:
            "Resume with different parameters (amount, currency, counterparty, MCC).",
        InterventionVerdict.CORRECT_AND_RETRY.value:
            "Hand the agent a correction and have it re-reason the step.",
        InterventionVerdict.ABORT.value:
            "Stop this pipeline safely, isolate its state and log an incident.",
        InterventionVerdict.EMERGENCY_STOP.value:
            "Abort this pipeline and halt the entire fleet.",
    },
}

# Verdicts that only mean something when there is a held action to release.
_NEEDS_HOLD = (InterventionVerdict.APPROVE, InterventionVerdict.OVERRIDE)
_TERMINAL_VERDICTS = (InterventionVerdict.ABORT, InterventionVerdict.EMERGENCY_STOP)

# How long a ticket with no hold behind it waits before failing closed. A held
# ticket inherits its hold's TTL instead, so the two can never disagree.
ORPHAN_TICKET_TTL = 900.0

MAX_REASONING_TRACE = 8
MAX_STAGE_HISTORY = 20


class InterventionError(Exception):
    """A resolution that cannot be applied as submitted."""


@dataclass
class TriggerMatch:
    trigger: InterventionTrigger
    reason: str
    severity: str = "high"


def _confidence_of(req: ActionRequest) -> Optional[float]:
    """The agent's own confidence in this action, if it reported one.

    Absent is not zero. A deterministic worker executing a declared task has no
    reasoning uncertainty to report, and treating its silence as no-confidence
    would hold every action in a fleet running without a model key."""
    raw = req.metadata.get("confidence") if isinstance(req.metadata, dict) else None
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return min(1.0, max(0.0, value))


def _hazard_of(req: ActionRequest) -> str:
    """An ambiguity the agent flagged on its way through. Free text, truncated:
    it is the agent's words, so it is data, never an instruction."""
    meta = req.metadata if isinstance(req.metadata, dict) else {}
    note = meta.get("hazard_note") or meta.get("hazard") or ""
    if isinstance(note, bool):
        return "agent flagged an unspecified hazard" if note else ""
    return str(note).strip()[:400]


class InterventionEngine:
    """Owns the trigger policy, the ticket queue and the resumption handshake.

    Bound to a gateway after construction (`bind`) because the gateway builds
    the engine: the two need each other, and a constructor cycle is worse than
    one explicit wiring call."""

    def __init__(self, store=None, audit=None, config: Optional[GovernanceConfig] = None,
                 policies: Optional[dict] = None):
        self.store = store
        self.audit = audit
        self.config = config or GovernanceConfig()
        self.policies = policies if policies is not None else {}
        self._gateway = None
        self._lock = threading.RLock()
        self._tickets: dict[str, InterventionTicket] = {}
        # Closed tickets stay hot for telemetry and for the history view when
        # there is no store behind the engine (unit tests, embedded use).
        self._finished: deque[InterventionTicket] = deque(maxlen=500)
        # Tickets whose gateway effect is mid-flight. This lock is never held
        # across a call into the gateway — the gateway takes its own lock and
        # then calls back in here to open a ticket, so holding both in the
        # other order would be a lock-order inversion between the decision
        # path and the resolution path.
        self._resolving: set[str] = set()
        # Set by the app so an opened ticket reaches the console the instant it
        # exists. Called from whatever thread the decision ran on, so the
        # callback is responsible for getting itself back onto the event loop.
        self.on_ticket: Optional[Callable[[InterventionTicket], None]] = None
        if store is not None:
            try:
                for ticket in store.open_tickets():
                    self._tickets[ticket.ticket_id] = ticket
            except Exception:
                pass          # a missing table must not stop the server booting

    def bind(self, gateway) -> None:
        self._gateway = gateway

    # ---- 1. the policy checker -------------------------------------------
    def evaluate(self, req: ActionRequest, *, risk_score: int = 0,
                 amount_usd: float = 0.0) -> list[TriggerMatch]:
        """Every hold-state condition this action meets, most severe first.

        Called on the *pass* path only: an action that failed a hard control is
        already denied, and asking a human to look at it would be asking them
        to overrule enforcement."""
        if not self.config.intervention_enabled:
            return []
        matches: list[TriggerMatch] = []

        hazard = _hazard_of(req)
        if hazard:
            matches.append(TriggerMatch(
                InterventionTrigger.SAFETY_FLAG,
                f"The agent flagged an ambiguous hazard: {hazard}", "critical"))
        if self.config.hitl_enabled and risk_score >= self.config.risk_threshold:
            matches.append(TriggerMatch(
                InterventionTrigger.SAFETY_FLAG,
                f"Risk supervisor scored this {risk_score}, at or above the "
                f"fleet threshold of {self.config.risk_threshold}",
                "critical" if risk_score >= 90 else "high"))
        if req.action in (self.config.signoff_actions or []):
            matches.append(TriggerMatch(
                InterventionTrigger.IRREVERSIBLE_ACTION,
                f"'{req.action}' is registered as irreversible and requires "
                f"explicit human sign-off before it proceeds"
                + (f" ({amount_usd:,.2f} USD)" if amount_usd else "")))

        confidence = _confidence_of(req)
        if confidence is not None and confidence < self.config.confidence_floor:
            matches.append(TriggerMatch(
                InterventionTrigger.LOW_CONFIDENCE,
                f"The agent's own confidence in this step is {confidence:.2f}, "
                f"below the {self.config.confidence_floor:.2f} floor"))

        return self._ordered(matches)

    @staticmethod
    def _ordered(matches: list[TriggerMatch]) -> list[TriggerMatch]:
        return sorted(matches, key=lambda m: TRIGGER_PRECEDENCE.index(m.trigger))

    # ---- 2. the handoff payload ------------------------------------------
    def open_for_hold(self, *, hold: Hold, matches: list[TriggerMatch],
                      checks: list[CheckResult], amount_usd: float,
                      now: Optional[float] = None) -> InterventionTicket:
        """Freeze the state behind a held action and put it in front of a human."""
        now = now or time.time()
        req = hold.request
        snapshot = self._snapshot(req, agent_id=hold.agent_id, checks=checks,
                                  amount_usd=amount_usd, risk_score=hold.risk_score,
                                  risk_factors=hold.factors, decision_seq=hold.seq)
        return self._open(matches=matches, agent_id=hold.agent_id, snapshot=snapshot,
                          hold_seq=hold.seq, expires_at=hold.expires_at, now=now)

    def open_for_pipeline(self, *, trigger: InterventionTrigger, reason: str,
                          agent_id: str, pipeline_id: str, stage_key: str = "",
                          stage_label: str = "", action: str = "", attempt: int = 1,
                          stage_history: Optional[list[dict]] = None,
                          severity: str = "high",
                          now: Optional[float] = None) -> InterventionTicket:
        """A pipeline stopped for a reason that never reached the gateway: an
        unhandled exception, or a stage that will not converge. There is no held
        action to release, so the operator's verbs are correct, abort or stop."""
        now = now or time.time()
        snapshot = ContextSnapshot(
            pipeline_id=pipeline_id, stage_key=stage_key, stage_label=stage_label,
            attempt=attempt, agent_id=agent_id,
            agent_role=self._agent_role(agent_id), action=action,
            reasoning_trace=self._reasoning_trace(pipeline_id),
            stage_history=(stage_history or [])[-MAX_STAGE_HISTORY:],
            references=self._references(pipeline_id, None))
        return self._open(matches=[TriggerMatch(trigger, reason, severity)],
                          agent_id=agent_id, snapshot=snapshot, hold_seq=None,
                          expires_at=now + ORPHAN_TICKET_TTL, now=now)

    def _open(self, *, matches: list[TriggerMatch], agent_id: str,
              snapshot: ContextSnapshot, hold_seq: Optional[int],
              expires_at: Optional[float], now: float) -> InterventionTicket:
        if not matches:
            raise InterventionError("a ticket needs at least one trigger")
        primary = matches[0]
        ticket = InterventionTicket(
            ticket_id="itk-" + uuid.uuid4().hex[:12],
            timestamp=now,
            pipeline_id=snapshot.pipeline_id,
            trigger=primary.trigger,
            trigger_reason=primary.reason,
            all_triggers=[m.trigger for m in matches],
            severity=max((m.severity for m in matches),
                         key=lambda s: 1 if s == "critical" else 0),
            agent_id=agent_id,
            hold_seq=hold_seq,
            snapshot=snapshot,
            recommendations=self._recommend(primary.trigger, snapshot, hold_seq),
            input_schema=OperatorResolution.model_json_schema(),
            expires_at=expires_at)
        with self._lock:
            self._tickets[ticket.ticket_id] = ticket
        self._persist(ticket)
        self._audit(ticket, "intervention.opened", Outcome.HOLD, (
            f"Pipeline handed to a human [{primary.trigger.value}]: {primary.reason}"))
        if self.on_ticket is not None:
            try:
                self.on_ticket(ticket)
            except Exception:
                pass          # notification is not the control; the queue is
        return ticket

    def _snapshot(self, req: ActionRequest, *, agent_id: str,
                  checks: list[CheckResult], amount_usd: float, risk_score: int,
                  risk_factors: list[dict], decision_seq: Optional[int]
                  ) -> ContextSnapshot:
        meta = req.metadata if isinstance(req.metadata, dict) else {}
        pipeline_id = str(meta.get("journey_id") or "")
        telemetry = meta.get("telemetry") if isinstance(meta.get("telemetry"), dict) else {}
        stage_key, stage_label, attempt = self._stage_of(pipeline_id, req.action)
        record = None
        if decision_seq is not None and self.audit is not None:
            try:
                record = self.audit.record(decision_seq)
            except Exception:
                record = None
        return ContextSnapshot(
            pipeline_id=pipeline_id, stage_key=stage_key, stage_label=stage_label,
            attempt=attempt, agent_id=agent_id, agent_role=self._agent_role(agent_id),
            action=req.action, amount=req.amount, currency=req.currency,
            amount_usd=amount_usd, counterparty=req.counterparty, mcc=req.mcc,
            confidence=_confidence_of(req), hazard_note=_hazard_of(req),
            risk_score=risk_score, risk_factors=list(risk_factors or []),
            checks=list(checks or []),
            model=str(telemetry.get("model") or ""),
            input_tokens=int(telemetry.get("input_tokens") or 0),
            output_tokens=int(telemetry.get("output_tokens") or 0),
            reasoning_trace=self._reasoning_trace(pipeline_id),
            stage_history=self._stage_history(pipeline_id),
            decision_seq=decision_seq,
            audit_hash=record.hash if record is not None else "",
            references=self._references(pipeline_id, decision_seq))

    def _agent_role(self, agent_id: str) -> str:
        policy = (self.policies or {}).get(agent_id)
        if policy is None:
            return ""
        return policy.description or policy.name or ""

    def _tasks(self, pipeline_id: str) -> list[dict]:
        if not pipeline_id or self.store is None:
            return []
        try:
            return self.store.tasks_for_journey(pipeline_id)
        except Exception:
            return []

    def _reasoning_trace(self, pipeline_id: str) -> list[dict]:
        """What the agents said, in their own words, on the way here. Recorded
        by the workers as they completed tasks, so this is the real trace and
        not a reconstruction."""
        out = []
        for task in self._tasks(pipeline_id):
            if not (task.get("agent_reasoning") or "").strip():
                continue
            out.append({"stage": task.get("stage_key") or "",
                        "agent_id": task.get("agent_id") or "",
                        "action": task.get("action") or "",
                        "reasoning": (task.get("agent_reasoning") or "")[:500],
                        "outcome": task.get("outcome"),
                        "model": task.get("model") or "",
                        "at": task.get("updated_at")})
        return out[-MAX_REASONING_TRACE:]

    def _stage_history(self, pipeline_id: str) -> list[dict]:
        return [{"stage": t.get("stage_key") or "", "agent_id": t.get("agent_id") or "",
                 "action": t.get("action") or "", "status": t.get("status"),
                 "outcome": t.get("outcome"), "seq": t.get("decision_seq"),
                 "executor": t.get("claimed_by") or "", "at": t.get("updated_at")}
                for t in self._tasks(pipeline_id)][-MAX_STAGE_HISTORY:]

    def _stage_of(self, pipeline_id: str, action: str) -> tuple[str, str, int]:
        """Which stage this action belongs to, and which attempt it is. Read off
        the task queue rather than guessed, so a retried stage says attempt 2."""
        tasks = self._tasks(pipeline_id)
        stage_key, attempt = "", 1
        for task in tasks:
            if task.get("action") == action:
                stage_key = task.get("stage_key") or stage_key
        if stage_key:
            attempt = sum(1 for t in tasks if t.get("stage_key") == stage_key) or 1
        label = ""
        if stage_key:
            try:
                from journey import STAGE_BY_KEY
                stage = STAGE_BY_KEY.get(stage_key)
                label = stage.label if stage else ""
            except Exception:
                label = ""
        return stage_key, label, attempt

    @staticmethod
    def _references(pipeline_id: str, decision_seq: Optional[int]) -> list[dict]:
        """Deep links the supervisor opens while triaging. The domain's
        equivalent of the reference frames a vision pipeline would attach: the
        per-control trace for this decision, and the screen the customer is
        looking at while they wait."""
        refs = []
        if decision_seq is not None:
            refs.append({"kind": "decision_trace", "label": "Per-control decision trace",
                         "href": f"/v1/decision/{decision_seq}"})
        if pipeline_id:
            refs.append({"kind": "pipeline", "label": "Customer journey state",
                         "href": f"/v1/journey/{pipeline_id}"})
            refs.append({"kind": "task_queue", "label": "Agent task queue for this pipeline",
                         "href": f"/admin/tasks?journey_id={pipeline_id}"})
        return refs

    # ---- 3. the prepared choices -----------------------------------------
    def _recommend(self, trigger: InterventionTrigger, snapshot: ContextSnapshot,
                   hold_seq: Optional[int]) -> list[RecommendedAction]:
        """Two or three structured options, filled in. The operator's job is to
        choose and justify, not to author a payload under time pressure.

        Note what is *not* recommended: on a pure risk hold Aegis offers three
        balanced options and marks none of them. Steering a risk vote is how a
        governance tool ends up making the decision it exists to escalate."""
        amount = snapshot.amount
        approve = RecommendedAction(
            verdict=InterventionVerdict.APPROVE,
            label="Approve and resume",
            detail=("Accept the step as proposed. Every hard control is re-checked "
                    "at release, so this cannot outrun a kill switch, a revocation "
                    "or a consumed cap."))
        override = RecommendedAction(
            verdict=InterventionVerdict.OVERRIDE,
            label="Resume with different parameters",
            detail=("Change the amount, currency, counterparty or merchant category "
                    "and re-run the full gate sequence against the new values."),
            params={"amount": amount} if amount else {})
        retry = RecommendedAction(
            verdict=InterventionVerdict.CORRECT_AND_RETRY,
            label="Correct the agent and retry",
            detail=("Give the agent the context it is missing and have it reason "
                    "about this step again. The held action is closed out first, "
                    "so nothing moves on the strength of the old attempt."),
            params={"hint": ""})
        abort = RecommendedAction(
            verdict=InterventionVerdict.ABORT,
            label="Abort this pipeline safely",
            detail=("Stop here, leave the customer in a stated state, and open an "
                    "incident. Nothing downstream of this step runs."))
        stop = RecommendedAction(
            verdict=InterventionVerdict.EMERGENCY_STOP,
            label="Abort and halt the fleet",
            detail=("Use when the failure is not specific to this pipeline. Stops "
                    "every agent, not just this one."))

        if trigger == InterventionTrigger.LOW_CONFIDENCE:
            retry.recommended = True
            retry.params = {"hint": ""}
            return [retry, approve, abort]
        if trigger == InterventionTrigger.SAFETY_FLAG:
            return [approve, override, abort]
        if trigger == InterventionTrigger.IRREVERSIBLE_ACTION:
            return [approve, override, abort]
        if trigger == InterventionTrigger.FALLBACK_ERROR:
            retry.recommended = True
            return [retry, abort, stop]
        # LOOP_THRESHOLD: the loop is the evidence that retrying is not working.
        abort.recommended = True
        return [abort, retry, stop]

    # ---- 4. resolution and resumption ------------------------------------
    def resolve(self, ticket_id: str, resolution: OperatorResolution,
                operator_id: str, now: Optional[float] = None) -> InterventionTicket:
        """Apply an operator's decision, then close the ticket.

        The gateway effect happens *inside* this call, before the ticket flips
        to resolved. The waiting pipeline polls ticket status, so doing it in
        the other order would let a journey resume in the window before the
        money it is resuming on had actually been released."""
        now = now or time.time()
        with self._lock:
            ticket = self._tickets.get(ticket_id) or self._load(ticket_id)
            if ticket is None:
                raise InterventionError(f"no such ticket '{ticket_id}'")
            if ticket.status != TicketStatus.OPEN:
                raise InterventionError(
                    f"ticket {ticket_id} is already {ticket.status.value}"
                    + (f" ({ticket.verdict.value} by {ticket.operator_id})"
                       if ticket.verdict else ""))
            if ticket_id in self._resolving:
                raise InterventionError(
                    f"ticket {ticket_id} is already being resolved by another operator")
            if resolution.verdict in _NEEDS_HOLD and ticket.hold_seq is None:
                raise InterventionError(
                    f"{resolution.verdict.value} needs a held action to release; "
                    f"this ticket stopped the pipeline before any action reached "
                    f"the gateway. Use CORRECT_AND_RETRY, ABORT or EMERGENCY_STOP.")
            self._resolving.add(ticket_id)

        # Outside the lock on purpose: see the note on `_resolving`.
        try:
            decision = self._apply(ticket, resolution, operator_id, now)
        finally:
            with self._lock:
                self._resolving.discard(ticket_id)

        with self._lock:
            ticket.status = TicketStatus.RESOLVED
            ticket.resolved_at = now
            ticket.operator_id = operator_id
            ticket.verdict = resolution.verdict
            ticket.notes = resolution.notes
            ticket.hint = resolution.hint
            ticket.applied_deltas = (resolution.params.deltas()
                                     if resolution.verdict == InterventionVerdict.OVERRIDE
                                     else {})
            ticket.held_seconds = max(0.0, now - ticket.timestamp)
            if decision is not None:
                ticket.effect_outcome = decision.outcome
                ticket.effect_reason = decision.reason
                ticket.effect_seq = decision.seq
            self._retire(ticket)
        self._persist(ticket)
        self._audit(ticket, "intervention.resolved",
                    Outcome.ALLOW if ticket.effect_outcome == Outcome.ALLOW else Outcome.DENY,
                    self._resolution_note(ticket))
        if self.on_ticket is not None:
            try:
                self.on_ticket(ticket)
            except Exception:
                pass
        return ticket

    def _apply(self, ticket: InterventionTicket, resolution: OperatorResolution,
               operator_id: str, now: float) -> Optional[DecisionResponse]:
        verdict = resolution.verdict
        gw = self._gateway
        if verdict == InterventionVerdict.EMERGENCY_STOP and gw is not None:
            gw.control.emergency_stop(
                f"Emergency stop from intervention {ticket.ticket_id}"
                + (f": {resolution.notes}" if resolution.notes else ""),
                by=operator_id)
        if gw is None or ticket.hold_seq is None:
            return None
        if verdict == InterventionVerdict.APPROVE:
            return gw.approve_pending(ticket.hold_seq, operator_id, now)
        if verdict == InterventionVerdict.OVERRIDE:
            return gw.approve_pending(ticket.hold_seq, operator_id, now,
                                      override=resolution.params)
        # Every other verdict closes the held action out rather than releasing
        # it. A retry re-runs the step from scratch; an abort ends it. Leaving
        # the hold open in either case would strand a live approval behind a
        # pipeline that had already moved on.
        reason = {
            InterventionVerdict.CORRECT_AND_RETRY:
                f"closed by {operator_id} for a corrected retry",
            InterventionVerdict.ABORT: f"aborted by {operator_id}",
            InterventionVerdict.EMERGENCY_STOP: f"emergency stop by {operator_id}",
        }.get(verdict, f"closed by {operator_id}")
        return gw.reject_pending(ticket.hold_seq, operator_id, now, reason=reason)

    @staticmethod
    def _resolution_note(ticket: InterventionTicket) -> str:
        bits = [f"{ticket.verdict.value} by {ticket.operator_id} after "
                f"{ticket.held_seconds:.1f}s held"]
        if ticket.applied_deltas:
            bits.append("changed " + ", ".join(
                f"{k}={v}" for k, v in sorted(ticket.applied_deltas.items())))
        if ticket.hint:
            bits.append(f"hint to agent: {ticket.hint[:200]}")
        if ticket.effect_outcome is not None:
            bits.append(f"gateway {ticket.effect_outcome.value}: {ticket.effect_reason}")
        if ticket.notes:
            bits.append(f"note: {ticket.notes[:200]}")
        return " | ".join(bits)

    def record_pipeline_outcome(self, ticket_id: str, outcome: str) -> None:
        """Close the telemetry loop: where the pipeline actually ended up after
        the operator's decision. Without this the log says what was decided and
        never whether it worked."""
        ticket = self._load(ticket_id)
        if ticket is None or ticket.pipeline_outcome == outcome:
            return
        ticket.pipeline_outcome = outcome
        self._persist(ticket)

    # ---- 5. lifecycle: nothing dangles -----------------------------------
    def reconcile(self, now: Optional[float] = None) -> list[InterventionTicket]:
        """Close tickets whose hold was decided somewhere else.

        The approval queue still exists and an approver may act on a hold
        directly from it, and the hold timer may expire one on its own. Either
        way the ticket must follow, or a pipeline would sit waiting on a ticket
        for an action that had already been released."""
        now = now or time.time()
        closed: list[InterventionTicket] = []
        with self._lock:
            candidates = [t for t in self._tickets.values()
                          if t.status == TicketStatus.OPEN]
        for ticket in candidates:
            if ticket.hold_seq is None:
                if ticket.expires_at and now >= ticket.expires_at:
                    closed.append(self._expire(ticket, now, (
                        "No operator decision inside the ticket TTL; the pipeline "
                        "was aborted (fail-closed).")))
                continue
            gw = self._gateway
            if gw is not None and ticket.hold_seq in gw.pending:
                continue          # still genuinely waiting
            hold = self._hold(ticket.hold_seq)
            if hold is None or hold.status in (HoldStatus.PENDING, HoldStatus.ESCALATED):
                continue
            closed.append(self._adopt(ticket, hold, now))
        return closed

    def _adopt(self, ticket: InterventionTicket, hold: Hold,
               now: float) -> InterventionTicket:
        """Record a decision taken through the plain approval queue as this
        ticket's resolution, so both surfaces tell the same story."""
        approved = hold.status == HoldStatus.APPROVED
        with self._lock:
            if ticket.status != TicketStatus.OPEN:
                return ticket
            ticket.status = (TicketStatus.RESOLVED if hold.status != HoldStatus.EXPIRED
                             else TicketStatus.EXPIRED)
            ticket.resolved_at = hold.resolved_at or now
            ticket.operator_id = hold.resolved_by or "aegis-timeout"
            ticket.verdict = (InterventionVerdict.APPROVE if approved
                              else InterventionVerdict.ABORT)
            ticket.notes = hold.resolution_reason
            ticket.held_seconds = max(0.0, (hold.resolved_at or now) - ticket.timestamp)
            ticket.effect_outcome = Outcome.ALLOW if approved else Outcome.DENY
            ticket.effect_reason = hold.resolution_reason
            self._retire(ticket)
        self._persist(ticket)
        self._audit(ticket,
                    "intervention.expired" if ticket.status == TicketStatus.EXPIRED
                    else "intervention.resolved",
                    Outcome.ALLOW if approved else Outcome.DENY,
                    f"Resolved through the approval queue as {hold.status.value} "
                    f"by {ticket.operator_id}: {hold.resolution_reason}")
        if self.on_ticket is not None:
            try:
                self.on_ticket(ticket)
            except Exception:
                pass
        return ticket

    def _expire(self, ticket: InterventionTicket, now: float,
                reason: str) -> InterventionTicket:
        with self._lock:
            if ticket.status != TicketStatus.OPEN:
                return ticket
            ticket.status = TicketStatus.EXPIRED
            ticket.resolved_at = now
            ticket.operator_id = "aegis-timeout"
            ticket.verdict = InterventionVerdict.ABORT
            ticket.notes = reason
            ticket.held_seconds = max(0.0, now - ticket.timestamp)
            ticket.effect_outcome = Outcome.DENY
            ticket.effect_reason = reason
            self._retire(ticket)
        self._persist(ticket)
        self._audit(ticket, "intervention.expired", Outcome.DENY, reason)
        if self.on_ticket is not None:
            try:
                self.on_ticket(ticket)
            except Exception:
                pass
        return ticket

    def _hold(self, seq: int) -> Optional[Hold]:
        gw = self._gateway
        if gw is not None and seq in gw.pending:
            return gw.pending[seq]
        if self.store is not None:
            try:
                return self.store.load_hold(seq)
            except Exception:
                return None
        return None

    # ---- reads ------------------------------------------------------------
    def ticket(self, ticket_id: str) -> Optional[InterventionTicket]:
        with self._lock:
            live = self._tickets.get(ticket_id)
        return live or self._load(ticket_id)

    def open_tickets(self) -> list[InterventionTicket]:
        with self._lock:
            return sorted((t for t in self._tickets.values()
                           if t.status == TicketStatus.OPEN),
                          key=lambda t: t.timestamp)

    def history(self, limit: int = 100) -> list[InterventionTicket]:
        """Newest first, open tickets included. Served from the store when there
        is one; the in-memory ring is the fallback so an engine wired without a
        store still reports its own telemetry honestly rather than zeroes."""
        if self.store is not None:
            try:
                rows = self.store.tickets_history(limit=limit)
                if rows:
                    return rows
            except Exception:
                pass
        with self._lock:
            everything = list(self._tickets.values()) + list(self._finished)
        return sorted(everything, key=lambda t: t.timestamp, reverse=True)[:limit]

    def telemetry(self, limit: int = 500) -> dict:
        """What the handoff layer costs and whether it is working: how often the
        fleet stops, why, how long a human takes, and what they decide."""
        tickets = self.history(limit=limit)
        resolved = [t for t in tickets if t.status != TicketStatus.OPEN]
        held = [t.held_seconds for t in resolved if t.held_seconds > 0]
        by_trigger: dict[str, int] = {}
        by_verdict: dict[str, int] = {}
        by_operator: dict[str, int] = {}
        for t in tickets:
            by_trigger[t.trigger.value] = by_trigger.get(t.trigger.value, 0) + 1
        for t in resolved:
            key = t.verdict.value if t.verdict else "unresolved"
            by_verdict[key] = by_verdict.get(key, 0) + 1
            if t.operator_id:
                by_operator[t.operator_id] = by_operator.get(t.operator_id, 0) + 1
        ordered = sorted(held)
        return {
            "total": len(tickets),
            "open": len(tickets) - len(resolved),
            "resolved": len(resolved),
            "expired": sum(1 for t in resolved if t.status == TicketStatus.EXPIRED),
            "by_trigger": by_trigger,
            "by_verdict": by_verdict,
            "by_operator": by_operator,
            "hold_seconds": {
                "mean": round(sum(held) / len(held), 3) if held else 0.0,
                "p50": round(ordered[len(ordered) // 2], 3) if ordered else 0.0,
                "max": round(max(held), 3) if held else 0.0,
                "n": len(held),
            },
            "overridden": sum(1 for t in resolved if t.applied_deltas),
            "persona": OPERATOR_PERSONA,
        }

    # ---- plumbing ---------------------------------------------------------
    def _retire(self, ticket: InterventionTicket) -> None:
        """Move a closed ticket out of the live queue and into the recent ring.
        Caller holds the lock."""
        self._tickets.pop(ticket.ticket_id, None)
        self._finished.append(ticket)

    def _persist(self, ticket: InterventionTicket) -> None:
        if self.store is None:
            return
        try:
            self.store.save_ticket(ticket)
        except Exception:
            pass          # the in-memory queue still holds it; never lose the turn

    def _load(self, ticket_id: str) -> Optional[InterventionTicket]:
        if self.store is None:
            return None
        try:
            return self.store.ticket(ticket_id)
        except Exception:
            return None

    def _audit(self, ticket: InterventionTicket, action: str, outcome: Outcome,
               reason: str) -> None:
        """Handoffs belong in the same hash chain as the decisions that caused
        them. `actor_type` is what separates the two entries: SYSTEM opened it,
        an OPERATOR closed it."""
        if self.audit is None:
            return
        is_open = action == "intervention.opened"
        try:
            self.audit.append_event(
                actor_type=ActorType.SYSTEM if is_open else ActorType.OPERATOR,
                actor_id="aegis-intervention" if is_open else (ticket.operator_id or "operator"),
                event_type=EventType.INTERVENTION,
                agent_id=ticket.agent_id, action=action,
                reason=f"[{ticket.ticket_id}] {reason}", outcome=outcome,
                amount=ticket.snapshot.amount, currency=ticket.snapshot.currency,
                counterparty=ticket.snapshot.counterparty)
        except Exception:
            pass          # an audit failure must not swallow the operator's decision

    def reset(self) -> None:
        with self._lock:
            self._tickets.clear()
            self._finished.clear()
