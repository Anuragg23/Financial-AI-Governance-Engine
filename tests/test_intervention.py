"""Human-in-the-loop: the handoff, the hold state, and getting moving again.

The claim this file defends is narrow and load-bearing: when Aegis stops, it
stops *with the context a person needs*, it cannot be talked past, and it starts
again with what the person said folded in rather than from a clean slate.

The tests are grouped the way the mechanism is: what makes it stop, what it
hands over, what a human may do about it, and what happens when nobody answers.
"""
import asyncio
import time

import pytest
from pydantic import ValidationError

from conftest import build_gateway, login, req
from intervention import InterventionEngine, InterventionError, OPERATOR_PERSONA
from journey import (JourneyEngine, ONBOARDING_STAGES, PIPELINE_HALTED,
                     PIPELINE_SETTLED, STATUS_AWAITING_INTERVENTION)
from models import (InterventionTrigger, InterventionVerdict, OperatorResolution,
                    Outcome, OverrideParams, TicketStatus)


async def _silent(_message):
    """The console's WebSocket is not under test here."""


def engine(**gw_kw):
    # pace=0 strips the presentation pauses; poll fast so a test that waits on a
    # human is bounded by the human, not by the poll interval.
    return JourneyEngine(build_gateway(**gw_kw), _silent, pace=0, poll=0.01)


def reporting(gateway, action, *, confidence=None, hazard=""):
    """Make the agent running `action` report confidence or a hazard, the way a
    real worker does when it submits through /v1/agent/action. Wrapping `decide`
    keeps the affordance in the test rather than in the product."""
    original = gateway.decide

    def decide(request, *a, **kw):
        if request.action == action:
            meta = dict(request.metadata or {})
            if confidence is not None:
                meta["confidence"] = confidence
            if hazard:
                meta["hazard_note"] = hazard
            request.metadata = meta
        return original(request, *a, **kw)

    gateway.decide = decide
    return gateway


def only_ticket(gateway):
    tickets = gateway.intervention.open_tickets()
    assert len(tickets) == 1, f"expected exactly one open handoff, got {len(tickets)}"
    return tickets[0]


async def wait_for_ticket(gateway, journey=None, timeout=5.0):
    """Wait for a handoff to open, and — when a journey is given — for that
    pipeline to actually park on it.

    The two are not the same instant. The ticket exists the moment the gateway
    decides; the pipeline parks a beat later, when the engine reads that
    outcome. A test that asserts the parked state has to wait for the pipeline,
    not for the ticket, or it races the thing it is testing."""
    deadline = time.time() + timeout
    while not gateway.intervention.open_tickets() and time.time() < deadline:
        await asyncio.sleep(0.01)
    assert gateway.intervention.open_tickets(), "no pipeline handed control to a human"
    ticket = only_ticket(gateway)
    if journey is not None:
        while journey.active_ticket_id != ticket.ticket_id and time.time() < deadline:
            await asyncio.sleep(0.01)
        assert journey.active_ticket_id == ticket.ticket_id, "the pipeline never parked"
    return ticket


async def resolve(gateway, ticket_id, verdict, operator="approver", **kw):
    resolution = OperatorResolution(verdict=verdict, **kw)
    return await asyncio.to_thread(gateway.intervention.resolve, ticket_id,
                                   resolution, operator)


# ==========================================================================
# 1. What makes the pipeline stop
# ==========================================================================
def test_low_confidence_below_the_floor_hands_over():
    """The headline trigger. The action is permitted by every control; the agent
    simply is not sure, and unsure is a reason to ask rather than to proceed."""
    gw = build_gateway()
    decision = gw.decide(req("billpay-agent", "payment.send", amount=100, mcc="saas",
                             counterparty="AWS", metadata={"confidence": 0.4}))

    assert decision.outcome == Outcome.HOLD
    ticket = only_ticket(gw)
    assert ticket.trigger == InterventionTrigger.LOW_CONFIDENCE
    assert "0.40" in ticket.trigger_reason and "0.75" in ticket.trigger_reason
    assert ticket.snapshot.confidence == 0.4


def test_confidence_at_or_above_the_floor_does_not():
    gw = build_gateway()
    decision = gw.decide(req("billpay-agent", "payment.send", amount=100, mcc="saas",
                             counterparty="AWS", metadata={"confidence": 0.75}))
    assert decision.outcome == Outcome.ALLOW
    assert gw.intervention.open_tickets() == []


def test_an_agent_that_reports_no_confidence_is_not_held():
    """Absent is not zero. A fleet running without a model key reports no
    confidence at all, and holding every one of its actions would make the
    handoff layer the thing that took the fleet down."""
    gw = build_gateway()
    assert gw.decide(req("billpay-agent", "payment.send", amount=100, mcc="saas",
                         counterparty="AWS")).outcome == Outcome.ALLOW
    assert gw.intervention.open_tickets() == []


