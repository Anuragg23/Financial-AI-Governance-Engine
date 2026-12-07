"""Identity, sessions and role-based access control.

Two populations authenticate here, and they are kept structurally apart:

* **Agents** present a bearer token. The `agent_id` used by every downstream
  control is derived from that token, never read from the request body. Before
  this existed, any caller could put `treasury-agent` in a JSON field and inherit
  a 12x larger ceiling with no credential at all.
* **Operators** log in and receive a session token carrying a role. The entire
  admin surface requires one, so a compromised agent can no longer rewrite its
  own policy, raise the fleet cap, resume a halted fleet or approve its own hold.

Secrets are never stored in the clear. Agent tokens and session tokens are kept
as HMAC-SHA256 digests under a server pepper (`AEGIS_SECRET`); operator
passwords use PBKDF2-HMAC-SHA256 with a per-user salt. The pepper also signs
offline grants, which is why it must not live in `aegis.db`.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Optional

import config
from models import (ActorType, EventType, OfflineGrant, Operator, Outcome, Role)

SESSION_TTL_SECONDS = 8 * 3600


def server_secret() -> str:
    """The signing pepper, resolved through the config layer (env or .env).
    In prod the server refuses to boot on the development fallback."""
    return config.secret()


def using_dev_secret() -> bool:
    return config.using_dev_secret()


# --------------------------------------------------------------------------
# Token + password primitives
# --------------------------------------------------------------------------
def new_token(prefix: str) -> str:
    return f"{prefix}_{secrets.token_urlsafe(32)}"


def token_hash(token: str) -> str:
    return hmac.new(server_secret().encode(), token.encode(), hashlib.sha256).hexdigest()


def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt + server_secret().encode(),
                             120_000)
    return f"pbkdf2$120000${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, rounds, salt_b64, dk_b64 = stored.split("$")
        if scheme != "pbkdf2":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(),
                                 salt + server_secret().encode(), int(rounds))
        return hmac.compare_digest(dk, expected)
    except Exception:
        # Malformed stored hash must never authenticate. Fail closed.
        return False


# --------------------------------------------------------------------------
# RBAC
# --------------------------------------------------------------------------
# Permission names are verbs on the control plane. The matrix is the whole
# policy: a role that lacks a permission cannot reach the endpoint, full stop.
P_VIEW = "admin.view"
P_POLICY_WRITE = "policy.write"
P_POLICY_PROPOSE = "policy.propose"
P_POLICY_SIMULATE = "policy.simulate"
P_CONFIG_WRITE = "config.write"
P_CONTROL_STOP = "control.stop"
P_CONTROL_REVOKE = "control.revoke"
P_APPROVE = "approval.decide"
P_AGENT_REGISTER = "agent.register"
P_AUDIT_EXPORT = "audit.export"
P_AUDIT_VERIFY = "audit.verify"
P_INCIDENT_MANAGE = "incident.manage"
P_DEMO = "demo.run"
P_GRANT_ISSUE = "grant.issue"

ROLE_PERMISSIONS: dict[Role, set[str]] = {
    # Registers agents and proposes permission changes. Cannot activate its own
    # proposal and cannot set caps.
    Role.AGENT_OWNER: {P_VIEW, P_AGENT_REGISTER, P_POLICY_PROPOSE, P_AUDIT_VERIFY},
    # Authors policy and sets caps and thresholds. Explicitly cannot approve an
    # individual payment: that is the human separation of duties.
    Role.RISK_OFFICER: {P_VIEW, P_POLICY_WRITE, P_POLICY_SIMULATE, P_CONFIG_WRITE,
                        P_AUDIT_VERIFY},
    # Runs the fleet. Can stop the world and quarantine an agent, cannot edit
    # policy or release money.
    Role.FLEET_OPERATOR: {P_VIEW, P_CONTROL_STOP, P_CONTROL_REVOKE, P_INCIDENT_MANAGE,
                          P_DEMO, P_AUDIT_VERIFY, P_GRANT_ISSUE},
    # Finance. Releases or refuses held payments, touches nothing else.
    Role.APPROVER: {P_VIEW, P_APPROVE, P_AUDIT_VERIFY},
    # Read, export, verify. No mutation at all, by construction.
    Role.AUDITOR: {P_VIEW, P_AUDIT_EXPORT, P_AUDIT_VERIFY},
    # Break-glass. Every action is still recorded in the chain under its name.
    Role.ADMIN: {P_VIEW, P_POLICY_WRITE, P_POLICY_PROPOSE, P_POLICY_SIMULATE,
                 P_CONFIG_WRITE, P_CONTROL_STOP, P_CONTROL_REVOKE, P_APPROVE,
                 P_AGENT_REGISTER, P_AUDIT_EXPORT, P_AUDIT_VERIFY, P_INCIDENT_MANAGE,
                 P_DEMO, P_GRANT_ISSUE},
}


def role_has(role: Role, permission: str) -> bool:
    return permission in ROLE_PERMISSIONS.get(role, set())


def permissions_for(role: Role) -> list[str]:
    return sorted(ROLE_PERMISSIONS.get(role, set()))


class Principal:
    """Who is making this request. Either an agent or an operator, never both."""

    def __init__(self, *, kind: ActorType, id: str, role: Optional[Role] = None,
                 display_name: str = ""):
        self.kind = kind
        self.id = id
        self.role = role
        self.display_name = display_name or id

    def can(self, permission: str) -> bool:
        return self.role is not None and role_has(self.role, permission)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Principal({self.kind.value}:{self.id}, role={self.role})"


SYSTEM = Principal(kind=ActorType.SYSTEM, id="system", display_name="Aegis")


# --------------------------------------------------------------------------
# Authenticator — the only thing that turns a credential into a Principal
# --------------------------------------------------------------------------
class Authenticator:
    def __init__(self, store):
        self.store = store
        # Agent identity is resolved on every single action, so the digest is
        # cached in memory. Only successful lookups are cached, so an invalid
        # token still costs a database read and cannot be used to probe cheaply.
        # Issuing or revoking a token clears the entry.
        self._agent_cache: dict[str, str] = {}
        # Same treatment for signing keys, keyed by key_id.
        self._key_cache: dict = {}

    # -- agents ------------------------------------------------------------
    def agent_from_token(self, token: str) -> Optional[str]:
        if not token:
            return None
        digest = token_hash(token)
        cached = self._agent_cache.get(digest)
        if cached is not None:
            return cached
        agent = self.store.agent_by_token_hash(digest)
        if agent is None:
            return None
        self._agent_cache[digest] = agent.agent_id
        return agent.agent_id

    def forget_agent_tokens(self) -> None:
        self._agent_cache.clear()

    def issue_agent_token(self, agent_id: str, name: str = "", owner: str = "") -> str:
        from models import AgentIdentity
        token = new_token("agt")
        self.store.save_agent(AgentIdentity(
            agent_id=agent_id, name=name, owner=owner, token_hash=token_hash(token),
            created_at=time.time(), active=True))
        self.forget_agent_tokens()
        return token

    def rotate_agent_token(self, agent_id: str) -> Optional[str]:
        """Mint a fresh token for an existing agent and bump its token_version so
        the old one stops resolving. The plaintext is returned exactly once, here;
        it is never stored and never logged."""
        existing = self.store.agent(agent_id)
        if existing is None:
            return None
        token = new_token("agt")
        existing.token_hash = token_hash(token)
        existing.token_version = (existing.token_version or 1) + 1
        existing.active = True
        self.store.save_agent(existing)
        self.forget_agent_tokens()
        return token

    def set_agent_active(self, agent_id: str, active: bool) -> bool:
        existing = self.store.agent(agent_id)
        if existing is None:
            return False
        existing.active = active
        self.store.save_agent(existing)
        self.forget_agent_tokens()
        return True

    # -- agent signing keys (the cryptographic identity path) --------------
    def issue_agent_key(self, agent_id: str, delegated_by: str = ""):
        """Mint an Ed25519 keypair for an agent and register the public half.
        Returns (private_key_b64, AgentKey). The private value is returned
        exactly once, here; it is never stored and never logged — the same
        rule as bearer tokens."""
        import identity
        from models import AgentKey
        private_b64, public_b64, key_id, fp = identity.generate_keypair()
        key = AgentKey(key_id=key_id, agent_id=agent_id, public_key=public_b64,
                       fingerprint=fp, created_at=time.time(), active=True,
                       delegated_by=delegated_by)
        self.store.save_agent_key(key)
        self._key_cache.pop(key_id, None)
        return private_b64, key

    def key_for_request(self, key_id: str):
        """Resolve a keyid to its registry record. Cached like the token
        digest cache — only successful lookups, cleared on any key change."""
        cached = self._key_cache.get(key_id)
        if cached is not None:
            return cached
        key = self.store.agent_key(key_id)
        if key is not None:
            self._key_cache[key_id] = key
        return key

    def forget_agent_keys(self) -> None:
        self._key_cache.clear()

    # -- operators ---------------------------------------------------------
    def login(self, username: str, password: str) -> Optional[tuple[str, Operator]]:
        op = self.store.operator(username)
        if op is None or not verify_password(password, op.password_hash):
            return None
        token = new_token("ses")
        now = time.time()
        self.store.save_session(token_hash(token), op.username, op.role.value,
                                now, now + SESSION_TTL_SECONDS)
        return token, op

    def operator_from_session(self, token: str) -> Optional[Principal]:
        if not token:
            return None
        row = self.store.session(token_hash(token))
        if row is None:
            return None
        if row["expires_at"] < time.time():
            self.store.delete_session(token_hash(token))
            return None
        op = self.store.operator(row["username"])
        return Principal(kind=ActorType.OPERATOR, id=row["username"],
                         role=Role(row["role"]),
                         display_name=op.display_name if op else row["username"])

    def logout(self, token: str) -> None:
        self.store.delete_session(token_hash(token))


# --------------------------------------------------------------------------
# Offline grants — the answer to "what happens when Aegis is down?"
# --------------------------------------------------------------------------
# Aegis fails CLOSED: if the PEP is unreachable, the agent SDK denies. That is
# the only posture consistent with the product's claim. A hard fail-closed
# rail, though, means a PEP outage is a payments outage, so an operator can
# pre-issue a small, signed, time-boxed envelope an agent may spend inside
# while the PEP is unreachable. The envelope is bounded on amount, count,
# action set and time; the agent cannot mint or widen one; and every action
# taken under it is reconciled into the audit chain when the PEP returns.
def sign_grant(grant: OfflineGrant) -> str:
    payload = json.dumps({
        "grant_id": grant.grant_id, "agent_id": grant.agent_id,
        "max_total_usd": grant.max_total_usd, "max_count": grant.max_count,
        "actions": sorted(grant.actions), "issued_at": grant.issued_at,
        "expires_at": grant.expires_at,
    }, sort_keys=True, separators=(",", ":"))
    return hmac.new(server_secret().encode(), payload.encode(), hashlib.sha256).hexdigest()


def verify_grant(grant: OfflineGrant, now: Optional[float] = None) -> tuple[bool, str]:
    now = now or time.time()
    if not hmac.compare_digest(grant.signature or "", sign_grant(grant)):
        return False, "grant signature invalid"
    if now > grant.expires_at:
        return False, "grant expired"
    if grant.max_total_usd <= 0 or grant.max_count <= 0:
        return False, "grant envelope is empty"
    return True, "grant valid"


def issue_grant(store, agent_id: str, *, max_total_usd: float, max_count: int,
                actions: list[str], ttl_seconds: int = 900) -> OfflineGrant:
    now = time.time()
    grant = OfflineGrant(
        grant_id=f"grt_{secrets.token_urlsafe(12)}", agent_id=agent_id,
        max_total_usd=max_total_usd, max_count=max_count, actions=actions,
        issued_at=now, expires_at=now + ttl_seconds)
    grant.signature = sign_grant(grant)
    store.save_offline_grant(grant.grant_id, agent_id, grant.model_dump_json(),
                             grant.issued_at, grant.expires_at)
    return grant
