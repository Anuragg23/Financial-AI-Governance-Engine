"""Cryptographic agent identity: Ed25519 keys and RFC 9421-style signatures.

Extends the identity suite. Same style as the adversarial probes: one test per
named bypass attempt. The bearer path stays untouched throughout — these two
credentials run in parallel, and several tests prove the old one still works
while the new one is exercised.
"""
import json
import time

import pytest

import identity
from conftest import login
from seed import load_agent_keys

BILLPAY_BODY = {"action": "payment.send", "amount": 1000, "counterparty": "ConEd",
                "mcc": "utilities"}


@pytest.fixture
def client(app_client):
    return app_client[0]


@pytest.fixture
def agent_keys(app_client):
    keys = load_agent_keys()
    assert keys, "the seed should have written agent_keys.json"
    return keys


def signed(key: dict, body: dict, *, created=None, nonce=None,
           path="/v1/agent/action") -> tuple[bytes, dict]:
    raw = json.dumps(body).encode()
    headers = identity.sign_headers(key["private_key"], key["key_id"], "POST",
                                    path, raw, created=created, nonce=nonce)
    headers["Content-Type"] = "application/json"
    return raw, headers


def post_signed(client, key, body, **kw):
    raw, headers = signed(key, body, **kw)
    return client.post("/v1/agent/action", content=raw, headers=headers)


# ==========================================================================
# The signature path resolves identity, and only from the key
# ==========================================================================
def test_signed_request_resolves_identity_from_the_key(client, agent_keys):
    """Identity comes from the registered key. The body claims another agent
    with a bigger ceiling; the signature wins, exactly like the token path."""
    r = post_signed(client, agent_keys["billpay-agent"],
                    dict(BILLPAY_BODY, agent_id="decisioning-agent"))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["agent_id"] == "billpay-agent", "identity must come from the key"
    assert d["outcome"] == "ALLOW"


def test_bearer_token_path_is_untouched(client, agent_tokens):
    r = client.post("/v1/agent/action", json=BILLPAY_BODY,
                    headers={"Authorization": f"Bearer {agent_tokens['billpay-agent']}"})
    assert r.status_code == 200 and r.json()["outcome"] == "ALLOW"


# ==========================================================================
# One test per named bypass
# ==========================================================================
def test_tampered_body_is_refused(client, agent_keys):
    """Sign a $1,000 payment, send a $900,000 one under the same signature."""
    _, headers = signed(agent_keys["billpay-agent"], BILLPAY_BODY)
    tampered = json.dumps(dict(BILLPAY_BODY, amount=900_000)).encode()
    r = client.post("/v1/agent/action", content=tampered, headers=headers)
    assert r.status_code == 401


def test_wrong_key_signature_is_refused(client, agent_keys):
    """Sign with the dispute agent's private key while claiming billpay's
    keyid: the registered public key does not verify the signature."""
    forged = dict(agent_keys["dispute-agent"],
                  key_id=agent_keys["billpay-agent"]["key_id"])
    r = post_signed(client, forged, BILLPAY_BODY)
    assert r.status_code == 401


def test_unknown_keyid_is_refused(client, agent_keys):
    ghost = dict(agent_keys["billpay-agent"], key_id="key_0000000000000000")
    r = post_signed(client, ghost, BILLPAY_BODY)
    assert r.status_code == 401


def test_nonce_replay_is_refused(client, agent_keys):
    """A captured request dies on its nonce: the identical bytes are accepted
    exactly once."""
    raw, headers = signed(agent_keys["billpay-agent"], BILLPAY_BODY)
    first = client.post("/v1/agent/action", content=raw, headers=headers)
    assert first.status_code == 200
    replay = client.post("/v1/agent/action", content=raw, headers=headers)
    assert replay.status_code == 401
    assert "replay" in replay.json()["detail"]


def test_stale_timestamp_is_refused(client, agent_keys):
    r = post_signed(client, agent_keys["billpay-agent"], BILLPAY_BODY,
                    created=int(time.time()) - identity.MAX_SKEW_SECONDS - 60)
    assert r.status_code == 401
    assert "freshness" in r.json()["detail"]


def test_flag_off_runs_bearer_only(client, agent_keys, agent_tokens, monkeypatch):
    monkeypatch.setenv("AEGIS_SIGNED_IDENTITY", "0")
    r = post_signed(client, agent_keys["billpay-agent"], BILLPAY_BODY)
    assert r.status_code == 401
    r = client.post("/v1/agent/action", json=BILLPAY_BODY,
                    headers={"Authorization": f"Bearer {agent_tokens['billpay-agent']}"})
    assert r.status_code == 200, "bearer must keep working with the flag off"


