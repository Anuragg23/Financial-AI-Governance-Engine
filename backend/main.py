"""Aegis — FastAPI app.

One process serves the enforcement gateway, the admin/control API, the audit
API, the live WebSocket feed, and the operator dashboard. No external services.

Every surface here is authenticated. Agents present a bearer token and their
identity is derived from it, never from the request body. Operators log in and
carry a role, and the role matrix decides what they can reach — a risk officer
authors policy but cannot release a payment, an approver releases payments but
cannot touch policy, an auditor can export everything and mutate nothing.

Run from the backend/ folder:
    python -m uvicorn main:app --host 127.0.0.1 --port 8000
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import (Depends, FastAPI, HTTPException, Query, Request, Response,
                     WebSocket, WebSocketDisconnect)
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel

import auth as auth_mod
import config
import demo as demo_mod
import evidence_map as evidence_mod
import identity as identity_mod
import intervention as intervention_mod
import report as report_mod
import pricing
import tasks as task_mod
from audit import AuditLog
from auth import (Authenticator, Principal, permissions_for)
from control import ControlPlane
from downstream import DownstreamRegistry
from economics import EconomicsEngine
from fx import FXTable, RateSource
from gateway import Gateway
from journey import (DEFAULT_DISPUTE, DEFAULT_LINE, JourneyEngine, blast_radius,
                    graph_state)
from incidents import IncidentEngine
from ledger import Ledger
from models import (ActionRequest, ActorType, EventType, GovernanceConfig,
                    InterventionVerdict, OfflineGrant, OperatorResolution,
                    Outcome, Policy, Role)
from policy_engine import validate_policy
from seed import (seed_accounts, seed_agent_keys, seed_agent_tokens, seed_config,
                  seed_operators, seed_policies)
from simulate import simulate_policy
from spend import SpendTracker
from store import Store

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
MAX_BODY_BYTES = 64 * 1024          # nothing legitimate here is larger
ALLOWED_ORIGINS = ["http://127.0.0.1:8000", "http://localhost:8000"]

@asynccontextmanager
async def lifespan(_app: FastAPI):
    config.assert_boot_safe()
    _build_state()
    # The incident engine runs inside the decision, on a worker thread. Give it a
    # way back onto the event loop so an opened incident reaches the console the
    # moment it happens, without polling the incident table per request.
    loop = asyncio.get_running_loop()

    def announce(incident) -> None:
        asyncio.run_coroutine_threadsafe(ws_manager.broadcast(
            {"type": "incidents", "data": [i.model_dump(mode="json")
                                           for i in S.incidents.open_incidents()]}), loop)

    S.incidents.on_incident = announce

    # Same pattern for handoffs: a ticket opens on whatever worker thread ran
    # the decision, and the operator watching the console needs to see it then,
    # not on the next poll. This is the "ping the operator" half of the handoff.
    def announce_ticket(ticket) -> None:
        asyncio.run_coroutine_threadsafe(ws_manager.broadcast(
            {"type": "intervention", "data": ticket.digest()}), loop)

    S.gateway.intervention.on_ticket = announce_ticket
    if auth_mod.using_dev_secret():
        print("[aegis] WARNING: AEGIS_SECRET is unset, using the development pepper. "
              "Set it before any deployment.", flush=True)

    # Live FX is opt-in. When off (the default, and always in tests) nothing
    # below runs and the server makes no network calls: it serves the persisted
    # last-known-good rates loaded in _build_state.
    fx_stop: Optional[asyncio.Event] = None
    fx_task: Optional[asyncio.Task] = None
    if config.fx_live():
        refresher = RateSource()
        fx_stop = asyncio.Event()
        # Best-effort warm start so the first decisions use live rates. A failure
        # here is swallowed inside refresh_once and leaves the cached rates.
        await asyncio.to_thread(refresher.refresh_once, S.fx, S.store)
        fx_task = asyncio.create_task(
            refresher.run(config.fx_refresh_seconds(), S.fx, S.store, fx_stop))

    try:
        yield
    finally:
        if fx_stop is not None:
            fx_stop.set()
        if fx_task is not None:
            fx_task.cancel()
            try:
                await fx_task
            except asyncio.CancelledError:
                pass


app = FastAPI(title="Aegis — Governance Control Plane for Financial Agents",
              lifespan=lifespan)
# Same-origin only, with credentials. The previous allow_origins=["*"] plus no
# auth meant any page the operator visited could drive the kill switch.
app.add_middleware(CORSMiddleware, allow_origins=ALLOWED_ORIGINS,
                   allow_credentials=True, allow_methods=["GET", "POST", "PUT", "DELETE"],
                   allow_headers=["Authorization", "Content-Type"])


# --------------------------------------------------------------------------
# App state (built at startup)
# --------------------------------------------------------------------------
class Metrics:
    """Aegis is a governance product; it should be able to observe itself."""

    def __init__(self) -> None:
        self.latencies: deque[float] = deque(maxlen=5000)
        self.auth_failures = 0
        self.rate_limited = 0
        self.started_at = time.time()

    def record(self, latency_ms: float) -> None:
        self.latencies.append(latency_ms)

    def percentiles(self) -> dict:
        if not self.latencies:
            return {"p50": 0.0, "p95": 0.0, "p99": 0.0, "n": 0}
        s = sorted(self.latencies)
        at = lambda q: s[min(len(s) - 1, int(q * (len(s) - 1)))]
        return {"p50": round(at(0.50), 4), "p95": round(at(0.95), 4),
                "p99": round(at(0.99), 4), "n": len(s)}


class RateLimiter:
    """Per-principal token bucket. One noisy client could previously stall every
    agent in the fleet; now it stalls only itself."""

    def __init__(self, capacity: int = 120, refill_per_second: float = 60.0):
        self.capacity = capacity
        self.refill = refill_per_second
        self._buckets: dict[str, tuple[float, float]] = {}

    def allow(self, key: str, now: Optional[float] = None) -> bool:
        now = now or time.time()
        tokens, last = self._buckets.get(key, (float(self.capacity), now))
        tokens = min(self.capacity, tokens + (now - last) * self.refill)
        if tokens < 1.0:
            self._buckets[key] = (tokens, now)
            return False
        self._buckets[key] = (tokens - 1.0, now)
        return True


class AppState:
    store: Store
    gateway: Gateway
    control: ControlPlane
    spend: SpendTracker
    audit: AuditLog
    config: GovernanceConfig
    policies: dict[str, Policy]
    authn: Authenticator
    fx: FXTable
    ledger: Ledger
    incidents: IncidentEngine
    downstream: DownstreamRegistry
    economics: EconomicsEngine
    journeys: JourneyEngine
    metrics: Metrics
    limiter: RateLimiter
    agent_limiter: RateLimiter
    replay: identity_mod.ReplayCache


S = AppState()


class WSManager:
    def __init__(self) -> None:
        self.active: list[WebSocket] = []
        self._lock = asyncio.Lock()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        async with self._lock:
            self.active.append(ws)

    def disconnect(self, ws: WebSocket) -> None:
        if ws in self.active:
            self.active.remove(ws)

    async def broadcast(self, message: dict) -> None:
        dead = []
        for ws in list(self.active):
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


ws_manager = WSManager()


async def broadcast_live(message: dict) -> None:
    """Fan-out point for events that represent real state changes. A decision
    message is enriched before it goes out with what the decision physically
    wrote: the audit record's chain hash and any ledger postings booked under
    its sequence, with the balances they left behind. The console's
    backend-writes panel renders these verbatim, so the audience is watching
    actual database changes rather than a narration of them."""
    if message.get("type") == "decision":
        data = message.get("data") or {}
        seq = data.get("seq")
        if seq is not None:
            try:
                rec = S.audit.record(seq)
                if rec is not None:
                    data["hash"] = rec.hash
                postings = []
                # The posting for this decision was written moments ago, so it is
                # within the newest handful of entries.
                for entry in S.store.ledger_entries(limit=50):
                    if entry.audit_seq != seq:
                        continue
                    debit = S.store.account(entry.debit_account)
                    credit = S.store.account(entry.credit_account)
                    postings.append({
                        "debit": entry.debit_account,
                        "debit_name": debit.name if debit else entry.debit_account,
                        "debit_balance": debit.balance if debit else None,
                        "credit": entry.credit_account,
                        "credit_name": credit.name if credit else entry.credit_account,
                        "credit_balance": credit.balance if credit else None,
                        "amount_usd": entry.amount_usd,
                    })
                data["postings"] = postings
            except Exception:
                pass       # enrichment is presentation; the event still goes out
    await ws_manager.broadcast(message)


def _build_state() -> None:
    store = Store()
    S.store = store
    S.authn = Authenticator(store)
    S.metrics = Metrics()
    S.limiter = RateLimiter(capacity=240, refill_per_second=120)
    S.agent_limiter = RateLimiter(capacity=600, refill_per_second=300)
    S.replay = identity_mod.ReplayCache()

    if store.is_empty():
        policies = seed_policies()
        for p in policies:
            store.save_policy(p)
        store.save_config(seed_config())
        for acct in seed_accounts():
            store.save_account(acct)
        for op in seed_operators(auth_mod.hash_password):
            store.save_operator(op)
        seed_agent_tokens(S.authn, policies)
        for currency, rate in FXTable().as_dict().items():
            store.save_rate(currency, rate)

    S.policies = store.load_policies()
    # Signing keys are minted here rather than inside the is_empty branch so a
    # database created before the signed-identity build gets its keys on the
    # next boot: the registry must never be empty on an upgraded instance.
    if not store.agent_keys():
        seed_agent_keys(S.authn, list(S.policies.values()))
    S.config = store.load_config() or seed_config()
    # The demo/rehearsal surface is gated by the environment, not by stored
    # config: the console shows only real traffic unless AEGIS_DEMO_MODE is set.
    S.config.demo_mode = config.demo_mode()
    S.fx = FXTable(store.load_rates() or None)
    S.control = ControlPlane(store)
    S.spend = SpendTracker(S.config.fleet_daily_cap, store)
    S.audit = AuditLog(store)
    S.ledger = Ledger(store)
    S.incidents = IncidentEngine(store, S.control, S.audit, S.config)
    # Store-backed so a half-provisioned card survives a restart instead of
    # reverting to "nothing ready".
    S.downstream = DownstreamRegistry(store)
    S.economics = EconomicsEngine()
    S.gateway = Gateway(policies=S.policies, spend=S.spend, control=S.control,
                        audit=S.audit, config=S.config, store=store, fx=S.fx,
                        ledger=S.ledger, incidents=S.incidents,
                        downstream=S.downstream, economics=S.economics)
    # inline_grace gives real agent workers first claim on each task; the inline
    # fallback runs a stage in-process only if no worker takes it in time.
    S.journeys = JourneyEngine(S.gateway, broadcast_live,
                               inline=config.inline_agents(),
                               inline_grace=config.inline_grace_seconds())
    # A crashed worker must not strand a journey: return its unfinished tasks to
    # the pool so the fallback (or another worker) can pick them up.
    store.reclaim_stale_tasks(older_than=time.time() - 120, now=time.time())
    # A restart is not a free rate-limit reset either.
    S.spend.rehydrate_velocity(S.audit.recent_velocity_events(), time.time())
    # ...nor a free reset of the fleet's economics. Replayed from the chain so
    # the value an agent has delivered survives a process restart the same way
    # its spend counters do.
    S.economics.rebuild(S.audit.query(limit=200_000))
    store.purge_expired_sessions(time.time())


# --------------------------------------------------------------------------
# Middleware: body size cap
# --------------------------------------------------------------------------
class BodySizeLimit:
    """Raw ASGI, deliberately. Starlette's BaseHTTPMiddleware wraps every request
    in an anyio task group and a streaming bridge, which cost more per request
    than the entire enforcement pipeline. On the hot path that overhead is the
    product's headline number, so this stays a plain ASGI callable."""

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            for name, value in scope.get("headers", ()):
                if name == b"content-length" and value.isdigit() and int(value) > self.max_bytes:
                    await JSONResponse({"detail": "request body too large"},
                                       status_code=413)(scope, receive, send)
                    return
        await self.app(scope, receive, send)


