"""Identity, RBAC and the control-plane API.

These are the probes that needed a running server: agent identity derived from a
token rather than a body field, an admin surface that a compromised agent cannot
reach, a role matrix where each persona is blocked from the thing it must not
do, and operator actions landing in the same hash chain as agent actions.
"""
import time

import pytest

from conftest import login

BILLPAY_BODY = {"action": "payment.send", "amount": 1000, "counterparty": "ConEd",
                "mcc": "utilities"}


@pytest.fixture
def client(app_client):
    return app_client[0]


def agent_headers(tokens, agent_id):
    return {"Authorization": f"Bearer {tokens[agent_id]}"}


# ==========================================================================
# A2 — identity
# ==========================================================================
def test_A2_agent_id_cannot_be_spoofed_from_the_body(client, agent_tokens):
    """$6,000 as billpay was denied; changing one string to another agent with a
    bigger ceiling allowed $60,000. 12x the ceiling, zero credentials."""
    body = dict(BILLPAY_BODY, agent_id="decisioning-agent", action="credit.decision",
                amount=45_000, counterparty="Maya Chandra", mcc="card_origination")
    r = client.post("/v1/agent/action", json=body,
                    headers=agent_headers(agent_tokens, "billpay-agent"))
    assert r.status_code == 200
    d = r.json()
    assert d["agent_id"] == "billpay-agent", "identity must come from the token"
    assert d["outcome"] == "DENY"


def test_A2b_no_token_is_no_action(client):
    r = client.post("/v1/agent/action", json=dict(BILLPAY_BODY, agent_id="billpay-agent"))
    assert r.status_code == 401
    r = client.post("/v1/agent/action", json=dict(BILLPAY_BODY, agent_id="billpay-agent"),
                    headers={"Authorization": "Bearer agt_not-a-real-token"})
    assert r.status_code == 401


def test_A2c_valid_token_allows_its_own_agent(client, agent_tokens):
    r = client.post("/v1/agent/action", json=BILLPAY_BODY,
                    headers=agent_headers(agent_tokens, "billpay-agent"))
    assert r.status_code == 200 and r.json()["outcome"] == "ALLOW"


def test_A1_negative_amount_is_rejected_at_the_boundary(client, agent_tokens):
    r = client.post("/v1/agent/action",
                    json=dict(BILLPAY_BODY, amount=-4_000_000),
                    headers=agent_headers(agent_tokens, "billpay-agent"))
    assert r.status_code == 422


# ==========================================================================
# A7 — the admin API
# ==========================================================================
ADMIN_SURFACE = [
    ("get", "/admin/state", None),
    ("get", "/admin/metrics", None),
    ("put", "/admin/config", {"fleet_daily_cap": 99_000_000}),
    ("post", "/admin/emergency-stop", {"reason": "x"}),
    ("post", "/admin/resume", {"reason": "x"}),
    ("post", "/admin/agent/billpay-agent/revoke", {"reason": "x"}),
    ("get", "/admin/incidents", None),
    ("get", "/audit", None),
    ("get", "/audit/verify", None),
    ("post", "/admin/demo/reset", None),
    ("post", "/admin/audit/tamper", None),
]


@pytest.mark.parametrize("method,path,body", ADMIN_SURFACE)
def test_A7_admin_api_requires_a_session(client, method, path, body):
    """A compromised agent could PUT its own policy, raise the fleet cap, resume
    a halted fleet, or approve its own hold. The data plane owned the control
    plane."""
    client.cookies.clear()          # no operator session in play
    r = getattr(client, method)(path, json=body) if body else getattr(client, method)(path)
    assert r.status_code == 401, f"{method.upper()} {path} was reachable unauthenticated"


def test_A7b_agent_token_is_not_an_operator_session(client, agent_tokens):
    client.cookies.clear()
    r = client.get("/admin/state", headers=agent_headers(agent_tokens, "billpay-agent"))
    assert r.status_code == 401


def test_A7c_policy_write_requires_the_risk_officer_role(client):
    ops = login(client, "ops", "ops123")            # fleet operator
    policy = client.get("/admin/policy/billpay-agent", headers=ops).json()
    policy["caps"]["per_txn"] = 5_000_000
    r = client.put("/admin/policy/billpay-agent", json=policy, headers=ops)
    assert r.status_code == 403 and "policy.write" in r.json()["detail"]


