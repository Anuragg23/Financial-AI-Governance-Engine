"""Fleet economics, least-privilege review and blast radius.

The claims under test are the ones the console makes on stage, so each one is
pinned rather than smoke-tested: a denial has a price, a held action is billed
once and not twice, an unused grant is detectable, and revoking an agent names
the applicants it strands.
"""
import time

import pytest

from conftest import build_gateway, req
from economics import (BLOCKED_VALUE_ALERT_USD, EconomicsEngine, Profile,
                       binding_control)
from journey import ONBOARDING_STAGES, blast_radius
from models import CheckResult, Outcome


# --------------------------------------------------------------------------
# Tallies
# --------------------------------------------------------------------------
def test_allow_books_value_and_cost_deny_books_blocked_value():
    e = EconomicsEngine({"a": Profile("a", value_per_success_usd=100.0,
                                      cost_per_action_usd=0.5, basis="test")})
    e.record("a", "act", Outcome.ALLOW)
    e.record("a", "act", Outcome.DENY)

    econ = e.agent_economics("a")
    assert econ["value_usd"] == 100.0
    assert econ["blocked_usd"] == 100.0
    # Cost is incurred on both, because a denied call still bills.
    assert econ["cost_usd"] == 1.0
    assert econ["net_usd"] == 99.0


def test_cost_per_success_is_none_not_zero_when_nothing_succeeded():
    """`0.00` would read as free, which is the opposite of what it means."""
    e = EconomicsEngine({"a": Profile("a", 100.0, 0.5, "test")})
    for _ in range(4):
        e.record("a", "act", Outcome.DENY)
    assert e.agent_economics("a")["cost_per_success_usd"] is None

    e.record("a", "act", Outcome.ALLOW)
    assert e.agent_economics("a")["cost_per_success_usd"] == pytest.approx(2.5)


def test_binding_control_is_the_first_failed_check_not_the_last():
    checks = [CheckResult(name="emergency_stop", passed=True, detail=""),
              CheckResult(name="cap_per_txn", passed=False, detail=""),
              CheckResult(name="velocity", passed=False, detail="")]
    assert binding_control(checks) == "cap_per_txn"
    assert binding_control([]) == "unknown"


def test_held_then_approved_is_one_attempt_billed_once():
    """A hold that a human releases is one agent call the gateway evaluated
    twice. Billing it twice would penalise exactly the risky agents whose
    actions reach a person."""
    e = EconomicsEngine({"a": Profile("a", 100.0, 0.5, "test")})
    e.record("a", "act", Outcome.HOLD)
    e.resolve_hold("a", "act", Outcome.ALLOW)

    econ = e.agent_economics("a")
    assert (econ["allow"], econ["hold"], econ["attempts"]) == (1, 0, 1)
    assert econ["cost_usd"] == 0.5
    assert econ["value_usd"] == 100.0


def test_held_then_rejected_books_blocked_value():
    e = EconomicsEngine({"a": Profile("a", 100.0, 0.5, "test")})
    e.record("a", "act", Outcome.HOLD)
    e.resolve_hold("a", "act", Outcome.DENY,
                   checks=[CheckResult(name="operator_approval", passed=False,
                                       detail="rejected")])
    econ = e.agent_economics("a")
    assert econ["deny"] == 1 and econ["hold"] == 0
    assert econ["blocked_usd"] == 100.0
    assert econ["binding_controls"][0] == {"control": "operator_approval", "count": 1}


def test_shares_are_relative_to_the_fleet():
    e = EconomicsEngine({"a": Profile("a", 100.0, 1.0, "t"),
                         "b": Profile("b", 0.0, 3.0, "t")})
    e.record("a", "x", Outcome.ALLOW)
    e.record("b", "y", Outcome.ALLOW)
    assert e.agent_economics("b")["cost_share"] == pytest.approx(0.75)
    assert e.agent_economics("b")["value_share"] == pytest.approx(0.0)
    assert e.fleet_totals()["net_usd"] == pytest.approx(96.0)


# --------------------------------------------------------------------------
# The two flags
# --------------------------------------------------------------------------
def test_blocked_value_flag_names_the_binding_control():
    e = EconomicsEngine({"a": Profile("a", 2_000.0, 0.1, "t")})
    for _ in range(4):
        e.record("a", "credit.decision", Outcome.DENY,
                 checks=[CheckResult(name="cap_per_txn", passed=False, detail="")])
    flags = [f for f in e.flags() if f["kind"] == "blocked_value"]
    assert len(flags) == 1
    assert flags[0]["amount_usd"] == 8_000.0 >= BLOCKED_VALUE_ALERT_USD
    assert flags[0]["binding_control"] == "cap_per_txn"