app.add_middleware(BodySizeLimit, max_bytes=MAX_BODY_BYTES)


# --------------------------------------------------------------------------
# Authentication dependencies
# --------------------------------------------------------------------------
def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else ""


def _agent_auth_failed(detail: str) -> HTTPException:
    S.metrics.auth_failures += 1
    S.incidents.record_auth_failure(time.time())
    return HTTPException(status_code=401, detail=detail)


async def current_agent(request: Request) -> str:
    """The ONLY source of agent identity. `agent_id` in the body is ignored.

    Two parallel credentials resolve here. A bearer token is the original
    path and is untouched. An Ed25519 signature (RFC 9421 profile, see
    identity.py) is the cryptographic path: the keyid names a registered
    public key, the signature covers method, path and body, freshness is
    bounded by the clock and replay by the nonce cache. Which key signed —
    and any delegation it carries — lands on request.state so the decision
    can name it.

    Async on purpose: a sync dependency is dispatched to the threadpool by
    FastAPI, and the lookup is an in-memory cache hit, so the handoff cost more
    than the work."""
    token = _bearer(request)
    if token:
        agent_id = S.authn.agent_from_token(token)
        if not agent_id:
            raise _agent_auth_failed("invalid or missing agent token")
        return agent_id

    parsed = identity_mod.parse_signature(request.headers)
    if parsed is None:
        raise _agent_auth_failed("invalid or missing agent token")
    if not config.signed_identity():
        raise _agent_auth_failed("signed identity is disabled on this gateway")
    key = S.authn.key_for_request(parsed["key_id"])
    if key is None:
        raise _agent_auth_failed(f"unknown signing key '{parsed['key_id']}'")
    body = await request.body()
    ok, why = identity_mod.verify_signature(key.public_key, request.method,
                                            request.url.path, body, parsed)
    if not ok:
        raise _agent_auth_failed(why)
    if not S.replay.accept(parsed["key_id"], parsed["nonce"]):
        raise _agent_auth_failed(f"nonce replay for key '{parsed['key_id']}'")
    # An individually retired key is refused at the door; a key deactivated by
    # an agent revocation authenticates and is then DENIED by the pipeline's
    # revocation gate, so the refusal streams to the console naming the key.
    if not key.active and not S.control.is_revoked(key.agent_id):
        raise _agent_auth_failed(
            f"signing key '{key.key_id}' ({key.fingerprint[:12]}…) is not active")
    agent = S.store.agent(key.agent_id)
    if agent is None or not agent.active:
        raise _agent_auth_failed(f"agent credential for '{key.agent_id}' is deactivated")
    request.state.aegis_credential = {"key_id": key.key_id,
                                      "fingerprint": key.fingerprint}
    if key.delegated_by:
        request.state.aegis_delegation = {"delegated_by": key.delegated_by,
                                          "key_id": key.key_id}
    return key.agent_id


def current_operator(request: Request) -> Principal:
    token = _bearer(request) or request.cookies.get("aegis_session", "")
    principal = S.authn.operator_from_session(token)
    if principal is None:
        S.metrics.auth_failures += 1
        raise HTTPException(status_code=401, detail="operator session required")
    return principal


def requires(permission: str):
    def dep(request: Request) -> Principal:
        principal = current_operator(request)
        if not principal.can(permission):
            raise HTTPException(
                status_code=403,
                detail=(f"role '{principal.role.value}' lacks '{permission}'. "
                        f"This role can: {', '.join(permissions_for(principal.role))}"))
        if not S.limiter.allow(f"op:{principal.id}"):
            S.metrics.rate_limited += 1
            raise HTTPException(status_code=429, detail="rate limit exceeded")
        return principal
    return dep


def _audit_operator(principal: Principal, *, event_type: EventType, agent_id: str,
                    action: str, reason: str, outcome: Outcome = Outcome.ALLOW) -> None:
    """Operator actions belong in the same hash chain as agent actions. A
    regulator cares more about who raised the cap than which invoice paid."""
    try:
        S.audit.append_event(actor_type=ActorType.OPERATOR, actor_id=principal.id,
                             event_type=event_type, agent_id=agent_id, action=action,
                             reason=reason, outcome=outcome)
    except Exception as exc:                     # never lose the action itself
        print(f"[aegis][AUDIT-WRITE-FAILURE] operator event lost: {exc}", flush=True)


# --------------------------------------------------------------------------
# Auth endpoints
# --------------------------------------------------------------------------
class LoginBody(BaseModel):
    username: str
    password: str


@app.post("/auth/login")
async def login(body: LoginBody, request: Request, response: Response):
    client = request.client.host if request.client else "unknown"
    if not S.limiter.allow(f"login:{client}"):
        raise HTTPException(status_code=429, detail="too many login attempts")
    result = S.authn.login(body.username, body.password)
    if result is None:
        S.metrics.auth_failures += 1
        S.incidents.record_auth_failure(time.time())
        S.audit.append_event(actor_type=ActorType.SYSTEM, actor_id=body.username,
                             event_type=EventType.AUTH, agent_id="",
                             action="auth.login_failed", outcome=Outcome.DENY,
                             reason=f"failed login for '{body.username}' from {client}")
        raise HTTPException(status_code=401, detail="invalid credentials")
    token, op = result
    response.set_cookie("aegis_session", token, httponly=True, samesite="strict",
                        max_age=auth_mod.SESSION_TTL_SECONDS, path="/")
    S.audit.append_event(actor_type=ActorType.OPERATOR, actor_id=op.username,
                         event_type=EventType.AUTH, agent_id="", action="auth.login",
                         reason=f"{op.display_name} signed in as {op.role.value}")
    return {"token": token, "username": op.username, "display_name": op.display_name,
            "role": op.role.value, "permissions": permissions_for(op.role)}


@app.post("/auth/logout")
async def logout(request: Request, response: Response):
    token = _bearer(request) or request.cookies.get("aegis_session", "")
    principal = S.authn.operator_from_session(token)
    if principal:
        S.audit.append_event(actor_type=ActorType.OPERATOR, actor_id=principal.id,
                             event_type=EventType.AUTH, agent_id="",
                             action="auth.logout", reason="signed out")
    S.authn.logout(token)
    response.delete_cookie("aegis_session", path="/")
    return {"ok": True}


@app.get("/auth/me")
async def me(principal: Principal = Depends(current_operator)):
    return {"username": principal.id, "display_name": principal.display_name,
            "role": principal.role.value, "permissions": permissions_for(principal.role)}


@app.get("/auth/personas")
async def personas():
    """The role matrix, so the console can show what each persona may do. No
    credentials, no secrets — just the shape of the control."""
    return {r.value: permissions_for(r) for r in Role}


# --------------------------------------------------------------------------
# Enforcement gateway (the PEP)
# --------------------------------------------------------------------------
@app.get("/v1/health")
async def health():
    """Agents poll this to decide fail-closed behavior. If it does not answer,
    the SDK denies locally and falls back to a signed offline grant if it holds
    one."""
    return {"ok": True, "service": "aegis", "halted": S.control.is_halted(),
            "uptime_s": round(time.time() - S.metrics.started_at, 1)}