def test_a_declared_hazard_hands_over_as_a_safety_flag():
    gw = build_gateway()
    decision = gw.decide(req("billpay-agent", "payment.send", amount=100, mcc="saas",
                             counterparty="AWS",
                             metadata={"hazard_note": "invoice number does not "
                                                      "match the payee on file"}))
    ticket = only_ticket(gw)
    assert decision.outcome == Outcome.HOLD
    assert ticket.trigger == InterventionTrigger.SAFETY_FLAG
    assert ticket.severity == "critical"
    assert "invoice number" in ticket.snapshot.hazard_note


def test_the_risk_supervisor_is_now_a_named_trigger():
    """The threshold hold that already existed did not stop being a control; it
    became a trigger with a name and a payload behind it."""
    gw = build_gateway(threshold=50)
    decision = gw.decide(req("dispute-agent", "credit.provisional", amount=9_900,
                             mcc="dispute", counterparty="Novel Payee"))
    ticket = only_ticket(gw)
    assert decision.outcome == Outcome.HOLD
    assert ticket.trigger == InterventionTrigger.SAFETY_FLAG
    assert ticket.snapshot.risk_score >= 50
    assert ticket.snapshot.risk_factors, "the operator gets the factors, not just a score"


def test_irreversible_actions_need_a_signature_only_when_registered():
    """Sign-off is opt-in on purpose: switching it on for every money movement
    by default would hold every statement payment in the fleet on upgrade, which
    is a policy change wearing a feature's clothes."""
    quiet = build_gateway()
    assert quiet.decide(req("billpay-agent", "payment.send", amount=100, mcc="saas",
                            counterparty="AWS")).outcome == Outcome.ALLOW

    strict = build_gateway(signoff_actions=["payment.send"])
    decision = strict.decide(req("billpay-agent", "payment.send", amount=100,
                                 mcc="saas", counterparty="AWS"))
    ticket = only_ticket(strict)
    assert decision.outcome == Outcome.HOLD
    assert ticket.trigger == InterventionTrigger.IRREVERSIBLE_ACTION


def test_the_most_severe_trigger_heads_the_ticket_and_the_rest_are_kept():
    """A large payment the agent is also unsure about is a safety ticket that
    mentions the confidence, not a confidence ticket that buries the risk."""
    gw = build_gateway(threshold=50, signoff_actions=["credit.provisional"])
    gw.decide(req("dispute-agent", "credit.provisional", amount=9_900, mcc="dispute",
                  counterparty="Novel Payee", metadata={"confidence": 0.2}))
    ticket = only_ticket(gw)

    assert ticket.trigger == InterventionTrigger.SAFETY_FLAG
    assert set(ticket.all_triggers) == {InterventionTrigger.SAFETY_FLAG,
                                        InterventionTrigger.IRREVERSIBLE_ACTION,
                                        InterventionTrigger.LOW_CONFIDENCE}


def test_a_denied_action_never_becomes_a_question_for_a_human():
    """The rule that keeps this layer honest: an intervention escalates, it
    never excuses. An action the hard controls refused is refused, and putting
    it in front of an approver would be inviting them to overrule enforcement."""
    gw = build_gateway()
    gw.control.emergency_stop("drill", by="ops")
    decision = gw.decide(req("billpay-agent", "payment.send", amount=100, mcc="saas",
                             counterparty="AWS", metadata={"confidence": 0.1}))

    assert decision.outcome == Outcome.DENY
    assert gw.intervention.open_tickets() == [], "a denial must not open a handoff"


def test_switching_the_layer_off_does_not_switch_the_risk_hold_off():
    """Turning off the context must never turn off the control the context was
    describing."""
    gw = build_gateway(threshold=50, intervention_enabled=False)
    decision = gw.decide(req("dispute-agent", "credit.provisional", amount=9_900,
                             mcc="dispute", counterparty="Novel Payee"))
    assert decision.outcome == Outcome.HOLD
    assert gw.intervention.open_tickets() == []
    assert decision.seq in gw.pending


# ==========================================================================
# 2. What is handed over
# ==========================================================================
def test_the_ticket_carries_the_frozen_state_a_supervisor_needs():
    gw = build_gateway()
    gw.decide(req("billpay-agent", "payment.send", amount=1_500, mcc="saas",
                  counterparty="AWS", metadata={"confidence": 0.3,
                                                "journey_id": "j-test",
                                                "telemetry": {"model": "claude-sonnet-5",
                                                              "input_tokens": 120,
                                                              "output_tokens": 40}}))
    snap = only_ticket(gw).snapshot

    assert snap.pipeline_id == "j-test"
    assert snap.agent_id == "billpay-agent" and snap.agent_role
    assert snap.action == "payment.send" and snap.amount == 1_500
    assert snap.counterparty == "AWS" and snap.mcc == "saas"
    assert snap.confidence == 0.3
    assert snap.model == "claude-sonnet-5" and snap.input_tokens == 120
    assert snap.checks, "the per-control trace is the most useful thing on the page"
    assert snap.decision_seq is not None and snap.audit_hash
    assert any(r["kind"] == "decision_trace" for r in snap.references)


