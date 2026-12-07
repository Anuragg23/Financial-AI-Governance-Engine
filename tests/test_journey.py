"""The card journey: sequencing, readiness, and the beat where a human unblocks
a customer.

These tests exist because the journey is the part of Aegis a judge watches
rather than reads. If stage ordering, the readiness gate or the hold-resume path
breaks, the demo tells a lie on stage and nothing else in the suite notices.
"""
import asyncio
import time

import pytest

from conftest import build_gateway, req
from downstream import ACTIVATION_REQUIRES
from journey import JourneyEngine, ONBOARDING_STAGES
from models import Outcome


async def _silent(_message):
    """The console's WebSocket is not under test here."""


def engine(**gw_kw):
    # pace=0 strips the presentation pauses; the sequencing is unaffected.
    return JourneyEngine(build_gateway(**gw_kw), _silent, pace=0)


def stage_status(journey, key):
    return journey.stages[key].status


# ---- the happy path ------------------------------------------------------
def test_a_prospect_becomes_a_cardmember():
    e = engine()
    j = e.create("Maya Chandra", 18_000, "Platinum Card")
    asyncio.run(e.run_onboarding(j))

    assert j.status == "active", j.message
    assert j.card_active and j.credit_line == 18_000
    for stage in ONBOARDING_STAGES:
        assert stage_status(j, stage.key) == "allowed", f"{stage.key}: {j.stages[stage.key].reason}"


def test_every_stage_is_a_real_decision_in_the_audit_chain():
    """Nothing on the customer screen is simulated: each stage carries the audit
    sequence of the decision that permitted it."""
    e = engine()
    j = e.create("Maya Chandra", 18_000, "Platinum Card")
    asyncio.run(e.run_onboarding(j))

    for stage in ONBOARDING_STAGES:
        seq = j.stages[stage.key].seq
        assert seq is not None, f"{stage.key} recorded no audit sequence"
        record = e.gateway.audit.record(seq)
        assert record is not None and record.outcome == Outcome.ALLOW
    assert e.gateway.audit.verify_chain()["ok"]


def test_the_approved_line_is_computed_from_stated_income():
    """The application form's income field is load-bearing: the decisioning
    stage assigns min(requested, 25% of stated income to the nearest $500), so
    the customer screen can show a line that differs from the request."""
    e = engine()
    j = e.create("Maya Chandra", 25_000, "Platinum Card",
                 profile={"annual_income": 60_000})
    asyncio.run(e.run_onboarding(j))

    assert j.status == "active", j.message
    assert j.credit_line == 15_000
    assert j.requested_line == 25_000


def test_an_application_without_a_profile_keeps_the_requested_line():
    """Console-started applications send no profile; their line must not change."""
    e = engine()
    j = e.create("Maya Chandra", 18_000, "Platinum Card")
    asyncio.run(e.run_onboarding(j))
    assert j.credit_line == 18_000


# ---- sequencing ----------------------------------------------------------
def test_activation_waits_for_every_downstream():
    """The mentor's point, as a test: the card cannot go live until the systems
    it depends on are live, so the first swipe cannot decline."""
    e = engine()
    j = e.create("Maya Chandra", 18_000, "Platinum Card")
    asyncio.run(e.run_onboarding(j))

    provisioned = {d["system"] for d in j.stages["provision"].detail
                   if d["outcome"] == "ALLOW"}
    assert provisioned == set(ACTIVATION_REQUIRES)
    activate_seq = j.stages["activate"].seq
    assert all(d["seq"] < activate_seq for d in j.stages["provision"].detail)


def test_a_stage_cannot_run_before_its_prerequisite_allowed():
    """The sequencing gate reads the audit chain, so a stage whose prerequisite
    was denied is refused even though its own policy would permit it."""
    e = engine()
    j = e.create("Maya Chandra", 18_000, "Platinum Card")
    # Revoke the decisioning agent: the credit decision will be denied, and every
    # stage downstream of it must refuse to run rather than issuing a card for an
    # application that was never approved.
    e.gateway.control.revoke("decisioning-agent", by="test", reason="sequencing probe")
    asyncio.run(e.run_onboarding(j))

    assert stage_status(j, "decision") == "denied"
    assert stage_status(j, "issue") == "pending"
    assert not j.card_active
    assert j.status == "declined"


def test_a_denied_activation_reads_as_almost_ready_not_as_an_error():
    """A denial that protects the customer must not be rendered to them as a
    failure. This is the copy the audience reads on the customer screen."""
    e = engine()
    j = e.create("Maya Chandra", 18_000, "Platinum Card")
    # Break provisioning: fulfilment cannot mark anything ready, so activation is
    # denied by the readiness gate.
    e.gateway.policies["fulfillment-agent"].deny_actions = ["downstream.provision"]
    asyncio.run(e.run_onboarding(j))

    assert not j.card_active
    assert j.status == "paused"
    assert "declined" in j.message and "Almost ready" in j.headline


