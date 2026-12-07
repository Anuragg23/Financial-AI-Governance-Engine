"""Tiny shared client for the scripted agents. Each agent action is one HTTP
request to the Aegis gateway — agents cannot touch payment rails directly, only
the governed endpoint.

Identity, in preference order:

1. **Ed25519 signed request** (RFC 9421 profile), when the agent's signing key
   exists in backend/agent_keys.json and the `cryptography` package is
   available. This is the client half of backend/identity.py: same signature
   base, same three headers, its own copy so the worker scripts stay
   standalone the way a bank's agent SDK would be.
2. **Bearer token** from backend/agent_tokens.json, the original path.

Either way the gateway derives the identity from the credential. `agent_id` is
not something a caller can choose: sending someone else's id in the body
changes nothing at all.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import sys
import time
from pathlib import Path

import httpx

try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
except ImportError:                     # bearer tokens still work without it
    Ed25519PrivateKey = None

BASE = os.environ.get("AEGIS_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
TOKENS_FILE = Path(__file__).resolve().parent.parent / "backend" / "agent_tokens.json"
KEYS_FILE = Path(__file__).resolve().parent.parent / "backend" / "agent_keys.json"

_COLOR = {"ALLOW": "\033[92m", "DENY": "\033[91m", "HOLD": "\033[93m"}
_RESET = "\033[0m"


def tokens() -> dict[str, str]:
    if not TOKENS_FILE.exists():
        sys.exit(f"No agent tokens at {TOKENS_FILE}. Start the gateway once (run.bat) "
                 "so the fleet is seeded and tokens are issued.")
    return json.loads(TOKENS_FILE.read_text())


_TOKENS = None
_KEYS = None


def _keys() -> dict:
    global _KEYS
    if _KEYS is None:
        try:
            _KEYS = json.loads(KEYS_FILE.read_text()) if KEYS_FILE.exists() else {}
        except Exception:
            _KEYS = {}
    return _KEYS


def _headers(agent_id: str) -> dict[str, str]:
    global _TOKENS
    if _TOKENS is None:
        _TOKENS = tokens()
    token = _TOKENS.get(agent_id)
    if token is None:
        return {}          # deliberately unauthenticated: used to prove 401
    return {"Authorization": f"Bearer {token}"}


def sign_headers(key: dict, method: str, path: str, body: bytes) -> dict[str, str]:
    """The client half of the RFC 9421 profile in backend/identity.py:
    Ed25519 over ("@method" "@path" "content-digest") with created, keyid and
    a one-time nonce."""
    created = int(time.time())
    nonce = secrets.token_hex(16)
    digest = f"sha-256=:{base64.b64encode(hashlib.sha256(body).digest()).decode()}:"
    params = (f'("@method" "@path" "content-digest");created={created};'
              f'keyid="{key["key_id"]}";alg="ed25519";nonce="{nonce}"')
    base = "\n".join([f'"@method": {method.upper()}', f'"@path": {path}',
                      f'"content-digest": {digest}',
                      f'"@signature-params": {params}'])
    private = Ed25519PrivateKey.from_private_bytes(
        base64.b64decode(key["private_key"]))
    sig = base64.b64encode(private.sign(base.encode())).decode()
    return {"Content-Digest": digest, "Signature-Input": f"aegis={params}",
            "Signature": f"aegis=:{sig}:"}


def act(client: httpx.Client, agent_id: str, action: str, *, amount: float = 0.0,
        counterparty: str | None = None, mcc: str | None = None,
        currency: str = "USD", as_agent: str | None = None,
        request_id: str | None = None, metadata: dict | None = None,
        key_alias: str | None = None) -> dict:
    """`as_agent` is the identity in the request BODY, used to demonstrate that a
    spoofed id is ignored. Authentication uses `agent_id`'s signing key when one
    exists (or the delegated key named by `key_alias`), else its bearer token."""
    body = json.dumps({
        "agent_id": as_agent or agent_id, "action": action, "amount": amount,
        "counterparty": counterparty, "mcc": mcc, "currency": currency,
        "request_id": request_id, "metadata": metadata or {},
    }).encode()
    key = _keys().get(key_alias or agent_id)
    if key and Ed25519PrivateKey is not None:
        headers = sign_headers(key, "POST", "/v1/agent/action", body)
    else:
        headers = _headers(agent_id)
    headers["Content-Type"] = "application/json"
    r = client.post(f"{BASE}/v1/agent/action", headers=headers, content=body)
    if r.status_code in (401, 403, 422, 429):
        return {"outcome": "DENY", "agent_id": agent_id, "action": action,
                "amount": amount, "currency": currency, "counterparty": counterparty,
                "risk_score": 0, "latency_ms": 0.0,
                "reason": f"HTTP {r.status_code}: {r.text[:160]}"}
    r.raise_for_status()
    return r.json()


def show(d: dict) -> None:
    c = _COLOR.get(d["outcome"], "")
    amt = f"{d['amount']:,.0f} {d['currency']}" if d["amount"] else "-"
    cp = d.get("counterparty") or "-"
    print(f"  {c}{d['outcome']:5}{_RESET} | {d['agent_id']:18} | {d['action']:18} "
          f"| {amt:>16} -> {cp:16} | risk {d['risk_score']:3} "
          f"| {d['latency_ms']:.3f}ms | {d['reason']}")