def test_the_ticket_offers_prepared_choices_and_publishes_its_own_schema():
    gw = build_gateway()
    gw.decide(req("billpay-agent", "payment.send", amount=100, mcc="saas",
                  counterparty="AWS", metadata={"confidence": 0.4}))
    ticket = only_ticket(gw)

    assert 2 <= len(ticket.recommendations) <= 3
    verdicts = [r.verdict for r in ticket.recommendations]
    assert InterventionVerdict.CORRECT_AND_RETRY in verdicts
    # An unsure agent should be given what it is missing, not decided for.
    recommended = [r for r in ticket.recommendations if r.recommended]
    assert [r.verdict for r in recommended] == [InterventionVerdict.CORRECT_AND_RETRY]

    schema = ticket.input_schema
    assert "verdict" in schema.get("properties", {})
    assert schema.get("required") == ["verdict"] or "verdict" in schema.get("required", [])


def test_a_risk_vote_is_offered_three_options_and_steered_towards_none():
    """Aegis marks a default when it knows something the operator does not. On a
    pure risk hold it does not, so it does not pretend to."""
    gw = build_gateway(threshold=50)
    gw.decide(req("dispute-agent", "credit.provisional", amount=9_900, mcc="dispute",
                  counterparty="Novel Payee"))
    ticket = only_ticket(gw)
    assert not any(r.recommended for r in ticket.recommendations)


def test_the_persona_is_part_of_the_contract():
    assert "Safety Dispatch" in OPERATOR_PERSONA["role"]
    for verdict in InterventionVerdict:
        assert verdict.value in OPERATOR_PERSONA["verdicts"]


# ==========================================================================
# 3. The decision protocol
# ==========================================================================
def test_the_resolution_schema_makes_each_verdict_carry_its_own_input():
    with pytest.raises(ValidationError):
        OperatorResolution(verdict=InterventionVerdict.OVERRIDE)
    with pytest.raises(ValidationError):
        OperatorResolution(verdict=InterventionVerdict.CORRECT_AND_RETRY, hint="  ")
    assert OperatorResolution(verdict=InterventionVerdict.APPROVE).verdict


def test_an_override_cannot_rewrite_who_is_acting_or_what_they_are_doing():
    """The privilege-escalation surface this layer would otherwise open. An
    approver may change what an action costs and who it pays. Letting them
    change the actor or the verb would make the approval queue a way to make one
    agent act as another."""
    for forbidden in ({"agent_id": "payroll-agent"}, {"action": "payment.send"},
                      {"metadata": {"confidence": 1.0}}):
        with pytest.raises(ValidationError):
            OverrideParams(**forbidden)
    assert OverrideParams(amount=10).deltas() == {"amount": 10}


def test_approve_releases_the_action_and_re_runs_every_control():
    gw = build_gateway()
    held = gw.decide(req("billpay-agent", "payment.send", amount=1_000, mcc="saas",
                         counterparty="AWS", metadata={"confidence": 0.4}))
    ticket = only_ticket(gw)
    spent_before = gw.spend.agent_spent("billpay-agent")

    resolved = gw.intervention.resolve(
        ticket.ticket_id, OperatorResolution(verdict=InterventionVerdict.APPROVE,
                                             notes="checked against the invoice"),
        "approver")

    assert resolved.status == TicketStatus.RESOLVED
    assert resolved.effect_outcome == Outcome.ALLOW
    assert resolved.operator_id == "approver" and resolved.held_seconds >= 0
    assert gw.spend.agent_spent("billpay-agent") == spent_before + 1_000
    assert held.seq not in gw.pending


def test_an_approval_cannot_outrun_a_control_that_bound_while_it_waited():
    gw = build_gateway()
    gw.decide(req("billpay-agent", "payment.send", amount=1_000, mcc="saas",
                  counterparty="AWS", metadata={"confidence": 0.4}))
    ticket = only_ticket(gw)
    gw.control.emergency_stop("stopped while the ticket was open", by="ops")

    resolved = gw.intervention.resolve(
        ticket.ticket_id, OperatorResolution(verdict=InterventionVerdict.APPROVE),
        "approver")

    assert resolved.verdict == InterventionVerdict.APPROVE
    assert resolved.effect_outcome == Outcome.DENY
    assert "emergency-stopped" in resolved.effect_reason
    assert gw.spend.agent_spent("billpay-agent") == 0


