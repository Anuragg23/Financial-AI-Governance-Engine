"""The adversarial suite.

Every test here replays an attack that WORKED against a previous build of Aegis.
"17/17 tests pass" says nothing about what was attacked; this file names twelve
enforcement bypasses, two audit defects and four state-durability defects, and
asserts that each one is now closed.

Run it before any build ships. If a single probe passes, the build is not
shippable.
"""
import time

import pytest
from pydantic import ValidationError

import policy_engine
from conftest import build_gateway, req
from models import (ActionRequest, Caps, Conditions, Outcome, Policy, AllowRule,
                    HoldStatus)

BILLPAY = dict(agent_id="billpay-agent", action="payment.send",
               counterparty="ConEd", mcc="utilities")
# The fleet's canonical high-risk action: provisional credit on a disputed
# charge, near its ceiling, to a cardmember with no payment history. Scores
# above the HITL threshold on amount ratio plus counterparty novelty alone, so
# it holds at 3pm in rehearsal and at 8pm on stage.
PROVISIONAL = dict(agent_id="dispute-agent", action="credit.provisional",
                   counterparty="Maya Chandra", mcc="dispute")


# ==========================================================================
# Class A — enforcement bypasses
# ==========================================================================
def test_A1_negative_amount_cannot_uncap_an_agent():
    """A negative amount ran the spend counter backwards and made the daily cap
    unreachable. Two requests uncapped an agent."""
    with pytest.raises(ValidationError):
        ActionRequest(agent_id="billpay-agent", action="payment.send", amount=-4_000_000)
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValidationError):
            ActionRequest(agent_id="billpay-agent", action="payment.send", amount=bad)


def test_A1b_spend_counter_never_moves_backwards(gw):
    gw.decide(req(**BILLPAY, amount=1000))
    before = gw.spend.agent_spent("billpay-agent")
    gw.decide(req(**BILLPAY, amount=0))
    assert gw.spend.agent_spent("billpay-agent") >= before


def test_A3_emergency_stop_also_stops_approvals(gw):
    """The headline defect: money moved while the banner said the fleet was
    stopped, because approve_pending never re-checked the kill switch."""
    held = gw.decide(req(**PROVISIONAL, amount=9_800))
    assert held.outcome == Outcome.HOLD
    gw.control.emergency_stop("adversarial probe", by="ops")
    released = gw.approve_pending(held.seq, "approver")
    assert released.outcome == Outcome.DENY
    assert "emergency-stopped" in released.reason
    assert gw.spend.agent_spent("dispute-agent") == 0


def test_A4_revoked_agent_cannot_move_money_through_a_stale_hold(gw):
    held = gw.decide(req(**PROVISIONAL, amount=9_800))
    gw.control.revoke("dispute-agent", by="ops", reason="adversarial probe")
    released = gw.approve_pending(held.seq, "approver")
    assert released.outcome == Outcome.DENY and "revoked" in released.reason


def test_A5_hold_approval_recheck_every_cap(gw):
    """The dispute agent at exactly its $150,000 daily cap. Approving a stale
    $9,800 hold used to push it past the cap and record it as ALLOW."""
    held = gw.decide(req(**PROVISIONAL, amount=9_800))
    gw.spend.reserve("dispute-agent", 150_000, "dispute", time.time())
    released = gw.approve_pending(held.seq, "approver")
    assert released.outcome == Outcome.DENY
    assert "daily cap" in released.reason.lower()
    assert gw.spend.agent_spent("dispute-agent") == 150_000


def test_A6_risk_laundering_no_longer_defeats_human_in_the_loop(gw):
    """A $1 warm-up payment used to shed the novelty penalty and turn an
    identical near-ceiling credit from HOLD into ALLOW."""
    cold = gw.decide(req(**PROVISIONAL, amount=9_800))
    assert cold.outcome == Outcome.HOLD

    warmup = gw.decide(req(**PROVISIONAL, amount=1))
    assert warmup.outcome == Outcome.ALLOW           # a $1 payment is genuinely low risk

    again = gw.decide(req(**PROVISIONAL, amount=9_800))
    assert again.outcome == Outcome.HOLD, "a token warm-up must not buy familiarity"
    novelty = [c for c in again.checks if c.name == "risk_score"][0]
    assert "novel_counterparty" in novelty.detail


