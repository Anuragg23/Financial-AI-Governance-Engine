# Aegis — Architecture

## Control plane + data plane

```
     AGENT FLEET (bearer token each)              OPERATOR CONSOLE (session + role)
  application · decisioning · fulfilment       policy · caps · feed · STOP · audit · export
  servicing · billpay · dispute · payroll             plus the CUSTOMER SCREEN at /journey
        │  every action = 1 governed request              │  WebSocket (live) + REST (admin)
        ▼                                                  ▼
 ┌──────────────────────  AEGIS GATEWAY  (FastAPI, one process)  ──────────────────────────────┐
 │                       auth.py — identity in, before anything else                            │
 │   agent token -> agent_id (the body is never trusted)   |   operator session -> role -> RBAC │
 │                                                                                              │
 │  POST /v1/agent/action  →  _run_gates(), fail-closed, one lock:                               │
 │    1. kill-switch on?     → DENY(halted)                                                     │
 │    2. agent revoked?      → DENY(revoked)                                                    │
 │    3. known agent?        → DENY(default-deny)                                               │
 │    4. FX normalize        → DENY(no rate)     ← every cap is compared in USD                 │
 │    5. policy allows?      → DENY(policy)      ← granular per-agent permissions               │
 │    6. downstreams ready?  → DENY(not ready)   ← the world, not the actor: card.activate       │
 │    7. caps + velocity ok? → DENY(cap/velocity)← per-txn, daily, per-MCC, fleet, attempts      │
 │    8. risk >= threshold?  → HOLD(pending approval)  ← human-in-the-loop, with a TTL          │
 │    9. else                → ALLOW + reserve + double-entry ledger posting                    │
 │                                                                                              │
 │  POST /admin/pending/{seq}/approve → THE SAME _run_gates(), steps 1-7, at release time       │
 │  EVERY outcome → hash-chained audit log (agent AND operator events) → WebSocket broadcast    │
 └───┬───────────┬────────────┬───────────┬──────────┬──────────┬──────────┬──────────┬────────┘
  auth.py  policy_engine  spend.py   control.py   risk.py    fx.py    audit.py   ledger.py
 (identity)    (PDP)   (caps/veloc) (kill/revoke) (scoring)  (USD)  (chain)   (balances)
                                     incidents.py (auto-quarantine)  simulate.py (what-if)
                    downstream.py (readiness)   journey.py (stage graph, HOLD pause/resume)
                    economics.py (value/cost/blocked-value observer, least privilege)
                              │  durable ▼
      store.py — SQLite (WAL): identity, sessions, policy versions, control state, spend,
      holds, counterparties, incidents, accounts, ledger, FX rates, checkpoints, audit chain
```

- **Data plane (PEP):** `gateway.py`. A single lock serializes each decision, so
  spend *check → reserve* is atomic. Fail-closed throughout: control-plane checks
  run first, an unknown agent is denied by default, an unknown currency is denied
  rather than guessed, and an action the audit log cannot record is not permitted.
- **Control plane:** identity and RBAC, the policy engine (PDP), spend accounting,
  kill switch / revocation, the incident engine, the audit log, and the operator
  API/dashboard.
- **One gate sequence, two entry points.** `_run_gates()` is called by the action
  path *and* the approval path. That is deliberate: when the approval path had
  its own shortcut into `spend.reserve`, a held payment could be released while
  the fleet was emergency-stopped, after the agent had been revoked, and past a
  fully consumed cap. Operator approval is a vote on risk, not an override of
  enforcement.
- **Nothing volatile.** Spend counters, the hold queue, counterparty history, the
  halt flag and the revocation set all live behind `store.py`. A crash loop used
  to be a way around the kill switch.

## Modules

| File | Responsibility |
|---|---|
| `gateway.py` | `_run_gates()`, the one ordered gate sequence, used by the action path and the approval path; HOLD lifecycle with TTL, escalation and auto-deny; idempotency. |
| `auth.py` | Agent tokens, operator sessions, the six-persona RBAC matrix, signed offline grants. Nothing else turns a credential into a principal. |
| `policy_engine.py` | Default-deny declarative evaluation; conditions; separation-of-duties; `validate_policy()` for write-time rejection. Engine-agnostic `evaluate()` — the OPA/Cedar swap point. |
| `spend.py` | Per-txn / per-agent-daily / per-MCC-daily / per-fleet caps + a rolling velocity window over attempts; atomic check + reserve; written through to the store. |
| `control.py` | Global emergency stop and per-agent revocation, read on every request, written through so both survive a restart. |
| `risk.py` | Transparent weighted risk score → HOLD above threshold; counterparty novelty from durable history. |
| `fx.py` | Currency normalization to USD. A missing rate denies; it never defaults. |
| `audit.py` | Append-only hash-chained log over agent and operator events; `verify_chain()` pinpoints tampering; checkpoints; export feeds. |
| `ledger.py` | Accounts and double-entry postings, plus the `RailAdapter` seam where a real payment rail attaches. |
| `incidents.py` | Deny-burst detection, incident lifecycle, auto-quarantine. |
| `economics.py` | An observer on the decision path, not a query over the audit table: per-agent value, cost, blocked value and binding-control histogram, rebuilt from the chain at startup. Also the least-privilege review (the grant diffed against every attempt observed). It sits off the hot path's critical section deliberately, because a per-agent aggregate recomputed on a once-a-second poll would be a self-inflicted latency problem in the one product whose headline number is enforcement latency. |
| `simulate.py` | Replays recorded traffic against a candidate policy and reports the decision delta before activation. |
| `demo.py` | In-console scenario runners, so the stage needs no terminal. |
| `store.py` | SQLite (WAL) persistence, 20 tables with a schema version — the Postgres swap point. |
| `main.py` | FastAPI: gateway endpoint, auth, admin/control API, audit API, WebSocket, serves the dashboard and its vendored assets. |