def test_override_releases_different_parameters_through_the_same_gates():
    gw = build_gateway()
    gw.decide(req("billpay-agent", "payment.send", amount=4_000, mcc="saas",
                  counterparty="AWS", metadata={"confidence": 0.4}))
    ticket = only_ticket(gw)

    resolved = gw.intervention.resolve(
        ticket.ticket_id,
        OperatorResolution(verdict=InterventionVerdict.OVERRIDE,
                           params=OverrideParams(amount=900),
                           notes="the invoice is 900, the agent read the wrong line"),
        "approver")

    assert resolved.effect_outcome == Outcome.ALLOW
    assert resolved.applied_deltas == {"amount": 900}
    assert gw.spend.agent_spent("billpay-agent") == 900, "the released amount, not the asked one"


def test_an_override_past_a_cap_is_refused_like_any_other_proposal():
    gw = build_gateway()
    gw.decide(req("billpay-agent", "payment.send", amount=1_000, mcc="saas",
                  counterparty="AWS", metadata={"confidence": 0.4}))
    ticket = only_ticket(gw)

    resolved = gw.intervention.resolve(
        ticket.ticket_id,
        OperatorResolution(verdict=InterventionVerdict.OVERRIDE,
                           params=OverrideParams(amount=4_900_000)),
        "approver")

    assert resolved.effect_outcome == Outcome.DENY
    assert gw.spend.agent_spent("billpay-agent") == 0


def test_abort_closes_the_held_action_without_moving_anything():
    gw = build_gateway()
    held = gw.decide(req("billpay-agent", "payment.send", amount=1_000, mcc="saas",
                         counterparty="AWS", metadata={"confidence": 0.4}))
    ticket = only_ticket(gw)

    resolved = gw.intervention.resolve(
        ticket.ticket_id, OperatorResolution(verdict=InterventionVerdict.ABORT,
                                             notes="payee is not on the invoice"),
        "approver")

    assert resolved.effect_outcome == Outcome.DENY
    assert gw.spend.agent_spent("billpay-agent") == 0
    assert held.seq not in gw.pending, "an aborted hold must not stay live"


def test_emergency_stop_halts_the_fleet_not_just_the_pipeline():
    gw = build_gateway()
    gw.decide(req("billpay-agent", "payment.send", amount=1_000, mcc="saas",
                  counterparty="AWS", metadata={"confidence": 0.4}))
    ticket = only_ticket(gw)

    gw.intervention.resolve(
        ticket.ticket_id,
        OperatorResolution(verdict=InterventionVerdict.EMERGENCY_STOP,
                           notes="the ticket queue is full of the same payee"),
        "ops")

    assert gw.control.is_halted()


def test_a_ticket_can_only_be_answered_once():
    gw = build_gateway()
    gw.decide(req("billpay-agent", "payment.send", amount=100, mcc="saas",
                  counterparty="AWS", metadata={"confidence": 0.4}))
    ticket = only_ticket(gw)
    gw.intervention.resolve(ticket.ticket_id,
                            OperatorResolution(verdict=InterventionVerdict.APPROVE),
                            "approver")

    with pytest.raises(InterventionError, match="already"):
        gw.intervention.resolve(ticket.ticket_id,
                                OperatorResolution(verdict=InterventionVerdict.ABORT),
                                "someone-else")


def test_approving_a_ticket_with_no_held_action_is_refused_as_meaningless():
    gw = build_gateway()
    ticket = gw.intervention.open_for_pipeline(
        trigger=InterventionTrigger.FALLBACK_ERROR, reason="the step raised",
        agent_id="billpay-agent", pipeline_id="j-test", stage_key="statement")

    with pytest.raises(InterventionError, match="needs a held action"):
        gw.intervention.resolve(ticket.ticket_id,
                                OperatorResolution(verdict=InterventionVerdict.APPROVE),
                                "approver")


# ==========================================================================
# 4. When nobody answers, and when someone answers elsewhere
# ==========================================================================
def test_a_ticket_nobody_answers_fails_closed_with_its_hold():
    gw = build_gateway(hold_ttl_seconds=1)
    held = gw.decide(req("billpay-agent", "payment.send", amount=1_000, mcc="saas",
                         counterparty="AWS", metadata={"confidence": 0.4}))
    ticket = only_ticket(gw)

    gw.expire_holds(now=time.time() + 2)

    closed = gw.intervention.ticket(ticket.ticket_id)
    assert closed.status == TicketStatus.EXPIRED
    assert closed.verdict == InterventionVerdict.ABORT, "silence is not consent"
    assert closed.effect_outcome == Outcome.DENY
    assert held.seq not in gw.pending
    assert gw.spend.agent_spent("billpay-agent") == 0


