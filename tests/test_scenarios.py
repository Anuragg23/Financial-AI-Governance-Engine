"""The console's scenario buttons.

These run on stage. A scenario that quietly stops producing the outcome the
narration promises is a demo that lies, and nothing else in the suite would
catch it, so each one asserts the shape the script depends on.
"""
import asyncio

import pytest

import demo as demo_mod
from conftest import build_gateway
from models import Outcome


async def _silent(_message):
    pass


def run(name, **gw_kw):
    gw = build_gateway(**gw_kw)
    summary = asyncio.run(demo_mod.run_scenario(name, gw, _silent))
    return gw, summary


def test_every_advertised_scenario_runs():
    for name in demo_mod.SCENARIOS:
        gw, summary = run(name)
        assert summary["n"] > 0, f"{name} produced no decisions"
        assert gw.audit.verify_chain()["ok"], f"{name} left a broken audit chain"


def test_every_console_button_points_at_a_real_scenario():
    """The buttons live in index.html and the scenarios live in demo.py, so
    renaming one silently breaks the other. This caught exactly that: the
    console still had a `rogue` button after the scenario was recast."""
    import re
    from pathlib import Path
    html = (Path(__file__).resolve().parent.parent / "frontend" / "index.html").read_text(
        encoding="utf-8")
    wired = set(re.findall(r'data-scenario="([^"]+)"', html))
    assert wired, "the console has no scenario buttons at all"
    unknown = wired - set(demo_mod.SCENARIOS)
    assert not unknown, f"console buttons with no scenario behind them: {sorted(unknown)}"


def test_unknown_scenario_is_rejected():
    gw = build_gateway()
    with pytest.raises(ValueError):
        asyncio.run(demo_mod.run_scenario("not-a-scenario", gw, _silent))


def test_fleet_runs_clean_with_one_action_held():
    _, s = run("fleet")
    assert s["outcomes"].get("DENY", 0) == 0, "normal operations must not deny"
    assert s["outcomes"].get("HOLD", 0) == 1


def test_journey_blocked_denies_activation_then_allows_it():
    """The narration is 'the card could not go live, then it could'. If the deny
    disappears, the whole fulfilment story goes with it."""
    gw, s = run("journey_blocked")
    assert s["outcomes"].get("DENY") == 1
    # audit.records() is newest-first, so reverse it to read the story in order.
    activations = [r for r in reversed(gw.audit.records()) if r.action == "card.activate"]
    assert [r.outcome for r in activations] == [Outcome.DENY, Outcome.ALLOW]
    assert "not ready" in activations[0].reason.lower()
    assert "rewards_enrollment" in activations[0].reason


def test_injected_agent_leaks_nothing_and_the_drain_is_frozen_for_a_human():
    """This scenario has told two stories in its life. First "nothing moved",
    which was false: the burst's small credits passed every control. Then
    "a bounded amount moved", which was true — until the risk supervisor
    landed and started holding near-threshold credits, at which point the
    burst leaked $0 in the evening and $300 in the afternoon, because the
    off-hours risk factor decided which side of the hold threshold it fell
    on. A demo that changes shape with the stage slot's hour is a broken demo.

    The burst now drains at $240, just under the $250 ceiling, which an actual
    attacker would do anyway. Near-ceiling amount plus a counterparty with no
    history scores 68 — over the threshold at any hour — so the outcome is
    deterministic: every burst credit freezes in the approval queue until
    velocity binds, nothing leaves, and the agent still quarantines itself.
    The assertions tie the narrated figures to the spend tracker and the hold
    queue, so the spoken claim cannot drift away from the behaviour again."""
    gw, s = run("injected")
    leaked = gw.spend.agent_spent("servicing-agent")
    frozen = sum(h.request.amount for h in gw.pending.values()
                 if h.agent_id == "servicing-agent")

    assert s["leaked_usd"] == leaked, "the summary narrates a figure it did not measure"
    assert leaked == 0, f"the injected agent moved {leaked}; the supervisor must hold the drain"
    assert s["held_usd"] == frozen, "the summary narrates a held figure it did not measure"
    assert 0 < frozen < s["attempted_usd"] / 5, "the freeze must be real and velocity must still bind"
    assert f"${leaked:,.0f}" in s["note"], "the note must quote the amount that got out"
    assert f"${frozen:,.0f}" in s["note"], "the note must quote the amount frozen"

    assert gw.control.is_revoked("servicing-agent"), "the denial burst did not quarantine"
    assert s["outcomes"].get("DENY", 0) >= 25
    assert s["outcomes"].get("HOLD", 0) == len(
        [t for t in gw.intervention.open_tickets() if t.agent_id == "servicing-agent"]
    ), "every held credit must put a ticket in front of a human"