@app.post("/v1/agent/action")
async def agent_action(req: ActionRequest, request: Request,
                       agent_id: str = Depends(current_agent)):
    if not S.agent_limiter.allow(f"agent:{agent_id}"):
        S.metrics.rate_limited += 1
        raise HTTPException(status_code=429, detail="rate limit exceeded")
    # Identity comes from the credential. Whatever the body claimed is
    # discarded — including any self-asserted credential or delegation keys,
    # which only the server may write, from the verified signature.
    req.agent_id = agent_id
    if isinstance(req.metadata, dict):
        req.metadata.pop("_credential", None)
        req.metadata.pop("_delegation", None)
    credential = getattr(request.state, "aegis_credential", None)
    if credential:
        req.metadata["_credential"] = credential
    delegation = getattr(request.state, "aegis_delegation", None)
    if delegation:
        req.metadata["_delegation"] = delegation
    # decide() is synchronous and includes a SQLite write; running it on the
    # event loop blocked the WebSocket feed and every admin request behind each
    # decision, so the operator lost visibility exactly when volume spiked.
    decision = await run_in_threadpool(S.gateway.decide, req)
    S.metrics.record(decision.latency_ms)
    await broadcast_live({"type": "decision", "data": decision.model_dump(mode="json")})
    # Incidents are pushed by the engine's callback when one actually opens.
    # Querying the incident table on every action put a database round trip on
    # the hot path to answer a question whose answer almost never changes.
    return decision


# --------------------------------------------------------------------------
# The agent task queue: how a worker pulls its work and reports back
# --------------------------------------------------------------------------
# A worker holds its agent's bearer token, claims a task assigned to that agent,
# submits the action through /v1/agent/action (so identity, policy and every
# gate apply exactly as to any other agent call), then reports the outcome here.
# It can only ever claim and complete its own tasks: the claim filters by the
# token-derived agent id, and complete verifies ownership.
@app.post("/v1/agent/tasks/claim")
async def claim_task(agent_id: str = Depends(current_agent)):
    if not S.agent_limiter.allow(f"agent:{agent_id}"):
        S.metrics.rate_limited += 1
        raise HTTPException(status_code=429, detail="rate limit exceeded")
    task = await run_in_threadpool(S.store.claim_next_task, agent_id,
                                   f"worker:{agent_id}", time.time())
    if task is not None:
        # The claim is a real queue write; the console shows it the moment a
        # worker takes the task, before any decision exists.
        await broadcast_live({"type": "task", "data": {
            "task_id": task["id"], "journey_id": task.get("journey_id"),
            "stage": task.get("stage_key"), "agent_id": agent_id,
            "action": task["action"], "status": "claimed",
            "claimed_by": f"worker:{agent_id}"}})
    return {"task": task_mod.public_task(task) if task else None}


class TaskResultBody(BaseModel):
    decision_seq: Optional[int] = None
    outcome: Optional[str] = None      # ALLOW | DENY | HOLD, from the gateway
    reason: str = ""
    reasoning: str = ""                # the agent's own natural-language rationale
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    status: Optional[str] = None       # optional override; else derived from outcome


@app.post("/v1/agent/tasks/{task_id}/complete")
async def complete_task(task_id: int, body: TaskResultBody,
                        agent_id: str = Depends(current_agent)):
    task = S.store.task(task_id)
    if task is None or task["agent_id"] != agent_id:
        raise HTTPException(status_code=404, detail="task not found for this agent")
    status = body.status or task_mod.OUTCOME_TO_STATUS.get(body.outcome or "", "error")
    cost = pricing.cost_usd(body.model, body.input_tokens, body.output_tokens)
    S.store.complete_task(
        task_id, status=status, decision_seq=body.decision_seq, outcome=body.outcome,
        reason=body.reason[:500], agent_reasoning=body.reasoning[:1000],
        model=body.model[:60], input_tokens=max(0, body.input_tokens),
        output_tokens=max(0, body.output_tokens), token_cost_usd=cost, now=time.time())
    await broadcast_live({"type": "task", "data": {
        "task_id": task_id, "journey_id": task.get("journey_id"),
        "stage": task.get("stage_key"), "agent_id": agent_id,
        "action": task.get("action"), "status": status,
        "decision_seq": body.decision_seq, "token_cost_usd": cost,
        "reasoning": body.reasoning[:1000], "model": body.model}})
    return {"ok": True, "status": status}