def test_resolving_a_hold_from_the_plain_approval_queue_closes_its_ticket():
    """Both surfaces stay live, so neither may be left holding a decision the
    other already made."""
    gw = build_gateway()
    held = gw.decide(req("billpay-agent", "payment.send", amount=1_000, mcc="saas",
                         counterparty="AWS", metadata={"confidence": 0.4}))
    ticket = only_ticket(gw)

    gw.approve_pending(held.seq, "marco")
    gw.intervention.reconcile()

    adopted = gw.intervention.ticket(ticket.ticket_id)
    assert adopted.status == TicketStatus.RESOLVED
    assert adopted.verdict == InterventionVerdict.APPROVE
    assert adopted.operator_id == "marco"
    assert gw.intervention.open_tickets() == []


# ==========================================================================
# 5. Audit and telemetry
# ==========================================================================
def test_every_handoff_lands_in_the_hash_chain():
    gw = build_gateway()
    gw.decide(req("billpay-agent", "payment.send", amount=1_000, mcc="saas",
                  counterparty="AWS", metadata={"confidence": 0.4}))
    ticket = only_ticket(gw)
    gw.intervention.resolve(
        ticket.ticket_id, OperatorResolution(verdict=InterventionVerdict.APPROVE,
                                             notes="verified"), "approver")

    events = [r for r in gw.audit.records(limit=100)
              if r.action.startswith("intervention.")]
    actions = {r.action for r in events}
    assert {"intervention.opened", "intervention.resolved"} <= actions
    opened = next(r for r in events if r.action == "intervention.opened")
    resolved = next(r for r in events if r.action == "intervention.resolved")
    assert ticket.ticket_id in opened.reason and ticket.ticket_id in resolved.reason
    assert opened.actor_type.value == "system"
    assert resolved.actor_type.value == "operator" and resolved.actor_id == "approver"
    # Duration held and the operator's own words are in the record, not just the verdict.
    assert "APPROVE by approver" in resolved.reason and "s held" in resolved.reason
    assert "verified" in resolved.reason
    assert gw.audit.verify_chain()["ok"], "the handoff must not break the chain"


def test_telemetry_reports_what_the_handoff_layer_cost():
    gw = build_gateway()
    for amount in (1_000, 1_100):
        gw.decide(req("billpay-agent", "payment.send", amount=amount, mcc="saas",
                      counterparty="AWS", metadata={"confidence": 0.4}))
        ticket = only_ticket(gw)
        gw.intervention.resolve(ticket.ticket_id,
                                OperatorResolution(verdict=InterventionVerdict.APPROVE),
                                "approver")

    telemetry = gw.intervention.telemetry()
    assert telemetry["total"] == 2 and telemetry["resolved"] == 2
    assert telemetry["by_trigger"]["low_confidence"] == 2
    assert telemetry["by_verdict"]["APPROVE"] == 2
    assert telemetry["by_operator"]["approver"] == 2
    assert telemetry["hold_seconds"]["n"] == 2


def test_a_ticket_survives_a_restart(tmp_db):
    """The one restart that matters is the one that happened because the
    pipeline stopped. A handoff that only lived in memory would lose its frozen
    context exactly then."""
    gw = build_gateway(tmp_db)
    gw.decide(req("billpay-agent", "payment.send", amount=1_000, mcc="saas",
                  counterparty="AWS", metadata={"confidence": 0.4}))
    ticket = only_ticket(gw)
    gw.store.close()

    restarted = build_gateway(tmp_db)
    assert [t.ticket_id for t in restarted.intervention.open_tickets()] == [ticket.ticket_id]
    revived = restarted.intervention.ticket(ticket.ticket_id)
    assert revived.snapshot.confidence == 0.4
    assert revived.recommendations and revived.snapshot.checks
    assert ticket.hold_seq in restarted.pending, "the hold came back with it"