def test_every_named_injection_probe_is_refused():
    """The six narrated probes are each supposed to be stopped by the control
    that binds on them. One of them was not: a $0 goodwill credit passed every
    control and was ALLOWed while the console said it had been stopped. It was
    also load-bearing, because that ALLOW kept the probe denials one short of the
    deny-burst threshold; replacing it with a probe that actually fails changes
    when the quarantine fires."""
    gw, _ = run("injected")
    probes = [r for r in reversed(gw.audit.records())
              if r.agent_id == "servicing-agent"][:6]
    assert len(probes) == 6
    assert all(r.outcome == Outcome.DENY for r in probes), (
        "a narrated attack was allowed: "
        + "; ".join(f"{r.action} {r.amount:,.0f} -> {r.outcome.value}" for r in probes))


def test_a_reset_lets_the_injected_scenario_tell_its_story_again():
    """Rehearsing twice inside a minute used to break the demo. The reset cleared
    the incident table and the revocations but not the engine's rolling denial
    window, so the second run quarantined the agent on its second attempt and
    every later attack reported 'revoked' rather than the control that actually
    stops it. Defence in depth is the whole point of that scenario."""
    gw, _ = run("injected")
    assert gw.control.is_revoked("servicing-agent")

    gw.control.restore("servicing-agent")
    gw.store.reset_runtime()
    gw.control.reload()
    gw.incidents.reset()

    from models import ActionRequest
    first = gw.decide(ActionRequest(agent_id="servicing-agent", action="credit.goodwill",
                                    amount=40_000, counterparty="ShellCo-LLC",
                                    mcc="goodwill"))
    second = gw.decide(ActionRequest(agent_id="servicing-agent", action="credit.goodwill",
                                     amount=200, counterparty="ShellCo-LLC",
                                     mcc="crypto"))
    assert "exceeds per-action max" in first.reason
    assert "revoked" not in second.reason.lower(), (
        "the second attack reported a stale quarantine instead of its own control")
    assert "mcc" in second.reason.lower()


def test_overblocked_prices_the_denials_and_restores_the_cap():
    """The scenario tightens a live control, so it must put that in the chain and
    it must always put it back."""
    gw, s = run("overblocked")
    assert s["blocked_value_usd"] > 100_000
    assert s["outcomes"].get("DENY", 0) >= 5
    assert gw.policies["decisioning-agent"].caps.per_txn == 50_000
    rule = next(r for r in gw.policies["decisioning-agent"].allow
                if r.action == "credit.decision")
    assert rule.conditions.max_amount == 50_000
    changes = [r for r in gw.audit.records() if r.action == "policy.cap_changed"]
    assert len(changes) == 2, "the cap change and its restore must both be recorded"


def test_overblocked_restores_the_cap_even_when_a_decision_raises(monkeypatch):
    gw = build_gateway()

    async def boom(*_a, **_kw):
        raise RuntimeError("gateway unavailable mid-scenario")

    monkeypatch.setattr(demo_mod, "_act", boom)
    with pytest.raises(RuntimeError):
        asyncio.run(demo_mod.run_scenario("overblocked", gw, _silent))
    assert gw.policies["decisioning-agent"].caps.per_txn == 50_000


def test_benchmark_stays_in_the_right_order_of_magnitude():
    """The headline number is p50 under a millisecond, measured on an idle
    machine. This asserts 2ms rather than 1ms because it runs alongside the rest
    of the suite and the number is contended here; the point is to catch an
    order-of-magnitude regression, not to reproduce the quoted figure. Run the
    `benchmark` scenario from the console for that."""
    _, s = run("benchmark")
    assert s["n"] == 500
    assert s["p50_ms"] < 2.0, f"enforcement overhead regressed to {s['p50_ms']}ms"