def test_no_blocked_value_flag_below_the_dollar_threshold():
    """Denial *count* is the wrong trigger: six blocked $12 screenings is noise."""
    e = EconomicsEngine({"a": Profile("a", 12.0, 0.1, "t")})
    for _ in range(50):
        e.record("a", "identity.verify", Outcome.DENY,
                 checks=[CheckResult(name="velocity", passed=False, detail="")])
    assert [f for f in e.flags() if f["kind"] == "blocked_value"] == []


def test_low_value_expensive_flag():
    e = EconomicsEngine({"earner": Profile("earner", 1_000.0, 0.01, "t"),
                         "burner": Profile("burner", 1.0, 0.50, "t")})
    for _ in range(20):
        e.record("earner", "credit.decision", Outcome.ALLOW)
    for _ in range(20):
        e.record("burner", "goodwill.credit", Outcome.DENY,
                 checks=[CheckResult(name="cap_per_txn", passed=False, detail="")])

    flags = [f for f in e.flags() if f["kind"] == "low_value_cost"]
    assert [f["agent_id"] for f in flags] == ["burner"]
    assert "No successful action yet" in flags[0]["detail"]


def test_waste_flag_needs_a_floor_of_attempts():
    """One expensive action is not a pattern."""
    e = EconomicsEngine({"earner": Profile("earner", 1_000.0, 0.01, "t"),
                         "burner": Profile("burner", 1.0, 5.0, "t")})
    e.record("earner", "x", Outcome.ALLOW)
    e.record("burner", "y", Outcome.DENY)
    assert [f for f in e.flags() if f["kind"] == "low_value_cost"] == []


def test_flags_use_the_policy_display_name_when_one_is_given(gw):
    e = EconomicsEngine({"decisioning-agent": Profile("decisioning-agent", 3_000.0,
                                                      0.1, "t")})
    for _ in range(3):
        e.record("decisioning-agent", "credit.decision", Outcome.DENY,
                 checks=[CheckResult(name="cap_per_txn", passed=False, detail="")])
    flag = e.flags(gw.policies)[0]
    assert flag["agent_name"] == gw.policies["decisioning-agent"].name


# --------------------------------------------------------------------------
# Least privilege
# --------------------------------------------------------------------------
def test_unused_grant_is_reported_as_a_finding(gw):
    policy = gw.policies["servicing-agent"]
    e = EconomicsEngine()
    review = e.authority_review(policy)
    assert review["decisions_observed"] == 0
    assert set(review["unused"]) == policy.allowed_actions()
    assert "not been exercised" in review["verdict"]


def test_attempted_but_never_allowed_is_a_distinct_finding(gw):
    policy = gw.policies["servicing-agent"]
    action = sorted(policy.allowed_actions())[0]
    e = EconomicsEngine()
    for _ in range(3):
        e.record(policy.agent_id, action, Outcome.DENY,
                 checks=[CheckResult(name="cap_per_txn", passed=False, detail="")])

    review = e.authority_review(policy)
    assert review["always_blocked"] == [action]
    assert action not in review["unused"]
    assert "never once allowed" in review["verdict"]


def test_exercised_grant_is_clean(gw):
    policy = gw.policies["application-agent"]
    e = EconomicsEngine()
    for action in policy.allowed_actions():
        e.record(policy.agent_id, action, Outcome.ALLOW)
    review = e.authority_review(policy)
    assert review["unused"] == [] and review["always_blocked"] == []
    assert "Nothing to trim" in review["verdict"]


# --------------------------------------------------------------------------
# Blast radius
# --------------------------------------------------------------------------
def test_blast_radius_walks_prerequisites_transitively():
    """Revoking fulfillment must reach `autopay` and `statement`, which belong to
    two other agents two and three hops downstream."""
    r = blast_radius("fulfillment-agent")
    owned = {s["key"] for s in r["owns"]}
    stalls = {s["key"] for s in r["stalls"]}
    assert owned == {"issue", "provision", "activate"}
    assert {"autopay", "statement"} <= stalls
    assert "decision" not in stalls          # upstream of it, not downstream


def test_blast_radius_for_the_last_stage_stalls_nothing():
    r = blast_radius("billpay-agent")
    assert {s["key"] for s in r["owns"]} == {"statement"}
    assert r["stalls"] == []


def test_agent_outside_the_journey_stalls_no_applicant():
    r = blast_radius("heartbeat-agent")
    assert r["owns"] == [] and r["in_flight"] == 0
    assert "no stage of the customer journey" in r["summary"]


