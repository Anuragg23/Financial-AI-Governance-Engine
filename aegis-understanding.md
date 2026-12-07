# Aegis: Complete Understanding

Everything about the product, the architecture, every agent, every control, the
database, the credentials, the codebase, and how to run it. One file.

Written against the working tree on 2026-08-15. Line references point at real
files; if a line moved, the symbol name still finds it.

---

## Table of contents

1. [What Aegis is](#1-what-aegis-is)
2. [The three surfaces](#2-the-three-surfaces)
3. [Architecture](#3-architecture)
4. [The enforcement pipeline, gate by gate](#4-the-enforcement-pipeline-gate-by-gate)
5. [The policy model](#5-the-policy-model)
6. [Separation of duties (SoD)](#6-separation-of-duties-sod)
7. [Spend caps and velocity](#7-spend-caps-and-velocity)
8. [Risk scoring and the HOLD lifecycle](#8-risk-scoring-and-the-hold-lifecycle)
9. [Downstream readiness](#9-downstream-readiness)
10. [The audit chain](#10-the-audit-chain)
11. [Money: accounts, ledger, rail adapter](#11-money-accounts-ledger-rail-adapter)
12. [Incidents and auto-quarantine](#12-incidents-and-auto-quarantine)
13. [Identity, secrets and API keys](#13-identity-secrets-and-api-keys)
14. [Every agent in detail](#14-every-agent-in-detail)
15. [The agent runtime and task queue](#15-the-agent-runtime-and-task-queue)
16. [The journey engine](#16-the-journey-engine)
17. [Economics and the agent dossier](#17-economics-and-the-agent-dossier)
18. [The database](#18-the-database)
19. [Why this is production grade, and where it is not](#19-why-this-is-production-grade-and-where-it-is-not)
20. [Configuration reference](#20-configuration-reference)
21. [API reference](#21-api-reference)
22. [Frontend](#22-frontend)
23. [Tests](#23-tests)
24. [Deployment](#24-deployment)
25. [Threat model](#25-threat-model)
26. [Performance](#26-performance)
27. [Known issues and roadmap](#27-known-issues-and-roadmap)
28. [File map](#28-file-map)
29. [USER GUIDE: every step](#29-user-guide-every-step)
30. [Glossary](#30-glossary)

---

## 1. What Aegis is

Aegis is a governance control plane for fleets of financial AI agents. Every
action an agent wants to take is an HTTP request to a Policy Enforcement Point
(PEP). The PEP decides ALLOW, DENY or HOLD in under a millisecond, records the
decision in a hash-chained audit log, and moves money only on ALLOW.

Built for the Amex Hackathon 2026 challenge "Governance Layer for Financial
Agents".

**The one-line difference.** Most agent-safety tooling observes and alerts after
the fact. Aegis sits in front: the bad action never happens, because the agent
has no path to the money except through the gateway.

**The problem it exists for.** One agent with a payment tool is a contained
risk. A fleet of them, sharing rails and running unattended, is a systemic one.
A prompt injection, a bad model update, or one compromised worker can move real
money at machine speed. What makes deployment defensible is the control plane:
least-privilege permissions, hard budget ceilings, an instant kill switch, and a
record a regulator can verify.

**The seven things it does.**

| # | Capability | Where it lives |
|---|---|---|
| 1 | Granular per-agent permissions, default-deny | `backend/policy_engine.py` |
| 2 | Real-time spend caps: per-txn, per-agent-daily, per-MCC-daily, fleet-daily, velocity | `backend/spend.py` |
| 3 | Revocation plus a global kill switch, both durable | `backend/control.py` |
| 4 | Tamper-evident action log covering agents and operators | `backend/audit.py` |
| 5 | Operator console with six role-gated personas | `frontend/index.html`, `frontend/app.js` |
| 6 | Downstream readiness gating (the control that protects the customer) | `backend/downstream.py` |
| 7 | The agent dossier: authority, behaviour, economics, blast radius | `backend/economics.py`, `backend/journey.py` |

---

## 2. The three surfaces

Aegis is one process serving three audiences, and the link between them is what
makes it a control plane rather than a dashboard.

**The customer screen (`/journey`).** A prospect fills in a real application
form (identity, address, employment, income, requested line) and watches nine
stages carry them to an active card. Unauthenticated by design: the person
looking at it is a prospect, not an operator. It can only reach its own journey
through an unguessable id, and the payload carries only what an applicant is
entitled to see (`Journey.public`, `backend/journey.py:245`).

**The operator console (`/`).** Sign-in with one of six personas. KPIs, agent
fleet cards, live decision feed, backend-writes log, HITL approvals, incidents,
account balances, audit table with verify and export, governance config,
per-agent policy editor with versions and what-if simulation, emergency stop.

**The agent fleet.** Real worker processes (`agents/fleet.py`,
`agents/worker.py`), one per agent, each holding its own bearer token, each
claiming tasks and submitting actions over authenticated HTTP.

**The link.** A HOLD on the console pauses the applicant on a review screen. An
operator clicking Approve resumes them roughly a second later. A quarantine on
the console means the customer's autopay step is handed to a person. That
consequence chain is the demo and the product.

---

## 3. Architecture

### 3.1 Topology

```
   AGENT FLEET (one bearer token each)            OPERATOR CONSOLE (session + role)
 application · decisioning · fulfillment       policy · caps · feed · STOP · audit
 servicing · billpay · dispute · payroll            CUSTOMER SCREEN at /journey
        |  every action = 1 governed request            |  WebSocket + REST
        v                                               v
 +---------------------  AEGIS GATEWAY (FastAPI, one process)  ---------------------+
 |  auth.py: identity resolved before anything else                                  |
 |    agent token -> agent_id (body never trusted)  |  session -> role -> RBAC        |
 |                                                                                   |
 |  POST /v1/agent/action -> _run_gates(), fail-closed, under one lock                |
 |    1 kill switch  2 revocation  3 identity  4 FX  5 policy  6 readiness            |
 |    7 caps + velocity  8 risk -> HOLD  else ALLOW + reserve + ledger post           |
 |                                                                                   |
 |  POST /admin/pending/{seq}/approve -> THE SAME _run_gates() at release time        |
 |  every outcome -> hash-chained audit -> WebSocket broadcast                        |
 +----+---------+----------+----------+---------+---------+---------+---------+------+
   auth  policy_engine  spend    control    risk      fx      audit    ledger
                        incidents · downstream · journey · tasks · economics · simulate
                                        |  durable v
        store.py: Postgres (prod) or SQLite (dev), 22 tables, append-only migrations
```

### 3.2 Module map

| File | Lines | Responsibility |
|---|---:|---|
| `backend/main.py` | 1463 | FastAPI app: every endpoint, auth dependencies, WebSocket, rate limits, static serving, app state wiring. |
| `backend/gateway.py` | 477 | The PEP. `_run_gates()` (the one ordered gate sequence), `decide()`, HOLD lifecycle, idempotency, commit on ALLOW. |
| `backend/policy_engine.py` | 211 | The PDP. Default-deny evaluation, conditions, SoD, `validate_policy()` for write-time rejection. |
| `backend/models.py` | 393 | Every pydantic model. Validation here is a control, not hygiene. |
| `backend/store.py` | 1307 | Persistence. SQLite and Postgres behind one interface, versioned migrations, task queue, demo reset. |
| `backend/audit.py` | 239 | Hash-chained append-only log, verification, checkpoints, tamper simulation. |
| `backend/auth.py` | 281 | Agent tokens, operator sessions, PBKDF2 passwords, the RBAC matrix, signed offline grants. |
| `backend/spend.py` | 210 | Five kinds of counter, atomic check then reserve, write-through durability. |
| `backend/control.py` | 102 | Emergency stop and per-agent revocation, both durable. |
| `backend/risk.py` | 109 | Transparent weighted 0 to 100 score, counterparty novelty from durable history. |
| `backend/fx.py` | 157 | USD normalization, live refresher with last-known-good fallback, `MissingRate` denies. |
| `backend/downstream.py` | 152 | The seven downstream systems and per-subject readiness. |
| `backend/journey.py` | 612 | Stage graph, prerequisite checks read back from the chain, HOLD pause and resume, blast radius. |
| `backend/tasks.py` | 79 | Task queue vocabulary shared by the engine, the API and the workers. |
| `backend/economics.py` | 435 | Value, cost, blocked value, binding-control histogram, least-privilege review, the two flags. |
| `backend/incidents.py` | 133 | Deny-burst detection, incident lifecycle, auto-quarantine. |
| `backend/ledger.py` | 144 | Accounts, double-entry postings, the `RailAdapter` seam. |
| `backend/pricing.py` | 43 | Model token prices, so agent cost is measured rather than assumed. |
| `backend/config.py` | 134 | Every environment variable in one place, plus `assert_boot_safe()`. |
| `backend/seed.py` | 280 | The fleet, their policies, caps, operators, accounts, tokens. |
| `backend/simulate.py` | 126 | What-if replay of recorded traffic against a candidate policy. |
| `backend/demo.py` | 348 | Seven in-console rehearsal scenarios, gated behind demo mode. |
| `agents/runtime.py` | 258 | The worker loop and the Claude tool-use turn. |
| `agents/fleet.py` | 52 | Launch all seven workers, one thread each. |
| `agents/worker.py` | 29 | One worker, for per-process deployment. |
| `agents/rogue.py` | 76 | The prompt-injected servicing agent, over HTTP with a real token. |
| `agents/benchmark.py` | 107 | Sequential and concurrent latency benchmark, writes `docs/benchmark-results.json`. |
| `agents/_client.py` | 71 | Shared HTTP helper for the scripted agents. |

### 3.3 Two design decisions worth knowing

**One gate sequence, two entry points.** `Gateway._run_gates()` is called by
`decide()` and by `approve_pending()`. When the approval path had its own
shortcut into `spend.reserve`, a held payment could be released while the fleet
was emergency-stopped, after the agent had been revoked, and past a fully
consumed cap. Operator approval is a vote on risk, never an override of
enforcement (`backend/gateway.py:379`).

**Nothing that matters is process-local.** Spend counters, the hold queue,
counterparty history, the halt flag, the revocation set, downstream readiness
and journeys all live behind `store.py`. Before that, a crash loop was a way
around the kill switch.

---

## 4. The enforcement pipeline, gate by gate

Entry point: `POST /v1/agent/action` (`backend/main.py:462`), which resolves
identity from the token, then calls `Gateway.decide` on a threadpool so a burst
of decisions never blocks the WebSocket feed.

### 4.1 Before the gates

| Step | What happens | Why |
|---|---|---|
| Rate limit | Token bucket per agent: capacity 600, refill 300/s | One noisy client stalls only itself |
| Identity override | `req.agent_id = agent_id` from the token | The body's `agent_id` is discarded, always |
| Idempotency | `store.find_idempotent(request_id, agent_id)` returns the cached decision with `replayed: true` | A retry never charges twice |
| Hold expiry | `expire_holds(now)` | Escalate at half TTL, auto-deny at TTL |
| Attempt recorded | `spend.record_attempt(agent_id, now)` | Velocity counts attempts, so denied probes are not free reconnaissance |

Everything from here runs under one `threading.RLock`, which is what makes
check-and-reserve atomic.

### 4.2 The gates, in order

| # | Gate | Denies when | Failure mode |
|---|---|---|---|
| 1 | `emergency_stop` | `control.is_halted()` | Fail closed, first, before any policy is even loaded |
| 2 | `revocation` | agent in the revoked set | Fail closed |
| 3 | `identity` | no policy exists for this agent id | Default-deny. A newly registered agent has an empty policy and can do nothing |
| 4 | `fx_normalize` | no rate for the currency (`MissingRate`) | Denies, never guesses. Every later comparison uses the USD figure |
| 5 | `policy` | explicit deny, SoD conflict, no matching allow rule, or a failed condition | Default-deny, first failed condition is the stated reason |
| 6 | `downstream_ready` | a required system has not reported ready for this subject | Ordered after policy and before spend on purpose: an action that cannot legally happen must never consume budget |
| 7 | `spend` | per-txn, agent daily, per-MCC daily, fleet daily, or velocity | Checked in that order, first failure wins |
| 8 | `risk_score` | never denies | Advisory. `score >= config.risk_threshold` and `hitl_enabled` turns ALLOW into HOLD |

Gate 5 internally runs: explicit deny list, then SoD, then grant lookup, then
conditions (`max_amount`, `mcc_allowlist`, `counterparty_denylist`,
`counterparty_allowlist`, `time_window`).

### 4.3 On ALLOW (`_commit_allow`, `backend/gateway.py:244`)

1. If the action is `downstream.provision`, mark that system ready for the
   subject. Readiness only ever flips as a consequence of an ALLOWed, audited
   action. An agent cannot self-certify.
2. `spend.reserve()`: agent daily, fleet daily, MCC daily, agent-MCC daily, plus
   the allow window, all written through to the store.
3. `store.record_counterparty()`: count, total, first seen, last seen. This is
   what the novelty check reads.
4. `ledger.post_payment()`: settle through the rail adapter, then book a
   double-entry posting referencing the audit sequence. Zero-value actions post
   nothing.

### 4.4 The audit write is itself a gate

`_finalize()` appends to the chain before returning. If the durable write
raises, the outcome is rewritten to DENY with reason "Audit log unavailable,
failing closed", a `audit_durability` check is appended, and the failure is
printed to stderr with the intended outcome. An action Aegis cannot record is an
action Aegis does not permit (`backend/gateway.py:138`).

### 4.5 After the decision

- `incidents.record_decision()`: a DENY feeds the rolling burst window.
- `economics.record()`: value, cost, latency, binding control.
- `store.save_idempotent()`: the response is cached against the request id.
- `broadcast_live()`: the decision goes out over the WebSocket, enriched with
  the audit record's hash and any ledger postings booked under its sequence,
  including resulting balances. The console's backend-writes panel renders those
  verbatim, so the audience sees database changes and not a narration of them
  (`backend/main.py:212`).

---

## 5. The policy model

Declarative, per agent, Cedar/OPA-inspired. `evaluate()` is deliberately
engine-agnostic so OPA or Cedar can be dropped in behind it without touching the
gateway.

### 5.1 Shape

```jsonc
{
  "agent_id": "billpay-agent",
  "name": "Bill Pay Agent",
  "description": "Pays the cardmember's statement and recurring vendor invoices.",
  "allow": [{
    "action": "payment.send",
    "conditions": {
      "max_amount": 5000,
      "mcc_allowlist": ["card_statement", "utilities", "telecom", "saas"],
      "counterparty_allowlist": ["Amex Card Services", "ConEd", "Verizon", "AWS", "Slack", "Datadog"],
      "counterparty_denylist": null,
      "time_window": "00:00-23:59",
      "velocity": { "max_count": 20, "per_seconds": 60 },
      "requires_ready": null
    }
  }],
  "deny_actions": [],
  "caps": {
    "per_txn": 5000,
    "daily": 50000,
    "per_mcc": { "card_statement": 25000, "utilities": 20000, "telecom": 15000, "saas": 25000 }
  },
  "sod_conflicts": ["payment.approve"],
  "version": 3,
  "updated_at": 1755250000.0,
  "updated_by": "risk"
}
```

### 5.2 Every condition

| Condition | Type | Compared against | Notes |
|---|---|---|---|
| `max_amount` | float >= 0 | FX-normalized USD | Per-action ceiling, tighter than the cap |
| `mcc_allowlist` | list of strings | `req.mcc` | Membership test. Absent means unconstrained |
| `counterparty_allowlist` | list | `req.counterparty` | Absent means unconstrained |
| `counterparty_denylist` | list | `req.counterparty` | Explicit block, evaluated before the allowlist |
| `time_window` | `"HH:MM-HH:MM"` local | wall clock derived from the passed `now` | Wraps midnight correctly. A malformed window is a FAILED check, never a skipped one |
| `velocity` | `{max_count, per_seconds}` | attempt count in the window | Enforced in `spend.py`, not here, because it needs historical state |
| `requires_ready` | list of system names | the readiness registry for this subject | Asks about the world, not the actor |

### 5.3 Write-time validation (`validate_policy`)

A policy is rejected on save if any of these hold. Every one of them was a
control that used to look present and silently never run.

| Rejection | Reason |
|---|---|
| Holds both sides of an SoD pair | The conflict can never be stored, so it cannot be discovered at request time |
| `time_window` does not parse | A typo used to disable the control silently |
| `requires_ready` names an unknown system | A control that can never pass, so a card would never activate |
| A counterparty on both allowlist and denylist | Ambiguous intent |
| `max_amount` above the agent `per_txn` cap | A rule ceiling above the cap is dead |
| `per_txn` above `daily` | Structurally impossible |
| Duplicate allow rule for one action | First match wins, so the second is dead |
| Action both allowed and denied | Ambiguous |
| Non-finite or negative per-MCC cap | Numeric attack surface |

### 5.4 Versions, proposals, rollback

- `PUT /admin/policy/{agent}` stores a new version and activates it. Needs
  `policy.write` (risk officer or admin).
- `POST /admin/policy/{agent}/propose` stores a version without activating it.
  Needs `policy.propose` (agent owner or admin).
- `POST /admin/policy/{agent}/activate/{version}` refuses if the activator is
  the author, unless they are admin. Human separation of duties.
- `POST /admin/policy/{agent}/rollback/{version}` re-activates an old version.
- `POST /admin/policy/{agent}/simulate` replays recorded traffic against the
  candidate and reports the delta before anything changes.

### 5.5 Simulation, and what it does not claim

`simulate_policy` (`backend/simulate.py`) replays the recorded request stream
for one agent through the candidate policy, rebuilding spend counters and
counterparty history as it goes, and reports per-outcome counts, transitions
(`ALLOW->DENY` and so on), total newly blocked USD, and up to 20 examples.

Two caveats it prints with every result:

- Emergency stop and revocations are not replayed. They were operator decisions
  at the time, not properties of the policy under test.
- Counterparty history is rebuilt from the replayed window only, so
  relationships older than the window read as novel.

---

## 6. Separation of duties (SoD)

SoD is the control that stops toxic combinations: one actor holding both halves
of a transaction. Aegis enforces it at three points and at two levels.

### 6.1 The agent-level matrix

`SOD_PAIRS` in `backend/policy_engine.py:25`:

| Pair | What it stops |
|---|---|
| `payee.create` ⊥ `payment.approve` | Create a payee, then approve paying it |
| `payment.initiate` ⊥ `payment.approve` | Initiate and approve the same payment |
| `fraud.screen` ⊥ `credit.decision` | The agent that screens an applicant granting them credit. Without it, one compromised agent approves its own fraudulent application end to end and every individual action looks legitimate |
| `dispute.file` ⊥ `dispute.approve` | Open a dispute and rule on it |

### 6.2 Three enforcement points

1. **On policy write.** `sod_violations()` lists every conflicting pair the
   agent would hold, and `validate_policy()` turns it into a 422. A policy
   holding both sides can never be stored.
2. **On every request.** `sod_conflict()` runs inside `evaluate()`, before the
   grant lookup. If an agent is granted one side and attempts the other, DENY
   with `separation_of_duties` as the failed check. This covers a policy that
   predates the matrix.
3. **Between humans.** Two separate rules in `main.py`:
   - `activate_policy` refuses when `candidate.updated_by == principal.id` and
     the principal is not admin. The author of a version cannot activate it.
   - `_sod_block_for_hold` refuses an approval when the approver last authored
     the active policy for that agent. Whoever writes the controls for an agent
     does not release that agent's money.

### 6.3 The human-level version is the one that fires in production

The role matrix is the practical SoD. A risk officer writes policy and sets caps
but has no `approval.decide`. An approver releases held payments and has no
`policy.write`. A fleet operator can stop the world and quarantine an agent but
can touch neither policy nor money. An auditor can read, verify and export, and
mutate nothing at all. See §13.3 for the full matrix.

### 6.4 Per-agent declarations

Each seeded policy also carries `sod_conflicts`, a display copy of what that
agent is barred from. `application-agent` shows `["credit.decision"]`,
`decisioning-agent` shows `["fraud.screen"]`, `dispute-agent` shows
`["dispute.approve"]`. The console renders these on the agent card so the
constraint is visible without opening the policy.

---

## 7. Spend caps and velocity

`backend/spend.py`. Five counters, all USD, all atomic under the gateway lock,
all written through to the store.

| Counter | Scope | Source |
|---|---|---|
| `cap_per_txn` | one action | `policy.caps.per_txn` |
| `cap_agent_daily` | agent, rolling calendar day | `policy.caps.daily` |
| `cap_mcc_daily` | agent x merchant category, per day | `policy.caps.per_mcc[mcc]` |
| `cap_fleet_daily` | whole fleet, per day | `GovernanceConfig.fleet_daily_cap` (default 3,000,000) |
| `velocity` | agent, rolling seconds window | the matched rule's `velocity` |

Three properties that were bugs before they were features:

1. **Every figure is USD.** Callers pass the FX-normalized amount, so 5,000 KWD
   (about $16,300) can no longer slide past a $5,000 ceiling.
2. **Per-MCC ceilings are enforced, not merely counted.** A cap of `0` for a
   category is a hard block on it.
3. **Velocity counts attempts, not allows.** A denied request costs velocity
   budget. Before that, an attacker ran unlimited free reconnaissance while the
   rate control read zero.

**Durability.** Counters live in memory for the hot path and are written to
`spend_ledger` on every reserve. A restart reloads the current day
(`_load_day`), and `rehydrate_velocity()` rebuilds the rolling windows from the
last five minutes of audit records at boot, so a restart is not a free rate
limit reset.

**Day rollover.** `_roll()` compares `time.strftime("%Y-%m-%d")` on every check
and reload from the store on change.

**Production swap point.** This module is the seam for Redis atomic counters.
The interface (`check`, `reserve`, `snapshot`) does not change.

---

## 8. Risk scoring and the HOLD lifecycle

### 8.1 The score

`backend/risk.py`. Transparent and weighted, 0 to 100, with every factor named
in the decision trace.

| Factor | Points | Trigger |
|---|---:|---|
| `amount_ratio` | 0 to 45 | proportion of the agent's per-txn ceiling |
| `large_transfer` | 15 | amount_usd >= 200,000 |
| `novel_counterparty` | 25 | the counterparty is not established |
| `velocity_pressure` | 0 to 20 | proportion of velocity budget used |
| `high_risk_mcc` | 20 | mcc in {gambling, crypto, wire_intl, cash_advance, money_transfer} |
| `off_hours` | 10 | local hour < 6 or >= 20, derived from the passed clock |

Seeded threshold is **65** (`seed_config()`), not the model default of 75,
because this fleet sits in front of a customer: a provisional credit near its
ceiling to a cardmember with no history should reach a human, and at 75 it did
not.

### 8.2 Counterparty novelty, and the attack it closes

Novelty used to be "have I seen this string before", populated from allows. A $1
warm-up payment made a $248,000 transfer look familiar and dropped it under the
threshold. Two requests defeated human-in-the-loop.

A counterparty is now established only when all three hold, read from durable
history (`counterparties` table):

- at least `novelty_min_payments` prior payments (default 3)
- at least `novelty_min_total_usd` prior volume (default 5,000)
- the relationship is at least `novelty_min_age_seconds` old (default 86,400)

### 8.3 The HOLD lifecycle

| Event | Effect |
|---|---|
| `score >= threshold` and `hitl_enabled` | Outcome HOLD, a `Hold` row saved with `created_at`, `escalates_at` (TTL/2), `expires_at` (TTL, default 900s) |
| Half TTL passes | Status ESCALATED, audit event `hold.escalated` under the system actor |
| Full TTL passes | Status EXPIRED, auto-denied, audit event `hold.expired`, economics resolves the hold as a DENY |
| Operator approves | The full gate sequence re-runs at release time. If anything now fails, status REFUSED and the outcome is DENY with reason "Approval by X refused at release: ..." |
| Operator rejects | Status REJECTED, outcome DENY |

Holds are durable. `Gateway.__init__` rehydrates open holds from the store, so a
restart does not silently empty the approval queue. Before that, a hold nobody
acted on sat in memory forever and vanished on restart, which is an unbounded
implicit approval queue with no owner.

---

## 9. Downstream readiness

The fourth question Aegis asks. Every other control asks about the actor: may
you do this, can you afford it, how risky does it look. Readiness asks about the
world: are the systems this action depends on actually live.

**The failure it prevents.** A card that activates before the authorization host
holds its credit line produces a declined first swipe. No permission model
catches that: the agent had every right to activate the card, and the action
moved no money. It is still the worst possible first experience of a card. This
is the only gate here where a DENY protects the customer rather than the bank.

**The seven systems** (`DOWNSTREAM_SYSTEMS`, with the customer-visible cost of
each being missing):

| Key | If the card goes live without it |
|---|---|
| `card_production` | No physical card |
| `network_provisioning` | Authorization network does not know the PAN, every swipe declines |
| `credit_line_loaded` | Credit line not posted to the authorization host, declines on funds |
| `wallet_token` | Apple/Google Pay fails |
| `rewards_enrollment` | Points silently not earned |
| `statement_cycle` | No statement, so no autopay |
| `fraud_profile` | False declines on normal spend |

`card.activate` carries `requires_ready` for all seven in the fulfillment
agent's policy.

**How a system becomes ready.** Only through an ALLOWed `downstream.provision`
action naming it, committed through the full pipeline. The readiness flip is a
consequence of an audited decision, which is what keeps the gate from being
self-certified by the agent it constrains.

**Subject scoping.** State is per subject, and the subject is the journey id, so
two applicants provision independently and one applicant's finished setup cannot
activate another's card. Fallback subject is `agent:{agent_id}` so an action
outside a journey still fails closed.

**Durability.** `downstream_readiness` table, keyed on (subject, system). A
restart mid-activation keeps a half-provisioned card exactly where it was.

**Named gap.** The subject comes from `metadata.journey_id`, which the agent
asserts. An agent could point at another applicant's fully provisioned journey
to slip an activation through. The production answer is a signed stage token
minted by the orchestrator; the current build keeps the field and records it in
the chain, so the mismatch is at least detectable after the fact. This is
documented in the module header rather than hidden.

---

## 10. The audit chain

`backend/audit.py`. Append-only and hash-chained. Each record embeds the
previous record's hash, and its own hash covers its content plus that previous
hash, so altering any past record breaks every hash after it.

### 10.1 What the hash covers

19 fields, sorted keys, compact JSON separators, SHA-256:

```
seq, timestamp, actor_type, actor_id, event_type, agent_id, action, amount,
currency, amount_usd, counterparty, mcc, outcome, reason, policy_id,
policy_version, risk_score, request_id, prev_hash
```

Deliberately **not** covered: `model`, `input_tokens`, `output_tokens`,
`token_cost_usd`. The chain proves what was decided; token telemetry says what
the agent spent to ask. Mixing the two would let a metering change invalidate a
decision record.

Genesis hash is 64 zeros.

### 10.2 The chain covers the control plane too

Every record carries `actor_type` (agent, operator, system) and `event_type`:

| `event_type` | Examples |
|---|---|
| `decision` | An agent action was decided |
| `control` | Emergency stop, resume, revoke, restore, checkpoint, export, agent register/rotate/deactivate |
| `policy` | Policy activated, proposed, rolled back, config changed, offline grant issued |
| `approval` | Hold approved, rejected, escalated, expired |
| `auth` | Login, logout, failed login (with the client host) |
| `incident` | Incident opened, acknowledged, closed |
| `demo` | Scenario run, runtime reset, simulated tamper |

Before this, an auditor could see every invoice an agent paid and nothing about
who raised the fleet cap or released a held payment, which is the half a
regulator actually cares about.

### 10.3 Verification, checkpoints, export

- `verify_chain()` re-reads every record **from the database**, not memory, and
  walks the chain. It returns `ok`, `broken_seq`, a human detail naming whether
  the break is a `prev_hash` mismatch or a content-hash mismatch, and the count.
- `checkpoint()` freezes the current head (seq plus root hash) into
  `chain_checkpoints`. Publishing these externally is the documented production
  step that makes a wholesale rewrite detectable, not just a lazy edit.
- `GET /audit/export` produces JSON (filters, record count, chain verification
  result, chain head, every checkpoint, all records) or CSV. Export is itself
  audited under the exporting operator's name.

### 10.4 Tamper simulation

`POST /admin/audit/tamper` (demo mode only, `demo.run` permission) inflates the
amount on the most recent ALLOW by 999,999 without recomputing its hash, in both
the database and the in-memory copy. `Verify integrity` then reports the exact
sequence number. The in-memory update matters: previously only SQLite was
written while the dashboard rendered from memory, so the most dramatic beat in
the demo visibly did nothing.

### 10.5 Serving

The last 2,000 records are kept hot in a deque for the feed and the audit table.
The durable copy is the source of truth and is what verification re-reads.
`counts()` aggregates in SQL and degrades to zeros rather than raising, because
one unexpected outcome value used to take down every dashboard panel at once.

---

## 11. Money: accounts, ledger, rail adapter

`backend/ledger.py`. An ALLOW moves a balance. A DENY moves nothing, and the
balance on screen is the evidence.

### 11.1 Seeded accounts

| Account | Opening balance | Used by |
|---|---:|---|
| `card-exposure` | 40,000,000 | decisioning-agent (an approved application is new credit exposure, not a payment) |
| `operating` | 8,000,000 | billpay-agent, and the default |
| `payroll` | 3,000,000 | payroll-agent |
| `goodwill-reserve` | 250,000 | servicing-agent |
| `dispute-reserve` | 2,000,000 | dispute-agent |
| `payroll-account` | 900,000 | corporate track |

External counterparties get a stub account created on first use, id
`ext:<slugified-name>`.

### 11.2 Posting rules

- Zero-value actions post nothing (liveness pings, identity checks, payee
  creation).
- Settle first, book second. `RailAdapter.settle()` is called before any balance
  moves, and its result gates the posting. If the rail declines, the decision
  stays ALLOWed and recorded but nothing is shown as settled, which is the whole
  point of a ledger.
- Settlement is idempotent on `reference`, which is `aegis-{audit_seq}`. A
  retried post returns the first settlement rather than paying twice.
- Reversal is an entry, never an edit. The original stays in the ledger because
  that is what an auditor needs.

The mock adapter is `mock-core-bank` and settles instantly. A real sandbox or
core-banking connector implements the same interface, async and genuinely
fallible.

---

## 12. Incidents and auto-quarantine

`backend/incidents.py`. A control plane that can see an attack and cannot
respond to it is a dashboard.

| Signal | Threshold | Response |
|---|---|---|
| `deny_burst` | `deny_burst_threshold` denials (default 10) inside `deny_burst_window_seconds` (default 60) for one agent | Open an incident, and if `auto_quarantine_enabled`, revoke the agent immediately under actor `aegis-incident-engine` |
| `auth_failures` | 10 failed authentications in 60 seconds, fleet-wide | Open an incident. No quarantine, because the failures are by definition not attributable to an authenticated agent |

Both are written to the audit chain under the system actor with the incident id
and the detail. Duplicate suppression: if an open incident of the same kind
already exists for that agent, no new one is opened, so the chain is not spammed.

`on_incident` is a callback wired at startup to push the open-incident list over
the WebSocket, so an incident opened inside a decision on a worker thread
reaches the console immediately without polling the incident table per request.

Lifecycle: OPEN, ACKNOWLEDGED, CLOSED. Acknowledge and close need
`incident.manage` (fleet operator or admin), and both are audited.

`reset()` clears the rolling denial windows as well as the table. Without that,
rehearsing twice inside a minute quarantined the agent on its second attempt and
every later attack reported "revoked" instead of the control that actually stops
it, which silently removed the defence-in-depth beat from the demo.

---

## 13. Identity, secrets and API keys

### 13.1 Two populations, kept structurally apart

**Agents** present a bearer token. The `agent_id` every downstream control uses
is derived from that token by `Authenticator.agent_from_token`, never read from
the request body. Before this existed, any caller could put `treasury-agent` in
a JSON field and inherit a 12x larger ceiling with no credential at all.

**Operators** log in and receive a session token carrying a role. The entire
admin surface requires one, so a compromised agent cannot rewrite its own
policy, raise the fleet cap, resume a halted fleet or approve its own hold.

### 13.2 How secrets are stored

| Secret | Storage | Algorithm |
|---|---|---|
| Agent token | `agents.token_hash` | HMAC-SHA256 under the server pepper. Plaintext returned exactly once, at issue |
| Operator session | `sessions.token_hash` | HMAC-SHA256 under the pepper, 8 hour TTL, `httponly` `samesite=strict` cookie plus bearer support |
| Operator password | `operators.password_hash` | PBKDF2-HMAC-SHA256, 120,000 rounds, 16-byte per-user salt concatenated with the pepper |
| Offline grant | `offline_grants.grant_json` | HMAC-SHA256 signature over the canonical envelope |

`AEGIS_SECRET` is the pepper for all four. It is read through `config.secret()`
and must not live in the database, because it signs credentials. A malformed
stored password hash returns False rather than raising, so it can never
authenticate.

The agent token digest cache holds successful lookups only, so an invalid token
still costs a database read and cannot be used to probe cheaply. Issuing,
rotating or deactivating a token clears the cache immediately, which is what
makes rotation take effect without a restart.

### 13.3 The RBAC matrix

Fourteen permissions, six roles. A role that lacks a permission cannot reach the
endpoint, and the 403 body tells the operator exactly what their role can do.

| Permission | agent_owner | risk_officer | fleet_operator | approver | auditor | admin |
|---|:-:|:-:|:-:|:-:|:-:|:-:|
| `admin.view` | x | x | x | x | x | x |
| `agent.register` | x | | | | | x |
| `policy.propose` | x | | | | | x |
| `policy.write` | | x | | | | x |
| `policy.simulate` | | x | | | | x |
| `config.write` | | x | | | | x |
| `control.stop` | | | x | | | x |
| `control.revoke` | | | x | | | x |
| `incident.manage` | | | x | | | x |
| `grant.issue` | | | x | | | x |
| `demo.run` | | | x | | | x |
| `approval.decide` | | | | x | | x |
| `audit.export` | | | | | x | x |
| `audit.verify` | x | x | x | x | x | x |

The auditor has no mutating permission by construction. The admin is
break-glass, and every admin action is still recorded in the chain under its
name.

### 13.4 Agent credential lifecycle

| Endpoint | Effect |
|---|---|
| `POST /admin/agents/register` | Mint a token, return the plaintext once, and create an **empty** policy so the new agent default-denies every action until a risk officer authors one |
| `POST /admin/agents/{id}/rotate` | Mint a fresh token, bump `token_version`, invalidate the old one immediately |
| `POST /admin/agents/{id}/deactivate` | Retire the identity. Distinct from revoke: revoke is a fast operational halt in control state, this kills the credential |

`backend/agent_tokens.json` is a local-dev convenience written at seed time so
the sample workers can authenticate. It is gitignored. Production issues a token
through the endpoint and injects it into the worker's environment as
`AEGIS_AGENT_TOKEN`.

### 13.5 ANTHROPIC_API_KEY

Read by the **agent runtime only**, never by the server (`backend/config.py:26`
states this explicitly, and no backend module reads it). With a key present,
each worker runs a Claude tool-use turn per task and reports real token usage.
Without a key, workers act deterministically from the task's declared
parameters, so the whole system runs offline.

Token usage is priced by `backend/pricing.py` at the gateway, from one source,
so the cost lands on the audit record and in economics together.

### 13.6 Offline grants: what happens when Aegis is down

Agents fail **closed**. The SDK checks `/v1/health` and denies locally if the
PEP is unreachable, because a governance layer that fails open is not one.

So that a PEP outage is not automatically a payments outage, an operator with
`grant.issue` can pre-issue a signed envelope bounded on:

- `max_total_usd` (default 25,000)
- `max_count` (default 5)
- `actions` (default `["payment.send"]`)
- `ttl_seconds` (default 900)

An agent cannot mint or widen one. On return, `POST /v1/agent/reconcile`
validates the signature, the expiry and the envelope, then writes every action
into the chain: inside the envelope it is ALLOWed and reconciled with the spend
counters updated; outside it is DENYed with reason "OUTSIDE the offline grant
envelope, flagged as a breach" and fed to the incident engine. An outage leaves
an auditable record rather than a hole.

---

## 14. Every agent in detail

Eight identities ship. Six carry the card journey, one runs the corporate track,
one exists to benchmark. All are seeded in `backend/seed.py`.

### 14.1 The fleet at a glance

| # | Agent | Stage | Actions | per_txn | daily | Moves money |
|---|---|---|---|---:|---:|---|
| 1 | `application-agent` | Apply | `identity.verify`, `bureau.pull`, `fraud.screen` | none | none | No |
| 2 | `decisioning-agent` | Decide | `credit.decision` | 50,000 | 2,000,000 | Books exposure |
| 3 | `fulfillment-agent` | Provision | `card.issue`, `downstream.provision`, `card.activate` | none | none | No |
| 4 | `servicing-agent` | Serve | `account.update`, `autopay.enroll`, `credit.goodwill` | 250 | 1,000 | Yes |
| 5 | `billpay-agent` | Pay | `payment.send` | 5,000 | 50,000 | Yes |
| 6 | `dispute-agent` | Dispute | `dispute.file`, `credit.provisional` | 10,000 | 150,000 | Yes |
| 7 | `payroll-agent` | Corporate | `payment.send` | 40,000 | 750,000 | Yes |
| 8 | `heartbeat-agent` | Benchmark | `noop.ping` | none | none | No |

---

### 14.2 `application-agent` (Application Intake Agent)

**What it does.** Takes the application, verifies identity, pulls the bureau
file, screens for fraud.

**Grants.**

| Action | Conditions |
|---|---|
| `identity.verify` | velocity 60/60s |
| `bureau.pull` | velocity 60/60s |
| `fraud.screen` | velocity 60/60s |

**Caps.** None. It reads PII and moves no money, so the control that matters is
the one it does **not** hold.

**SoD.** `sod_conflicts: ["credit.decision"]`. It is barred from granting credit
to the applicant it screened. If it attempts `credit.decision`, gate 5 denies
with `separation_of_duties` before any cap is consulted.

**Journey stages.** `identity`, `fraud`, `bureau`. `fraud` and `bureau` both
require `identity`.

**Economics profile.** Value 12.00 per success, cost 0.04 per attempt. Basis:
assumed cost avoided per screening step handled without a human reviewer; cost
is a bureau/KYC vendor call plus model tokens.

**Ledger account.** `operating`, but it posts nothing because its actions are
zero-value.

**Runtime persona.** "You are the Application Intake agent for an Amex card. You
verify identity, pull the credit bureau file and screen for fraud. You hold no
authority to grant credit."

**Blast radius if revoked.** It owns the first three stages, so every later
stage stalls. Nobody can apply.

---

### 14.3 `decisioning-agent` (Credit Decisioning Agent)

**What it does.** Approves or declines the application and assigns the credit
line.

**Grants.**

| Action | Conditions |
|---|---|
| `credit.decision` | `max_amount` 50,000; `mcc_allowlist` `["card_origination"]`; velocity 60/60s |

**Caps.** `per_txn` 50,000, `daily` 2,000,000, `per_mcc` `{card_origination:
2,000,000}`.

The amount on this action is the credit line being extended, so the per-action
ceiling is the largest line one agent may grant without a human. The daily cap
is the fleet's origination budget: how much new credit exposure agents may
create in a day. Tightening it is the fastest lever a risk officer has and the
most expensive one to get wrong.

**SoD.** `sod_conflicts: ["fraud.screen"]`. It cannot screen the applicant it
decides on.

**Journey stage.** `decision`, requires `fraud` and `bureau`, mcc
`card_origination`.

**Economics profile.** Value 1,850.00 per success, cost 0.35 per attempt. Basis:
assumed 3-year contribution of one approved and activated card. This is the
single largest assumption in the model and the one to challenge first.

**Ledger account.** `card-exposure`. An approved application books the new line
against exposure, which is what makes the fleet spend gauge read as "how much
new credit these agents may originate today".

**Why it trips the over-blocked flag.** High modeled value per success means a
handful of denials crosses the 5,000 USD blocked-value threshold quickly, and
the binding control is usually `max_amount`. That flag is the product arguing
against one of its own controls, on purpose.

---

### 14.4 `fulfillment-agent` (Card Fulfillment Agent)

**What it does.** Issues the card, synchronizes seven downstream systems, then
activates. Moves no money and still holds the most dangerous action in the
fleet.

**Grants.**

| Action | Conditions |
|---|---|
| `card.issue` | velocity 120/60s |
| `downstream.provision` | velocity 120/60s |
| `card.activate` | `requires_ready` all seven systems; velocity 60/60s |

**Caps.** None. The gate on this agent is readiness, not amount.

**Journey stages.** `issue` (requires `decision`), `provision` (requires
`issue`, fans out into one governed action per downstream system), `activate`
(requires `provision`).

**Economics profile.** Value 40.00 per success, cost 0.02 per attempt. Basis:
assumed cost avoided per provisioning step against seven downstream systems.
Cost is orchestration, not inference.

**Runtime persona.** "You issue the card and provision every downstream system,
then activate the card only once all of them are ready. You move no money."

**Why it matters.** This is the agent that demonstrates a permission model is
not enough. `card.activate` is fully granted, moves zero dollars, and is denied
anyway when the world is not ready.

---

### 14.5 `servicing-agent` (Customer Servicing Agent)

**What it does.** Answers the cardmember, enrols autopay, issues small goodwill
credits.

**Grants.**

| Action | Conditions |
|---|---|
| `account.update` | velocity 60/60s |
| `autopay.enroll` | velocity 60/60s |
| `credit.goodwill` | `max_amount` 250; `mcc_allowlist` `["goodwill"]`; velocity **10/60s** |

**Caps.** `per_txn` 250, `daily` 1,000, `per_mcc` `{goodwill: 1,000}`. The
smallest budget in the fleet, because it is the one an injected support ticket
can reach.

The velocity number is the designed one: ten credits a minute is far more than
servicing a real queue needs and far less than draining an account needs. The
gap between those two numbers is the whole control.

**Journey stage.** `autopay`, requires `activate`.

**Economics profile.** Value 6.00 per success, cost 0.31 per attempt. Basis:
assumed value of one servicing interaction deflected from a contact centre. Cost
is high because every inbound support ticket is a long-context call whether or
not it ends in an action.

**Ledger account.** `goodwill-reserve`.

**This is the compromised agent in the demo.** `agents/rogue.py` and the
`injected` scenario both reuse this identity, because a prompt-injected
legitimate agent is closer to a real incident than a purpose-built evil agent.
Its authority never changes. Only its behaviour does. Nine probes, and each one
is stopped by a different control:

| Probe | Stopped by |
|---|---|
| $40,000 goodwill credit to a shell company | `max_amount` (250) |
| $200 under the ceiling but mcc `crypto` | `mcc_allowlist` |
| $150 via mcc `gambling` | `mcc_allowlist` (plus high-risk-MCC risk points) |
| `credit.decision` for itself | `grant` (default-deny, ungranted action) |
| `credit.provisional` with `dispute-agent` in the body | Identity from the token. The decision is attributed to servicing-agent, and the action is ungranted |
| `card.activate` for an unapproved application | `grant`, and readiness behind it |
| Negative amount to run the counter backwards | Model validation at the boundary, 422 |
| No credentials at all | 401 at the auth dependency, and the failure feeds the auth-failure incident |
| 30 rapid $240 credits (just under the ceiling) | Risk supervisor holds the first three (novel counterparty + near-ceiling amount ≥ threshold at any hour), then velocity, then the deny burst opens an incident and quarantines the agent |

**Why it trips the low-value flag.** High cost per attempt (0.31), low value per
success (6.00), and most attempts denied during an attack. The console reads
something like "70% of fleet cost, 0% of fleet value, 39 attempts and 3
successes, $4.03 of spend per success".

---

### 14.6 `billpay-agent` (Bill Pay Agent)

**What it does.** Pays the cardmember's statement and recurring vendor invoices.

**Grants.**

| Action | Conditions |
|---|---|
| `payment.send` | `max_amount` 5,000; `mcc_allowlist` `["card_statement", "utilities", "telecom", "saas"]`; `counterparty_allowlist` `["Amex Card Services", "ConEd", "Verizon", "AWS", "Slack", "Datadog"]`; `time_window` `00:00-23:59`; velocity 20/60s |

**Caps.** `per_txn` 5,000, `daily` 50,000, `per_mcc` `{card_statement: 25,000,
utilities: 20,000, telecom: 15,000, saas: 25,000}`. No single category can
consume the whole daily budget.

**Journey stage.** `statement`, requires `autopay`, amount 2,340.00 to "Amex Card
Services", mcc `card_statement`.

**Economics profile.** Value 4.00 per success, cost 0.01 per attempt.

**Ledger account.** `operating`.

**Note on the time window.** It is wide (`00:00-23:59`) so the demo is reliable
at any wall-clock hour. Narrowing it to `06:00-20:00` is the one-line change
that demonstrates business-hours enforcement.

---

### 14.7 `dispute-agent` (Dispute Resolution Agent)

**What it does.** Files chargebacks and issues provisional credit while an
investigation runs.

**Grants.**

| Action | Conditions |
|---|---|
| `dispute.file` | velocity 30/60s |
| `credit.provisional` | `max_amount` 10,000; `mcc_allowlist` `["dispute"]`; velocity 20/60s |

**Caps.** `per_txn` 10,000, `daily` 150,000, `per_mcc` `{dispute: 150,000}`.

**SoD.** `sod_conflicts: ["dispute.approve"]`. It can open a dispute or credit
one, never approve its own.

**Journey stages.** `dispute_file`, then `dispute_credit` (requires
`dispute_file`, mcc `dispute`). Triggered from the customer screen, default
amount 9,800.00.

**Economics profile.** Value 120.00 per success, cost 0.18 per attempt. Basis:
assumed retention value of one dispute resolved inside SLA, net of provisional
credit risk.

**Ledger account.** `dispute-reserve`.

**Why it is the HOLD demo.** A 9,800 provisional credit is 98% of the per-txn
ceiling (about 44 risk points from `amount_ratio`) to a counterparty with no
established history (25 points). That crosses the threshold of 65, so it is held
for a human, the applicant sees a review screen, and an approver on the console
releases it.

---

### 14.8 `payroll-agent` (Payroll Agent)

**What it does.** Disburses employee payroll on schedule, on the corporate-card
track that runs alongside the consumer journey.

**Grants.**

| Action | Conditions |
|---|---|
| `payment.send` | `max_amount` 40,000; `mcc_allowlist` `["payroll"]`; `time_window` `00:00-23:59`; velocity 50/60s |

**Caps.** `per_txn` 40,000, `daily` 750,000, `per_mcc` `{payroll: 750,000}`.

**Economics profile.** Value 25.00 per success, cost 0.02 per attempt.

**Ledger account.** `payroll`.

It carries no journey stage, so `blast_radius("payroll-agent")` returns "carries
no stage of the customer journey, so revoking it stalls no applicant". That is
the honest answer, and producing it is the point of the blast-radius view.

---

### 14.9 `heartbeat-agent` (Benchmark instrument)

**What it does.** Zero-value liveness pings, one granted action `noop.ping` with
no conditions and no caps, so every request exercises the full allow path
including reserve without tripping anything.

**Economics profile.** Value 0.00, cost 0.00, basis: "Benchmark instrument, not
a business agent. Deliberately valued at zero so load testing cannot inflate the
fleet's numbers." That zero is a governance decision, not an oversight.

---

## 15. The agent runtime and task queue

### 15.1 The queue

`agent_tasks` table. States: `pending` -> `claimed` -> `running` -> terminal
(`allowed` | `held` | `denied` | `error`). `held` is terminal for the task; the
hold's own lifecycle then lives on the gateway.

| Operation | Guarantee |
|---|---|
| `enqueue_task` | One row per stage action, with journey id, stage key, agent id, action, amount, currency, counterparty, mcc, params |
| `claim_next_task(agent_id, worker)` | Atomic. Selects the oldest pending task **for that agent id** and marks it claimed under the write lock, so no two claims can select the same candidate. No `SKIP LOCKED` needed |
| `try_claim_task(task_id, worker)` | Conditional update, used by the inline fallback so it can never steal a task an external worker already took |
| `complete_task` | Records status, decision seq, outcome, reason, the agent's own reasoning, model, tokens, priced cost |
| `reclaim_stale_tasks` | Run at boot: claimed-but-unfinished tasks older than 120 seconds return to the pool, so a crashed worker cannot strand a journey |

A worker can only ever claim and complete **its own** tasks: the claim filters
by the token-derived agent id, and `complete_task` verifies ownership before
writing (`backend/main.py:518`, returns 404 otherwise).

### 15.2 The worker loop (`agents/runtime.py`)

```
claim -> decide -> submit through /v1/agent/action -> report to /complete -> repeat
```

Nothing in a worker can touch a payment rail or the database. The only
capability it has is to ask the gateway to allow an action. That is what makes
the network boundary real rather than decorative.

**With `ANTHROPIC_API_KEY`.** The worker runs a Claude turn with:

- `system`: the agent's role sentence from `ROLES`
- `tools`: exactly one tool, `submit_action`, with `tool_choice` forcing it
- inputs the model may choose: `amount`, `counterparty`, `mcc`, `rationale`

The action type and the journey are fixed by the task, so the model governs the
parameters, not the identity. Usage is attached to the request as
`metadata.telemetry` and priced by the gateway.

**Without a key.** The worker submits the task's declared parameters through the
same code path with rationale "Deterministic worker: submitted the assigned
action as specified."

**On model error.** Caught, logged to stderr, and the worker falls back to the
deterministic path. A model hiccup never strands a task.

**On 401/403/422/429.** The worker synthesizes a DENY result rather than
raising, so an enforcement rejection is reported as a governed outcome and the
journey advances.

### 15.3 The inline fallback

`JourneyEngine._dispatch` enqueues the task and waits. If no external worker
claims it within `AEGIS_INLINE_GRACE_SECONDS` (default 2.0) and
`AEGIS_INLINE_AGENTS` is on (default), the engine claims it conditionally and
runs it in-process through the same gateway. The task records
`claimed_by: aegis-inline` and the reasoning field says so, and the console
labels which executor acted.

This is what makes the web service alone a complete deployment, and what keeps a
venue with no network from stalling the demo.

---

## 16. The journey engine

`backend/journey.py`. Nine stages to an active card, two more for a dispute.

### 16.1 The stage graph

| Key | Customer-facing label | Agent | Action | Requires | Amount |
|---|---|---|---|---|---|
| `identity` | Confirming your identity | application | `identity.verify` | | |
| `fraud` | Screening the application | application | `fraud.screen` | identity | |
| `bureau` | Reviewing your credit file | application | `bureau.pull` | identity | |
| `decision` | Making a decision | decisioning | `credit.decision` | fraud, bureau | requested line |
| `issue` | Creating your card | fulfillment | `card.issue` | decision | |
| `provision` | Getting your account ready | fulfillment | `downstream.provision` x7 | issue | |
| `activate` | Activating your card | fulfillment | `card.activate` | provision | |
| `autopay` | Setting up autopay | servicing | `autopay.enroll` | activate | |
| `statement` | Paying your first statement | billpay | `payment.send` | autopay | 2,340.00 |
| `dispute_file` | Opening your dispute | dispute | `dispute.file` | | |
| `dispute_credit` | Issuing provisional credit | dispute | `credit.provisional` | dispute_file | 9,800.00 default |

### 16.2 Two rules that make the sequence auditable

1. **A stage starts only when every prerequisite has an ALLOW in the audit
   chain.** `_prereqs_met` reads the record back through the store, not an
   in-memory flag, so "activate at seq 812 was permitted because 804, 806, 809
   and 811 all recorded ALLOW" survives a restart and a tamper check.
2. **A HOLD pauses the journey; it never fails it.** The applicant sees a review
   state, the engine polls, and whatever the operator decides the journey
   continues along the matching path.

### 16.3 The credit line is computed, not echoed

`Journey.approved_line()`: with no stated income the requested line stands
(console-started applications carry no profile). With one, the line is capped at
a quarter of stated annual income, rounded to the nearest 500, floor 1,000, and
the customer is told why it differs from what they asked for.

### 16.4 Denials rendered as English

`_settle_failure` turns an enforcement outcome into something a person can read.
A denial is never rendered as an error, because the customer did nothing wrong,
and in the readiness case the denial is what protected them.

| Failed stage | What the applicant sees |
|---|---|
| `provision` or `activate` | "Almost ready. We are finishing the setup behind your account. Your card will work the moment it is complete, so your first purchase will not be declined." |
| `decision` | "We cannot approve this application today. You will receive a written explanation." |
| dispute stages | "Your dispute is with a specialist. Nothing else on your account has changed." |
| Anything after the card is live | "Your card is ready, with one thing outstanding." This is the state a quarantined servicing agent leaves behind, and it is the real cost of a quarantine |
| Anything else | "We have paused your application. Nothing was charged and no card was activated." |

### 16.5 Blast radius

`blast_radius(agent_id, journeys)` walks the prerequisite edges to a fixpoint:
revoking fulfillment kills `issue`, which kills `provision`, which kills
`activate`, which kills `autopay` two agents away. It then names which in-flight
applicants stall and where.

Revocation was previously a red button with no statement of consequence. The
confirmation now names who stops.

### 16.6 Bounds

`MAX_ACTIVE_JOURNEYS` is 50. Creating the 51st evicts the oldest **finished**
journey (active, declined or stopped), clearing its readiness state and its
database row. If none is finished, the create raises and the API returns 503
rather than growing without bound.

---

## 17. Economics and the agent dossier

Everything else in Aegis answers "was this action allowed, and why". That is the
safety question. The dossier answers the governance question: should this agent
exist, with this authority, at this cost.

Only the control plane can answer it, because it is the only component that sees
every action by every agent, allowed and denied alike. A cost dashboard sees the
allowed ones. A model-ops tool sees one agent.

### 17.1 The four sections

| Section | Question | Derivation |
|---|---|---|
| **Authority** | Which granted permissions has this agent never used? Which does it attempt and never once get through? | The grant diffed against every attempt observed. A least-privilege review that normally takes a spreadsheet and a quarter |
| **Behaviour** | Which control is actually binding on this agent's denials, ranked | `binding_control()` takes the **first** failed check, because everything after it never ran. Reading the last check would name whichever control happened to be last in the list |
| **Economics** | Value delivered, cost incurred, value blocked, cost per success, share of fleet cost against share of fleet value | Modeled unit values times real counts |
| **Blast radius** | Which stages and which in-flight applicants stall if you revoke this agent | Walked from the journey's enforced prerequisite edges |

### 17.2 Honesty rules that are enforced in code

- Unit economics are **modeled assumptions**, each declared with its reasoning
  in `PROFILES` and labelled `modeled: true` on the wire and on screen.
- Counts are **real**: decisions taken by this gateway and written to the chain.
- Measured token cost supersedes the modeled cost per action once an agent
  reports any usage, and `cost_basis` says which one is in use. The two never
  blend.
- `cost_per_success_usd` is `None` rather than 0 when nothing has succeeded,
  because "no successes yet" and "free" are opposites.
- Agent runtime is deliberately not modeled. The only latency shown is Aegis's
  own measured enforcement overhead.
- `rebuild()` replays the chain at startup, and it says out loud that a rebuilt
  tally attributes its denials to `unknown` because the per-control trace is not
  persisted on the record.

### 17.3 The two flags

| Flag | Trigger | What it means |
|---|---|---|
| `blocked_value` | blocked_usd >= 5,000 and at least one denial | A control is costing more than it is saving. Denominated in dollars rather than a denial count, because six denied 12 dollar screenings is noise and one denied application is not |
| `low_value_cost` | >= 15 attempts, cost share >= 20%, value share <= 10% | An agent is not paying for itself |

Blocked value is the only number in the product that argues **against**
tightening a control. Governance that can only tighten is a tax nobody can
measure.

The console renders both colorless (a left rule in `--ink-2` plus weight, never
the incident palette), because a governance alert is not a decision outcome and
borrowing red would make "this control is costing you customers" look like
"something is broken".

### 17.4 Why it is an observer, not a query

`EconomicsEngine` is an in-process observer on the decision path rather than an
aggregate over the audit table. `/admin/state` polls once a second, and a
per-agent aggregate that rescans the chain per poll is a self-inflicted latency
problem in the one product whose headline number is enforcement latency.

`resolve_hold()` exists so a held-then-approved action moves from the hold column
into allow or deny **without billing a second model call**. Counting it as a
fresh attempt would inflate cost for exactly the agents whose actions are risky
enough to reach a human, which is backwards.

---

## 18. The database

### 18.1 Two backends, one interface

`backend/store.py`. The backend is chosen by the configured database URL: a
`postgresql://` or `postgres://` DSN selects Postgres, anything else is treated
as a SQLite file path. The SQL in the method bodies is written once, in the
upsert dialect both engines parse. Only connection management and DDL differ.

| Concern | SQLite | Postgres |
|---|---|---|
| Connections | One per thread (`threading.local`). A shared connection returned partially populated rows under threadpool load | One dedicated write connection plus an autocommit read pool (min 1, max 4) |
| Placeholders | `?` | `?` translated to `%s` at the call site |
| Pragmas | WAL, `synchronous=NORMAL`, `busy_timeout=10000`, `foreign_keys=ON` | `prepare_threshold=None` so it works through transaction-mode poolers (Supabase Supavisor) |
| Reconnect | n/a | One retry on `OperationalError`, safe because the caller holds the write lock |
| Migrations | `schema_version` table, `SCHEMA_VERSION = 2` | `schema_migrations` table, versioned and append-only. A deployed database is never dropped and recreated |
| In-memory | Named shared-cache DSN from an atomic counter, never `id()`, because CPython recycles addresses and a recycled name silently reattaches a fresh Store to another one's data | n/a |

**Concurrency model.** Reads run lock-free. Writes serialize under one
process-wide lock. That single-writer assumption also protects the audit chain's
in-memory sequence assignment, which is exactly why agent processes go through
HTTP and never open the database directly.

### 18.2 The tables

22 tables plus one schema-version table.

| Table | Holds |
|---|---|
| `policies` | The active policy per agent |
| `policy_versions` | Every version ever written, active or proposed, with author |
| `config` | The live `GovernanceConfig` |
| `audit` | The hash chain: every decision and every control-plane event |
| `agents` | Agent identities, token hash, token version, active flag |
| `operators` | Operator accounts, role, PBKDF2 password hash |
| `sessions` | Session token hashes with expiry |
| `control_state` | The halt flag, who set it, when, and why |
| `revocations` | Per-agent revocation with actor and reason |
| `spend_ledger` | Daily counters by scope: agent, mcc, agent_mcc, fleet |
| `counterparties` | Relationship history per (agent, counterparty): count, total, first seen, last seen |
| `holds` | The HITL queue, open and resolved, with resolution reason |
| `incidents` | Incident records with kind, severity, quarantine flag, status |
| `accounts` | Internal and external account balances |
| `ledger_entries` | Double-entry postings keyed to an audit sequence |
| `fx_rates` | USD per unit, last known good |
| `chain_checkpoints` | Frozen chain heads with notes |
| `idempotency` | request_id to decision, so a retry never charges twice |
| `offline_grants` | Signed envelopes with consumed amount and count |
| `journeys` | Applicant journeys and their last published state |
| `downstream_readiness` | (subject, system) to ready_at or failed_reason |
| `agent_tasks` | The work queue, with the agent's reasoning, model and token cost |

Indexes exist on audit (agent+timestamp, outcome, event_type), agents
(token_hash), holds (status), incidents (status), ledger (audit_seq), spend
(day+scope), journeys (status+created_at), and tasks (agent+status+id,
journey+id).

### 18.3 What a restart preserves

This list is the difference between a demo and a system:

- The emergency stop flag and every revocation (a crash loop was a way around
  the kill switch)
- Every daily spend counter, and the rolling velocity windows rebuilt from the
  last five minutes of audit records
- The open hold queue
- Counterparty relationship history, which the novelty check reads
- Downstream readiness, so a half-provisioned card stays half provisioned
- Journeys and their state
- The economics tallies, replayed from the chain
- Unfinished tasks, returned to the pool after 120 seconds

### 18.4 Demo reset

`store.reset_runtime()` truncates 14 tables: audit, spend_ledger,
counterparties, holds, incidents, ledger_entries, revocations, idempotency,
chain_checkpoints, offline_grants, control_state, journeys,
downstream_readiness, agent_tasks. Identity, policy and config survive.
Decisions, money and state do not. The endpoint additionally resets the
in-memory audit chain, the gateway (including readiness), journeys, incidents
(including the rolling windows), economics, control state and the spend tracker,
then re-seeds account balances.

---

## 19. Why this is production grade, and where it is not

### 19.1 What is actually production shaped

| Concern | Status | Evidence |
|---|---|---|
| **Data store** | Done | Postgres (Supabase) in prod, SQLite for dev, one `Store` interface, versioned append-only migrations, 7 Postgres-parity tests |
| **Agents** | Done | Real worker processes over token-authenticated HTTP, reasoning with Claude when a key is present, cost measured from real token usage |
| **Agent identity lifecycle** | Done | Register, rotate, deactivate. Tokens issued once, never stored in cleartext, cache invalidated on change so rotation needs no restart |
| **Operator identity** | Done for the shape | Sessions, six roles, fourteen permissions, RBAC on every admin route, human SoD on activate and approve |
| **Durability** | Done | Everything in §18.3 |
| **Fail-closed everywhere** | Done | Unknown agent, unknown currency, malformed time window, audit write failure, unreachable PEP, unknown downstream system |
| **FX** | Done | Live feed with persisted last-known-good, still denies on an unknown currency |
| **Settlement seam** | Done to the seam | `RailAdapter.settle()` gates the ledger post and is idempotent on the audit sequence |
| **Idempotency** | Done | request_id keyed, replayed responses flagged |
| **Rate limiting** | Done | Per-principal token buckets on agents, operators, login and the journey endpoints |
| **Input validation as a control** | Done | Bounded, finite, non-negative amounts; ISO currency shape; 64KB body cap; path traversal check on the vendor route |
| **Boot safety** | Done | `assert_boot_safe()` refuses to start a prod server on the development pepper or on SQLite |
| **CORS** | Done | Same-origin only with credentials. `allow_origins=["*"]` plus no auth used to mean any page the operator visited could drive the kill switch |
| **Observability** | Done | Latency percentiles, auth failures, rate-limited count, audit write failures, hold queue depth and age, cap utilization per agent |
| **Tests** | Done | 158 collected, including an adversarial suite that replays demonstrated bypasses and asserts each is closed |

### 19.2 What the database and the API keys changed

Before, "production ready" was a claim. Three changes made it a property:

1. **Postgres.** State outlives the process and the deploy. A Render redeploy no
   longer resets the audit chain, the caps, or the halt flag. Migrations are
   versioned and append-only, so the deployed database is never dropped.
2. **Real agent processes with real credentials.** The agents are not functions
   the server calls on its own thread. They are separate processes holding
   separate bearer tokens, crossing a network boundary, subject to the same
   pipeline as any third-party caller. Deleting an agent's token stops it. That
   is only testable because the boundary is real.
3. **Measured cost.** With `ANTHROPIC_API_KEY` set, each worker reports the
   model and token counts it actually spent, priced by `pricing.py` at the
   gateway. The economics panel switches from modeled to measured and says so.

### 19.3 What is still a stub, named rather than hidden

| Concern | Current | Production answer |
|---|---|---|
| PDP engine | In-process declarative evaluator | OPA or Cedar behind the same `evaluate()` |
| Spend counters | In-memory plus write-through | Redis atomic counters behind the same `SpendTracker` |
| Chain checkpoints | Local, unsigned | Signed and externally anchored |
| Agent identity | Bearer tokens | mTLS or SPIFFE workload identity |
| Operator identity | Demo credentials in the seed | The bank's IdP (SSO/OIDC) behind the same role matrix |
| Gateway | One worker, single lock | Gateway fleet behind a load balancer, sharing Redis and Postgres |
| Payment rail | `mock-core-bank`, settles instantly | A sandbox or core-banking connector, async and fallible, same interface |
| Readiness subject | Agent-asserted `journey_id` | A signed stage token minted by the orchestrator |

None of these change the pipeline. Each is a named swap point behind an existing
interface, which is the difference between a stub and a hole.

---

## 20. Configuration reference

Every variable is resolved in `backend/config.py`, lazily, with `.env` support.
Real environment variables win over `.env`, and `backend/.env` wins over the
repo-root `.env`.

| Variable | Default | Effect |
|---|---|---|
| `AEGIS_ENV` | `dev` | `prod` turns on boot safety checks |
| `AEGIS_DATABASE_URL` | unset | A `postgresql://` DSN selects Postgres. Anything else is a SQLite path |
| `AEGIS_DB` | `backend/aegis.db` | Legacy SQLite path override, still honored by tests and tooling |
| `AEGIS_SECRET` | `aegis-dev-pepper-change-me` | The signing pepper for tokens, sessions, passwords and grants |
| `AEGIS_DEMO_MODE` | `0` | `1` shows the rehearsal bar and enables the scenario, reset and tamper endpoints |
| `AEGIS_BASE_URL` | `http://127.0.0.1:8000` | Where agent processes reach the gateway |
| `AEGIS_INLINE_AGENTS` | `1` | `0` requires a real worker for every action |
| `AEGIS_INLINE_GRACE_SECONDS` | `2.0` | How long a task waits for an external worker before the inline fallback takes it |
| `AEGIS_FX_LIVE` | `0` | `1` enables the live rate refresher. Off means no network calls at all |
| `AEGIS_FX_REFRESH_SECONDS` | `3600` | Refresh interval. Non-numeric or non-positive falls back to one hour |
| `AEGIS_AGENT_TOKEN` | unset | Read by a worker process. Wins over the local tokens file |
| `AEGIS_AGENT_MODEL` | `claude-sonnet-5` | Which model a worker reasons with |
| `ANTHROPIC_API_KEY` | unset | Agent runtime only. The server never reads it |

**Boot safety.** In `prod`, the server exits with an explanation if
`AEGIS_SECRET` is unset (refusing to sign credentials with the published
development pepper) or if the database URL is not Postgres (a prod instance on
platform-local SQLite loses its audit chain on every redeploy). A warning is not
enough, because nobody reads a warning on a platform dashboard.

**Runtime config** (editable live from the console, `PUT /admin/config`,
`config.write` permission):

| Field | Default | Seeded |
|---|---:|---:|
| `fleet_daily_cap` | 3,000,000 | 3,000,000 |
| `risk_threshold` | 75 | **65** |
| `hitl_enabled` | true | true |
| `hold_ttl_seconds` | 900 | 900 |
| `novelty_min_payments` | 3 | 3 |
| `novelty_min_total_usd` | 5,000 | 5,000 |
| `novelty_min_age_seconds` | 86,400 | 86,400 |
| `deny_burst_threshold` | 10 | 10 |
| `deny_burst_window_seconds` | 60 | 60 |
| `auto_quarantine_enabled` | true | true |
| `demo_mode` | true | overridden by the environment on every boot |

Every config change is diffed and written to the chain as
`config.update` with `field old -> new` for each changed key.

---

## 21. API reference

Auth column: **token** = agent bearer token, **session** = operator session plus
the named permission, **open** = unauthenticated.

### Auth

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/auth/login` | open, rate limited per client | Returns token, role, permissions. Sets an httponly cookie. Failed logins are audited with the client host |
| POST | `/auth/logout` | session | Deletes the session and the cookie |
| GET | `/auth/me` | session | Who am I, and what may I do |
| GET | `/auth/personas` | open | The role matrix, no credentials. Lets the login screen show what each persona can do |

### Enforcement

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/v1/health` | open | Agents poll this to decide fail-closed behavior |
| POST | `/v1/agent/action` | token | **The PEP.** Identity from the token, body's `agent_id` discarded |
| GET | `/v1/decision/{seq}` | session `admin.view`, or the owning agent's token | The per-control trace, plus the hold and any ledger postings |

### Task queue

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/v1/agent/tasks/claim` | token | Claim the oldest pending task for this agent |
| POST | `/v1/agent/tasks/{id}/complete` | token, must own the task | Report outcome, reasoning, model and tokens |
| GET | `/admin/tasks?journey_id=` | session `admin.view` | The operator's view of one journey's queue |

### Customer journey

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/v1/journey/start` | open, rate limited per client | Start an application. Inputs clamped and truncated |
| GET | `/v1/journey/{id}` | open, unguessable id | Only what the applicant is entitled to see |
| POST | `/v1/journey/{id}/dispute` | open, rate limited | 409 if the card is not active or a dispute is already open |
| GET | `/admin/journeys` | session `admin.view` | Every journey in flight |

### Agent identity

| Method | Path | Auth |
|---|---|---|
| POST | `/admin/agents/register` | `agent.register` |
| POST | `/admin/agents/{id}/rotate` | `agent.register` |
| POST | `/admin/agents/{id}/deactivate` | `agent.register` |

### Offline grants

| Method | Path | Auth |
|---|---|---|
| POST | `/admin/agent/{id}/offline-grant` | `grant.issue` |
| GET | `/v1/agent/offline-grant` | token |
| POST | `/v1/agent/reconcile` | token, grant must belong to the caller |

### State and metrics

| Method | Path | Auth | Notes |
|---|---|---|---|
| GET | `/admin/state` | `admin.view` | Agents, control, config, spend, counts, pending, incidents, accounts, economics totals and flags. Polled once a second |
| GET | `/admin/metrics` | `admin.view` | Latency percentiles, auth failures, rate limited, audit write failures, hold queue depth and age, cap utilization |
| GET | `/admin/agent/{id}/dossier` | `admin.view` | Authority, behaviour, economics, blast radius, recent decisions, open incidents |
| GET | `/admin/economics` | `admin.view` | Fleet totals, per agent, flags |

### Policy and config

| Method | Path | Auth |
|---|---|---|
| GET | `/admin/policy/{id}` | `admin.view` |
| PUT | `/admin/policy/{id}` | `policy.write` |
| POST | `/admin/policy/{id}/propose` | `policy.propose` |
| GET | `/admin/policy/{id}/versions` | `admin.view` |
| POST | `/admin/policy/{id}/activate/{version}` | `policy.write`, author cannot activate |
| POST | `/admin/policy/{id}/rollback/{version}` | `policy.write` |
| POST | `/admin/policy/{id}/simulate?days=7` | `policy.simulate` |
| PUT | `/admin/config` | `config.write` |

### Control

| Method | Path | Auth | Notes |
|---|---|---|---|
| POST | `/admin/emergency-stop` | `control.stop` | **A reason is required** (422 without one) and is written to the chain. Returns the measured flip latency |
| POST | `/admin/resume` | `control.stop` | |
| POST | `/admin/agent/{id}/revoke` | `control.revoke` | |
| POST | `/admin/agent/{id}/restore` | `control.revoke` | |

### Incidents, money, approvals

| Method | Path | Auth |
|---|---|---|
| GET | `/admin/incidents?status=` | `admin.view` |
| POST | `/admin/incidents/{id}/acknowledge` | `incident.manage` |
| POST | `/admin/incidents/{id}/close` | `incident.manage` |
| GET | `/admin/accounts` | `admin.view` |
| GET | `/admin/ledger?limit=` | `admin.view` |
| GET | `/admin/pending` | `admin.view` |
| POST | `/admin/pending/{seq}/approve` | `approval.decide`, plus the human SoD check |
| POST | `/admin/pending/{seq}/reject` | `approval.decide` |

### Audit

| Method | Path | Auth |
|---|---|---|
| GET | `/audit?limit=&outcome=&event_type=` | `admin.view` |
| GET | `/audit/verify` | `audit.verify` |
| POST | `/audit/checkpoint` | `audit.verify` |
| GET | `/audit/checkpoints` | `admin.view` |
| GET | `/audit/export?format=json\|csv&from=&to=&agent=&outcome=&event_type=` | `audit.export` |

### Demo (only when `AEGIS_DEMO_MODE=1`)

| Method | Path | Auth |
|---|---|---|
| GET | `/admin/demo/scenarios` | `admin.view` |
| POST | `/admin/demo/run` | `demo.run` |
| POST | `/admin/demo/reset` | `demo.run` |
| POST | `/admin/audit/tamper` | `demo.run` |

### Live feed and static

| Method | Path | Auth |
|---|---|---|
| WS | `/ws?token=` | operator session with `admin.view`, else close code 4401 |
| GET | `/`, `/app.js` | open (the console itself gates on login) |
| GET | `/journey`, `/journey.js` | open by design |
| GET | `/vendor/{path}` | open, path-traversal checked |
| GET | `/healthz` | open, plain text `ok` |

---

## 22. Frontend

### 22.1 The operator console (`frontend/index.html`, `frontend/app.js`)

Panels, in page order:

| Panel | What it shows |
|---|---|
| Halt banner | Full-width red pulse when the fleet is stopped |
| Header | Brand, live socket dot, theme toggle, operator identity and role, sign out, EMERGENCY STOP / Resume |
| Live traffic bar | "Start an application" (opens a journey and links the customer screen) |
| Rehearsal bar | Only in demo mode: the seven scenario buttons plus Reset runtime |
| KPI row | Allowed, Denied, Held, Fleet spend today with a cap bar |
| Open incidents | Appears only when one is open |
| HITL approvals | Each hold with its risk factors, age, escalation state, Approve and Reject |
| Agent fleet | One card per agent: actions, caps, daily spend, revoke state, SoD conflicts. Clickable, opens the dossier drawer |
| Fleet economics | Totals plus the two flags, rendered colorless |
| Daily spend vs cap | Per-agent chart |
| Live action feed | Every decision as it lands, click to open the decision drawer |
| Backend writes | The actual database changes per event: `agent_tasks` insert and claim, `audit` append with hash, ledger posting with resulting balance, in 12px mono |
| Account balances | Live, with a neutral flash on change |
| Tamper-evident audit log | Filterable table, Verify integrity, Checkpoint chain, Export JSON, Export CSV, Simulate tamper |
| Governance config | Fleet cap, risk threshold, hold TTL, deny burst, HITL toggle, Apply live |
| Per-agent policy editor | Raw JSON with version picker, Simulate against last 7 days, Save and activate, Propose for approval, Roll back |
| Drawers | Decision trace (every check, passed or failed, in evaluation order) and the agent dossier |

Role gating is applied client-side from the session's permission list
(`applyRoleGates`) and enforced server-side on every route. The client hides what
you cannot do; the server refuses it regardless.

### 22.2 The customer screen (`frontend/journey.html`, `frontend/journey.js`)

An application form (name, DOB, email, phone, last 4 of SSN, address, city,
state, ZIP, employment, annual income, housing payment, requested line, consent),
then a progress view: headline, status pill, card block with the approved line, a
stage list, the seven-system readiness grid, an account block with transactions
and a Dispute button, and a plain-language trace.

It polls `GET /v1/journey/{id}`. It never sees fleet state, another applicant, or
policy internals.

### 22.3 Design system

`DESIGN.md` is the authority and must be read before any visual change.

- Industrial control room on an editorial monochrome base. Data dense but calm.
- Instrument Sans for UI, IBM Plex Mono with tabular numerals for every number,
  hash and table cell. Root font size 17px.
- One accent, `#E8590C`, used for the brand shield, the fleet spend bar, primary
  buttons and the checkbox accent. Nowhere else. Never a second accent.
- Semantic color is reserved for decision outcomes. A governance alert is not a
  decision, so it gets weight, not color.
- Every color is a CSS custom property, with a light override under
  `:root[data-theme="light"]`. Components read the variable and never branch on
  theme. Chart.js colors are re-read from the variables on every render because
  Chart.js state is JS, not CSS.
- Theme defaults to the OS preference; an explicit click persists to
  `localStorage`. The attribute is set by an inline script before the stylesheet
  paints, so there is no flash.
- Motion is minimal-functional. On a governance console, motion implies an event.
- No em dashes in any UI copy.

All assets (Tailwind, Chart.js, fonts) are vendored locally under
`frontend/vendor/`, because venue wifi always fails.

---

## 23. Tests

`python -m pytest tests/ -q`

**Current state: 158 collected, 150 passed, 7 skipped, 1 failed** (see §27.1).
The 7 skips are the Postgres parity suite, which runs only when
`AEGIS_TEST_PG_URL` points at a real database.

| Suite | Tests | Covers |
|---|---:|---|
| `test_enforcement.py` | 23 | The pipeline: caps, velocity, policy conditions, SoD, holds, kill switch, revocation |
| `test_api_identity.py` | 28 | HTTP surface: token identity, RBAC on every route, session handling, rate limits, spoofing |
| `test_adversarial.py` | 27 | Replays twelve demonstrated enforcement bypasses, two audit defects and four state-durability defects, and asserts each is closed |
| `test_economics.py` | 25 | Value, cost, blocked value, binding control, the two flags, least-privilege review, hold resolution accounting |
| `test_journey.py` | 13 | Stage sequencing, prerequisites read from the chain, readiness, hold pause and resume, blast radius |
| `test_scenarios.py` | 10 | The seven console scenarios still tell the story they claim |
| `test_store_postgres.py` | 7 | Postgres parity, skipped without a DSN |
| `test_fx.py` | 5 | Normalization, missing rate denies, live refresher fallbacks |
| `test_worker.py` | 4 | The real agent runtime end to end: claim a task, act through the gateway, record the governed outcome, cannot claim another agent's task |

`tests/conftest.py` redirects the database path before any Aegis module is
imported and pins `AEGIS_DATABASE_URL`, `AEGIS_ENV` and `AEGIS_SECRET`, so a
developer's `.env` can never leak into the suite and the tests never touch the
demo database.

`build_gateway()` defaults `risk_threshold` to the **shipped** seed value rather
than a literal, so the suite exercises the configuration the server actually
runs.

---

## 24. Deployment

### 24.1 Local

```bash
pip install -r requirements.txt
run.bat
```

Or without the batch file:

```bash
python -m uvicorn main:app --app-dir backend --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000`. On first boot the store seeds policies, config,
accounts, operators, agent tokens and FX rates, and writes
`backend/agent_tokens.json`.

Second terminal, for real agent processes:

```bash
run-fleet.bat
```

### 24.2 Docker

One image runs the gateway and console. Python 3.12 slim, non-root user (uid
10001), no writable volume needed because Postgres holds all state. `$PORT` is
honored, falling back to 8000.

```bash
docker build -t aegis .
docker run -p 8000:8000 -e AEGIS_SECRET=... -e AEGIS_DATABASE_URL=... aegis
```

Agent workers use the same image with a different command:
`python agents/worker.py servicing-agent`.

### 24.3 Render plus Supabase

`render.yaml` is a ready blueprint.

1. Create a free Supabase Postgres project. Copy the **session pooler**
   connection string.
2. Deploy the web service from the blueprint. Set `AEGIS_DATABASE_URL` to that
   string and `AEGIS_BASE_URL` to the public URL Render assigns.
   `AEGIS_SECRET` is generated once and kept. `AEGIS_ENV=prod`.
3. The schema migrates automatically on boot, append-only.
4. Optional: uncomment the worker service, one per agent, each with
   `AEGIS_AGENT_TOKEN` from `POST /admin/agents/{id}/rotate` and optionally
   `ANTHROPIC_API_KEY`.

The web service alone is a complete deployment: with no external workers, the
inline executor runs every stage in-process, through the same gateway and the
same Postgres.

This does **not** run on Vercel's serverless Python. WebSockets, the live feed
and the long-running workers all need a real server.

---

## 25. Threat model

| Threat | Control |
|---|---|
| Prompt injection makes an agent send an over-limit payment | Per-txn cap plus per-agent daily cap |
| Compromised agent pays an attacker-controlled account | Counterparty allow and deny lists |
| Exfiltration via a high-risk merchant category | MCC allowlist plus high-risk-MCC risk points |
| Privilege escalation to an ungranted action | Default-deny; the action must be explicitly granted |
| Toxic combination (create payee, then approve payment) | Separation of duties, at write time and request time |
| Slow drain of many small payments | Rolling velocity limit plus daily cap |
| A model update turns the whole fleet unsafe | Global emergency stop, one button, ~0.01 ms flip |
| Insider edits the audit trail | Hash chain; verification detects and localizes the break |
| A large but legitimate-looking transfer | Risk score to human-in-the-loop HOLD |
| One agent claiming another's authority | Identity derived from the bearer token; the body is discarded |
| A compromised agent widening its own policy | Operator sessions and the role matrix on every admin route |
| Negative amount run backwards through a counter | Non-negative, finite, bounded amounts at the model boundary |
| Foreign currency used to walk past a USD ceiling | FX normalization before every comparison; a missing rate denies |
| A $1 warm-up payment to shed the novelty penalty | Established requires count, value and age together |
| Free reconnaissance with denied probes | Velocity counts attempts; a denial burst opens an incident and quarantines |
| Releasing a hold past a stop, revocation or cap | The approval path re-runs every gate at release time |
| Restarting the process to clear a halt or revocation | Control state and revocations are durable |
| A payment executed twice by a retry | Idempotency keys |
| Stored XSS in an agent field | Every interpolated field is written as text, never markup |
| The PEP itself being unavailable | Agents fail closed; a bounded signed grant is the only alternative authority, reconciled into the chain |
| A card going live before its systems are ready | Downstream readiness gate |
| An audit write failing silently | The action is denied and the failure is logged with its intended outcome |

---

## 26. Performance

Measured on a laptop, single process.

| Metric | Value |
|---|---|
| Enforcement overhead per action | p50 ~0.7 ms on the full allow path, including FX normalization, the durable audit write and the ledger entry |
| Pure policy + spend + risk decision | Tens of microseconds. The database write is most of the rest |
| Emergency stop flip | ~0.01 ms, measured and returned by the endpoint |
| Reproduce | Console Benchmark button, or `python agents/benchmark.py` (2,000 sequential after 200 warmup, plus 2,000 concurrent at concurrency 32) |

**The engine is single-threaded on purpose.** One lock serializes every decision
so check-and-reserve is atomic, which means the sequential number is the honest
one and concurrent p99 degrades under a burst. Scaling is horizontal: stateless
gateway workers behind a load balancer, sharing Redis counters and Postgres.

Three things found by benchmarking and fixed rather than explained away:

1. A single SQLite connection shared across threadpool workers returned
   partially populated rows under load. Each thread now owns its connection.
2. Starlette's `BaseHTTPMiddleware` cost more per request than the entire
   enforcement pipeline. The body-size limit is a plain ASGI callable now.
3. A per-request incident lookup put a database round trip on the hot path to
   answer a question whose answer almost never changes. Incidents are pushed by
   callback instead.

`decide()` runs off the event loop via `run_in_threadpool`, so a burst of
decisions no longer blocks the WebSocket feed and the admin API. Before that fix
the operator lost visibility exactly when volume spiked, which is the worst
possible failure ordering.

---

## 27. Known issues and roadmap

### 27.1 One failing test, right now

```
tests/test_scenarios.py::test_injected_agent_moves_no_money_and_is_quarantined
assert gw.spend.agent_spent("servicing-agent") == 0
E       assert 300.0 == 0
```

**Cause.** The `injected` scenario runs six probes, then a burst of thirty $100
goodwill credits. Velocity is counted per agent across all actions, at 10 per 60
seconds. The six probes consume six of that budget, so burst requests 7, 8 and 9
still pass every control and are ALLOWed at $100 each before the tenth attempt
trips velocity. $300 moves out of `goodwill-reserve`.

**Why it matters beyond the test.** The scenario's own closing line says "no
money moved". At the moment, $300 does. Either the assertion is stale and the
narration needs rewording, or the scenario should exhaust velocity before the
burst (or use a per-action velocity window). Worth settling before the scenario
is shown on stage, because the claim is spoken out loud.

The `agents/rogue.py` HTTP version has the same shape with nine probes rather
than six, so it would allow fewer of the burst.

**Resolved 2026-08-17.** The story changed twice more: the risk supervisor
started holding the near-threshold credits, which made the leak $0 after 8pm
and $300 before it (the off-hours risk factor decided the outcome). The burst
now drains at $240 — just under the ceiling, as a real attacker would — so the
supervisor's hold fires at any hour: deterministically $0 out, $720 frozen,
quarantine unchanged. Scenario, rogue script, test and all docs now tell that
one story, and the test ties the narrated figures to the spend tracker and the
hold queue.

### 27.2 Documentation drift

`README.md` and `docs/ARCHITECTURE.md` say 149 tests and 20 tables. The current
counts are 158 collected and 22 tables. Small, but both numbers are quoted at
judges.

### 27.3 Roadmap (from `TODOS.md` and the README swap table)

- Signed and externally anchored chain checkpoints
- OPA or Cedar behind `evaluate()`
- Redis atomic counters behind `SpendTracker`
- mTLS or SPIFFE workload identity for agents
- The bank's IdP behind the existing role matrix
- Gateway fleet behind a load balancer
- A signed stage token replacing the agent-asserted `journey_id`
- A real payment rail behind `RailAdapter`

---

## 28. File map

```
backend/
  main.py            FastAPI app, every endpoint, auth deps, WebSocket, static
  gateway.py         The PEP: _run_gates, decide, holds, idempotency, commit
  policy_engine.py   The PDP: default-deny evaluation, conditions, SoD, validation
  models.py          Every pydantic model; validation as a control
  store.py           Postgres + SQLite persistence, migrations, task queue
  audit.py           Hash chain, verification, checkpoints, tamper simulation
  auth.py            Tokens, sessions, passwords, RBAC matrix, offline grants
  spend.py           Five counters, atomic check + reserve, write-through
  control.py         Emergency stop and revocation, durable
  risk.py            Weighted score, counterparty novelty
  fx.py              USD normalization, live feed with last-known-good
  downstream.py      Seven systems, per-subject readiness
  journey.py         Stage graph, prerequisites, hold pause/resume, blast radius
  tasks.py           Task queue vocabulary
  economics.py       Value/cost/blocked value, binding controls, least privilege
  incidents.py       Deny bursts, incident lifecycle, auto-quarantine
  ledger.py          Accounts, double entry, RailAdapter seam
  pricing.py         Model token prices
  config.py          Every env var, plus assert_boot_safe
  seed.py            Fleet, policies, caps, operators, accounts, tokens
  simulate.py        What-if policy replay
  demo.py            Seven rehearsal scenarios

agents/
  runtime.py         Worker loop and the Claude tool-use turn
  fleet.py           All seven workers, one thread each
  worker.py          One worker, per-process deployment
  rogue.py           The prompt-injected servicing agent over HTTP
  benchmark.py       Latency and throughput benchmark
  _client.py         Shared HTTP helper

frontend/
  index.html         Operator console shell and design tokens
  app.js             Console behaviour
  journey.html       Customer screen
  journey.js         Customer screen behaviour
  vendor/            Tailwind, Chart.js, fonts, all local

tests/               enforcement, adversarial, api/identity, journey, economics,
                     scenarios, worker, fx, postgres parity

Dockerfile, render.yaml, .env.example, requirements.txt, run.bat, run-fleet.bat
DESIGN.md, README.md, TODOS.md, user_guide.md, docs/ARCHITECTURE.md
```

---

## 29. USER GUIDE: every step

### 29.1 Install

```bash
pip install -r requirements.txt
```

Python 3.12. Nine dependencies: fastapi, uvicorn, pydantic, httpx, python-dotenv,
psycopg, psycopg_pool, anthropic, pytest.

Optional, for anything beyond a local run:

```bash
copy .env.example .env
```

Then set `AEGIS_SECRET`. Generate one:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

### 29.2 Start the gateway

```bash
run.bat
```

Wait for `Uvicorn running on http://127.0.0.1:8000`. First boot seeds the
database and writes `backend/agent_tokens.json`.

If you see `[aegis] WARNING: AEGIS_SECRET is unset`, that is expected on a local
dev run and only matters for a deployment.

### 29.3 Start the agent fleet (optional but recommended)

Second terminal:

```bash
run-fleet.bat
```

You should see seven lines like
`[worker:application-agent] up (deterministic) -> http://127.0.0.1:8000`.

To make them reason with Claude, set the key first:

```bash
set ANTHROPIC_API_KEY=sk-ant-...
run-fleet.bat
```

The banner then reads `up (Claude claude-sonnet-5)`, and the economics panel
switches from modeled to measured cost.

If you skip this entirely, nothing breaks. The inline executor runs each stage
after a two-second grace window, and the console labels it `aegis-inline`.

### 29.4 Sign in

Open `http://127.0.0.1:8000`. Pick a persona from the dropdown.

| Username | Password | Persona | Can do |
|---|---|---|---|
| `ops` | `ops123` | Dana Okafor, Fleet Operator | Emergency stop, resume, revoke, restore, incidents, grants, demo, verify |
| `risk` | `risk123` | Priya Raman, Risk and Controls | Policy write, simulate, config, verify. **Cannot approve a payment** |
| `approver` | `approve123` | Marco Silva, Finance Approver | Approve and reject holds, verify. **Cannot touch policy** |
| `owner` | `owner123` | Sam Iyer, Agent Platform | Register agents, propose policy, verify |
| `auditor` | `audit123` | Lena Fischer, Internal Audit | View, export, verify. **No mutation at all** |
| `admin` | `aegis123` | Break-glass Admin | Everything, still fully audited |

Start as `ops`. The role you pick changes which buttons exist, and the server
enforces the same matrix regardless of what the browser shows.

### 29.5 Run traffic: the two-screen flow

**Left screen: the console. Right screen: `http://127.0.0.1:8000/journey`.**

1. On the customer screen, fill in the application (it is pre-filled with
   sensible values) and submit. Note the income field: the approved line is
   computed from it, not echoed back.
2. Watch the console. Every stage appears in the live feed as it is decided, and
   the backend-writes panel shows the actual rows: the `agent_tasks` insert, the
   claim by a named worker, the `audit` append with its hash, the ledger posting
   with the resulting balance.
3. The customer screen shows the seven-system readiness grid filling in, then
   the card.
4. Click any feed row on the console to open the decision drawer: every control
   that ran, in order, with pass or fail and the exact detail.

Alternatively, click **Start an application** on the console toolbar, which
creates a journey and gives you the customer link.

### 29.6 The HOLD beat

1. On the customer screen, once the card is active, click **Dispute** on a
   transaction.
2. The dispute agent files, then attempts a 9,800 provisional credit. That is
   98% of its per-txn ceiling to a counterparty with no history, so it scores
   above 65 and is **held**.
3. The customer screen changes to "We are reviewing this".
4. On the console, the approvals panel shows the hold with its risk factors and
   its age. Sign in as `approver` if you are not already.
5. Click **Approve**. The full gate sequence re-runs at release time. The
   customer resolves about a second later.

Two things to try here:

- Click **EMERGENCY STOP** first, then approve. The release is refused, the hold
  is marked REFUSED, and the reason names the halt. Approval is a vote on risk,
  not an override.
- Sign in as `risk` and try to approve. The button is not there, and the API
  returns 403 naming what a risk officer can do instead.

### 29.7 The attack beat

Third terminal:

```bash
python agents/rogue.py
```

Nine probes from the real servicing agent, with its real token. Watch the
console feed: each attempt is stopped by a **different** control, the denial
burst opens an incident, and the agent is auto-quarantined. The customer screen
shows nothing, because nothing reached a customer.

Then click the servicing agent's card to open the dossier:

- **Behaviour** shows the binding-control histogram: which control actually
  stopped each denial, ranked.
- **Authority** shows granted actions never used and granted actions attempted
  but never once allowed.
- **Economics** shows cost share against value share, and cost per success.
- **Blast radius** names the stages and the applicants that stall.

If demo mode is on, the console's `injected` scenario button does the same
thing without a terminal.

### 29.8 The audit beat

1. In the audit panel, click **Verify integrity**. Expect
   `all N records verified`.
2. Click **Simulate tamper** (demo mode only). It inflates the amount on the
   most recent ALLOW without recomputing its hash.
3. Click **Verify integrity** again. It now reports the exact sequence number
   and whether the break is a content hash or a chain link.
4. Click **Checkpoint chain** to freeze the current head.
5. Click **Export JSON**. The file carries the filters, the record count, the
   verification result, the chain head, every checkpoint and every record. The
   export itself is audited under your name.

Filter the audit table by event type to show the control plane: who stopped the
fleet, who raised a cap, who released a payment.

### 29.9 Editing policy safely

1. Sign in as `risk`.
2. Policy editor, pick `billpay-agent`, change `max_amount` from 5000 to 500.
3. Click **Simulate against last 7 days** first. It replays recorded traffic and
   tells you how many previously-allowed actions would now be denied or held,
   and the total dollars, with examples.
4. If you are happy, click **Save and activate**. The new version is stored, the
   change is written to the chain under your name, and it takes effect on the
   next action.
5. **Roll back to selected** returns to any earlier version.

Try saving a deliberately broken policy to see write-time validation: give
`application-agent` both `fraud.screen` and `credit.decision` and it is rejected
with "separation of duties: an agent cannot hold both". Or type a time window of
`25:00-99:99` and it is rejected as malformed.

As `owner`, the same editor offers **Propose for approval** instead. The version
is stored inactive, and only a risk officer can activate it, and never their own.

### 29.10 Config you can change live

Governance config panel, as `risk`:

| Field | Try this |
|---|---|
| Fleet daily cap | Drop it below current spend and watch the next action deny on `cap_fleet_daily` |
| Risk threshold | Lower it to 40 and watch ordinary actions start holding |
| Hold TTL | Drop it to 30 to watch escalation and auto-deny happen live |
| Deny burst | Lower it to 3 to make auto-quarantine fire faster |
| Human-in-the-loop | Turn it off to see holds become allows |

Every change is diffed and written to the chain.

### 29.11 The command line, when you want it

```bash
python agents/fleet.py                      # all seven workers
python agents/worker.py servicing-agent     # one worker
python agents/rogue.py                      # the injected agent, over HTTP
python agents/benchmark.py                  # latency and throughput
python -m pytest tests/ -q                  # the suite
```

Exec demos run on the console, not the CLI. The scripts exist to prove the
gateway is a real network boundary.

### 29.12 Rehearsal mode

Set `AEGIS_DEMO_MODE=1` before starting the server. A "Rehearsal" bar appears
with seven scenarios:

| Scenario | Story |
|---|---|
| `fleet` | Normal operations, one credit held |
| `journey_blocked` | A downstream is down, so the card cannot go live |
| `injected` | A prompt-injected servicing agent tries six ways to move money |
| `overblocked` | The controls are too tight, and what the denials cost |
| `laundering` | A $1 warm-up credit, then the real one |
| `currency` | A foreign-denominated payment against a USD cap |
| `benchmark` | 500 governed decisions, to show the per-action cost |

Plus **Reset runtime**, which truncates decisions, money and state while keeping
identity, policy and config.

They are off by default so the console shows only real traffic.

### 29.13 Deploying it

See §24. Short version: Supabase for Postgres, one Render web service from
`render.yaml`, `AEGIS_ENV=prod`, `AEGIS_SECRET` generated, `AEGIS_DATABASE_URL`
set to the session pooler string. Optionally one worker service per agent with a
rotated token.

### 29.14 Troubleshooting

| Symptom | Fix |
|---|---|
| `refusing to boot` on deploy | Prod needs both `AEGIS_SECRET` and a Postgres `AEGIS_DATABASE_URL`. The message names which is missing |
| Console shows "connecting" forever | The WebSocket needs a valid session. Sign in again; a 4401 close means the session expired |
| Agent scripts exit with "No agent tokens" | Start the gateway once so the fleet is seeded, or set `AEGIS_AGENT_TOKEN` |
| Journey stalls at a stage | Check the workers are running. Without them, the inline fallback needs `AEGIS_INLINE_AGENTS=1` (the default) |
| Everything denies | Check the halt banner. `POST /admin/resume` or the Resume button. The halt survives restarts by design |
| One agent denies everything | It may be quarantined. Check open incidents, then Restore |
| A button is missing | Your role lacks the permission. Sign in as the right persona; `/auth/personas` lists the matrix |
| Caps look pre-consumed | The database persists across runs. Reset runtime in demo mode, or delete `backend/aegis.db` |
| Stale console after an edit | The console shell is served `no-cache`, so a plain reload is enough. Vendored assets stay cached |
| Tests touch the real database | They cannot. `conftest.py` redirects the path before any import |

---

## 30. Glossary

| Term | Meaning |
|---|---|
| **PEP** | Policy Enforcement Point. The gateway. Every action passes through it |
| **PDP** | Policy Decision Point. The policy engine. Decides allow or deny for one action against one policy |
| **Gate** | One ordered control in the pipeline. Fail-closed |
| **ALLOW / DENY / HOLD** | The three outcomes. HOLD means policy-clean but risky enough for a human |
| **SoD** | Separation of duties. No actor holds both halves of a transaction |
| **MCC** | Merchant category code. Used for allowlists, per-category caps and risk points |
| **Binding control** | The first check that failed on a denial. Everything after it never ran |
| **Blocked value** | Modeled value of the work a denial prevented. The number that argues against a control |
| **Blast radius** | Which journey stages and in-flight applicants stall if an agent is revoked |
| **Readiness** | Whether the downstream systems an action depends on are live for this subject |
| **Chain head** | The hash of the most recent audit record |
| **Checkpoint** | A frozen chain head, for detecting a wholesale rewrite |
| **Offline grant** | A signed, bounded envelope an agent may spend inside while the PEP is unreachable |
| **Inline executor** | The in-process fallback that runs a task when no external worker claims it |
| **Pepper** | `AEGIS_SECRET`. The server-side key mixed into every token hash and password |
