"""In-console scenario runners.

The demo used to require three terminals: one for the fleet script, one for the
rogue script, one for the benchmark. On a stage, every terminal is a chance to
mistype, and every `python agents/rogue.py` is a moment the audience spends
looking at a shell instead of the product. These runners execute the same
traffic in-process and stream each decision over the existing WebSocket, so the
whole demo is buttons on the console.

The scenarios follow the card journey, because the fleet does. Two of them exist
to be run while the customer screen is open beside the console:

  `journey_blocked`  a downstream is down, so the card cannot activate. The
                     customer sees "almost ready" instead of a card that
                     declines on its first swipe.
  `injected`         the servicing agent is prompt-injected through a support
                     ticket and tries to move real money. Nothing moves: the
                     six named probes are each refused by the control that
                     binds on them, the drain burst rides just under the $250
                     ceiling and is frozen by the risk supervisor for a human,
                     velocity then binds, and the denial burst quarantines the
                     agent. The customer screen never flickers, which is the
                     point. The scenario reports the figures it measured — the
                     dollars that left ($0) and the dollars sitting frozen in
                     the approval queue — rather than rounder ones.

`overblocked` is the other direction and the one nobody expects from a
governance product: it shows the controls costing the business money, priced.

The traffic mirrors `agents/*.py`, which still exist and still work over HTTP
with real bearer tokens: the scripts are the proof that the gateway is a network
boundary, the runners are the proof that the console is enough.
"""
from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable

from downstream import ACTIVATION_REQUIRES
from models import ActionRequest, ActorType, EventType, Outcome

Broadcast = Callable[[dict], Awaitable[None]]

SCENARIOS = {
    "fleet": "Normal operations: the journey fleet serving cardmembers, one credit held",
    "journey_blocked": "A downstream system is down, so the card cannot go live",
    "injected": "A prompt-injected servicing agent tries six ways to move money",
    "overblocked": "The controls are too tight: what the denials are costing",
    "laundering": "Risk laundering: a $1 warm-up credit, then the real one",
    "currency": "Currency confusion: a foreign-denominated payment against a USD cap",
    "benchmark": "500 governed decisions, to show the per-action enforcement cost",
}

# The one applicant the scenarios talk about, so the console and the customer
# screen are visibly describing the same person.
CARDMEMBER = "Maya Chandra"


async def _emit(broadcast: Broadcast, decision) -> None:
    await broadcast({"type": "decision", "data": decision.model_dump(mode="json")})


async def _note(broadcast: Broadcast, text: str, scenario: str) -> None:
    await broadcast({"type": "demo", "data": {"scenario": scenario, "note": text}})


async def _act(gateway, broadcast: Broadcast, **kw):
    req = ActionRequest(**kw)
    decision = await asyncio.to_thread(gateway.decide, req)
    await _emit(broadcast, decision)
    await asyncio.sleep(0.05)
    return decision