## Policy model (per agent, declarative)

```jsonc
{
  "agent_id": "billpay-agent",
  "allow": [{
    "action": "payment.send",
    "conditions": {
      "max_amount": 5000,
      "mcc_allowlist": ["utilities", "telecom", "saas"],
      "counterparty_allowlist": ["ConEd", "Verizon", "AWS", "Slack", "Datadog"],
      "time_window": "00:00-23:59",
      "velocity": { "max_count": 20, "per_seconds": 60 }
    }
  }],
  "deny_actions": [],
  "caps": {
    "per_txn": 5000,
    "daily": 50000,
    "per_mcc": { "utilities": 20000, "telecom": 15000, "saas": 25000 }
  },
  "sod_conflicts": ["payment.approve"],
  "version": 1,
  "updated_by": "seed"
}
```

Policies are versioned. A write stores a new version and activates it; a
*proposal* stores a version without activating it. `validate_policy()` rejects a
structurally broken policy on write rather than at request time: duplicate rules,
a malformed time window, a rule ceiling above the agent cap, a counterparty on
both lists, or a policy holding both sides of a separation-of-duties pair.

**Separation of duties, at two levels.**

*Between agents:* a global conflict matrix (`fraud.screen` ⊥ `credit.decision`,
`dispute.file` ⊥ `dispute.approve`, `payee.create` ⊥ `payment.approve`,
`payment.initiate` ⊥ `payment.approve`). The first pair is the one that matters
here: the agent that screens an applicant cannot be the agent that grants them
credit, so one compromised agent cannot approve its own fraudulent application. An agent holding one side and attempting
the other is denied, and a policy granting both is rejected when it is saved.

*Between humans:* the level that actually fires in production. The operator who
authors a policy cannot activate it, and the operator who authors the policy
governing an agent cannot release that agent's held payments. A risk officer
writes controls; an approver releases money; neither can do the other's job.

## Threat model (what each control stops)

| Threat | Control |
|---|---|
| Prompt injection makes an agent send an over-limit payment | Per-txn cap + per-agent daily cap |
| Compromised agent pays an attacker-controlled account | Counterparty allow/deny list |
| Data-exfil via a high-risk merchant category | MCC allow-list + high-risk-MCC risk points |
| Privilege escalation to an ungranted action | Default-deny; action must be explicitly granted |
| Toxic-combination fraud (create payee → approve payment) | Separation of duties |
| "Slow drain" many small payments | Rolling velocity limit + daily cap |
| A model update turns the whole fleet unsafe | Global emergency stop (one button) |
| Insider edits the audit trail to hide activity | Hash-chained log; verification detects + localizes tampering |
| A large but legitimate-looking transfer | Risk score → human-in-the-loop HOLD |
| One agent claiming another agent's authority | Identity derived from a bearer token; the body's `agent_id` is discarded |
| A compromised agent calling the control plane to widen its own policy | Operator sessions and the role matrix on every admin route |
| A negative amount run backwards through a spend counter | Non-negative, finite, bounded amounts at the model boundary |
| Foreign currency used to walk past a USD ceiling | FX normalization before every cap comparison; a missing rate denies |
| A token warm-up payment to shed the novelty penalty | Counterparty established only on count, value and age together |
| Free reconnaissance with denied probes | Velocity counts attempts, and a denial burst opens an incident and quarantines the agent |
| Releasing a held payment past a stop, revocation or cap | The approval path re-runs every gate at release time |
| Restarting the process to clear a halt or a revocation | Control state and revocations are durable |
| A payment executed twice by a retry | Idempotency keys on the action |
| A stored payload in an agent field executing in the operator console | Every interpolated field is written as text, never markup |
| The PEP itself being unavailable | Agents fail closed; a bounded, signed offline grant is the only alternative authority, and it is reconciled into the chain |

## Latency and concurrency, honestly

Per-action overhead is **p50 ~0.7 ms** on the full allow path, including FX
normalization, the durable audit write and the ledger posting. The pure
policy + spend + risk decision is tens of microseconds; SQLite is most of the
rest. Reproduce it from the console's Benchmark button or `agents/benchmark.py`.

Two things are worth stating rather than hiding:

**The engine is single-threaded by design.** One lock serializes every decision
so check-and-reserve is atomic, which means the sequential number above is the
honest one and concurrent p99 degrades under a burst: 32 in-flight requests
queue behind that lock. `decide()` now runs off the event loop
(`run_in_threadpool`), so a burst of decisions no longer blocks the WebSocket
feed and the admin API — before that fix the operator lost visibility exactly
when volume spiked, which is the worst possible failure ordering.

**Scaling is horizontal, not vertical.** Multiple stateless gateway workers
behind a load balancer, sharing Redis counters and a Postgres or streaming audit
sink. Both are the swap points named in the README; neither changes the pipeline.

Two things were found by benchmarking and fixed rather than explained away: a
single SQLite connection shared across threadpool workers returned
partially-populated rows under load (each thread now owns its connection), and
the per-request incident lookup plus Starlette's `BaseHTTPMiddleware` together
cost more than the entire enforcement pipeline.