def test_blast_radius_counts_only_applicants_still_needing_the_agent():
    from journey import Journey

    finished = Journey("Cleared", 18_000.0, "Platinum Card")
    for s in ONBOARDING_STAGES:
        finished.stages[s.key].status = "allowed"
    finished.status = "active"

    mid = Journey("Mid Flight", 18_000.0, "Platinum Card")
    for key in ("identity", "fraud", "bureau", "decision"):
        mid.stages[key].status = "allowed"
    mid.status = "running"

    r = blast_radius("fulfillment-agent",
                     {finished.id: finished, mid.id: mid})
    assert r["in_flight"] == 1
    assert r["applicants"][0]["applicant"] == "Mid Flight"
    assert "issue" in r["applicants"][0]["blocked_on"]


# --------------------------------------------------------------------------
# Wired into the real gateway
# --------------------------------------------------------------------------
def test_gateway_feeds_the_engine_on_every_outcome():
    e = EconomicsEngine()
    gw = build_gateway(economics=e)
    gw.decide(req("application-agent", "identity.verify"))
    gw.decide(req("application-agent", "payment.send", amount=500.0,
                  counterparty="Anyone"))          # not granted -> DENY

    econ = e.agent_economics("application-agent")
    assert econ["allow"] == 1 and econ["deny"] == 1
    assert econ["binding_controls"][0]["control"] == "grant"
    assert econ["latency_ms"]["n"] == 2


def test_an_idempotent_replay_is_not_billed_twice():
    e = EconomicsEngine()
    gw = build_gateway(economics=e)
    for _ in range(3):
        gw.decide(req("application-agent", "identity.verify", request_id="rid-1"))
    assert e.agent_economics("application-agent")["attempts"] == 1


def test_rebuild_from_the_chain_survives_a_restart(tmp_db):
    gw = build_gateway(db_path=tmp_db, economics=EconomicsEngine())
    gw.decide(req("application-agent", "identity.verify"))
    gw.decide(req("application-agent", "identity.verify"))
    before = gw.economics.agent_economics("application-agent")

    revived = EconomicsEngine()
    gw2 = build_gateway(db_path=tmp_db, economics=revived)
    after = revived.agent_economics("application-agent")

    assert after["allow"] == before["allow"] == 2
    assert after["value_usd"] == before["value_usd"]
    # Named limitation: the per-control trace is not persisted on the record, so
    # a rebuilt histogram has no history to attribute denials to.
    assert after["latency_ms"]["n"] == 0
    assert gw2 is not None


def test_dossier_endpoint_is_view_gated_and_complete(app_client):
    from conftest import login
    client, _ = app_client
    headers = login(client, "ops", "ops123")

    client.cookies.clear()          # no operator session in play
    assert client.get("/admin/agent/fulfillment-agent/dossier").status_code == 401
    assert client.get("/admin/agent/nope/dossier", headers=headers).status_code == 404

    d = client.get("/admin/agent/fulfillment-agent/dossier", headers=headers).json()
    assert set(d) >= {"authority", "economics", "blast_radius", "recent_decisions",
                      "caps", "sod_conflicts", "policy_version"}
    assert d["economics"]["modeled"] is True
    assert d["economics"]["basis"]
    assert {s["key"] for s in d["blast_radius"]["owns"]} == {"issue", "provision",
                                                             "activate"}


def test_admin_state_carries_totals_and_flags(app_client):
    from conftest import login
    client, _ = app_client
    headers = login(client, "ops", "ops123")
    s = client.get("/admin/state", headers=headers).json()
    assert {"value_usd", "cost_usd", "blocked_usd", "net_usd",
            "attempts"} <= set(s["economics"])
    assert isinstance(s["economic_flags"], list)


def test_every_seeded_agent_has_a_declared_economic_profile(gw):
    """A missing profile silently values an agent at zero, which would quietly
    understate the fleet and mis-rank both flags."""
    from economics import PROFILES
    missing = sorted(set(gw.policies) - set(PROFILES))
    assert missing == [], f"no economic profile declared for: {missing}"


def test_profiles_declare_their_basis():
    from economics import PROFILES
    assert all(p.basis.strip() for p in PROFILES.values())


# --------------------------------------------------------------------------
# The fleet leading-indicator report
# --------------------------------------------------------------------------
# Same discipline as the dossier claims above: known chain state in, known
# near-miss / decay / drift / saturation / HITL numbers out, and the empty
# state renders as an honest "nothing found" rather than breaking.
from report import build_fleet_report  # noqa: E402