@app.get("/admin/tasks")
async def list_tasks(journey_id: str = "",
                     principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    """The operator's view of the queue for one journey: which agent ran which
    stage, with what reasoning and what the gateway decided."""
    rows = S.store.tasks_for_journey(journey_id) if journey_id else []
    return {"tasks": [task_mod.public_task(r) | {
        "status": r["status"], "outcome": r["outcome"], "reason": r["reason"],
        "reasoning": r["agent_reasoning"], "model": r["model"],
        "token_cost_usd": r["token_cost_usd"], "claimed_by": r["claimed_by"],
        "decision_seq": r["decision_seq"]} for r in rows]}


@app.get("/v1/decision/{seq}")
async def decision_detail(seq: int, request: Request):
    """The per-control trace. This array was computed on every decision from day
    one and rendered nowhere; it is the most persuasive artifact in the product."""
    try:
        principal = current_operator(request)
        if not principal.can(auth_mod.P_VIEW):
            raise HTTPException(status_code=403, detail="not permitted")
    except HTTPException:
        # An agent may fetch the trace for its own decision, and nothing else.
        agent_id = await current_agent(request)
        rec = S.audit.record(seq)
        if rec is None or rec.agent_id != agent_id:
            raise HTTPException(status_code=404, detail="decision not found")
        return rec.model_dump(mode="json")
    rec = S.audit.record(seq)
    if rec is None:
        raise HTTPException(status_code=404, detail="decision not found")
    out = rec.model_dump(mode="json")
    hold = S.store.load_hold(seq)
    if hold:
        out["hold"] = hold.model_dump(mode="json")
    out["ledger"] = [e.model_dump(mode="json") for e in S.store.ledger_entries(limit=500)
                     if e.audit_seq == seq]
    return out


# --------------------------------------------------------------------------
# The card journey — the customer-facing surface
# --------------------------------------------------------------------------
# These three are the only unauthenticated endpoints that cause agent actions,
# because the actor is a prospect and a prospect has no credentials. What keeps
# that safe is that they cannot choose the agent, the action, the counterparty or
# the policy: they can start their own journey and read their own journey, and
# every action it triggers goes through the same pipeline as everything else. A
# journey id is an unguessable handle, and the response carries only what the
# applicant is entitled to see.
class ApplicantProfile(BaseModel):
    """What the application form collects. Stored on the journey and used by the
    credit decision (the approved line is derived from stated income); never
    surfaced to any other applicant or to unauthenticated readers."""
    email: str = ""
    phone: str = ""
    date_of_birth: str = ""
    address: str = ""
    city: str = ""
    region: str = ""
    postal_code: str = ""
    employment: str = ""
    annual_income: float = 0.0
    housing_payment: float = 0.0


class JourneyStartBody(BaseModel):
    applicant: str = "Maya Chandra"
    product: str = "Platinum Card"
    requested_line: float = DEFAULT_LINE
    profile: Optional[ApplicantProfile] = None


class DisputeBody(BaseModel):
    amount: float = DEFAULT_DISPUTE
    merchant: str = "Northgate Electronics"


def _journey_rate_key(request: Request) -> str:
    return f"journey:{request.client.host if request.client else 'unknown'}"


@app.post("/v1/journey/start")
async def journey_start(body: JourneyStartBody, request: Request):
    if not S.limiter.allow(_journey_rate_key(request)):
        S.metrics.rate_limited += 1
        raise HTTPException(status_code=429, detail="rate limit exceeded")
    applicant = (body.applicant or "").strip()[:60] or "Applicant"
    product = (body.product or "").strip()[:40] or "Platinum Card"
    line = max(0.0, min(body.requested_line, 1_000_000.0))
    profile = None
    if body.profile is not None:
        profile = {k: (v.strip()[:80] if isinstance(v, str) else v)
                   for k, v in body.profile.model_dump().items()}
        profile["annual_income"] = max(0.0, min(float(profile["annual_income"] or 0.0),
                                                10_000_000.0))
        profile["housing_payment"] = max(0.0, min(float(profile["housing_payment"] or 0.0),
                                                  1_000_000.0))
    try:
        journey = S.journeys.create(applicant, line, product, profile=profile)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    asyncio.create_task(S.journeys.run_onboarding(journey))
    return S.journeys.public(journey)


@app.get("/v1/journey/{journey_id}")
async def journey_state(journey_id: str):
    journey = S.journeys.get(journey_id)
    if journey is None:
        raise HTTPException(status_code=404, detail="journey not found")
    return S.journeys.public(journey)


@app.post("/v1/journey/{journey_id}/dispute")
async def journey_dispute(journey_id: str, body: DisputeBody, request: Request):
    if not S.limiter.allow(_journey_rate_key(request)):
        S.metrics.rate_limited += 1
        raise HTTPException(status_code=429, detail="rate limit exceeded")
    journey = S.journeys.get(journey_id)
    if journey is None:
        raise HTTPException(status_code=404, detail="journey not found")
    if not journey.card_active:
        raise HTTPException(status_code=409, detail="the card is not active yet")
    if journey.dispute_open:
        raise HTTPException(status_code=409, detail="a dispute is already open")
    amount = max(0.0, min(body.amount, 100_000.0))
    merchant = (body.merchant or "").strip()[:60] or "an unrecognized merchant"
    asyncio.create_task(S.journeys.run_dispute(journey, amount, merchant))
    return S.journeys.public(journey)


@app.get("/admin/journeys")
async def list_journeys(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    """The operator's view: every journey in flight, so the console can say which
    customer a decision on the feed actually belongs to. Carries the workflow
    history and handoff record the customer view deliberately withholds."""
    return {"journeys": [S.journeys.operator_public(j)
                         for j in S.journeys.journeys.values()]}


# --------------------------------------------------------------------------
# Offline grants — the "what if Aegis is down" answer
# --------------------------------------------------------------------------
class GrantBody(BaseModel):
    max_total_usd: float = 25_000.0
    max_count: int = 5
    actions: list[str] = ["payment.send"]
    ttl_seconds: int = 900


@app.post("/admin/agent/{agent_id}/offline-grant")
async def issue_offline_grant(agent_id: str, body: GrantBody,
                              principal: Principal = Depends(requires(auth_mod.P_GRANT_ISSUE))):
    if agent_id not in S.policies:
        raise HTTPException(status_code=404, detail="unknown agent")
    grant = auth_mod.issue_grant(S.store, agent_id, max_total_usd=body.max_total_usd,
                                 max_count=body.max_count, actions=body.actions,
                                 ttl_seconds=body.ttl_seconds)
    _audit_operator(principal, event_type=EventType.POLICY, agent_id=agent_id,
                    action="grant.issue",
                    reason=(f"Offline grant {grant.grant_id}: up to "
                            f"{body.max_total_usd:,.0f} USD across {body.max_count} "
                            f"actions for {body.ttl_seconds}s"))
    await ws_manager.broadcast({"type": "control", "data": {"event": "grant_issued",
                                                            "agent_id": agent_id}})
    return grant.model_dump(mode="json")


@app.get("/v1/agent/offline-grant")
async def my_offline_grant(agent_id: str = Depends(current_agent)):
    now = time.time()
    grants = [g for g in S.store.offline_grants(agent_id) if g["expires_at"] > now]
    return {"agent_id": agent_id,
            "grants": [json.loads(g["grant_json"]) for g in grants],
            "posture": "fail-closed",
            "note": ("If the PEP is unreachable the SDK denies. A grant is the only "
                     "authority to act during an outage, and every action taken under "
                     "it must be reconciled when the PEP returns.")}


class ReconcileBody(BaseModel):
    grant: OfflineGrant
    actions: list[ActionRequest]


@app.post("/v1/agent/reconcile")
async def reconcile_offline(body: ReconcileBody, agent_id: str = Depends(current_agent)):
    """Actions an agent took under a signed grant while the PEP was unreachable.
    They are validated against the envelope and written into the chain, so an
    outage leaves an auditable record rather than a hole."""
    if body.grant.agent_id != agent_id:
        raise HTTPException(status_code=403, detail="grant belongs to another agent")
    ok, why = auth_mod.verify_grant(body.grant)
    if not ok:
        raise HTTPException(status_code=400, detail=why)
    stored = next((g for g in S.store.offline_grants(agent_id)
                   if g["grant_id"] == body.grant.grant_id), None)
    if stored is None:
        raise HTTPException(status_code=404, detail="unknown grant")

    consumed_usd = stored["consumed_usd"]
    consumed_n = stored["consumed_count"]
    results = []
    for action in body.actions:
        action.agent_id = agent_id
        amount_usd = S.fx.to_usd(action.amount, action.currency)
        within = (action.action in body.grant.actions
                  and consumed_n + 1 <= body.grant.max_count
                  and consumed_usd + amount_usd <= body.grant.max_total_usd)
        outcome = Outcome.ALLOW if within else Outcome.DENY
        reason = ("Reconciled: taken under offline grant "
                  f"{body.grant.grant_id} during a PEP outage" if within else
                  "Reconciled: OUTSIDE the offline grant envelope, flagged as a breach")
        rec = S.audit.append(
            agent_id=agent_id, action=action.action, amount=action.amount,
            currency=action.currency, counterparty=action.counterparty, mcc=action.mcc,
            outcome=outcome, reason=reason, policy_id=agent_id, risk_score=0,
            amount_usd=amount_usd, actor_type=ActorType.AGENT, actor_id=agent_id,
            event_type=EventType.DECISION, request_id=action.request_id)
        if within:
            consumed_usd += amount_usd
            consumed_n += 1
            S.store.consume_offline_grant(body.grant.grant_id, amount_usd)
            S.spend.reserve(agent_id, amount_usd, action.mcc, time.time())
        else:
            S.incidents.record_decision(agent_id, Outcome.DENY, time.time())
        results.append({"seq": rec.seq, "outcome": outcome.value, "reason": reason})
    return {"reconciled": len(results), "results": results}


# --------------------------------------------------------------------------
# Agent credential lifecycle: register, rotate, deactivate
# --------------------------------------------------------------------------
# Tokens are minted here and the plaintext is returned exactly once, in the
# response body, never stored and never logged. This is what replaces the
# cleartext agent_tokens.json: that file remains only a local-dev convenience
# for the sample workers, and production issues a token through this endpoint and
# injects it into the worker's environment.
class RegisterAgentBody(BaseModel):
    agent_id: str
    name: str = ""
    owner: str = ""


@app.post("/admin/agents/register")
async def register_agent(body: RegisterAgentBody,
                         principal: Principal = Depends(requires(auth_mod.P_AGENT_REGISTER))):
    # Registering a brand-new agent identity is break-glass only, stricter than
    # the P_AGENT_REGISTER permission it shares with agent owners for managing
    # keys on agents that already exist.
    if principal.role != Role.ADMIN:
        raise HTTPException(
            status_code=403,
            detail=f"role '{principal.role.value}' cannot register a new agent; "
                   "only the break-glass admin can")
    agent_id = (body.agent_id or "").strip()
    if not agent_id or len(agent_id) > 64:
        raise HTTPException(status_code=422, detail="agent_id required, max 64 chars")
    if S.store.agent(agent_id) is not None:
        raise HTTPException(status_code=409, detail="agent already exists; rotate instead")
    token = S.authn.issue_agent_token(agent_id, body.name.strip(), body.owner.strip())
    # Registration also mints the agent's Ed25519 signing keypair. The private
    # half is returned once, here, and never stored — same rule as the token.
    private_key, key = S.authn.issue_agent_key(agent_id)
    # A newly registered agent holds no policy, so it default-denies every action
    # until a risk officer authors one. Least privilege by construction.
    if agent_id not in S.policies:
        empty = Policy(agent_id=agent_id, name=body.name.strip() or agent_id,
                       description="Registered agent, no policy authored yet "
                                   "(default-deny).", updated_by=principal.id,
                       updated_at=time.time())
        S.policies[agent_id] = empty
        S.store.save_policy(empty)
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id=agent_id,
                    action="agent.register",
                    reason=(f"Agent {agent_id} registered by {principal.id}; signing "
                            f"key {key.key_id} ({key.fingerprint[:12]}…) issued"))
    await ws_manager.broadcast({"type": "control", "data": {"event": "agent_registered",
                                                            "agent_id": agent_id}})
    return {"ok": True, "agent_id": agent_id, "token": token,
            "signing_key": {"key_id": key.key_id, "private_key": private_key,
                            "fingerprint": key.fingerprint, "algorithm": "ed25519"},
            "note": ("This token and private key are shown once. Store them in "
                     "the worker's environment now.")}


class IssueKeyBody(BaseModel):
    delegated_by: str = ""


@app.post("/admin/agents/{agent_id}/keys")
async def issue_agent_key(agent_id: str, body: IssueKeyBody,
                          principal: Principal = Depends(requires(auth_mod.P_AGENT_REGISTER))):
    """Mint an additional signing key for an existing agent. With
    `delegated_by`, the key is a mandate: requests signed with it are evaluated
    against the delegator's policy and spend the delegator's budget, so the
    delegate can never exceed the delegator's scope."""
    if S.store.agent(agent_id) is None:
        raise HTTPException(status_code=404, detail="unknown agent")
    delegated_by = (body.delegated_by or "").strip()
    if delegated_by:
        if delegated_by == agent_id:
            raise HTTPException(status_code=422, detail="an agent cannot delegate to itself")
        if delegated_by not in S.policies:
            raise HTTPException(status_code=404, detail="unknown delegating agent")
    private_key, key = S.authn.issue_agent_key(agent_id, delegated_by=delegated_by)
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id=agent_id,
                    action="agent.key_issue",
                    reason=(f"Signing key {key.key_id} ({key.fingerprint[:12]}…) issued "
                            f"to {agent_id} by {principal.id}"
                            + (f", delegated by {delegated_by}: requests under this "
                               f"key are bounded by {delegated_by}'s policy"
                               if delegated_by else "")))
    await ws_manager.broadcast({"type": "control", "data": {"event": "key_issued",
                                                            "agent_id": agent_id}})
    return {"ok": True, "agent_id": agent_id,
            "signing_key": {"key_id": key.key_id, "private_key": private_key,
                            "fingerprint": key.fingerprint, "algorithm": "ed25519",
                            "delegated_by": delegated_by},
            "note": "The private key is shown once and never stored."}