# ==========================================================================
# 6. End to end: a pipeline stops, a human answers, the pipeline finishes
# ==========================================================================
def test_low_confidence_pauses_the_pipeline_and_an_approval_resumes_it():
    """The whole mechanism in one test. The identity step comes back unsure, the
    pipeline freezes in `awaiting_intervention` with a ticket, a supervisor
    approves, and the applicant ends up with a working card."""
    e = engine()
    reporting(e.gateway, "identity.verify", confidence=0.35)
    j = e.create("Maya Chandra", 18_000, "Platinum Card")

    async def run():
        pipeline = asyncio.create_task(e.run_onboarding(j))
        ticket = await wait_for_ticket(e.gateway, j)

        assert j.pipeline_status == STATUS_AWAITING_INTERVENTION
        assert j.status == "paused", "the applicant sees a review state, not jargon"
        assert j.active_ticket_id == ticket.ticket_id
        assert j.stages["identity"].status == "held"
        assert ticket.trigger == InterventionTrigger.LOW_CONFIDENCE
        assert ticket.snapshot.stage_key == "identity"

        await resolve(e.gateway, ticket.ticket_id, InterventionVerdict.APPROVE,
                      notes="documents check out")
        await asyncio.wait_for(pipeline, timeout=15)
        return ticket

    ticket = asyncio.run(run())

    assert j.status == "active" and j.card_active
    assert j.pipeline_status == PIPELINE_SETTLED
    assert j.active_ticket_id is None
    for stage in ONBOARDING_STAGES:
        assert j.stages[stage.key].status == "allowed", j.stages[stage.key].reason
    # The prior workflow history survived the handoff rather than restarting.
    events = [h["event"] for h in j.history]
    assert events[0] == "pipeline.started"
    assert "intervention.opened" in events and "intervention.resolved" in events
    assert events[-1] == "pipeline.settled"
    resolved = next(h for h in j.history if h["event"] == "intervention.resolved")
    assert resolved["verdict"] == "APPROVE" and resolved["operator_id"] == "approver"
    # And the telemetry loop closed: the record says how it actually ended.
    assert e.gateway.intervention.ticket(ticket.ticket_id).pipeline_outcome == "active"


def test_correct_and_retry_reruns_the_step_with_the_operators_hint():
    """The verdict that gives the agent something it did not have. The step runs
    again from the top, and the correction rides on the new task."""
    e = engine()
    gateway = e.gateway
    original = gateway.decide
    attempts = {"n": 0}

    def unsure_once(request, *a, **kw):
        # Unsure on the first attempt only, so the retry can succeed.
        if request.action == "identity.verify":
            attempts["n"] += 1
            if attempts["n"] == 1:
                request.metadata = dict(request.metadata or {}) | {"confidence": 0.3}
        return original(request, *a, **kw)

    gateway.decide = unsure_once
    j = e.create("Maya Chandra", 18_000, "Platinum Card")

    async def run():
        pipeline = asyncio.create_task(e.run_onboarding(j))
        ticket = await wait_for_ticket(gateway, j)
        await resolve(gateway, ticket.ticket_id, InterventionVerdict.CORRECT_AND_RETRY,
                      hint="Use the passport on file, not the expired licence.")
        await asyncio.wait_for(pipeline, timeout=15)

    asyncio.run(run())

    assert j.status == "active" and j.card_active
    assert j.attempts["identity"] == 2, "the stage ran again rather than being waved through"
    # The hint reached the agent as an instruction on the retried task.
    identity_tasks = [t for t in e.store.tasks_for_journey(j.id)
                      if t["stage_key"] == "identity"]
    assert len(identity_tasks) == 2
    assert "passport" in identity_tasks[1]["params_json"]
    assert e.store.task(identity_tasks[0]["id"])["status"] == "held"


def test_abort_stops_the_pipeline_and_leaves_the_customer_in_a_stated_state():
    e = engine()
    reporting(e.gateway, "identity.verify", confidence=0.2)
    j = e.create("Maya Chandra", 18_000, "Platinum Card")

    async def run():
        pipeline = asyncio.create_task(e.run_onboarding(j))
        ticket = await wait_for_ticket(e.gateway, j)
        await resolve(e.gateway, ticket.ticket_id, InterventionVerdict.ABORT,
                      notes="identity documents do not match the application")
        await asyncio.wait_for(pipeline, timeout=15)

    asyncio.run(run())

    assert not j.card_active
    assert j.stages["identity"].status == "denied"
    assert j.stages["decision"].status == "pending", "nothing downstream ran"
    assert j.status == "stopped"
    assert j.pipeline_status == PIPELINE_HALTED, "stopped is not the same as finished"
    assert "Nothing was charged" in j.message


def test_a_step_that_will_not_converge_stops_asking_the_agent():
    """The loop threshold. Three unsure attempts is not a reason for a fourth;
    it is the evidence that retrying is not what is missing."""
    e = engine(max_stage_attempts=2)
    reporting(e.gateway, "identity.verify", confidence=0.2)
    j = e.create("Maya Chandra", 18_000, "Platinum Card")
    seen = []

    async def run():
        pipeline = asyncio.create_task(e.run_onboarding(j))
        # Two low-confidence handoffs, each answered with "try again".
        for _ in range(2):
            ticket = await wait_for_ticket(e.gateway, j)
            seen.append(ticket.trigger)
            await resolve(e.gateway, ticket.ticket_id,
                          InterventionVerdict.CORRECT_AND_RETRY, hint="try the passport")
        # The budget is spent, so the loop itself is now the reason to ask.
        ticket = await wait_for_ticket(e.gateway, j)
        seen.append(ticket.trigger)
        assert ticket.hold_seq is None, "no action is held; the loop is the subject"
        assert any(r.recommended and r.verdict == InterventionVerdict.ABORT
                   for r in ticket.recommendations)
        await resolve(e.gateway, ticket.ticket_id, InterventionVerdict.ABORT,
                      notes="this application needs manual underwriting")
        await asyncio.wait_for(pipeline, timeout=15)

    asyncio.run(run())

    assert seen == [InterventionTrigger.LOW_CONFIDENCE,
                    InterventionTrigger.LOW_CONFIDENCE,
                    InterventionTrigger.LOOP_THRESHOLD]
    assert j.attempts["identity"] == 2
    assert not j.card_active