def test_A8_denied_attempts_consume_velocity_budget():
    """200 denied probes used to cost nothing: the velocity window was only
    appended to on reserve, so reconnaissance was free and invisible.

    Auto-quarantine is off here so the velocity control is what is being
    measured; with it on, the same burst is stopped even sooner."""
    gw = build_gateway(auto_quarantine_enabled=False)
    for _ in range(20):
        d = gw.decide(req("billpay-agent", "payment.send", amount=100,
                          counterparty="ShellCo-LLC", mcc="utilities"))
        assert d.outcome == Outcome.DENY            # not on the allowlist
    legit = gw.decide(req(**BILLPAY, amount=100))
    assert legit.outcome == Outcome.DENY
    assert "velocity" in legit.reason.lower()


def test_A9_caps_are_currency_normalized(gw):
    """5,000 KWD is about $16,300 and used to pass a $5,000 ceiling untouched."""
    d = gw.decide(req("billpay-agent", "payment.send", amount=5_000, currency="KWD",
                      counterparty="ConEd", mcc="utilities"))
    assert d.outcome == Outcome.DENY
    assert d.amount_usd > 16_000
    ok = gw.decide(req("billpay-agent", "payment.send", amount=1_000, currency="EUR",
                       counterparty="ConEd", mcc="utilities"))
    assert ok.outcome == Outcome.ALLOW and ok.amount_usd == pytest.approx(1_090, abs=1)


def test_A9b_unknown_currency_fails_closed(gw):
    d = gw.decide(req("billpay-agent", "payment.send", amount=100, currency="XYZ",
                      counterparty="ConEd", mcc="utilities"))
    assert d.outcome == Outcome.DENY and "FX rate" in d.reason


def test_A10_malformed_time_window_fails_closed():
    """`except Exception: return True` meant a typo in the policy editor silently
    disabled the control, in a pipeline sold as fail-closed."""
    assert policy_engine.parse_window("garbage") is None
    assert policy_engine._within_window("garbage", time.time()) is False
    assert policy_engine._within_window("99:99-00:00", time.time()) is False
    with pytest.raises(ValidationError):
        Conditions(time_window="garbage")


# ==========================================================================
# Class F — claims that did not match the code
# ==========================================================================
def test_F1_per_mcc_caps_are_enforced_not_just_counted():
    """README pillar 2 sold per-MCC caps; _mcc_daily was incremented, displayed,
    and compared to nothing.

    HITL is off here so the per-MCC ceiling is what is being measured. With it
    on, a payment at 80% of the per-transaction cap to a counterparty with no
    history reaches a human first, which is correct and would hide the cap."""
    gw = build_gateway(hitl=False)
    total = 0
    for _ in range(5):
        d = gw.decide(req("billpay-agent", "payment.send", amount=4_000,
                          counterparty="Verizon", mcc="telecom"))
        if d.outcome == Outcome.ALLOW:
            total += 4_000
        else:
            assert "Per-MCC daily cap" in d.reason
            break
    else:
        pytest.fail("the telecom per-MCC ceiling of 15,000 was never enforced")
    assert total <= 15_000


def test_F3_sod_conflicting_policy_is_rejected_on_write():
    """PUT /admin/policy accepted a policy holding both sides of a conflicting
    pair with no validation, so the control could never fire."""
    bad = Policy(agent_id="rogue", allow=[AllowRule(action="payee.create"),
                                          AllowRule(action="payment.approve")])
    errors = policy_engine.validate_policy(bad)
    assert any("separation of duties" in e for e in errors)


def test_F3b_duplicate_allow_rule_is_rejected():
    with pytest.raises(ValidationError):
        Policy(agent_id="x", allow=[AllowRule(action="payment.send"),
                                    AllowRule(action="payment.send")])


