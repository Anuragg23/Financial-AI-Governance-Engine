# Aegis — Governance Control Plane for Financial Agent Fleets

**Amex Hackathon 2026 · Challenge: "Governance Layer for Financial Agents"**

Aegis is the safety infrastructure that lets a bank run fleets of autonomous AI
agents without creating systemic risk. Every agent action is routed through a
**Policy Enforcement Point** that decides — in sub-millisecond time — whether the
action is permitted, within budget, and low-risk, then records the decision in a
**tamper-evident** log. One button halts the entire fleet instantly.

> Most agent-safety demos *log and alert* after the fact. Aegis **enforces**:
> the bad action never happens.

📄 Full docs: [architecture](docs/ARCHITECTURE.md) ·
[NIST AI RMF mapping](docs/NIST-mapping.md)

📦 This archive is the runnable prototype: the server, the two screens, the
agent workers, and the documents you need to run and assess them. The design
system, the user guide, the presentation storyboard, the deployment manifests
and the 245-test suite live in the project repository, not here.

---

## Why this matters

A single autonomous agent with a payment tool is a contained risk. A *fleet* of
them sharing rails and running unattended is a systemic one. A prompt injection,
a bad model update, or one compromised agent can move real money at machine
speed. The governance layer is the control plane that makes trustworthy
deployment possible: least-privilege permissions, hard budget ceilings, an
instant kill switch, and an audit trail a regulator can trust.

## The fleet carries a customer, not a category

Aegis governs the card lifecycle, because an agent fleet only matters when the
agents depend on each other. Six agents carry a prospect to an active card:

| # | Agent | Stage | What it can do |
|---|-------|-------|----------------|
| 1 | `application-agent` | Apply | Identity, bureau, fraud screen. No credit authority at all. |
| 2 | `decisioning-agent` | Decide | Approves the application and assigns the line. Barred from screening the applicant it decides on. |
| 3 | `fulfillment-agent` | Provision | Issues the card and synchronizes seven downstream systems. Moves no money and still holds the most dangerous action in the fleet. |
| 4 | `servicing-agent` | Serve | Autopay, account updates, goodwill credits up to $250. |
| 5 | `billpay-agent` | Pay | Statement autopay and vendor bills. |
| 6 | `dispute-agent` | Dispute | Files chargebacks and issues provisional credit. |

`payroll-agent` runs the corporate-card track alongside them.

**Two screens, one system.** `/journey` is the customer's window: a prospect
applies, and every step is a real action through the real gateway. `/` is the
operator console watching it happen. A HOLD pauses the applicant on a review
screen, and an operator clicking Approve on the console resumes them a second
later. That link is what makes this a control plane rather than a dashboard.

## The five pillars (all implemented and tested)

| # | Requirement | How Aegis does it |
|---|---|---|
| 1 | **Granular per-agent permissions** | Declarative, default-deny policy per agent: allowed `action × resource` under conditions (max amount, MCC allow-list, counterparty allow/deny, time window, velocity) + **separation-of-duties**, enforced between agents and between humans. Agent identity comes from a registered Ed25519 signing key (RFC 9421-style signed requests) or a bearer token, never from a request field. A delegated key acts under the delegator's policy, so a mandate can never exceed the scope of the agent that granted it. |
| 2 | **Dynamic spend caps, real-time** | Atomic check-and-reserve counters: per-transaction, per-agent daily, **per-merchant-category daily**, per-fleet daily, and a rolling velocity window that counts attempts rather than successes. Every figure is FX-normalized to USD first. Live cap edits take effect on the next action, and counters survive a restart. |
| 3 | **Revocation + emergency stop** | Per-agent revoke and a global kill switch, both checked first (fail-closed) and both re-checked when a held payment is released. Fleet halt flips in **~0.01 ms**, denies the next action, and survives a process restart. An automatic incident engine quarantines an agent on a burst of denials. |
| 4 | **Full action log** | Append-only, **hash-chained** audit log covering agent actions *and* operator actions: who stopped the fleet, who raised a cap, who released a payment. Any alteration breaks the chain and the verifier pinpoints the record. Filterable, exportable as signed-context JSON or CSV, with chain checkpoints. |
| 5 | **Operator dashboard** | Console with six role-gated personas across five linkable sections (Overview, Fleet, Audit, Reports, Settings): per-agent policy editor with versions, rollback and what-if simulation, live decision feed with a per-control drill-down, spend gauges, HOLD queue with timeout and escalation, incident panel, account balances, audit viewer, export and integrity check, emergency-stop / revoke, and a live view of real traffic driven from the customer screen. |
| 6 | **Downstream readiness** | The control that is not about the actor. `card.activate` is denied until all seven systems the card depends on report ready for that applicant, so a card cannot go live before the authorization host holds its credit line. This is the only gate here where a DENY protects the customer rather than the bank, and readiness flips only as a consequence of an ALLOWed, audited provisioning action. |
| 7 | **The agent dossier** | Every other panel is a view onto *decisions* and answers "was this action allowed". Clicking an agent answers the other question a bank has to settle: **should this agent hold this authority, at this cost?** Four sections, all derived from the enforcement chain rather than declared anywhere. See below. |