def report_for(gw, **kw):
    return build_fleet_report(
        records=gw.audit.query(limit=200_000), policies=gw.policies,
        holds=gw.store.all_holds(), journeys={},
        fleet_daily_cap=gw.config.fleet_daily_cap, **kw)


def test_near_miss_surfaces_an_allow_riding_under_its_ceiling(gw):
    """The $9,800 provisional credit against a $10,000 ceiling is the finding
    the demo never narrates: it passed, at 98% of the control."""
    d = gw.decide(req("dispute-agent", "credit.provisional", amount=9_800,
                      counterparty="Maya Chandra", mcc="dispute"))
    assert d.outcome in (Outcome.ALLOW, Outcome.HOLD)
    small = gw.decide(req("billpay-agent", "payment.send", amount=1_000,
                          counterparty="ConEd", mcc="utilities"))

    nm = report_for(gw)["near_misses"]
    hits = [i for i in nm["items"] if i["seq"] == d.seq and i["control"] == "max_amount"]
    assert len(hits) == 1
    assert hits[0]["utilization"] == pytest.approx(0.98)
    assert hits[0]["agent_id"] == "dispute-agent"
    # A payment at 20% of its cap is not a near-miss.
    assert all(i["seq"] != small.seq for i in nm["items"])


def test_near_miss_surfaces_velocity_window_pressure(gw):
    """Nine goodwill credits inside a 10-per-minute window: the ninth rides at
    90% of the velocity control and must be named."""
    base = time.time()
    last = None
    for i in range(9):
        last = gw.decide(req("servicing-agent", "credit.goodwill", amount=10,
                             counterparty="Maya Chandra", mcc="goodwill"),
                         now=base + i * 0.2)
    nm = report_for(gw)["near_misses"]
    hits = [i for i in nm["items"] if i["seq"] == last.seq and i["control"] == "velocity"]
    assert len(hits) == 1
    assert hits[0]["observed"] == 9 and hits[0]["limit"] == 10


def test_report_empty_state_renders_cleanly(gw):
    """A governance report that only shows problems it found is less credible
    than one that shows what it checked. Every section exists when empty."""
    import json as json_mod
    r = report_for(gw)
    assert r["near_misses"]["items"] == []
    assert "No allowed or held action" in r["near_misses"]["note"]
    assert r["behavioural_drift"]["items"] == []
    assert r["hitl_health"]["hold_volume"] == 0
    assert r["hitl_health"]["median_time_to_decision_s"] is None
    assert r["concentration"]["items"]
    assert r["chain"]["first_seq"] is None
    json_mod.dumps(r)          # the payload must be JSON-serializable as-is


def test_permission_decay_lists_only_unexercised_grants(gw):
    gw.decide(req("application-agent", "identity.verify"))
    pd = report_for(gw)["permission_decay"]
    ids = {i["grant_id"] for i in pd["items"]}
    assert "billpay-agent/payment.send@v1" in ids
    assert not any(i.startswith("application-agent/identity.verify") for i in ids)
    granted = sum(len(p.allowed_actions()) for p in gw.policies.values())
    assert pd["grants_total"] == granted
    assert len(pd["items"]) == granted - 1


def test_control_saturation_counts_binding_denials_and_flags_never_bound(gw):
    over = gw.decide(req("servicing-agent", "credit.goodwill", amount=40_000,
                         counterparty="ShellCo-LLC", mcc="goodwill"))
    wrong_mcc = gw.decide(req("servicing-agent", "credit.goodwill", amount=200,
                              counterparty="ShellCo-LLC", mcc="crypto"))
    assert over.outcome == Outcome.DENY and wrong_mcc.outcome == Outcome.DENY

    cs = report_for(gw)["control_saturation"]
    by_control = {i["control"]: i for i in cs["items"]}
    assert by_control["max_amount"]["binding_denials"] == 1
    assert over.seq in by_control["max_amount"]["seqs"]
    assert by_control["mcc_allowlist"]["binding_denials"] == 1
    assert wrong_mcc.seq in by_control["mcc_allowlist"]["seqs"]
    # Velocity is defined in policy and never bound here: flagged, not hidden.
    assert by_control["velocity"]["status"] == "never_bound"
    assert "untested defence" in by_control["velocity"]["reading"]
    assert "never bound a denial" in cs["note"]