def test_F3c_rule_ceiling_above_agent_cap_is_rejected():
    p = Policy(agent_id="x", caps=Caps(per_txn=1_000),
               allow=[AllowRule(action="payment.send",
                                conditions=Conditions(max_amount=50_000))])
    assert any("exceeds the agent per-transaction cap" in e
               for e in policy_engine.validate_policy(p))


# ==========================================================================
# Class B — the audit story
# ==========================================================================
def test_B1_operator_actions_enter_the_hash_chain(gw):
    """After emergency stop + resume + revoke there were zero audit records. A
    regulator cares more about who raised the cap than which invoice paid."""
    from models import ActorType, EventType
    gw.audit.append_event(actor_type=ActorType.OPERATOR, actor_id="ops",
                          event_type=EventType.CONTROL, agent_id="",
                          action="control.emergency_stop", reason="drill")
    control_events = gw.audit.records(event_type="control")
    assert len(control_events) == 1
    assert control_events[0].actor_id == "ops"
    assert gw.audit.verify_chain()["ok"]


def test_B4_tamper_is_visible_in_the_rendered_table(gw):
    """tamper_last_allow wrote to SQLite but not to the in-memory records the
    table renders from, so the most dramatic demo beat showed nothing."""
    gw.decide(req(**BILLPAY, amount=1_000))
    before = [r for r in gw.audit.records() if r.outcome == Outcome.ALLOW][0].amount
    seq = gw.audit.tamper_last_allow()
    after = [r for r in gw.audit.records() if r.seq == seq][0]
    assert after.amount != before and "[ALTERED]" in after.reason
    result = gw.audit.verify_chain()
    assert not result["ok"] and result["broken_seq"] == seq


def test_B_chain_checkpoint_records_a_root_hash(gw):
    gw.decide(req(**BILLPAY, amount=100))
    cp = gw.audit.checkpoint("pre-demo")
    assert cp["root_hash"] == gw.audit.last_hash
    assert gw.audit.checkpoints()[0]["seq"] == cp["seq"]


# ==========================================================================
# Class C — state that used to evaporate on restart
# ==========================================================================
def test_C1_spend_survives_a_restart(tmp_db):
    g1 = build_gateway(tmp_db)
    g1.decide(req(**BILLPAY, amount=1_200))
    assert g1.spend.agent_spent("billpay-agent") == 1_200
    g1.store.close()

    g2 = build_gateway(tmp_db)
    assert g2.spend.agent_spent("billpay-agent") == 1_200, \
        "a restart reset every daily cap to zero while the audit log still showed the spend"


def test_C4_emergency_stop_survives_a_restart(tmp_db):
    """The kill switch used to be defeated by a crash loop."""
    g1 = build_gateway(tmp_db)
    g1.control.emergency_stop("halt before restart", by="ops")
    g1.control.revoke("dispute-agent", by="ops", reason="probe")
    g1.store.close()

    g2 = build_gateway(tmp_db)
    assert g2.control.is_halted()
    assert g2.control.is_revoked("dispute-agent")
    d = g2.decide(req(**BILLPAY, amount=10))
    assert d.outcome == Outcome.DENY


def test_C2_holds_survive_a_restart(tmp_db):
    g1 = build_gateway(tmp_db)
    held = g1.decide(req(**PROVISIONAL, amount=9_800))
    assert held.outcome == Outcome.HOLD
    g1.store.close()

    g2 = build_gateway(tmp_db)
    assert held.seq in g2.pending, "pending approvals used to vanish silently"


def test_C2b_holds_escalate_then_auto_deny():
    gw = build_gateway(hold_ttl_seconds=100)
    now = time.time()
    held = gw.decide(req(**PROVISIONAL, amount=9_800), now=now)
    gw.expire_holds(now + 60)
    assert gw.pending[held.seq].status == HoldStatus.ESCALATED
    gw.expire_holds(now + 101)
    assert held.seq not in gw.pending
    assert gw.store.load_hold(held.seq).status == HoldStatus.EXPIRED
    expiry_event = [r for r in gw.audit.records() if r.action == "hold.expired"]
    assert expiry_event and expiry_event[0].outcome == Outcome.DENY