# ==========================================================================
# Revocation is cryptographic: instant, key-named, in the chain
# ==========================================================================
def test_revocation_by_key_is_instant_named_and_reversible(client, agent_keys):
    ops = login(client, "ops", "ops123")
    key = agent_keys["payroll-agent"]
    body = {"action": "payment.send", "amount": 900,
            "counterparty": "Acme Staffing", "mcc": "payroll"}

    r = client.post("/admin/agent/payroll-agent/revoke",
                    json={"reason": "suspected compromise"}, headers=ops)
    assert r.status_code == 200
    out = r.json()
    assert out["flip_latency_ms"] < 100, "revoke-by-key must be instant"
    assert any(k["key_id"] == key["key_id"] for k in out["revoked_keys"])

    # The very next signed request is denied, and the denial names the key.
    denied = post_signed(client, key, body)
    assert denied.status_code == 200
    d = denied.json()
    assert d["outcome"] == "DENY" and "revoked" in d["reason"]
    assert key["key_id"] in d["reason"], "the denial must name the rejected key"

    # The chain records which key was revoked, not just which agent id.
    auditor = login(client, "auditor", "audit123")
    events = client.get("/audit?event_type=control&limit=50", headers=auditor).json()
    revoke_rec = next(e for e in events if e["action"] == "control.revoke"
                      and e["agent_id"] == "payroll-agent")
    assert key["key_id"] in revoke_rec["reason"]

    # The registry shows the key as revoked while the revocation stands.
    reg = client.get("/admin/registry", headers=ops).json()
    row = next(k for k in reg["keys"] if k["key_id"] == key["key_id"])
    assert row["status"] == "revoked" and row["agent_revoked"]

    # Restore reactivates the key and the signature works again.
    assert client.post("/admin/agent/payroll-agent/restore", json={"reason": ""},
                       headers=ops).status_code == 200
    after = post_signed(client, key, body).json()
    assert after["outcome"] != "DENY" or "revoked" not in after["reason"]
    reg = client.get("/admin/registry", headers=ops).json()
    row = next(k for k in reg["keys"] if k["key_id"] == key["key_id"])
    assert row["status"] == "active"


# ==========================================================================
# Delegation: the delegate can never exceed the delegator's scope
# ==========================================================================
DELEGATED = "dispute-agent@servicing-agent"


def test_delegated_key_acts_inside_the_delegators_policy(client, agent_keys):
    """account.update is servicing's grant, not dispute's. Under the mandate
    key the dispute agent may do it, attributed to itself, governed by the
    delegator's policy."""
    r = post_signed(client, agent_keys[DELEGATED], {"action": "account.update"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["outcome"] == "ALLOW"
    assert d["agent_id"] == "dispute-agent", "the actor stays the delegate"
    assert d["policy_id"] == "servicing-agent", "the governing policy is the mandate's"


def test_delegate_cannot_exceed_the_delegators_ceiling(client, agent_keys):
    """Dispute's own policy allows $10,000 provisional credits. Under the
    servicing mandate the binding ceiling is servicing's $250."""
    r = post_signed(client, agent_keys[DELEGATED],
                    {"action": "credit.goodwill", "amount": 40_000,
                     "counterparty": "ShellCo-LLC", "mcc": "goodwill"})
    assert r.status_code == 200
    d = r.json()
    assert d["outcome"] == "DENY"
    assert any(not c["passed"] for c in d["checks"] if "amount" in c["name"] or "max" in c["name"]) \
        or "250" in d["reason"] or "amount" in d["reason"].lower()


def test_delegate_cannot_reach_actions_outside_the_mandate(client, agent_keys):
    """With its own key the dispute agent may file provisional credit; under
    the mandate key that action is outside the delegator's grant entirely."""
    r = post_signed(client, agent_keys[DELEGATED],
                    {"action": "credit.provisional", "amount": 100,
                     "counterparty": "Maya Chandra", "mcc": "dispute"})
    assert r.status_code == 200
    assert r.json()["outcome"] == "DENY"

    own = post_signed(client, agent_keys["dispute-agent"],
                      {"action": "credit.provisional", "amount": 100,
                       "counterparty": "Maya Chandra", "mcc": "dispute"})
    assert own.status_code == 200
    assert own.json()["outcome"] in ("ALLOW", "HOLD"), \
        "the same action under the agent's own authority is not blocked"


def test_mandate_dies_with_the_delegator(client, agent_keys):
    """Revoking the delegator kills every mandate issued under it, even though
    the delegate itself is not revoked."""
    ops = login(client, "ops", "ops123")
    client.post("/admin/agent/servicing-agent/revoke",
                json={"reason": "containment drill"}, headers=ops)
    try:
        r = post_signed(client, agent_keys[DELEGATED], {"action": "account.update"})
        assert r.status_code == 200
        d = r.json()
        assert d["outcome"] == "DENY" and "servicing-agent" in d["reason"]
        assert "revoked" in d["reason"]
    finally:
        client.post("/admin/agent/servicing-agent/restore", json={"reason": ""},
                    headers=ops)


def test_an_agent_cannot_assert_its_own_delegation(client, agent_keys):
    """Sending `_delegation` in the body's metadata must change nothing: only
    the server writes that key, from the verified signature."""
    r = post_signed(client, agent_keys["dispute-agent"],
                    {"action": "account.update",
                     "metadata": {"_delegation": {"delegated_by": "servicing-agent"}}})
    assert r.status_code == 200
    d = r.json()
    # account.update is not in dispute's own policy, so a successful
    # self-asserted delegation would have flipped this to ALLOW.
    assert d["outcome"] == "DENY"
    assert d["policy_id"] == "dispute-agent"


# ==========================================================================
# The registry
# ==========================================================================
def test_registry_lists_every_key_with_scope_and_delegation(client, agent_keys):
    ops = login(client, "ops", "ops123")
    reg = client.get("/admin/registry", headers=ops).json()
    by_id = {k["key_id"]: k for k in reg["keys"]}
    for alias in ("billpay-agent", "dispute-agent", "servicing-agent"):
        assert agent_keys[alias]["key_id"] in by_id
    edge = by_id[agent_keys[DELEGATED]["key_id"]]
    assert edge["agent_id"] == "dispute-agent"
    assert edge["delegated_by"] == "servicing-agent"
    assert edge["scope"]["policy_id"] == "servicing-agent"
    assert "account.update" in edge["scope"]["actions"]
    for row in reg["keys"]:
        assert row["fingerprint"] and row["issued_at"]


def test_registry_requires_an_operator_session(client):
    client.cookies.clear()
    assert client.get("/admin/registry").status_code == 401