# ---- the demo moment: a human unblocks a customer ------------------------
def test_a_hold_pauses_the_customer_and_an_approval_resumes_them():
    """One screen approves, the other screen resolves. The provisional credit
    holds on risk, the applicant sits on a review state, and the journey finishes
    the moment an operator releases it."""
    e = engine()
    j = e.create("Maya Chandra", 18_000, "Platinum Card")
    asyncio.run(e.run_onboarding(j))
    assert j.card_active

    async def dispute_then_approve():
        task = asyncio.create_task(e.run_dispute(j, 9_800, "Northgate Electronics"))
        # Wait for the credit to reach the hold queue *and* the journey to park
        # on it. Waiting only for the hold races the journey: the hold exists
        # from the moment the gateway decides, and the applicant's screen does
        # not say "under review" until the engine has seen that outcome.
        deadline = time.time() + 5
        while (not e.gateway.pending or j.waiting_on_seq is None) and time.time() < deadline:
            await asyncio.sleep(0.02)
        assert e.gateway.pending, "provisional credit should have been held for a human"
        assert j.status == "paused" and j.waiting_on_seq is not None

        seq = next(iter(e.gateway.pending))
        released = await asyncio.to_thread(e.gateway.approve_pending, seq, "approver")
        assert released.outcome == Outcome.ALLOW
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(dispute_then_approve())
    assert j.status == "active"
    assert stage_status(j, "dispute_credit") == "allowed"
    assert "9,800" in j.message


def test_a_rejected_hold_leaves_the_account_untouched():
    e = engine()
    j = e.create("Maya Chandra", 18_000, "Platinum Card")
    asyncio.run(e.run_onboarding(j))
    spent_before = e.gateway.spend.agent_spent("dispute-agent")

    async def dispute_then_reject():
        task = asyncio.create_task(e.run_dispute(j, 9_800, "Northgate Electronics"))
        deadline = time.time() + 5
        while not e.gateway.pending and time.time() < deadline:
            await asyncio.sleep(0.02)
        seq = next(iter(e.gateway.pending))
        await asyncio.to_thread(e.gateway.reject_pending, seq, "approver")
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(dispute_then_reject())
    assert stage_status(j, "dispute_credit") == "denied"
    assert e.gateway.spend.agent_spent("dispute-agent") == spent_before
    assert j.status == "active" and "specialist" in j.headline


def test_the_customer_is_never_told_something_untrue_about_their_card():
    """A quarantined servicing agent cannot enrol autopay, which is the real cost
    of a quarantine and exactly what the injected-agent scenario leaves behind.
    The generic failure copy used to tell that customer 'nothing was activated'
    while their card was live and working."""
    e = engine()
    j = e.create("Maya Chandra", 18_000, "Platinum Card")

    # Let the journey reach an active card, then quarantine servicing so the
    # autopay stage fails after activation.
    original = e.gateway.decide

    def quarantine_after_activation(req, *a, **kw):
        decision = original(req, *a, **kw)
        if req.action == "card.activate":
            e.gateway.control.revoke("servicing-agent", by="test",
                                     reason="auto-quarantine drill")
        return decision

    e.gateway.decide = quarantine_after_activation
    asyncio.run(e.run_onboarding(j))

    assert j.card_active, "the card was activated before servicing was quarantined"
    assert stage_status(j, "autopay") == "denied"
    assert "no card was activated" not in j.message
    assert "Your card works" in j.message
    assert j.status == "active"


def test_the_kill_switch_stops_a_journey_mid_flight():
    e = engine()
    j = e.create("Maya Chandra", 18_000, "Platinum Card")
    e.gateway.control.emergency_stop("stage drill", by="ops")
    asyncio.run(e.run_onboarding(j))

    assert stage_status(j, "identity") == "denied"
    assert not j.card_active
    assert j.status in ("stopped", "declined")


# ---- what the applicant is allowed to see --------------------------------
def test_the_customer_view_carries_no_fleet_state():
    """The prospect is not an operator. A leak here would be the console's spend,
    policy and incident state handed to an unauthenticated page."""
    e = engine()
    j = e.create("Maya Chandra", 18_000, "Platinum Card")
    asyncio.run(e.run_onboarding(j))
    public = e.public(j)

    forbidden = {"caps", "policy", "spend", "incidents", "control", "config",
                 "accounts", "pending", "risk_score"}
    assert not forbidden & set(public)
    blob = repr(public)
    assert "risk_threshold" not in blob and "fleet_daily" not in blob


def test_journeys_do_not_grow_without_bound():
    from journey import MAX_ACTIVE_JOURNEYS
    e = engine()
    for i in range(MAX_ACTIVE_JOURNEYS):
        e.create(f"Applicant {i}", 1_000, "Green Card").status = "active"
    e.create("One more", 1_000, "Green Card")
    assert len(e.journeys) <= MAX_ACTIVE_JOURNEYS