# ==========================================================================
# The persona matrix — each role blocked from the thing it must not do
# ==========================================================================
FORBIDDEN = [
    ("risk", "risk123", "post", "/admin/pending/1/approve", None,
     "a risk officer must not release individual payments"),
    ("approver", "approve123", "put", "/admin/config", {"fleet_daily_cap": 1},
     "an approver must not set caps"),
    ("ops", "ops123", "put", "/admin/config", {"fleet_daily_cap": 1},
     "a fleet operator must not edit policy or config"),
    ("auditor", "audit123", "post", "/admin/emergency-stop", {"reason": "x"},
     "an auditor must not mutate anything"),
    ("auditor", "audit123", "post", "/admin/pending/1/approve", None,
     "an auditor must not approve"),
    ("owner", "owner123", "post", "/admin/emergency-stop", {"reason": "x"},
     "an agent owner must not stop the fleet"),
    ("owner", "owner123", "put", "/admin/config", {"fleet_daily_cap": 1},
     "an agent owner must not set caps"),
]


@pytest.mark.parametrize("user,pw,method,path,body,why", FORBIDDEN)
def test_role_matrix_blocks_the_wrong_persona(client, user, pw, method, path, body, why):
    headers = login(client, user, pw)
    r = getattr(client, method)(path, json=body, headers=headers) if body \
        else getattr(client, method)(path, headers=headers)
    assert r.status_code == 403, why


def test_every_role_can_read_state(client):
    for user, pw in [("ops", "ops123"), ("risk", "risk123"), ("approver", "approve123"),
                     ("owner", "owner123"), ("auditor", "audit123")]:
        assert client.get("/admin/state", headers=login(client, user, pw)).status_code == 200


def test_bad_credentials_are_refused_and_recorded(client):
    r = client.post("/auth/login", json={"username": "ops", "password": "wrong"})
    assert r.status_code == 401
    auditor = login(client, "auditor", "audit123")
    events = client.get("/audit?event_type=auth&limit=50", headers=auditor).json()
    assert any(e["action"] == "auth.login_failed" for e in events)


# ==========================================================================
# B1 — operator actions in the chain
# ==========================================================================
def test_B1_control_plane_actions_are_recorded_with_a_reason(client):
    ops = login(client, "ops", "ops123")
    assert client.post("/admin/emergency-stop", json={"reason": ""},
                       headers=ops).status_code == 422, "a reason is mandatory"
    r = client.post("/admin/emergency-stop",
                    json={"reason": "suspected compromise of billpay-agent"}, headers=ops)
    assert r.status_code == 200
    client.post("/admin/resume", json={"reason": "contained"}, headers=ops)

    auditor = login(client, "auditor", "audit123")
    events = client.get("/audit?event_type=control&limit=50", headers=auditor).json()
    stop = next(e for e in events if e["action"] == "control.emergency_stop")
    assert stop["actor_id"] == "ops" and stop["actor_type"] == "operator"
    assert "suspected compromise" in stop["reason"]
    assert client.get("/audit/verify", headers=auditor).json()["ok"]


def test_config_change_records_the_before_and_after(client):
    risk = login(client, "risk", "risk123")
    cfg = client.get("/admin/state", headers=risk).json()["config"]
    was = cfg["risk_threshold"]
    cfg["risk_threshold"] = was + 5
    assert client.put("/admin/config", json=cfg, headers=risk).status_code == 200
    auditor = login(client, "auditor", "audit123")
    events = client.get("/audit?event_type=policy&limit=50", headers=auditor).json()
    assert any(f"risk_threshold {was} -> {was + 5}" in e["reason"] for e in events)
    cfg["risk_threshold"] = was
    client.put("/admin/config", json=cfg, headers=risk)


# ==========================================================================
# E5 — the decision drill-down, and B5 — the auditor's artifact
# ==========================================================================
def test_E5_decision_detail_exposes_the_per_control_trace(client, agent_tokens):
    r = client.post("/v1/agent/action",
                    json=dict(BILLPAY_BODY, amount=50_000, counterparty="ShellCo-LLC"),
                    headers=agent_headers(agent_tokens, "billpay-agent"))
    seq = r.json()["seq"]
    assert [c["name"] for c in r.json()["checks"]], "checks[] must be on every decision"
    detail = client.get(f"/v1/decision/{seq}", headers=login(client, "ops", "ops123"))
    assert detail.status_code == 200 and detail.json()["seq"] == seq