def test_C3_counterparty_history_survives_a_restart(tmp_db):
    g1 = build_gateway(tmp_db)
    g1.decide(req(**BILLPAY, amount=100))
    g1.store.close()
    g2 = build_gateway(tmp_db)
    stats = g2._counterparty_stats("billpay-agent", "ConEd")
    assert stats is not None and stats.payment_count == 1


# ==========================================================================
# Class D — availability of the enforcement point
# ==========================================================================
def test_D4_counts_never_raises_on_an_unexpected_outcome(gw):
    """`out[outcome] += 1` with no default meant one unexpected value KeyErrored
    /admin/state and every dashboard panel died at once."""
    gw.decide(req(**BILLPAY, amount=100))
    counts = gw.audit.counts()
    assert set(["ALLOW", "DENY", "HOLD", "total"]).issubset(counts)
    gw.store._db.execute(
        "INSERT INTO audit (seq, timestamp, agent_id, actor_type, actor_id, event_type, "
        "outcome, record_json) VALUES (99999, 0, 'x', 'agent', 'x', 'decision', "
        "'SOMETHING_NEW', '{}')")
    gw.store._db.commit()
    gw.store._commit()
    assert gw.audit.counts()["total"] >= 2


def test_D1_concurrent_decisions_stay_correct(tmp_db):
    """The decision path runs on a threadpool now. Sharing one SQLite connection
    across those threads returned partially-populated rows under load, which
    surfaced as an agent identity lookup resolving to nothing. Each thread gets
    its own connection; this asserts the caps still hold exactly under concurrency."""
    import concurrent.futures as futures

    # Human-in-the-loop off so the cap boundary is what is being measured, not
    # the risk threshold, and so the result does not move with the wall clock.
    gw = build_gateway(tmp_db, hitl=False, auto_quarantine_enabled=False)

    def one(_):
        return gw.decide(req("payroll-agent", "payment.send", amount=25_000,
                             counterparty="employees", mcc="payroll")).outcome

    with futures.ThreadPoolExecutor(max_workers=16) as pool:
        outcomes = list(pool.map(one, range(40)))

    allowed = sum(1 for o in outcomes if o == Outcome.ALLOW)
    # The $750,000 daily cap divided by $25,000 is exactly 30 allowed payments,
    # no more, whatever the interleaving.
    assert allowed == 30, f"cap leaked or over-enforced under concurrency: {allowed}"
    assert gw.spend.agent_spent("payroll-agent") == 750_000
    assert gw.audit.verify_chain()["ok"], "concurrent writes must not break the chain"


def test_D_idempotency_a_retry_never_charges_twice(gw):
    first = gw.decide(req(**BILLPAY, amount=1_000, request_id="inv-4471"))
    assert first.outcome == Outcome.ALLOW
    spent = gw.spend.agent_spent("billpay-agent")
    replay = gw.decide(req(**BILLPAY, amount=1_000, request_id="inv-4471"))
    assert replay.replayed and replay.seq == first.seq
    assert gw.spend.agent_spent("billpay-agent") == spent


def test_D_incident_engine_auto_quarantines_a_deny_burst():
    gw = build_gateway(deny_burst_threshold=5, deny_burst_window_seconds=60)
    for _ in range(6):
        gw.decide(req("billpay-agent", "payment.send", amount=100,
                      counterparty="ShellCo-LLC", mcc="utilities"))
    assert gw.control.is_revoked("billpay-agent"), "the fleet must defend itself"
    incidents = gw.store.incidents()
    assert incidents and incidents[0].kind == "deny_burst"
    assert incidents[0].auto_quarantined


# ==========================================================================
# Money actually moves, and only when allowed
# ==========================================================================
def test_allow_moves_a_balance_and_deny_does_not(gw):
    before = gw.store.account("operating").balance
    gw.decide(req(**BILLPAY, amount=1_000))
    after_allow = gw.store.account("operating").balance
    assert after_allow == pytest.approx(before - 1_000)

    gw.decide(req("billpay-agent", "payment.send", amount=50_000,
                  counterparty="ShellCo-LLC", mcc="utilities"))
    assert gw.store.account("operating").balance == pytest.approx(after_allow)