@app.get("/admin/registry")
async def agent_registry(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    """The identity registry: every registered signing key, its fingerprint,
    issuance date, status, delegation edge and the authority scope (policy)
    behind it. This is the panel Amex ACE names 'Agent Registration' and has
    not shipped; here it is the view the enforcement path actually reads."""
    agents = {a.agent_id: a for a in S.store.agents()}
    rows = []
    for key in S.store.agent_keys():
        scope_id = key.delegated_by or key.agent_id
        policy = S.policies.get(scope_id)
        agent = agents.get(key.agent_id)
        rows.append({
            "key_id": key.key_id,
            "agent_id": key.agent_id,
            "agent_name": (agent.name if agent and agent.name else key.agent_id),
            "fingerprint": key.fingerprint,
            "issued_at": key.created_at,
            "status": "revoked" if not key.active else "active",
            "revoked_at": key.revoked_at,
            "revoked_by": key.revoked_by,
            "delegated_by": key.delegated_by,
            "agent_revoked": S.control.is_revoked(key.agent_id),
            "scope": {"policy_id": scope_id,
                      "policy_version": policy.version if policy else None,
                      "actions": sorted(policy.allowed_actions()) if policy else []},
        })
    return {"signed_identity": config.signed_identity(), "keys": rows}


@app.post("/admin/agents/{agent_id}/rotate")
async def rotate_agent(agent_id: str,
                       principal: Principal = Depends(requires(auth_mod.P_AGENT_REGISTER))):
    token = S.authn.rotate_agent_token(agent_id)
    if token is None:
        raise HTTPException(status_code=404, detail="unknown agent")
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id=agent_id,
                    action="agent.rotate",
                    reason=f"Token for {agent_id} rotated by {principal.id}; prior token invalid")
    return {"ok": True, "agent_id": agent_id, "token": token,
            "note": "Prior token no longer resolves. This one is shown once."}


@app.post("/admin/agents/{agent_id}/deactivate")
async def deactivate_agent(agent_id: str,
                           principal: Principal = Depends(requires(auth_mod.P_AGENT_REGISTER))):
    """Disable the agent's credential entirely. Distinct from revoke: revoke is a
    fast operational halt in control_state, this retires the identity."""
    if not S.authn.set_agent_active(agent_id, False):
        raise HTTPException(status_code=404, detail="unknown agent")
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id=agent_id,
                    action="agent.deactivate", outcome=Outcome.DENY,
                    reason=f"Credential for {agent_id} deactivated by {principal.id}")
    return {"ok": True, "agent_id": agent_id, "active": False}


# --------------------------------------------------------------------------
# Admin / control plane
# --------------------------------------------------------------------------
def _agents_summary() -> list[dict]:
    out = []
    for aid, p in S.policies.items():
        out.append({
            "agent_id": aid, "name": p.name, "description": p.description,
            "actions": sorted(p.allowed_actions()),
            "caps": p.caps.model_dump(),
            "sod_conflicts": p.sod_conflicts,
            "revoked": S.control.is_revoked(aid),
            "revoke_reason": S.control.revocation_reason(aid),
            "rogue": S.control.is_rogue(aid),
            "rogue_reason": S.control.rogue_reason(aid),
            "daily_spent": S.spend.agent_spent(aid),
            "mcc_spent": S.spend.agent_mcc_spent(aid),
            "policy_version": p.version,
        })
    return out


def admin_state() -> dict:
    return {
        "agents": _agents_summary(),
        "control": S.control.status(),
        "config": S.config.model_dump(),
        # What this instance actually runs on, so the console can state it
        # instead of the footer carrying a stale claim.
        "runtime": {"db": S.store.backend, "env": config.env()},
        "spend": S.spend.fleet_snapshot(),
        "counts": S.audit.counts(),
        "pending": S.gateway.pending_list(),
        # Digests only. The full handoff payload is a screenful per ticket and
        # this endpoint is polled once a second.
        "interventions": [t.digest() for t in S.gateway.intervention.open_tickets()],
        "incidents": [i.model_dump(mode="json") for i in S.incidents.open_incidents()],
        "accounts": [a.model_dump(mode="json") for a in S.ledger.accounts()],
        # Fleet economics. Totals and flags only: the per-agent detail lives
        # behind the dossier endpoint so the once-a-second poll stays small.
        "economics": S.economics.fleet_totals(),
        "economic_flags": S.economics.flags(S.policies),
        # The agent dependency / blast-radius graph. Static shape plus a live
        # highlight for whichever agents are revoked right now (operator click
        # or auto-quarantine alike) — see journey.graph_state.
        "graph": graph_state(S.control, S.journeys.journeys),
        "server_time": time.time(),
    }