## The agent dossier

The control plane is the only component that sees every action by every agent,
allowed and denied alike. That makes four things computable here and nowhere
else in the stack:

| Section | What it answers | Why only here |
|---|---|---|
| **Authority** | Which granted permissions has this agent never actually used? Which does it attempt and never once get through? | A least-privilege review normally means a spreadsheet and a quarter's delay. Here it is the grant diffed against every attempt ever observed. |
| **Behaviour** | Which control is actually *binding* on this agent's denials, ranked. | The injected servicing agent reads `revocation x23 · velocity x4 · grant x3 · mcc_allowlist x2 · max_amount x1`. Six attacks, four different controls, one auto-quarantine, as a histogram rather than a claim. The three HOLDs it does not show are the $720 of near-ceiling drain credits the risk supervisor froze for a human before velocity bound: see the injected scenario below. |
| **Economics** | Value delivered, cost incurred, **value blocked**, cost per success, share of fleet cost against share of fleet value. | Blocked value is the only number in the product that argues *against* tightening a control. Governance that can only tighten is a tax nobody can measure. |
| **Blast radius** | Which journey stages and which in-flight applicants stall if you revoke this agent. | Walked from the journey's *enforced* prerequisite edges. Revoke was previously a red button with no statement of consequence; the confirmation now names who stops and where. |

The console surfaces the two flags this produces without anyone opening a
dossier: a **high-value agent being over-blocked** (decisioning, $11,100 of
modeled value denied, binding control `max_amount`) and a **low-value agent
consuming the fleet's budget** (servicing, 70% of fleet cost for 0% of fleet
value, 39 attempts and 3 successes, $4.03 of spend per success).

**On honesty.** Unit economics are *modeled assumptions*, each declared with its
reasoning in `backend/economics.py` and labelled as modeled on screen. The counts
they multiply are real decisions from the hash chain. Nothing here is a claim
about anyone's book, and agent runtime is deliberately not modeled at all: the
only latency shown is Aegis's own measured enforcement overhead.

## The fleet report

The dossier answers "what happened". The **fleet report** answers the question
a control owner has after a run: *what is about to happen?* Same argument as
the dossier — the control plane is the only component that sees every attempt,
allowed and denied alike — extended forward. Six sections, computed live from
the chain and current policy state on every generation, never pre-written:
**near-misses** (actions that passed every hard control while riding within
10% of one — the $240 drain credits under the $250 ceiling live here, not in
the denials), **permission decay** (grants with zero attempts over the
window), **behavioural drift** (each agent against its own baseline),
**control saturation** (which defined controls have ever actually bound a
denial; zero is flagged as dead policy or untested defence, without deciding
which), **HITL health** (hold volume, median time to decision, expiry-as-deny
and override rates), and **concentration** (fleet-wide blast radius, ranked).
Every line cites the audit sequence numbers behind it, empty sections render
as checked-and-empty rather than hidden, and the whole thing downloads as
JSON from the console.