def test_an_unhandled_error_becomes_a_handoff_rather_than_a_dead_end():
    """This used to end the journey with an apology and a stack trace nobody
    saw. A step the platform cannot finish is the case it needs a person for."""
    e = engine()
    original = e.gateway.decide
    failures = {"n": 0}

    def explode_once(request, *a, **kw):
        if request.action == "identity.verify" and failures["n"] == 0:
            failures["n"] += 1
            raise RuntimeError("bureau connector timed out")
        return original(request, *a, **kw)

    e.gateway.decide = explode_once
    j = e.create("Maya Chandra", 18_000, "Platinum Card")

    async def run():
        pipeline = asyncio.create_task(e.run_onboarding(j))
        ticket = await wait_for_ticket(e.gateway, j)
        assert ticket.trigger == InterventionTrigger.FALLBACK_ERROR
        assert ticket.severity == "critical"
        assert "bureau connector timed out" in ticket.trigger_reason
        await resolve(e.gateway, ticket.ticket_id,
                      InterventionVerdict.CORRECT_AND_RETRY,
                      hint="the connector is back, run it again")
        await asyncio.wait_for(pipeline, timeout=15)

    asyncio.run(run())

    assert j.status == "active" and j.card_active
    assert any(h["event"] == "pipeline.exception" for h in j.history)


def test_emergency_stop_from_a_pipeline_halts_the_fleet():
    e = engine()
    reporting(e.gateway, "identity.verify", confidence=0.2)
    j = e.create("Maya Chandra", 18_000, "Platinum Card")

    async def run():
        pipeline = asyncio.create_task(e.run_onboarding(j))
        ticket = await wait_for_ticket(e.gateway, j)
        await resolve(e.gateway, ticket.ticket_id, InterventionVerdict.EMERGENCY_STOP,
                      operator="ops", notes="every application is coming back unsure")
        await asyncio.wait_for(pipeline, timeout=15)

    asyncio.run(run())

    assert e.gateway.control.is_halted()
    assert j.pipeline_status == PIPELINE_HALTED
    assert not j.card_active


def test_a_pipeline_nobody_rescues_gives_up_rather_than_waiting_forever():
    e = engine(hold_ttl_seconds=2)
    reporting(e.gateway, "identity.verify", confidence=0.2)
    j = e.create("Maya Chandra", 18_000, "Platinum Card")

    async def run():
        pipeline = asyncio.create_task(e.run_onboarding(j))
        await wait_for_ticket(e.gateway, j)
        assert j.pipeline_status == STATUS_AWAITING_INTERVENTION
        # Nobody answers. The hold TTL is the clock, and the journey's own poll
        # loop is what drives it.
        await asyncio.wait_for(pipeline, timeout=15)

    asyncio.run(run())

    assert not j.card_active
    assert j.stages["identity"].status == "denied"
    assert j.status == "stopped"


def test_the_applicant_never_sees_who_reviewed_them():
    """The customer view is entitled to 'a person is looking at this'. It is not
    entitled to which person, what they decided, or what they typed."""
    e = engine()
    reporting(e.gateway, "identity.verify", confidence=0.3)
    j = e.create("Maya Chandra", 18_000, "Platinum Card")

    async def run():
        pipeline = asyncio.create_task(e.run_onboarding(j))
        ticket = await wait_for_ticket(e.gateway, j)
        await resolve(e.gateway, ticket.ticket_id, InterventionVerdict.APPROVE,
                      operator="marco.silva", notes="internal: escalated by fraud ops")
        await asyncio.wait_for(pipeline, timeout=15)

    asyncio.run(run())

    customer = repr(e.public(j))
    assert "marco.silva" not in customer
    assert "escalated by fraud ops" not in customer
    assert "history" not in e.public(j)
    # The operator's view carries exactly what the customer's does not.
    operator = e.operator_public(j)
    assert "marco.silva" in repr(operator["history"])
    assert "escalated by fraud ops" in repr(operator["history"])
    assert len(operator["ticket_ids"]) == 1