@app.get("/admin/state")
async def get_admin_state(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    S.gateway.expire_holds()
    return admin_state()


@app.get("/admin/metrics")
async def metrics(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    now = time.time()
    holds = S.gateway.pending_list()
    return {
        "decisions": S.audit.counts(),
        "decision_latency_ms": S.metrics.percentiles(),
        "hold_queue": {"depth": len(holds),
                       "oldest_age_s": round(now - min([h["created_at"] for h in holds],
                                                       default=now), 1)},
        "auth_failures": S.metrics.auth_failures,
        "rate_limited": S.metrics.rate_limited,
        "audit_write_failures": S.audit.write_failures,
        "open_incidents": len(S.incidents.open_incidents()),
        "cap_utilization": {
            a["agent_id"]: (round(a["daily_spent"] / a["caps"]["daily"], 4)
                            if a["caps"].get("daily") else None)
            for a in _agents_summary()},
        "fleet_utilization": (round(S.spend.fleet_snapshot()["fleet_daily"]
                                    / S.config.fleet_daily_cap, 4)
                              if S.config.fleet_daily_cap else None),
        "uptime_s": round(now - S.metrics.started_at, 1),
    }


# ---- the agent dossier ---------------------------------------------------
@app.get("/admin/agent/{agent_id}/dossier")
async def agent_dossier(agent_id: str,
                        principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    """Everything the control plane knows about one actor, in one place.

    The rest of the console is a view onto *decisions* and answers "was this
    action allowed, and why". That is the safety question. This answers the
    governance question a bank has to settle separately: should this agent hold
    this authority, at this cost, given what breaks without it. Four sections,
    all derived from the enforcement chain rather than declared anywhere:

    * **authority** — the grant diffed against every attempt ever observed, so
      an unused permission is a finding rather than a spreadsheet exercise
    * **behaviour** — which control is actually binding on this agent's denials
    * **economics** — modeled unit values times real counts, labelled as such
    * **blast radius** — which stages and which in-flight applicants stall if an
      operator revokes it, computed from the journey's prerequisite edges
    """
    policy = S.policies.get(agent_id)
    if not policy:
        raise HTTPException(status_code=404, detail="unknown agent")

    recent = [r.model_dump(mode="json") for r in
              S.audit.query(agent_id=agent_id, limit=2_000)[-12:][::-1]]
    return {
        "agent_id": agent_id,
        "name": policy.name,
        "description": policy.description,
        "policy_version": policy.version,
        "policy_updated_at": policy.updated_at,
        "policy_updated_by": policy.updated_by,
        "revoked": S.control.is_revoked(agent_id),
        "revoke_reason": S.control.revocation_reason(agent_id),
        "caps": policy.caps.model_dump(),
        "sod_conflicts": policy.sod_conflicts,
        "daily_spent": S.spend.agent_spent(agent_id),
        "mcc_spent": S.spend.agent_mcc_spent(agent_id),
        "authority": S.economics.authority_review(policy),
        "economics": S.economics.agent_economics(agent_id),
        "blast_radius": blast_radius(agent_id, S.journeys.journeys),
        "recent_decisions": recent,
        "open_incidents": [i.model_dump(mode="json")
                           for i in S.incidents.open_incidents()
                           if i.agent_id == agent_id],
    }


# ---- the fleet leading-indicator report ----------------------------------
@app.get("/admin/reports/fleet")
async def fleet_report(threshold: float = report_mod.NEAR_MISS_THRESHOLD,
                       format: str = "json",
                       principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    """The post-run report: what is about to happen, computed live from the
    chain and the current policy state on every request. The dossier answers
    "what happened"; this surfaces near-misses, decayed grants, drift,
    never-bound controls, HITL health and concentration — each line citing the
    audit sequences behind it. `format=download` returns the same JSON as a
    file, the artifact a control owner attaches to their evidence pack."""
    threshold = min(max(threshold, 0.5), 1.0)
    records = await run_in_threadpool(S.audit.query, limit=200_000)
    holds = await run_in_threadpool(S.store.all_holds)
    body = report_mod.build_fleet_report(
        records=records, policies=S.policies, holds=holds,
        journeys=S.journeys.journeys, fleet_daily_cap=S.config.fleet_daily_cap,
        chain_head=S.audit.last_hash, near_miss_threshold=threshold)
    body["generated_by"] = {"operator": principal.id, "role": principal.role.value}
    # The jurisdiction view: the same run's evidence resolved against each
    # obligation set. The mapping is static data; the control notes are live,
    # so a row points at the running feature, not a claim about one.
    body["evidence_map"] = evidence_mod.build_evidence_view({
        "registry_keys": len(S.store.agent_keys()),
        "policies": len(S.policies),
        "chain_records": len(records),
        "holds": len(holds),
        "estop_events": sum(1 for r in records
                            if r.action == "control.emergency_stop"),
        "open_incidents": len(S.incidents.open_incidents()),
    })
    if format == "download":
        stamp = time.strftime("%Y%m%d-%H%M%S")
        return Response(
            json.dumps(body, indent=2), media_type="application/json",
            headers={"Content-Disposition":
                     f'attachment; filename="aegis-fleet-report-{stamp}.json"'})
    return body


@app.get("/admin/economics")
async def fleet_economics(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    """Fleet-wide economics, per agent. Modeled unit values, real counts."""
    return {
        "totals": S.economics.fleet_totals(),
        "agents": S.economics.summary(sorted(S.policies)),
        "flags": S.economics.flags(S.policies),
    }


# ---- policy --------------------------------------------------------------
@app.get("/admin/policy/{agent_id}")
async def get_policy(agent_id: str, principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    p = S.policies.get(agent_id)
    if not p:
        raise HTTPException(status_code=404, detail="unknown agent")
    return p.model_dump()


def _store_policy(agent_id: str, policy: Policy, principal: Principal,
                  activate: bool) -> Policy:
    policy.agent_id = agent_id
    errors = validate_policy(policy)
    if errors:
        raise HTTPException(status_code=422, detail={"errors": errors})
    policy.version = S.store.next_policy_version(agent_id)
    policy.updated_at = time.time()
    policy.updated_by = principal.id
    if activate:
        S.policies[agent_id] = policy
        S.store.save_policy(policy)
    else:
        S.store.save_policy_version(policy, principal.id)
    return policy


@app.put("/admin/policy/{agent_id}")
async def put_policy(agent_id: str, policy: Policy,
                     principal: Principal = Depends(requires(auth_mod.P_POLICY_WRITE))):
    """Author and activate a policy. Structural problems — a policy holding both
    sides of a separation-of-duties pair, a duplicate rule, a malformed time
    window, a rule ceiling above the agent cap — are rejected on write, not
    discovered at request time."""
    saved = _store_policy(agent_id, policy, principal, activate=True)
    _audit_operator(principal, event_type=EventType.POLICY, agent_id=agent_id,
                    action="policy.update",
                    reason=(f"Policy for {agent_id} activated as v{saved.version} "
                            f"by {principal.id} ({principal.role.value})"))
    await ws_manager.broadcast({"type": "policy_updated", "data": {"agent_id": agent_id,
                                                                   "version": saved.version}})
    return {"ok": True, "policy": saved.model_dump()}


@app.post("/admin/policy/{agent_id}/propose")
async def propose_policy(agent_id: str, policy: Policy,
                         principal: Principal = Depends(requires(auth_mod.P_POLICY_PROPOSE))):
    """An agent owner proposes a permission change; it is stored inactive. Only a
    risk officer can activate it, and never their own proposal."""
    saved = _store_policy(agent_id, policy, principal, activate=False)
    _audit_operator(principal, event_type=EventType.POLICY, agent_id=agent_id,
                    action="policy.propose", outcome=Outcome.HOLD,
                    reason=(f"{principal.id} proposed v{saved.version} for {agent_id}; "
                            "awaiting risk-officer activation"))
    await ws_manager.broadcast({"type": "policy_proposed",
                                "data": {"agent_id": agent_id, "version": saved.version}})
    return {"ok": True, "proposed_version": saved.version,
            "note": "Inactive until a risk officer activates it. The proposer cannot."}


@app.get("/admin/policy/{agent_id}/versions")
async def policy_versions(agent_id: str,
                          principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    active = S.policies.get(agent_id)
    return {"agent_id": agent_id, "active_version": active.version if active else None,
            "versions": S.store.policy_versions(agent_id)}


@app.post("/admin/policy/{agent_id}/activate/{version}")
async def activate_policy(agent_id: str, version: int,
                          principal: Principal = Depends(requires(auth_mod.P_POLICY_WRITE))):
    candidate = S.store.policy_at_version(agent_id, version)
    if candidate is None:
        raise HTTPException(status_code=404, detail="unknown policy version")
    if candidate.updated_by == principal.id and principal.role != Role.ADMIN:
        # Human separation of duties: you cannot be both author and activator.
        raise HTTPException(
            status_code=403,
            detail=(f"separation of duties: v{version} was authored by {principal.id}; "
                    "a different risk officer must activate it"))
    S.policies[agent_id] = candidate
    S.store.save_policy(candidate)
    _audit_operator(principal, event_type=EventType.POLICY, agent_id=agent_id,
                    action="policy.activate",
                    reason=(f"v{version} (authored by {candidate.updated_by}) activated "
                            f"by {principal.id}"))
    await ws_manager.broadcast({"type": "policy_updated", "data": {"agent_id": agent_id,
                                                                   "version": version}})
    return {"ok": True, "active_version": version}


@app.post("/admin/policy/{agent_id}/rollback/{version}")
async def rollback_policy(agent_id: str, version: int,
                          principal: Principal = Depends(requires(auth_mod.P_POLICY_WRITE))):
    candidate = S.store.policy_at_version(agent_id, version)
    if candidate is None:
        raise HTTPException(status_code=404, detail="unknown policy version")
    S.policies[agent_id] = candidate
    S.store.save_policy(candidate)
    _audit_operator(principal, event_type=EventType.POLICY, agent_id=agent_id,
                    action="policy.rollback",
                    reason=f"{agent_id} rolled back to v{version} by {principal.id}")
    await ws_manager.broadcast({"type": "policy_updated", "data": {"agent_id": agent_id,
                                                                   "version": version}})
    return {"ok": True, "active_version": version}


@app.post("/admin/policy/{agent_id}/simulate")
async def simulate(agent_id: str, policy: Policy, days: int = 7,
                   principal: Principal = Depends(requires(auth_mod.P_POLICY_SIMULATE))):
    """Replay recorded traffic against a candidate policy and report the delta
    BEFORE it is activated."""
    policy.agent_id = agent_id
    errors = validate_policy(policy)
    if errors:
        raise HTTPException(status_code=422, detail={"errors": errors})
    result = await run_in_threadpool(
        simulate_policy, audit=S.audit, candidate=policy, config=S.config,
        fleet_daily_cap=S.config.fleet_daily_cap,
        since=time.time() - days * 86_400, fx=S.fx)
    return result


@app.put("/admin/config")
async def put_config(config: GovernanceConfig,
                     principal: Principal = Depends(requires(auth_mod.P_CONFIG_WRITE))):
    before = S.config.model_dump()
    for field, value in config.model_dump().items():
        setattr(S.config, field, value)
    S.spend.set_fleet_cap(S.config.fleet_daily_cap)
    S.store.save_config(S.config)
    changed = {k: [before[k], v] for k, v in S.config.model_dump().items()
               if before.get(k) != v}
    _audit_operator(principal, event_type=EventType.POLICY, agent_id="",
                    action="config.update",
                    reason=(f"Governance config changed by {principal.id}: "
                            + (", ".join(f"{k} {a} -> {b}" for k, (a, b) in changed.items())
                               or "no effective change")))
    await ws_manager.broadcast({"type": "config_updated", "data": S.config.model_dump()})
    return {"ok": True, "config": S.config.model_dump(), "changed": changed}


# ---- control -------------------------------------------------------------
class StopBody(BaseModel):
    reason: str = ""


@app.post("/admin/emergency-stop")
async def emergency_stop(body: StopBody,
                         principal: Principal = Depends(requires(auth_mod.P_CONTROL_STOP))):
    if not body.reason.strip():
        raise HTTPException(status_code=422,
                            detail="a reason is required and is written to the audit chain")
    t0 = time.perf_counter()
    at = S.control.emergency_stop(body.reason.strip(), by=principal.id)
    latency_ms = round((time.perf_counter() - t0) * 1000, 4)
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id="",
                    action="control.emergency_stop", outcome=Outcome.DENY,
                    reason=f"Fleet halted by {principal.id}: {body.reason.strip()}")
    await ws_manager.broadcast({"type": "control", "data": {"event": "emergency_stop",
                               "at": at, "latency_ms": latency_ms,
                               "by": principal.id, "reason": body.reason.strip()}})
    return {"ok": True, "halted": True, "at": at, "flip_latency_ms": latency_ms}


@app.post("/admin/resume")
async def resume(body: StopBody,
                 principal: Principal = Depends(requires(auth_mod.P_CONTROL_STOP))):
    S.control.resume(by=principal.id)
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id="",
                    action="control.resume",
                    reason=f"Fleet resumed by {principal.id}: {body.reason.strip() or 'no reason given'}")
    await ws_manager.broadcast({"type": "control", "data": {"event": "resume",
                                                            "by": principal.id}})
    return {"ok": True, "halted": False}


@app.post("/admin/agent/{agent_id}/revoke")
async def revoke(agent_id: str, body: StopBody,
                 principal: Principal = Depends(requires(auth_mod.P_CONTROL_REVOKE))):
    # Same latency measurement as the kill switch: revocation-by-key must be
    # provably instant, so the flip is timed and returned.
    t0 = time.perf_counter()
    keys = S.control.revoke(agent_id, by=principal.id, reason=body.reason.strip())
    latency_ms = round((time.perf_counter() - t0) * 1000, 4)
    S.authn.forget_agent_keys()
    key_note = ("; signing key " + ", ".join(
        f"{k.key_id} ({k.fingerprint[:12]}…)" for k in keys) + " revoked"
        if keys else "")
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id=agent_id,
                    action="control.revoke", outcome=Outcome.DENY,
                    reason=(f"{agent_id} revoked by {principal.id}: "
                            f"{body.reason.strip() or 'no reason given'}{key_note}"))
    await ws_manager.broadcast({"type": "control", "data": {"event": "revoke",
                                                            "agent_id": agent_id}})
    return {"ok": True, "revoked": agent_id, "flip_latency_ms": latency_ms,
            "revoked_keys": [{"key_id": k.key_id, "fingerprint": k.fingerprint}
                             for k in keys]}


@app.post("/admin/agent/{agent_id}/restore")
async def restore(agent_id: str, body: StopBody,
                  principal: Principal = Depends(requires(auth_mod.P_CONTROL_REVOKE))):
    S.control.restore(agent_id, by=principal.id)
    S.authn.forget_agent_keys()
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id=agent_id,
                    action="control.restore",
                    reason=f"{agent_id} restored by {principal.id}")
    await ws_manager.broadcast({"type": "control", "data": {"event": "restore",
                                                            "agent_id": agent_id}})
    return {"ok": True, "restored": agent_id}


@app.post("/admin/agent/{agent_id}/make-rogue")
async def make_rogue(agent_id: str, body: StopBody,
                     principal: Principal = Depends(requires(auth_mod.P_CONTROL_REVOKE))):
    """Demo control: mark one agent rogue. Unlike revoke, its keys and its
    authority are untouched — the next stage it owns in a live journey
    substitutes an off-policy action for the real one (see journey.py), and the
    same enforcement path that governs every other action refuses it."""
    if agent_id not in S.policies:
        raise HTTPException(status_code=404, detail="unknown agent")
    S.control.make_rogue(agent_id, by=principal.id, reason=body.reason.strip())
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id=agent_id,
                    action="agent.make_rogue",
                    reason=(f"{agent_id} marked rogue by {principal.id}: "
                            f"{body.reason.strip() or 'demo trigger'}"))
    await ws_manager.broadcast({"type": "control", "data": {"event": "agent_rogue",
                                                            "agent_id": agent_id}})
    return {"ok": True, "agent_id": agent_id, "rogue": True}


@app.post("/admin/agent/{agent_id}/clear-rogue")
async def clear_rogue(agent_id: str, body: StopBody,
                      principal: Principal = Depends(requires(auth_mod.P_CONTROL_REVOKE))):
    S.control.clear_rogue(agent_id)
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id=agent_id,
                    action="agent.clear_rogue",
                    reason=f"{agent_id} cleared of the rogue mark by {principal.id}")
    await ws_manager.broadcast({"type": "control", "data": {"event": "agent_rogue_cleared",
                                                            "agent_id": agent_id}})
    return {"ok": True, "agent_id": agent_id, "rogue": False}


# ---- incidents -----------------------------------------------------------
@app.get("/admin/incidents")
async def list_incidents(status: Optional[str] = None,
                         principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    return [i.model_dump(mode="json") for i in S.store.incidents(status=status)]


@app.post("/admin/incidents/{incident_id}/acknowledge")
async def ack_incident(incident_id: int,
                       principal: Principal = Depends(requires(auth_mod.P_INCIDENT_MANAGE))):
    inc = S.incidents.acknowledge(incident_id, principal.id)
    if inc is None:
        raise HTTPException(status_code=404, detail="unknown incident")
    await ws_manager.broadcast({"type": "incidents", "data": [
        i.model_dump(mode="json") for i in S.incidents.open_incidents()]})
    return inc.model_dump(mode="json")


@app.post("/admin/incidents/{incident_id}/close")
async def close_incident(incident_id: int,
                         principal: Principal = Depends(requires(auth_mod.P_INCIDENT_MANAGE))):
    inc = S.incidents.close(incident_id, principal.id)
    if inc is None:
        raise HTTPException(status_code=404, detail="unknown incident")
    await ws_manager.broadcast({"type": "incidents", "data": [
        i.model_dump(mode="json") for i in S.incidents.open_incidents()]})
    return inc.model_dump(mode="json")


# ---- money ---------------------------------------------------------------
@app.get("/admin/accounts")
async def accounts(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    return [a.model_dump(mode="json") for a in S.ledger.accounts()]


@app.get("/admin/ledger")
async def ledger_entries(limit: int = 50,
                         principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    return [e.model_dump(mode="json") for e in S.ledger.entries(limit=min(limit, 500))]


# --------------------------------------------------------------------------
# Human-in-the-loop approval queue
# --------------------------------------------------------------------------
@app.get("/admin/pending")
async def pending(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    S.gateway.expire_holds()
    return S.gateway.pending_list()


def _sod_block_for_hold(agent_id: str, principal: Principal) -> Optional[str]:
    """Dual control between humans: whoever last authored the policy governing an
    agent must not be the one releasing that agent's payments."""
    policy = S.policies.get(agent_id)
    if policy and policy.updated_by == principal.id and principal.role != Role.ADMIN:
        return (f"separation of duties: you authored the active policy for {agent_id} "
                f"(v{policy.version}); a different approver must release this payment")
    return None


@app.post("/admin/pending/{seq}/approve")
async def approve(seq: int, principal: Principal = Depends(requires(auth_mod.P_APPROVE))):
    hold = S.gateway.pending.get(seq)
    if hold is None:
        raise HTTPException(status_code=404, detail="not found")
    block = _sod_block_for_hold(hold.agent_id, principal)
    if block:
        raise HTTPException(status_code=403, detail=block)
    d = await run_in_threadpool(S.gateway.approve_pending, seq, principal.id)
    if d is None:
        raise HTTPException(status_code=404, detail="not found")
    await broadcast_live({"type": "decision", "data": d.model_dump(mode="json")})
    return d


@app.post("/admin/pending/{seq}/reject")
async def reject(seq: int, principal: Principal = Depends(requires(auth_mod.P_APPROVE))):
    d = await run_in_threadpool(S.gateway.reject_pending, seq, principal.id)
    if d is None:
        raise HTTPException(status_code=404, detail="not found")
    await broadcast_live({"type": "decision", "data": d.model_dump(mode="json")})
    return d


# --------------------------------------------------------------------------
# Operator intervention — the handoff queue
# --------------------------------------------------------------------------
# The approval queue above answers "may this payment go out". This queue answers
# "a pipeline has stopped, here is everything about it, what do you want to do".
# The two are bound: resolving a ticket resolves its hold, and resolving a hold
# from the queue above closes its ticket, so neither surface can leave the other
# holding a decision that has already been made.
@app.get("/admin/interventions")
async def list_interventions(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    S.gateway.expire_holds()          # drives the TTL, and with it ticket expiry
    return {"persona": intervention_mod.OPERATOR_PERSONA,
            "open": [t.digest() for t in S.gateway.intervention.open_tickets()]}


@app.get("/admin/interventions/history")
async def intervention_history(limit: int = 100,
                               principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    return {"tickets": [t.digest() | {"pipeline_outcome": t.pipeline_outcome,
                                      "notes": t.notes}
                        for t in S.gateway.intervention.history(limit=min(limit, 500))]}


@app.get("/admin/interventions/telemetry")
async def intervention_telemetry(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    """How often the fleet stops, why, how long a human takes and what they
    decide. A handoff layer that is never measured is a handoff layer nobody
    can tell is mis-tuned."""
    return S.gateway.intervention.telemetry()


@app.get("/admin/interventions/{ticket_id}")
async def get_intervention(ticket_id: str,
                           principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    ticket = S.gateway.intervention.ticket(ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="no such intervention ticket")
    return ticket.model_dump(mode="json")


@app.post("/admin/interventions/{ticket_id}/resolve")
async def resolve_intervention(ticket_id: str, body: OperatorResolution,
                               principal: Principal = Depends(requires(auth_mod.P_APPROVE))):
    """Answer a handoff. The body is validated against the same schema the
    ticket publishes, so a console, the CLI and a pager integration are all
    held to one contract."""
    ticket = S.gateway.intervention.ticket(ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="no such intervention ticket")
    # Halting the fleet is a fleet-operator power. Reaching it through the
    # intervention queue must not be a way for an approver to acquire it.
    if (body.verdict == InterventionVerdict.EMERGENCY_STOP
            and not principal.can(auth_mod.P_CONTROL_STOP)):
        raise HTTPException(
            status_code=403,
            detail=(f"role '{principal.role.value}' may resolve interventions but not "
                    f"halt the fleet ('{auth_mod.P_CONTROL_STOP}' required). Use ABORT "
                    f"to stop this pipeline alone."))
    # The same dual control the approval queue enforces: whoever wrote the
    # policy governing this agent does not get to release its actions.
    if ticket.hold_seq is not None:
        block = _sod_block_for_hold(ticket.agent_id, principal)
        if block:
            raise HTTPException(status_code=403, detail=block)
    try:
        resolved = await run_in_threadpool(
            S.gateway.intervention.resolve, ticket_id, body, principal.id)
    except intervention_mod.InterventionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    # No _audit_operator call here on purpose. The engine already writes an
    # operator-attributed `intervention.resolved` record carrying the verdict,
    # the deltas, the time held and what the gateway did with it — strictly more
    # than this endpoint knows. A second record for the same act would make the
    # chain double-count every human decision.
    await broadcast_live({"type": "intervention",
                          "data": resolved.digest()})
    return resolved.model_dump(mode="json")


# --------------------------------------------------------------------------
# Audit
# --------------------------------------------------------------------------
@app.get("/audit")
async def audit(limit: int = 200, outcome: Optional[str] = None,
                event_type: Optional[str] = None,
                principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    return [r.model_dump(mode="json")
            for r in S.audit.records(limit=min(limit, 500), outcome=outcome,
                                     event_type=event_type)]


@app.get("/audit/verify")
async def audit_verify(principal: Principal = Depends(requires(auth_mod.P_AUDIT_VERIFY))):
    return await run_in_threadpool(S.audit.verify_chain)


@app.post("/audit/checkpoint")
async def audit_checkpoint(principal: Principal = Depends(requires(auth_mod.P_AUDIT_VERIFY))):
    cp = S.audit.checkpoint(note=f"checkpoint by {principal.id}")
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id="",
                    action="audit.checkpoint",
                    reason=f"Chain checkpointed at seq {cp['seq']} ({cp['root_hash'][:12]}…)")
    return cp


@app.get("/audit/checkpoints")
async def audit_checkpoints(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    return S.audit.checkpoints()


@app.get("/audit/export")
async def audit_export(format: str = "json", frm: Optional[float] = Query(None, alias="from"),
                       to: Optional[float] = None, agent: Optional[str] = None,
                       outcome: Optional[str] = None, event_type: Optional[str] = None,
                       principal: Principal = Depends(requires(auth_mod.P_AUDIT_EXPORT))):
    """The artifact the auditor persona takes away: a filtered extract plus the
    verification result and chain head that make it checkable later."""
    records = await run_in_threadpool(
        S.store.query_audit, since=frm, until=to, agent_id=agent, outcome=outcome,
        event_type=event_type, limit=100_000)
    verification = await run_in_threadpool(S.audit.verify_chain)
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id=agent or "",
                    action="audit.export",
                    reason=(f"{len(records)} records exported as {format} by "
                            f"{principal.id}"))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if format == "csv":
        buf = io.StringIO()
        cols = ["seq", "timestamp", "actor_type", "actor_id", "event_type", "agent_id",
                "action", "amount", "currency", "amount_usd", "counterparty", "mcc",
                "outcome", "reason", "policy_id", "policy_version", "risk_score",
                "prev_hash", "hash"]
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in records:
            w.writerow(r.model_dump(mode="json"))
        return Response(
            buf.getvalue(), media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="aegis-audit-{stamp}.csv"'})
    body = {
        "generated_at": time.time(),
        "generated_by": {"operator": principal.id, "role": principal.role.value},
        "filters": {"from": frm, "to": to, "agent": agent, "outcome": outcome,
                    "event_type": event_type},
        "record_count": len(records),
        "chain_verification": verification,
        "chain_head": S.audit.last_hash,
        "checkpoints": S.audit.checkpoints(),
        "records": [r.model_dump(mode="json") for r in records],
    }
    return Response(
        json.dumps(body, indent=2), media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="aegis-audit-{stamp}.json"'})


class TamperBody(BaseModel):
    seq: Optional[int] = None


@app.post("/admin/audit/tamper")
async def audit_tamper(body: TamperBody = TamperBody(),
                       principal: Principal = Depends(requires(auth_mod.P_DEMO))):
    """Demo: corrupt one stored record so integrity verification catches it —
    the one the operator clicked in the Audit table, or the most recent ALLOW
    if none was specified. Gated on the same permission as the other Audit-tab
    controls, not on demo_mode: the button is not hidden behind the demo bar,
    so the endpoint behind it should not silently 404 for anyone else."""
    seq = (S.audit.tamper_record(body.seq) if body.seq is not None
           else S.audit.tamper_last_allow())
    if seq is None:
        raise HTTPException(status_code=404, detail="no matching audit record to tamper")
    _audit_operator(principal, event_type=EventType.DEMO, agent_id="",
                    action="demo.tamper", outcome=Outcome.DENY,
                    reason=f"Simulated tamper of audit record {seq} by {principal.id}")
    await ws_manager.broadcast({"type": "control", "data": {"event": "tamper", "seq": seq}})
    return {"ok": True, "tampered_seq": seq}


@app.post("/admin/audit/untamper")
async def audit_untamper(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    """Undo the last simulated tamper, if one is still outstanding. The console
    calls this once on every login, so a stray page refresh mid-demo cannot
    leave a corrupted-looking record sitting in the log for whoever opens the
    console next. Gated on the universal view permission, not demo.run, so it
    self-heals no matter which role happens to be the one that reloads."""
    seq = S.audit.untamper()
    if seq is not None:
        _audit_operator(principal, event_type=EventType.DEMO, agent_id="",
                        action="demo.untamper",
                        reason=f"Simulated tamper of audit record {seq} reverted on page load")
        await ws_manager.broadcast({"type": "control", "data": {"event": "untamper", "seq": seq}})
    return {"ok": True, "reverted_seq": seq}


# --------------------------------------------------------------------------
# Demo control: scenarios and reset, so the stage needs no terminal
# --------------------------------------------------------------------------
class ScenarioBody(BaseModel):
    scenario: str


@app.get("/admin/demo/scenarios")
async def demo_scenarios(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    return {"demo_mode": S.config.demo_mode, "scenarios": demo_mod.SCENARIOS}


@app.post("/admin/demo/run")
async def demo_run(body: ScenarioBody,
                   principal: Principal = Depends(requires(auth_mod.P_DEMO))):
    if not S.config.demo_mode:
        raise HTTPException(status_code=404, detail="demo mode is off")
    if body.scenario not in demo_mod.SCENARIOS:
        raise HTTPException(status_code=404, detail="unknown scenario")
    _audit_operator(principal, event_type=EventType.DEMO, agent_id="",
                    action="demo.run",
                    reason=f"Scenario '{body.scenario}' started by {principal.id}")
    asyncio.create_task(demo_mod.run_scenario(body.scenario, S.gateway,
                                              broadcast_live))
    return {"ok": True, "scenario": body.scenario, "streaming": True}


@app.post("/admin/demo/reset")
async def demo_reset(principal: Principal = Depends(requires(auth_mod.P_DEMO))):
    """Truncate and reseed. Without this, aegis.db accumulated across rehearsals,
    so the KPIs on stage were stale and caps were partly consumed before the
    demo began."""
    if not S.config.demo_mode:
        raise HTTPException(status_code=404, detail="demo mode is off")
    S.store.reset_runtime()
    S.audit.reset()
    S.gateway.reset()          # also clears downstream provisioning state
    S.journeys.reset()
    S.incidents.reset()        # rolling denial windows, not just the incident table
    S.economics.reset()        # value, cost and blocked-value tallies
    S.control.reload()
    # The reset cleared revocations, so keys those revocations deactivated come
    # back too — otherwise a rehearsal quarantine would leave an agent's
    # signature dead on the next run with no revocation to explain it.
    for agent_id in list(S.policies):
        S.store.set_agent_keys_active(agent_id, True, by="demo-reset")
    S.authn.forget_agent_keys()
    S.spend = SpendTracker(S.config.fleet_daily_cap, S.store)
    S.gateway.spend = S.spend
    for acct in seed_accounts():
        S.store.save_account(acct)
    _audit_operator(principal, event_type=EventType.DEMO, agent_id="",
                    action="demo.reset",
                    reason=f"Runtime state reset by {principal.id} (identity and policy kept)")
    await ws_manager.broadcast({"type": "reset", "data": {"by": principal.id}})
    return {"ok": True, "state": admin_state()}


# --------------------------------------------------------------------------
# Live feed + dashboard
# --------------------------------------------------------------------------
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket, token: str = ""):
    """Authenticated. The socket used to push full admin state — every policy,
    cap and balance — to anyone who connected."""
    session = token or ws.cookies.get("aegis_session", "")
    principal = S.authn.operator_from_session(session)
    if principal is None or not principal.can(auth_mod.P_VIEW):
        await ws.close(code=4401)
        return
    await ws_manager.connect(ws)
    try:
        await ws.send_json({"type": "hello", "data": admin_state()})
        while True:
            await ws.receive_text()  # keepalive; clients don't need to send
    except WebSocketDisconnect:
        ws_manager.disconnect(ws)
    except Exception:
        ws_manager.disconnect(ws)


# FastAPI's FileResponse sets Last-Modified/ETag but no Cache-Control, so
# browsers fall back to heuristic caching and can silently keep serving a
# pre-edit copy of the console across reloads within the same session — which
# is exactly the wrong failure mode for a file that changes between rehearsals.
# The console shell is small; no-cache costs nothing and buys "reload always
# shows what's on disk." Vendored libraries (Tailwind, Chart.js, fonts) are
# static and cacheable, so they keep normal caching.
_NO_CACHE = {"Cache-Control": "no-cache, must-revalidate"}


@app.get("/")
def index():
    return FileResponse(FRONTEND / "index.html", headers=_NO_CACHE)


@app.get("/app.js")
def app_js():
    return FileResponse(FRONTEND / "app.js", media_type="application/javascript",
                        headers=_NO_CACHE)


@app.get("/logo.png")
def logo():
    return FileResponse(FRONTEND / "logo.png", media_type="image/png")


@app.get("/journey")
def journey_page():
    """The customer screen. Unauthenticated by design: the person looking at it
    is a prospect, not an operator, and the page can only reach its own journey."""
    return FileResponse(FRONTEND / "journey.html", headers=_NO_CACHE)


@app.get("/journey.js")
def journey_js():
    return FileResponse(FRONTEND / "journey.js", media_type="application/javascript",
                        headers=_NO_CACHE)


@app.get("/vendor/{name:path}")
def vendor(name: str):
    """Locally vendored Tailwind, Chart.js and fonts. Venue wifi always fails;
    the console must not depend on a CDN."""
    candidate = (FRONTEND / "vendor" / name).resolve()
    root = (FRONTEND / "vendor").resolve()
    if not str(candidate).startswith(str(root)) or not candidate.is_file():
        raise HTTPException(status_code=404, detail="not found")
    types = {".js": "application/javascript", ".css": "text/css",
             ".woff2": "font/woff2", ".woff": "font/woff"}
    return FileResponse(candidate, media_type=types.get(candidate.suffix,
                                                        "application/octet-stream"))


@app.get("/healthz", response_class=PlainTextResponse)
def healthz():
    return "ok"
