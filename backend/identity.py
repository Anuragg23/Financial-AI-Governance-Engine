"""Cryptographic agent identity — Ed25519 keys and signed requests.

This is the upgrade of the roadmap row "Bearer-token agent identity ->
mTLS / SPIFFE": each agent holds an Ed25519 keypair and signs its requests in
the shape of RFC 9421 (HTTP Message Signatures), the mechanism the agentic
payments ecosystem has converged on. The identifier is a registered public key
referenced by `keyid`; the private key is generated once at registration and
never stored, exactly like the bearer tokens it runs alongside.

Profile, fixed on purpose (a PEP should accept one signature shape, not
negotiate): covered components are `"@method" "@path" "content-digest"`,
algorithm is ed25519, and the signature parameters carry `created`, `keyid`
and a `nonce`. Freshness is bounded by MAX_SKEW_SECONDS and replay by the
nonce cache, so a captured request dies twice: once on the clock and once on
the nonce.

Wire format (three headers, per RFC 9421 / RFC 3230):

    Content-Digest:  sha-256=:BASE64(sha256(body)):
    Signature-Input: aegis=("@method" "@path" "content-digest");created=T;\
                     keyid="key_...";alg="ed25519";nonce="..."
    Signature:       aegis=:BASE64(ed25519_sig(signature_base)):

The bearer-token path is untouched: this is a parallel identity path, gated by
AEGIS_SIGNED_IDENTITY, and an agent may hold both credentials at once.
"""
from __future__ import annotations

import base64
import hashlib
import re
import threading
import time
from typing import Optional

from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey, Ed25519PublicKey)
from cryptography.exceptions import InvalidSignature

# A signature older (or newer, for clock skew) than this is stale regardless of
# nonce. This also bounds the replay window a gateway restart could reopen,
# since the nonce cache is in-memory: a replayed capture is refused by the
# clock even when the cache is cold.
MAX_SKEW_SECONDS = 120

SIGNATURE_LABEL = "aegis"
COVERED_COMPONENTS = '("@method" "@path" "content-digest")'


# --------------------------------------------------------------------------
# Keys
# --------------------------------------------------------------------------
def generate_keypair() -> tuple[str, str, str, str]:
    """Mint an Ed25519 keypair. Returns (private_b64, public_b64, key_id,
    fingerprint). The private value is the raw 32-byte seed, base64 — returned
    exactly once by the caller and never stored, same rule as bearer tokens."""
    private = Ed25519PrivateKey.generate()
    private_b64 = base64.b64encode(private.private_bytes_raw()).decode()
    public_b64 = base64.b64encode(private.public_key().public_bytes_raw()).decode()
    fp = fingerprint(public_b64)
    return private_b64, public_b64, f"key_{fp[:16]}", fp


def fingerprint(public_b64: str) -> str:
    """SHA-256 over the raw public key bytes, hex. This is the value the
    registry shows and the audit chain records when a key is revoked."""
    return hashlib.sha256(base64.b64decode(public_b64)).hexdigest()


# --------------------------------------------------------------------------
# Signature base + signing (used by the agent SDK side and by tests)
# --------------------------------------------------------------------------
def content_digest(body: bytes) -> str:
    return f"sha-256=:{base64.b64encode(hashlib.sha256(body).digest()).decode()}:"


def signature_params(created: int, key_id: str, nonce: str) -> str:
    return (f'{COVERED_COMPONENTS};created={created};keyid="{key_id}";'
            f'alg="ed25519";nonce="{nonce}"')


def signature_base(method: str, path: str, digest: str, params: str) -> str:
    return "\n".join([
        f'"@method": {method.upper()}',
        f'"@path": {path}',
        f'"content-digest": {digest}',
        f'"@signature-params": {params}',
    ])