# ==========================================================================
# 7. The API surface
# ==========================================================================
def test_the_handoff_queue_is_authenticated_and_role_gated(app_client):
    client, _ = app_client
    # The suite shares one client, and logging in sets a session cookie on it.
    # Drop the jar so "unauthenticated" means it: every other request in this
    # file carries an explicit Authorization header.
    client.cookies.clear()
    assert client.get("/admin/interventions").status_code == 401

    auditor = login(client, "auditor", "audit123")
    listing = client.get("/admin/interventions", headers=auditor)
    assert listing.status_code == 200
    assert "Safety Dispatch" in listing.json()["persona"]["role"]

    # An auditor reads everything and mutates nothing, this queue included.
    refused = client.post("/admin/interventions/itk-nope/resolve", headers=auditor,
                          json={"verdict": "APPROVE"})
    assert refused.status_code == 403

    approver = login(client, "approver", "approve123")
    assert client.get("/admin/interventions/itk-nope",
                      headers=approver).status_code == 404


def test_an_operator_triages_and_resolves_a_real_handoff_over_http(app_client,
                                                                   agent_tokens):
    client, _ = app_client
    agent = {"Authorization": f"Bearer {agent_tokens['dispute-agent']}"}

    decision = client.post("/v1/agent/action", headers=agent, json={
        "action": "credit.provisional", "amount": 9_900, "mcc": "dispute",
        "counterparty": "Handoff Test Payee",
        "metadata": {"confidence": 0.4}}).json()
    assert decision["outcome"] == "HOLD"

    approver = login(client, "approver", "approve123")
    queue = client.get("/admin/interventions", headers=approver).json()["open"]
    mine = next(t for t in queue if t["hold_seq"] == decision["seq"])

    full = client.get(f"/admin/interventions/{mine['ticket_id']}",
                      headers=approver).json()
    assert full["snapshot"]["checks"], "the trace travels with the ticket"
    assert full["recommendations"] and full["input_schema"]

    # A body the published schema rejects is rejected here too.
    bad = client.post(f"/admin/interventions/{mine['ticket_id']}/resolve",
                      headers=approver, json={"verdict": "OVERRIDE"})
    assert bad.status_code == 422

    resolved = client.post(f"/admin/interventions/{mine['ticket_id']}/resolve",
                           headers=approver,
                           json={"verdict": "APPROVE", "notes": "confirmed with the file"})
    assert resolved.status_code == 200
    assert resolved.json()["effect_outcome"] == "ALLOW"

    # Answered once, and the queue no longer offers it.
    again = client.post(f"/admin/interventions/{mine['ticket_id']}/resolve",
                        headers=approver, json={"verdict": "ABORT"})
    assert again.status_code == 409
    assert not any(t["ticket_id"] == mine["ticket_id"] for t in
                   client.get("/admin/interventions", headers=approver).json()["open"])


def test_an_approver_cannot_reach_the_kill_switch_through_the_handoff_queue(
        app_client, agent_tokens):
    """EMERGENCY_STOP is a fleet-operator power. If resolving a ticket granted
    it, the approval role would quietly include halting the company."""
    client, _ = app_client
    agent = {"Authorization": f"Bearer {agent_tokens['dispute-agent']}"}
    decision = client.post("/v1/agent/action", headers=agent, json={
        "action": "credit.provisional", "amount": 9_800, "mcc": "dispute",
        "counterparty": "Kill Switch Probe", "metadata": {"confidence": 0.4}}).json()
    assert decision["outcome"] == "HOLD"

    approver = login(client, "approver", "approve123")
    queue = client.get("/admin/interventions", headers=approver).json()["open"]
    mine = next(t for t in queue if t["hold_seq"] == decision["seq"])

    refused = client.post(f"/admin/interventions/{mine['ticket_id']}/resolve",
                          headers=approver,
                          json={"verdict": "EMERGENCY_STOP", "notes": "probe"})
    assert refused.status_code == 403
    assert "ABORT" in refused.json()["detail"]

    # The ticket is untouched and still answerable the legitimate way.
    assert client.post(f"/admin/interventions/{mine['ticket_id']}/resolve",
                       headers=approver,
                       json={"verdict": "ABORT"}).status_code == 200
    assert not client.get("/admin/state", headers=approver).json()["control"]["halted"]


def test_telemetry_is_reportable_over_http(app_client):
    client, _ = app_client
    approver = login(client, "approver", "approve123")
    telemetry = client.get("/admin/interventions/telemetry", headers=approver)
    assert telemetry.status_code == 200
    body = telemetry.json()
    assert {"total", "by_trigger", "by_verdict", "hold_seconds"} <= set(body)
    assert "Safety Dispatch" in body["persona"]["role"]