def test_behavioural_drift_flags_a_changed_agent_against_its_own_baseline(gw):
    base = time.time()
    for i in range(4):
        gw.decide(req("billpay-agent", "payment.send", amount=100,
                      counterparty="ConEd", mcc="utilities"), now=base + i * 8)
    for i in range(4):
        gw.decide(req("billpay-agent", "payment.send", amount=1_500,
                      counterparty="AWS", mcc="saas"), now=base + 32 + i * 8)

    bd = report_for(gw)["behavioural_drift"]
    row = next(i for i in bd["items"] if i["agent_id"] == "billpay-agent")
    assert row["flagged"]
    assert row["novel_counterparties"] == ["AWS"]
    assert row["mean_amount_baseline_usd"] == pytest.approx(100.0)
    assert row["mean_amount_recent_usd"] == pytest.approx(1_500.0)
    assert row["baseline_seqs"][1] < row["recent_seqs"][0]


def test_drift_needs_history_and_says_so(gw):
    gw.decide(req("billpay-agent", "payment.send", amount=100,
                  counterparty="ConEd", mcc="utilities"))
    bd = report_for(gw)["behavioural_drift"]
    assert bd["items"] == []
    assert any(i["agent_id"] == "billpay-agent" for i in bd["insufficient_history"])


def test_hitl_health_pins_volume_median_expiry_and_override():
    from models import OverrideParams
    gw = build_gateway(threshold=1)          # every clean action holds
    t0 = time.time()

    approved = gw.decide(req("billpay-agent", "payment.send", amount=100,
                             counterparty="ConEd", mcc="utilities"), now=t0)
    overridden = gw.decide(req("billpay-agent", "payment.send", amount=200,
                               counterparty="ConEd", mcc="utilities"), now=t0)
    rejected = gw.decide(req("billpay-agent", "payment.send", amount=300,
                             counterparty="ConEd", mcc="utilities"), now=t0)
    expired = gw.decide(req("billpay-agent", "payment.send", amount=400,
                            counterparty="ConEd", mcc="utilities"), now=t0)
    assert all(d.outcome == Outcome.HOLD
               for d in (approved, overridden, rejected, expired))

    gw.approve_pending(approved.seq, "marco", now=t0 + 10)
    gw.approve_pending(overridden.seq, "marco", now=t0 + 20,
                       override=OverrideParams(amount=150))
    gw.reject_pending(rejected.seq, "marco", now=t0 + 30)
    gw.expire_holds(now=t0 + gw.config.hold_ttl_seconds + 1)

    hh = build_fleet_report(
        records=gw.audit.query(limit=200_000), policies=gw.policies,
        holds=gw.store.all_holds(), journeys={},
        fleet_daily_cap=gw.config.fleet_daily_cap)["hitl_health"]
    assert hh["hold_volume"] == 4 and hh["open"] == 0 and hh["resolved"] == 4
    assert hh["outcomes"] == {"approved": 2, "rejected": 1, "expired": 1,
                              "refused": 0}
    assert hh["expiry_as_deny_rate"] == pytest.approx(0.25)
    assert hh["operator_override_rate"] == pytest.approx(0.5)
    assert hh["median_time_to_decision_s"] is not None


def test_report_endpoint_is_live_gated_and_downloadable(app_client):
    from conftest import login
    client, _ = app_client

    client.cookies.clear()
    assert client.get("/admin/reports/fleet").status_code == 401

    headers = login(client, "ops", "ops123")
    r = client.get("/admin/reports/fleet", headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert {"near_misses", "permission_decay", "behavioural_drift",
            "control_saturation", "hitl_health", "concentration",
            "chain", "caveats"} <= set(body)
    assert body["generated_by"]["operator"] == "ops"

    d = client.get("/admin/reports/fleet?format=download", headers=headers)
    assert d.status_code == 200
    assert "aegis-fleet-report" in d.headers["content-disposition"]


def test_report_is_computed_fresh_per_request(app_client, agent_tokens):
    """Never pre-written, never cached: a decision taken between two requests
    appears in the second."""
    from conftest import login
    client, _ = app_client
    headers = login(client, "ops", "ops123")
    before = client.get("/admin/reports/fleet", headers=headers).json()
    client.post("/v1/agent/action",
                json={"action": "payment.send", "amount": 4_900,
                      "counterparty": "ConEd", "mcc": "utilities"},
                headers={"Authorization": f"Bearer {agent_tokens['billpay-agent']}"})
    after = client.get("/admin/reports/fleet", headers=headers).json()
    assert after["chain"]["decisions"] == before["chain"]["decisions"] + 1
    assert after["generated_at"] > before["generated_at"]
    # $4,900 against the $5,000 per-transaction cap: a fresh 98% near-miss.
    assert any(i["utilization"] >= 0.9 and i["agent_id"] == "billpay-agent"
               for i in after["near_misses"]["items"])