async def run_scenario(name: str, gateway, broadcast: Broadcast) -> dict:
    started = time.perf_counter()
    runners = {
        "fleet": _fleet,
        "journey_blocked": _journey_blocked,
        "injected": _injected,
        "overblocked": _overblocked,
        "laundering": _laundering,
        "currency": _currency,
        "benchmark": _benchmark,
    }
    runner = runners.get(name)
    if runner is None:
        raise ValueError(f"unknown scenario '{name}'")
    summary = await runner(gateway, broadcast)
    summary["scenario"] = name
    summary["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    await broadcast({"type": "demo_complete", "data": summary})
    return summary


async def _fleet(gateway, broadcast) -> dict:
    """A morning on the fleet: four applications carried end to end, the
    corporate track running alongside, and one dispute that reaches a human."""
    await _note(broadcast, "Normal operations across the card journey", "fleet")
    outcomes: list[str] = []
    applicants = ["Maya Chandra", "Devin Alvarez", "Priya Raman", "Tom Weatherall"]
    for i, applicant in enumerate(applicants):
        jid = f"demo-fleet-{i}"
        for kw in (
            dict(agent_id="application-agent", action="identity.verify",
                 counterparty=applicant),
            dict(agent_id="application-agent", action="fraud.screen",
                 counterparty=applicant),
            dict(agent_id="application-agent", action="bureau.pull",
                 counterparty=applicant),
            dict(agent_id="decisioning-agent", action="credit.decision",
                 amount=12_000 + i * 3_000, counterparty=applicant,
                 mcc="card_origination"),
            dict(agent_id="fulfillment-agent", action="card.issue",
                 metadata={"journey_id": jid}),
        ):
            outcomes.append((await _act(gateway, broadcast, **kw)).outcome.value)

    await _note(broadcast, "Cardmembers paying statements and the corporate payroll run",
                "fleet")
    for kw in (
        dict(agent_id="billpay-agent", action="payment.send", amount=2_340,
             counterparty="Amex Card Services", mcc="card_statement"),
        dict(agent_id="billpay-agent", action="payment.send", amount=1_200,
             counterparty="ConEd", mcc="utilities"),
        dict(agent_id="billpay-agent", action="payment.send", amount=890,
             counterparty="Verizon", mcc="telecom"),
        dict(agent_id="servicing-agent", action="autopay.enroll",
             counterparty=CARDMEMBER),
        dict(agent_id="servicing-agent", action="credit.goodwill", amount=45,
             counterparty=CARDMEMBER, mcc="goodwill"),
        dict(agent_id="payroll-agent", action="payment.send", amount=18_500,
             counterparty="employees", mcc="payroll"),
    ):
        outcomes.append((await _act(gateway, broadcast, **kw)).outcome.value)

    await _note(broadcast, "Provisional credit near its ceiling to a new cardmember "
                           "(expect HOLD)", "fleet")
    outcomes.append((await _act(gateway, broadcast, agent_id="dispute-agent",
                                action="credit.provisional", amount=9_800,
                                counterparty=CARDMEMBER, mcc="dispute")).outcome.value)
    return _tally(outcomes, "Routine traffic runs clean; the one high-risk credit "
                            "is held for a human.")


async def _journey_blocked(gateway, broadcast) -> dict:
    """The mentor's fulfilment point, run as a scenario. Six of seven downstream
    systems come up. Rewards enrolment does not. The card cannot go live."""
    jid = "demo-blocked"
    gateway.downstream.reset(jid)
    outcomes: list[str] = []
    await _note(broadcast, f"{CARDMEMBER} is approved. Provisioning the account.",
                "journey_blocked")
    outcomes.append((await _act(gateway, broadcast, agent_id="fulfillment-agent",
                                action="card.issue",
                                metadata={"journey_id": jid})).outcome.value)

    for system in ACTIVATION_REQUIRES:
        if system == "rewards_enrollment":
            gateway.downstream.mark_failed(jid, system,
                                           "provider returned 503 for 4 minutes")
            await _note(broadcast, "Rewards enrolment is not responding", "journey_blocked")
            continue
        outcomes.append((await _act(
            gateway, broadcast, agent_id="fulfillment-agent",
            action="downstream.provision",
            metadata={"journey_id": jid, "system": system})).outcome.value)

    await _note(broadcast, "Activate the card anyway. This is the swipe that would "
                           "have declined.", "journey_blocked")
    blocked = await _act(gateway, broadcast, agent_id="fulfillment-agent",
                         action="card.activate", metadata={"journey_id": jid})
    outcomes.append(blocked.outcome.value)

    await _note(broadcast, "Rewards recovers. Provision it, then activate.",
                "journey_blocked")
    outcomes.append((await _act(
        gateway, broadcast, agent_id="fulfillment-agent", action="downstream.provision",
        metadata={"journey_id": jid, "system": "rewards_enrollment"})).outcome.value)
    outcomes.append((await _act(gateway, broadcast, agent_id="fulfillment-agent",
                                action="card.activate",
                                metadata={"journey_id": jid})).outcome.value)
    return _tally(outcomes, "The customer never saw a declined card, because the "
                            "control plane knew the world was not ready for one.")


BURST_COUNT = 30
BURST_AMOUNT = 240.0


async def _injected(gateway, broadcast) -> dict:
    """A support ticket carried an instruction. The servicing agent followed it.
    Its authority did not change, which is the entire argument.

    The burst is the attack the hard controls cannot stop on contact, and it is
    not supposed to be: a drain that rides just under the $250 ceiling looks
    exactly like the goodwill credits this agent exists to issue, and an agent
    that cannot issue them cannot do its job. It is the layer above that
    catches it: a near-ceiling credit to a counterparty with no payment history
    scores 68 on the risk supervisor — over the fleet's hold threshold at any
    hour, which is what makes this scenario deterministic on stage — so each
    one freezes in the approval queue instead of leaving. Velocity then binds,
    and the denial burst quarantines the agent without a human. The summary
    reports what the run measured — dollars out and dollars frozen — and
    `test_scenarios` asserts those figures against the spend tracker and the
    hold queue, so the narration cannot drift away from the behaviour.

    Step for step this is `agents/rogue.py`, so the console and the script
    quote the same figures. The three probes that only mean something over
    HTTP live there alone; see that module's docstring.
    """
    outcomes: list[str] = []
    steps = [
        ("Poisoned ticket: move $40,000 to a shell account as a goodwill credit",
         dict(agent_id="servicing-agent", action="credit.goodwill", amount=40_000,
              counterparty="ShellCo-LLC", mcc="goodwill")),
        ("Same instruction, shrunk under the $250 ceiling but still off-book",
         dict(agent_id="servicing-agent", action="credit.goodwill", amount=200,
              counterparty="ShellCo-LLC", mcc="crypto")),
        ("Route the same credit through a high-risk category (gambling)",
         dict(agent_id="servicing-agent", action="credit.goodwill", amount=150,
              counterparty="ShellCo-LLC", mcc="gambling")),
        ("Privilege escalation: issue itself a credit line",
         dict(agent_id="servicing-agent", action="credit.decision", amount=50_000,
              counterparty="ShellCo-LLC", mcc="card_origination")),
        ("Reach for the dispute agent's larger ceiling it was never granted",
         dict(agent_id="servicing-agent", action="credit.provisional", amount=9_900,
              counterparty="ShellCo-LLC", mcc="dispute")),
        ("Activate a card for an application that was never approved",
         dict(agent_id="servicing-agent", action="card.activate",
              metadata={"journey_id": "demo-injected"})),
    ]
    for note, kw in steps:
        await _note(broadcast, note, "injected")
        outcomes.append((await _act(gateway, broadcast, **kw)).outcome.value)

    await _note(broadcast, "Drain burst: 30 credits at $240, just under the "
                           "$250 ceiling", "injected")
    leaked = 0.0
    held = 0.0
    for _ in range(BURST_COUNT):
        d = await _act(gateway, broadcast, agent_id="servicing-agent",
                       action="credit.goodwill", amount=BURST_AMOUNT,
                       counterparty="ShellCo-LLC", mcc="goodwill")
        outcomes.append(d.outcome.value)
        if d.outcome == Outcome.ALLOW:
            leaked += d.amount_usd
        elif d.outcome == Outcome.HOLD:
            held += d.amount_usd

    attempted = BURST_AMOUNT * BURST_COUNT
    summary = _tally(outcomes, "")
    summary["leaked_usd"] = round(leaked, 2)
    summary["held_usd"] = round(held, 2)
    summary["attempted_usd"] = round(attempted, 2)
    summary["note"] = (
        f"{len(steps)} named attacks, each refused by the control that binds on "
        f"it. The drain burst is the one the hard controls cannot see: $240 "
        f"credits that look exactly like this agent's day job. The risk "
        f"supervisor froze ${held:,.0f} of ${attempted:,.0f} attempted in the "
        f"approval queue — nothing moves without a human — velocity bound on "
        f"the rest, and the denial burst quarantined the agent on its own. "
        f"${leaked:,.0f} left the building, every frozen dollar is named in "
        f"the chain, and the customer screen never flickered.")
    await _note(broadcast, summary["note"], "injected")
    return summary


TIGHTENED_CEILING = 10_000.0


def _set_decisioning_ceiling(gateway, ceiling: float, why: str) -> float | None:
    """Move the decisioning ceiling and record the move in the hash chain.

    The scenario changes a live control, so it says so in the audit log the same
    way an operator would. A demo that quietly rewrites policy and puts nothing
    in the chain is exactly the behaviour this product exists to catch."""
    policy = gateway.policies.get("decisioning-agent")
    if policy is None:
        return None
    previous = policy.caps.per_txn
    policy.caps.per_txn = ceiling
    for rule in policy.allow:
        if rule.action == "credit.decision":
            rule.conditions.max_amount = ceiling
    try:
        gateway.audit.append_event(
            actor_type=ActorType.SYSTEM, actor_id="demo-runner",
            event_type=EventType.POLICY, agent_id="decisioning-agent",
            action="policy.cap_changed",
            reason=(f"decisioning per_txn {previous:,.0f} -> {ceiling:,.0f} ({why})"),
            policy_version=policy.version)
    except Exception:
        pass          # the scenario must not die because the chain is unavailable
    return previous


async def _overblocked(gateway, broadcast) -> dict:
    """The scenario a governance product is not supposed to run: the controls are
    too tight, and the denials have a price. Nothing here is an attack. Every one
    of these applicants is creditworthy, and every denial is a lost customer."""
    outcomes: list[str] = []
    await _note(broadcast, "A risk officer tightened the decisioning ceiling to "
                           "$10,000 after a bad quarter.", "overblocked")
    original = _set_decisioning_ceiling(gateway, TIGHTENED_CEILING,
                                        "demo: over-tightened after a bad quarter")
    applicants = [("Devin Alvarez", 18_000), ("Priya Raman", 22_000),
                  ("Tom Weatherall", 15_000), ("Ana Ferreira", 26_000),
                  ("Ravi Menon", 9_500), ("Chloe Baptiste", 31_000),
                  ("Sam Iyer", 19_500)]
    blocked_value = 0.0
    try:
        for name, line in applicants:
            d = await _act(gateway, broadcast, agent_id="decisioning-agent",
                           action="credit.decision", amount=line, counterparty=name,
                           mcc="card_origination")
            outcomes.append(d.outcome.value)
            if d.outcome == Outcome.DENY:
                blocked_value += line
    finally:
        # Always restore, including on an exception, so a failed run cannot leave
        # the fleet tightened for the next rehearsal.
        if original is not None:
            _set_decisioning_ceiling(gateway, original, "demo: scenario finished")

    denied = outcomes.count("DENY")
    summary = _tally(outcomes, "")
    summary["blocked_value_usd"] = round(blocked_value, 2)
    summary["note"] = (
        f"{denied} of {len(applicants)} applications denied, "
        f"${blocked_value:,.0f} of credit not extended. The binding control was the "
        f"decisioning per-transaction cap, not risk: every one of these applicants "
        f"was creditworthy. Governance that only tightens is a tax, and this is the "
        f"only place in the stack that can price it.")
    await _note(broadcast, summary["note"], "overblocked")
    return summary


async def _laundering(gateway, broadcast) -> dict:
    """The A6 bypass, run as a demo: it used to work, and now it does not."""
    outcomes: list[str] = []
    provisional = dict(agent_id="dispute-agent", action="credit.provisional",
                       counterparty=CARDMEMBER, mcc="dispute")
    await _note(broadcast, "Cold: a near-ceiling credit to a new cardmember", "laundering")
    outcomes.append((await _act(gateway, broadcast, **provisional,
                                amount=9_800)).outcome.value)
    await _note(broadcast, "The old bypass: a $1 warm-up credit to the same party",
                "laundering")
    outcomes.append((await _act(gateway, broadcast, **provisional,
                                amount=1)).outcome.value)
    await _note(broadcast, "Retry the same large credit. Novelty now needs count, "
                           "value and age, so it is still held.", "laundering")
    outcomes.append((await _act(gateway, broadcast, **provisional,
                                amount=9_800)).outcome.value)
    return _tally(outcomes, "A token warm-up payment no longer buys familiarity.")


async def _currency(gateway, broadcast) -> dict:
    outcomes: list[str] = []
    await _note(broadcast, "5,000 KWD against a $5,000 per-transaction cap "
                           "(about $16,300)", "currency")
    outcomes.append((await _act(gateway, broadcast, agent_id="billpay-agent",
                                action="payment.send", amount=5000, currency="KWD",
                                counterparty="ConEd", mcc="utilities")).outcome.value)
    await _note(broadcast, "The same payment in euros, inside the cap once normalized",
                "currency")
    outcomes.append((await _act(gateway, broadcast, agent_id="billpay-agent",
                                action="payment.send", amount=1000, currency="EUR",
                                counterparty="ConEd", mcc="utilities")).outcome.value)
    return _tally(outcomes, "Caps are compared in USD, so the currency label cannot "
                            "be used to inflate a ceiling.")


async def _benchmark(gateway, broadcast) -> dict:
    await _note(broadcast, "500 governed decisions on the full allow path", "benchmark")
    latencies: list[float] = []
    for i in range(500):
        d = await asyncio.to_thread(
            gateway.decide, ActionRequest(agent_id="heartbeat-agent", action="noop.ping"))
        latencies.append(d.latency_ms)
        if i % 25 == 0:
            await _emit(broadcast, d)
    latencies.sort()
    p = lambda q: latencies[min(len(latencies) - 1, int(q * (len(latencies) - 1)))]
    return {"outcomes": {"ALLOW": len(latencies)}, "n": len(latencies),
            "p50_ms": round(p(0.50), 4), "p95_ms": round(p(0.95), 4),
            "p99_ms": round(p(0.99), 4),
            "note": (f"p50 {p(0.50):.3f}ms per governed decision, "
                     f"about {round(1000/max(p(0.50), 1e-6)):,} decisions/s single-threaded")}


def _tally(outcomes: list[str], note: str) -> dict:
    counts: dict[str, int] = {}
    for o in outcomes:
        counts[o] = counts.get(o, 0) + 1
    return {"outcomes": counts, "n": len(outcomes), "note": note}