def test_E5b_an_agent_sees_its_own_trace_and_no_one_elses(client, agent_tokens):
    client.cookies.clear()
    mine = client.post("/v1/agent/action", json=BILLPAY_BODY,
                       headers=agent_headers(agent_tokens, "billpay-agent")).json()
    ok = client.get(f"/v1/decision/{mine['seq']}",
                    headers=agent_headers(agent_tokens, "billpay-agent"))
    assert ok.status_code == 200 and ok.json()["agent_id"] == "billpay-agent"
    other = client.get(f"/v1/decision/{mine['seq']}",
                       headers=agent_headers(agent_tokens, "dispute-agent"))
    assert other.status_code == 404, "an agent must not read another agent's decisions"


def test_B5_audit_export_is_a_verifiable_artifact(client):
    auditor = login(client, "auditor", "audit123")
    j = client.get("/audit/export?format=json", headers=auditor)
    assert j.status_code == 200
    body = j.json()
    assert body["chain_verification"]["ok"] and body["chain_head"]
    assert body["generated_by"]["role"] == "auditor"
    c = client.get("/audit/export?format=csv", headers=auditor)
    assert c.status_code == 200 and "seq,timestamp" in c.text
    assert "attachment" in c.headers["content-disposition"]


def test_export_is_denied_to_roles_without_it(client):
    assert client.get("/audit/export", headers=login(client, "approver", "approve123")
                      ).status_code == 403


# ==========================================================================
# Policy lifecycle: validation, versions, simulation, human SoD
# ==========================================================================
def test_sod_conflicting_policy_is_rejected_on_write(client):
    risk = login(client, "risk", "risk123")
    policy = client.get("/admin/policy/application-agent", headers=risk).json()
    policy["allow"].append({"action": "credit.decision", "conditions": {}})
    r = client.put("/admin/policy/application-agent", json=policy, headers=risk)
    assert r.status_code == 422
    assert any("separation of duties" in e for e in r.json()["detail"]["errors"])


def test_policy_versions_and_rollback(client):
    risk = login(client, "risk", "risk123")
    policy = client.get("/admin/policy/dispute-agent", headers=risk).json()
    original_cap = policy["caps"]["per_txn"]
    policy["caps"]["per_txn"] = 50_000
    policy["allow"][0]["conditions"]["max_amount"] = 50_000
    v = client.put("/admin/policy/dispute-agent", json=policy, headers=risk).json()["policy"]["version"]
    versions = client.get("/admin/policy/dispute-agent/versions", headers=risk).json()
    assert versions["active_version"] == v and len(versions["versions"]) >= 2
    assert client.post(f"/admin/policy/dispute-agent/rollback/1", headers=risk).status_code == 200
    assert client.get("/admin/policy/dispute-agent",
                      headers=risk).json()["caps"]["per_txn"] == original_cap


def test_proposal_cannot_be_activated_by_its_author(client):
    """Human separation of duties: an agent owner proposes, a risk officer
    activates, and the same person can never do both."""
    owner = login(client, "owner", "owner123")
    policy = client.get("/admin/policy/payroll-agent", headers=owner).json()
    policy["caps"]["daily"] = 900_000
    proposed = client.post("/admin/policy/payroll-agent/propose", json=policy,
                           headers=owner)
    assert proposed.status_code == 200
    version = proposed.json()["proposed_version"]
    # The proposal is NOT live.
    assert client.get("/admin/policy/payroll-agent",
                      headers=owner).json()["caps"]["daily"] == 750_000
    # The proposer cannot activate it, even after being handed the permission.
    assert client.post(f"/admin/policy/payroll-agent/activate/{version}",
                       headers=owner).status_code == 403
    risk = login(client, "risk", "risk123")
    assert client.post(f"/admin/policy/payroll-agent/activate/{version}",
                       headers=risk).status_code == 200
    assert client.get("/admin/policy/payroll-agent",
                      headers=risk).json()["caps"]["daily"] == 900_000