def sign_headers(private_b64: str, key_id: str, method: str, path: str,
                 body: bytes, created: Optional[int] = None,
                 nonce: Optional[str] = None) -> dict[str, str]:
    """Build the three signature headers for one request. This is the whole
    client side of the protocol; agents/_client.py carries a copy of the same
    construction so the worker scripts stay standalone."""
    import secrets
    created = int(created if created is not None else time.time())
    nonce = nonce or secrets.token_hex(16)
    digest = content_digest(body)
    params = signature_params(created, key_id, nonce)
    key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(private_b64))
    sig = key.sign(signature_base(method, path, digest, params).encode())
    return {
        "Content-Digest": digest,
        "Signature-Input": f"{SIGNATURE_LABEL}={params}",
        "Signature": f"{SIGNATURE_LABEL}=:{base64.b64encode(sig).decode()}:",
    }


# --------------------------------------------------------------------------
# Verification (the gateway side)
# --------------------------------------------------------------------------
_INPUT_RE = re.compile(
    r'^' + re.escape(SIGNATURE_LABEL) + r'='
    + re.escape(COVERED_COMPONENTS)
    + r';created=(\d+);keyid="([A-Za-z0-9_\-]+)";alg="ed25519";nonce="([A-Za-z0-9_\-]+)"$')
_SIG_RE = re.compile(r'^' + re.escape(SIGNATURE_LABEL) + r'=:([A-Za-z0-9+/=]+):$')


def parse_signature(headers) -> Optional[dict]:
    """Strict parse of the fixed profile. Anything off-shape is treated as
    'no signature presented', which fails closed at authentication. `headers`
    is any case-insensitive mapping (Starlette's Headers qualifies)."""
    sig_input = headers.get("signature-input") or ""
    sig = headers.get("signature") or ""
    digest = headers.get("content-digest") or ""
    m_in = _INPUT_RE.match(sig_input.strip())
    m_sig = _SIG_RE.match(sig.strip())
    if not m_in or not m_sig or not digest:
        return None
    return {"created": int(m_in.group(1)), "key_id": m_in.group(2),
            "nonce": m_in.group(3), "signature_b64": m_sig.group(1),
            "content_digest": digest.strip()}


def verify_signature(public_b64: str, method: str, path: str, body: bytes,
                     parsed: dict, now: Optional[float] = None) -> tuple[bool, str]:
    """Verify one parsed signature against a registered public key. Order:
    digest (the body is what was signed), freshness (a stale capture dies on
    the clock), then the Ed25519 verification itself."""
    now = now or time.time()
    if content_digest(body) != parsed["content_digest"]:
        return False, "content digest does not match the request body"
    if abs(now - parsed["created"]) > MAX_SKEW_SECONDS:
        return False, (f"signature timestamp outside the {MAX_SKEW_SECONDS}s "
                       "freshness window")
    params = signature_params(parsed["created"], parsed["key_id"], parsed["nonce"])
    base = signature_base(method, path, parsed["content_digest"], params)
    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_b64))
        key.verify(base64.b64decode(parsed["signature_b64"]), base.encode())
    except (InvalidSignature, ValueError):
        return False, "signature verification failed"
    return True, "signature valid"


class ReplayCache:
    """One-time nonces. A (key_id, nonce) pair is accepted exactly once inside
    the freshness window; entries older than the window are pruned since the
    clock check refuses them anyway."""

    def __init__(self) -> None:
        self._seen: dict[tuple[str, str], float] = {}
        self._lock = threading.Lock()

    def accept(self, key_id: str, nonce: str, now: Optional[float] = None) -> bool:
        now = now or time.time()
        with self._lock:
            cutoff = now - MAX_SKEW_SECONDS * 2
            if len(self._seen) > 10_000:
                self._seen = {k: t for k, t in self._seen.items() if t > cutoff}
            if (key_id, nonce) in self._seen:
                return False
            self._seen[(key_id, nonce)] = now
            return True

    def reset(self) -> None:
        with self._lock:
            self._seen.clear()