The report carries an **evidence map**: the same run's artifacts resolved
against five regulators' obligation sets (RBI draft MRM guidance 2026, SR
26-2 / OCC 2026-13 with its explicit agentic-AI scope exclusion, EU AI Act
Art. 50 and the deferred Annex III(5)(b), MAS AI risk guidelines, PRA
SS1/23), switchable live in the console. Every row says **Evidenced,
Partially evidenced or Not covered** and never anything stronger: no tool
makes an institution meet a regulation, an accountable officer attests, and
Aegis is the system of record for the artifacts they attest over. Each
jurisdiction deliberately shows its Not covered rows (board cadence,
independent validation, the model's own conceptual soundness); an all-green
map would be the tell of a tool overclaiming.

## The enforcement pipeline

Every action hits `POST /v1/agent/action` with the agent's bearer token and runs
this ordered, fail-closed pipeline:

```
authn → kill-switch → revoked → identity → fx → policy → readiness
      → spend/per-MCC/velocity → risk(HOLD) → ALLOW + reserve + ledger
        every outcome → hash-chained audit log → live WebSocket broadcast
```

Policy-clean but high-risk actions (near-cap, unestablished counterparty,
high-risk category) are **held for human approval** rather than executed.
Releasing a held action re-runs every gate above, so an approval cannot outrun
the kill switch, a revocation or a consumed cap.

## Measured results (laptop, single process)

- **Enforcement overhead per action: p50 ~0.7 ms** (full allow path incl. FX
  normalization, the durable audit write and the ledger entry). Reproduce it
  from the console. The engine is deliberately single-threaded so
  check-and-reserve is atomic; scaling is horizontal, and
  [ARCHITECTURE.md](docs/ARCHITECTURE.md) says what that costs under a burst.
- **Emergency stop:** kill-switch flip ~0.01 ms; the next action returns `DENY`,
  including a payment already held for approval.
- **Auditability:** whole-log hash verification; a simulated tamper is detected
  and localized to the exact sequence number.
- **Enforcement accuracy:** 245 automated tests, including an adversarial suite
  that replays twelve demonstrated enforcement bypasses, two audit defects and
  four state-durability defects and asserts each one is closed, plus a journey
  suite covering stage sequencing, readiness and the hold-resume path, an
  economics suite that pins the dossier's claims, and a worker suite that drives
  the real agent runtime end-to-end through the gateway (claim a task, act, and
  record the governed outcome), and a signed-identity suite that probes the
  Ed25519 path one bypass at a time (tampered body, forged key, nonce replay,
  stale timestamp, revoked key, over-scope delegation), and a graph suite that
  holds the console's dependency drawing to the same prerequisite edges the
  enforcement walks, so the picture cannot drift from what is enforced. A
  further seven Postgres-parity tests run against a real database when
  `AEGIS_TEST_PG_URL` is set.

## What happens when Aegis is down

Agents fail **closed**: the SDK checks `/v1/health` and denies locally if the PEP
is unreachable, because a governance layer that fails open is not one. So that a
PEP outage is not automatically a payments outage, an operator can pre-issue a
**signed offline grant**: a short-lived envelope bounded on amount, count and
action set. An agent cannot mint or widen one, and every action taken under it is
reconciled into the audit chain when the PEP returns.

## Run it locally

```bash
pip install -r requirements.txt
run.bat                       # Windows  (or: cd backend && python -m uvicorn main:app --port 8000)
```

Open **http://127.0.0.1:8000** and sign in. Six demo personas ship with the
fleet; start as `ops` / `ops123` (fleet operator). The rest are `risk` /
`risk123` (risk and controls), `approver` / `approve123` (finance approver),
`owner` / `owner123` (agent platform), `auditor` / `audit123` (internal audit)
and `admin` / `aegis123` (break-glass). Separation of duties is real and
enforced server-side: the operator who can stop the fleet cannot release held
money, and the approver who releases money cannot stop the fleet. Write
`AEGIS_SECRET` into a `.env` file at the repository root
for anything beyond a local demo; on a plain local run it defaults to SQLite and
a development pepper.

Traffic is real, not scripted. Start an application from the console ("Start an
application") or from the customer screen, and the fleet carries it stage by
stage. For the agents to run as their own processes rather than the server's
inline fallback, launch the worker fleet in a second terminal:

```bash
python agents/fleet.py        # one worker per agent, each with its own token
python agents/worker.py servicing-agent   # or a single agent
python agents/rogue.py        # prompt-injected servicing agent — $0 out, $720 frozen, then quarantined
```

Set `ANTHROPIC_API_KEY` before launching the fleet and each worker reasons with
Claude about its task and reports real token usage, which the economics panel
prices. Without a key the workers act deterministically, so the demo still runs
offline. If no worker claims a task within a couple of seconds, the server's
inline executor runs it through the same gateway, so the journey never stalls.

**Demo flow (two screens, console left, `/journey` right):** open the customer
screen and apply, and watch every agent decision stream into the console → file a
dispute and approve the hold on the console, and watch the customer resolve a
second later → run `python agents/rogue.py` (the drain burst rides just under the $250
ceiling, the risk supervisor freezes $720 of $7,200 attempted in the approval
queue, velocity binds on the rest, then the incident engine quarantines the
injected agent on its own — $0 out, and no cardmember is touched), then open its
dossier for the
binding-control histogram and the least-privilege finding → open the decisioning
dossier for the priced economics → **EMERGENCY STOP** with a reason, then try to
approve a held payment and watch it refused → **Verify integrity** → **Export**.

The seven scripted scenarios remain as a stage fallback for a venue with no
network or no key: set `AEGIS_DEMO_MODE=1` and a "Rehearsal" bar appears on the
console. They are off by default so the console shows only real traffic.

## Database and deployment

State lives in Postgres in production and SQLite for local dev, chosen by
`AEGIS_DATABASE_URL`: a `postgresql://...` DSN selects Postgres (the schema
migrates automatically on boot, append-only), anything else is a SQLite file.

- **Database:** a free Supabase Postgres project. Paste its session-pooler
  connection string into `AEGIS_DATABASE_URL`.
- **Backend + console:** one Docker image (`Dockerfile`), deployed on Render or
  Railway. `render.yaml` is a ready blueprint. WebSockets, the live feed and the
  long-running workers all need a real server, so this does **not** run on
  Vercel's serverless Python. The web service alone is a complete deployment: the
  inline executor is the fleet when no external workers run.
- **Agents in the cloud:** the same image with `python agents/worker.py <id>`,
  one service per agent, each holding a token issued by
  `POST /admin/agents/{id}/rotate` and injected as `AEGIS_AGENT_TOKEN`.

A prod boot refuses to start on the development pepper or on SQLite
(`config.assert_boot_safe`), so a misconfigured deployment fails loudly instead
of signing credentials with a published key.

## Tech + honest production path

FastAPI, a durable store, an in-process declarative PDP, a served dashboard, all
assets vendored locally. The interfaces are the real swap points, and several
that were stubs in the hackathon build are now the production piece:

| Concern | Status |
|---|---|
| Data store | **Done.** Postgres (Supabase) in prod, SQLite for dev, one `Store` interface, append-only migrations. |
| Agents | **Done.** Real worker processes over token-authenticated HTTP, reasoning with Claude when a key is present, cost measured from real token usage. |
| Agent identity lifecycle | **Done.** Register, rotate and deactivate endpoints; tokens issued once and never stored in cleartext. |
| FX | **Done.** Live rate feed with a persisted last-known-good fallback, still fail-closed on an unknown currency (`AEGIS_FX_LIVE`). |
| Settlement | **Done to the seam.** The `RailAdapter` result now gates the ledger post and is idempotent on the audit sequence; a real rail implements the same interface. |
| In-process declarative PDP | Roadmap: **OPA / Cedar** behind the same `evaluate()`. |
| Spend counters | Roadmap: **Redis** atomic counters behind the same `SpendTracker` (today written through to the store). |
| Hash chain + local checkpoints | Roadmap: **signed** checkpoints anchored externally. |
| Agent identity | **Done.** Per-agent Ed25519 keys and RFC 9421-style signed requests (`keyid` + signature over method, path and body, with freshness and replay bounds), a registry with delegation edges, and revoke-by-key. Bearer tokens remain as the compatible parallel path. Roadmap: mTLS / SPIFFE for transport-layer identity. |
| Demo operator credentials | Roadmap: the bank's IdP (SSO/OIDC) behind the same role matrix. |
| Single gateway worker | Roadmap: gateway fleet behind a load balancer. |

The roadmap items are written up with their reasoning in the project backlog.

## Repo layout

The three directories below are what this archive ships, alongside the two
write-ups in `docs/`. The rest of the layout (`tests/`, the deployment
manifests) is listed so the shape of the project is legible; those files live
in the repository.

```
backend/   gateway (PEP) + policy + spend + control + audit + risk + identity
           + ledger + incidents + downstream readiness + journey orchestrator
           + task queue + fleet economics and the agent dossier + token pricing
           + config + store (Postgres/SQLite) + simulation + API
agents/    real worker runtime (Claude tool-use loop) + fleet launcher
           + single-agent worker + injected scenario + benchmark
frontend/  operator console (index.html + app.js), customer screen
           (journey.html + journey.js), vendored assets
tests/     enforcement + adversarial + identity/RBAC + journey + economics
           + dependency graph + worker end-to-end + Postgres parity + FX
Dockerfile, render.yaml, .env.example   deployment
```
#   F i n a n c i a l - A I - G o v e r n a n c e - E n g i n e  
 