def test_policy_simulation_reports_the_delta_before_activation(client, agent_tokens):
    for amount in (1_000, 2_000, 4_000):
        client.post("/v1/agent/action", json=dict(BILLPAY_BODY, amount=amount),
                    headers=agent_headers(agent_tokens, "billpay-agent"))
    risk = login(client, "risk", "risk123")
    policy = client.get("/admin/policy/billpay-agent", headers=risk).json()
    policy["caps"]["per_txn"] = 1_500
    policy["allow"][0]["conditions"]["max_amount"] = 1_500
    r = client.post("/admin/policy/billpay-agent/simulate", json=policy, headers=risk)
    assert r.status_code == 200
    sim = r.json()
    assert sim["records_replayed"] > 0
    assert sim["transitions"].get("ALLOW->DENY", 0) >= 1
    assert sim["newly_blocked_usd"] > 0
    assert "would change outcome" in sim["summary"]
    # Simulating changed nothing.
    assert client.get("/admin/policy/billpay-agent",
                      headers=risk).json()["caps"]["per_txn"] == 5_000


# ==========================================================================
# Incidents, money, demo control, offline grants
# ==========================================================================
def test_incident_panel_lists_open_incidents(client):
    ops = login(client, "ops", "ops123")
    assert client.get("/admin/incidents", headers=ops).status_code == 200


def test_accounts_and_ledger_are_visible(client):
    ops = login(client, "ops", "ops123")
    accounts = client.get("/admin/accounts", headers=ops).json()
    assert any(a["id"] == "operating" for a in accounts)
    assert client.get("/admin/ledger", headers=ops).status_code == 200


def test_demo_reset_clears_runtime_state_but_keeps_identity(client, agent_tokens):
    ops = login(client, "ops", "ops123")
    r = client.post("/admin/demo/reset", headers=ops)
    assert r.status_code == 200
    state = r.json()["state"]
    assert state["spend"]["fleet_daily"] == 0
    # Identity survived the reset: the agent's token still works.
    assert client.post("/v1/agent/action", json=BILLPAY_BODY,
                       headers=agent_headers(agent_tokens, "billpay-agent")
                       ).json()["outcome"] == "ALLOW"


def test_offline_grant_is_signed_bounded_and_reconciled(client, agent_tokens):
    """The answer to 'what happens when Aegis is down'. Fail closed, plus a small
    signed envelope that is reconciled into the chain afterwards."""
    ops = login(client, "ops", "ops123")
    grant = client.post("/admin/agent/billpay-agent/offline-grant",
                        json={"max_total_usd": 2_000, "max_count": 2,
                              "actions": ["payment.send"], "ttl_seconds": 600},
                        headers=ops).json()
    assert grant["signature"]

    headers = agent_headers(agent_tokens, "billpay-agent")
    mine = client.get("/v1/agent/offline-grant", headers=headers).json()
    assert mine["posture"] == "fail-closed" and mine["grants"]

    forged = dict(grant, max_total_usd=10_000_000)
    r = client.post("/v1/agent/reconcile",
                    json={"grant": forged, "actions": [dict(BILLPAY_BODY, amount=500)]},
                    headers=headers)
    assert r.status_code == 400, "an agent must not be able to widen its own envelope"

    r = client.post("/v1/agent/reconcile", json={
        "grant": grant,
        "actions": [dict(BILLPAY_BODY, amount=500), dict(BILLPAY_BODY, amount=9_000)]},
        headers=headers)
    assert r.status_code == 200
    outcomes = [x["outcome"] for x in r.json()["results"]]
    assert outcomes == ["ALLOW", "DENY"], "spend beyond the envelope is a recorded breach"


def test_health_endpoint_answers_for_fail_closed_clients(client):
    r = client.get("/v1/health")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_websocket_requires_a_session(client):
    """The socket used to push full admin state — every policy, cap and balance —
    to anyone who connected."""
    leaked = None
    client.cookies.clear()          # no session cookie, no bearer token
    try:
        with client.websocket_connect("/ws") as ws:
            message = ws.receive()
            if message.get("type") == "websocket.send":
                leaked = message
    except Exception:
        pass                       # closed before the handshake completed: correct
    assert leaked is None, "an unauthenticated socket received fleet state"


def test_websocket_with_a_session_streams_state(client):
    token = client.post("/auth/login",
                        json={"username": "ops", "password": "ops123"}).json()["token"]
    with client.websocket_connect(f"/ws?token={token}") as ws:
        hello = ws.receive_json()
    assert hello["type"] == "hello" and "agents" in hello["data"]


def test_oversized_body_is_refused(client, agent_tokens):
    r = client.post("/v1/agent/action",
                    json=dict(BILLPAY_BODY, metadata={"pad": "x" * 100_000}),
                    headers=agent_headers(agent_tokens, "billpay-agent"))
    assert r.status_code == 413
