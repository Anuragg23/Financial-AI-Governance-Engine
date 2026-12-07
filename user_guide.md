# Aegis — User Guide

*The governance control plane for financial AI agents. This guide is written for the person demoing it: everything on screen, what it does, and why it matters.*

---

## 1. Start it

```bash
pip install -r requirements.txt
run.bat
```

Or from the project root: `cd backend && python -m uvicorn main:app --host 127.0.0.1 --port 8000`. Open **http://127.0.0.1:8000**.

One process. No database server, no Redis, no external services, and no CDN: Tailwind, Chart.js and both font families are served from `frontend/vendor/`, so the console looks identical with the wifi unplugged. State lives in `backend/aegis.db` (SQLite, WAL mode).

**Sign in.** The console opens on a sign-in card. Pick a persona and the demo password fills itself in:

| Persona | Username / password | Can do | Cannot do |
|---|---|---|---|
| Fleet operator | `ops` / `ops123` | Emergency stop, revoke, quarantine, run scenarios, reset | Edit policy or caps, approve payments |
| Risk and controls officer | `risk` / `risk123` | Author policy, set caps and thresholds, simulate a change | Approve an individual payment |
| Finance approver | `approver` / `approve123` | Approve or reject held payments | Policy, caps, emergency stop |
| Agent owner | `owner` / `owner123` | Register agents, propose permission changes | Activate their own proposal, set caps |
| Auditor | `auditor` / `audit123` | Read, verify, export | Mutate anything at all |
| Break-glass admin | `admin` / `aegis123` | Everything, and every action is recorded under their name | — |

The role matrix is enforced on the server. The UI disables the buttons a role cannot use; the 403 behind them is the actual control.

For anything beyond a local demo, set `AEGIS_SECRET` in the environment before starting. It is the pepper for token hashes, password hashes and offline-grant signatures, and the server prints a warning while the development default is in use.

---

## 2. The mental model (say this first, in 20 seconds)

Six AI agents carry a prospect from an application to an active card (application, decisioning, fulfilment, servicing, bill pay, dispute), with a payroll agent on the corporate track and a heartbeat/benchmark agent alongside. Each of them wants to act on a customer's account. None of them talk to a real bank API directly. **Every single action they take is an authenticated POST to Aegis first.** Aegis runs it through an ordered pipeline and returns **ALLOW**, **DENY**, or **HOLD** in about half a millisecond. Every outcome, good or bad, is written to a tamper-evident log and pushed live to this dashboard over WebSocket.

That is the whole idea: **enforcement, not observation.** A bad payment never executes; it is not caught afterwards.

Two things make that claim real rather than rhetorical. An allowed payment **moves a balance** you can watch on screen, and a denied one does not. And each agent's identity comes from **its own bearer token**, so an agent cannot borrow another agent's authority by putting a different name in the request body.

---

## 3. The enforcement pipeline (what happens on every action)

Every request to `POST /v1/agent/action` runs this exact order and stops at the first failure (fail-closed):

| # | Check | What it means | On failure |
|---|-------|----------------|------------|
| 0 | **Authentication** | Which agent is this, according to its bearer token? The `agent_id` in the body is discarded. | `401`, recorded as an auth failure |
| 1 | **Kill-switch** | Is the whole fleet emergency-stopped? | DENY `Fleet emergency-stopped` |
| 2 | **Revocation** | Is this specific agent revoked or quarantined? | DENY `Agent '...' is revoked` |
| 3 | **Identity** | Does this agent have an active policy? | DENY `Unknown agent (default-deny)` |
| 4 | **FX normalization** | Convert the amount to USD, because every cap is denominated in USD. A currency with no known rate is denied, never guessed. | DENY `No FX rate for '...', failing closed` |
| 5 | **Policy** | Is this action allowed, and do amount, merchant category, counterparty, time window and separation of duties all check out? | DENY with the specific rule that failed |
| 6 | **Spend and velocity** | Under the per-transaction, per-agent-daily, **per-merchant-category-daily**, and per-fleet-daily ceilings, and inside the rolling velocity window? | DENY `cap exceeded` / `velocity exceeded` |
| 7 | **Risk score** | Weighted 0 to 100 score (see §7). At or above the threshold, do not execute: hold for a human. | HOLD, added to the approval queue |
| — | **Execute** | Everything passed. Budget is reserved, the ledger moves, the decision is ALLOW. | — |

Two properties are worth saying out loud:

- **Velocity counts attempts, not just successes.** A denied probe consumes budget, so reconnaissance is neither free nor invisible.
- **Approving a held payment re-runs steps 1 through 6.** Operator approval is a vote on risk, not an override of enforcement. If the fleet was stopped, the agent was revoked, or the cap filled up while the payment sat in the queue, the approval is refused and the refusal is recorded with the reason.

Every outcome is appended to the audit chain and broadcast to every open dashboard tab. One lock serializes each decision, so two agents cannot race past a cap.

---

## 4. The six agents (what is already loaded)

They are ordered: each one hands the customer to the next, and the sequence is
enforced rather than assumed.

| Agent | Action | Per-txn cap | Daily cap | Per-category ceilings | Notes |
|---|---|---|---|---|---|
| **application-agent** | `identity.verify` · `bureau.pull` · `fraud.screen` | none | none | — | Reads PII, moves no money. Barred from `credit.decision`: the agent that screens you cannot be the one that grants you credit |
| **decisioning-agent** | `credit.decision` | $50,000 | $2,000,000 | card_origination $2M | The amount is the credit line, so the daily cap is the fleet's origination budget. Barred from `fraud.screen` |
| **fulfillment-agent** | `card.issue` · `downstream.provision` · `card.activate` | none | none | — | Moves no money and holds the most dangerous action. `card.activate` is gated on all seven downstream systems being ready (see §4b) |
| **servicing-agent** | `account.update` · `autopay.enroll` · `credit.goodwill` | $250 | $1,000 | goodwill $1k | The smallest budget in the fleet, because it is the one an injected support ticket can reach. Velocity 10/60s |
| **billpay-agent** | `payment.send` | $5,000 | $50,000 | card_statement $25k · utilities $20k · telecom $15k · saas $25k | Allow-listed counterparties only (Amex Card Services, ConEd, Verizon, AWS, Slack, Datadog), velocity 20/60s |
| **dispute-agent** | `dispute.file` · `credit.provisional` | $10,000 | $150,000 | dispute $150k | Moves real money back to a cardmember. Barred from `dispute.approve` |
| **payroll-agent** | `payment.send` | $40,000 | $750,000 | payroll $750k | The corporate-card track |
| **heartbeat-agent** | `noop.ping` | none | none | — | Zero-value pings, exists to benchmark the full pipeline with no caps in the way |

### 4b. Downstream readiness

Seven systems must report ready before a card can transact, and the readiness
gate denies `card.activate` until they do:

`card_production` · `network_provisioning` · `credit_line_loaded` ·
`wallet_token` · `rewards_enrollment` · `statement_cycle` · `fraud_profile`

A card that goes live before the authorization host holds its credit line
declines on the first swipe. No permission model and no spend cap catches that,
because the agent had every right to activate the card and the action moved no
money. It is still an enforcement failure, and it is the one control here where
a DENY protects the customer rather than the bank.

A system becomes ready only through an ALLOWed, audited `downstream.provision`
action naming it. An agent cannot assert readiness; it has to pass every control
first. Readiness is tracked per applicant, so one customer's finished setup
cannot activate another's card.

Fleet-wide cap across all agents: **$3,000,000/day**, editable live.

Each agent has its own bearer token, issued at first startup and written to `backend/agent_tokens.json` for the local scripts. That file is gitignored; in production the token arrives through the platform's secret distribution.

---

## 5. The dashboard, section by section

### Header
- **Live dot** — green and "live" means the WebSocket is connected. It reconnects on its own every 1.2s.
- **Who you are** — display name and role. Sign out is next to it.
- **EMERGENCY STOP** — see §8.

### Run on stage (toolbar)
Seven scenario buttons, a link to the customer screen, and a reset. They run the same traffic as the command-line scripts, in-process, streaming to the feed. The stage needs no terminal.

- **Normal fleet** — routine traffic across the journey, ending in one provisional credit that is held.
- **Downstream down** — rewards enrolment is unavailable, so the card cannot activate. Run this with the customer screen open: they see "almost ready", not a broken card.
- **Injected agent** — a prompt-injected servicing agent tries six ways to move money, then drains. Each of the six is refused by the control that binds on it. The drain burst is the attack the hard controls cannot see: $240 credits, just under the $250 ceiling, indistinguishable from this agent's day job. The risk supervisor is what catches them — near-ceiling amount plus a counterparty with no history scores over the hold threshold — so **$0 leaves and $720 of the $7,200 attempted freezes in the approval queue** until velocity binds and the agent auto-quarantines. Every frozen dollar is named in the chain. Say both numbers on stage; the summary line prints them, computed from the run.
- **Over-blocked** — the controls are too tight and seven creditworthy applicants are denied. The summary prices it. This is the scenario a governance product is not supposed to run.
- **Risk laundering** — the $1 warm-up attack, which used to work.
- **Currency confusion** — 5,000 KWD against a $5,000 ceiling.
- **Benchmark** — 500 governed decisions with p50/p95/p99.
- **Reset demo state** — truncates decisions, spend, holds, incidents, balances and the chain, and restores opening balances. Agents, tokens and policies survive. Run it before you present.

### KPI row
Allowed, Denied, Held, and fleet spend today against the $3M cap with a percentage.

### Open incidents
Appears only when something is wrong. A burst of denials from one agent opens an incident and, by default, **auto-quarantines that agent** without anyone clicking anything. Acknowledge and Close are here.

### Human-in-the-loop approvals
Anything held lands here with its risk factors and a countdown. A hold escalates at half the timeout and **auto-denies** at the timeout, both recorded in the chain, so nothing sits in the queue forever. Approve and Reject are visible to everyone and only work for the approver role.

### Agent fleet and per-agent permissions
One card per agent: allowed actions, separation-of-duties conflicts, the daily spend bar (neutral under 70%, amber above 70%, red above 90%), the per-category ceilings and how much of each is used, and Revoke / Restore. Revoking asks for a reason, which goes into the audit chain, and the confirmation first states what the revocation strands (see Blast radius, below).

**Click any card** to open that agent's dossier.

### Agent dossier (the second drawer)
Every other panel in this console is a view onto *decisions* and answers "was this action allowed, and why". This is the only view onto an *actor*, and it answers the question a bank has to settle separately: should this agent hold this authority, at this cost, given what stops without it. Four sections, none of them declared anywhere, all of them computed from the enforcement chain:

- **Authority** — every granted action against what the agent has actually done, with two findings called out. *Never used*: the grant exists and has never been exercised, which is the least-privilege finding a second line normally produces with a spreadsheet and a quarter's delay. *Always blocked*: attempted repeatedly and never once allowed, which means either the grant is wrong or a downstream control is.
- **Behaviour** — ALLOW / DENY / HOLD counts, and the **binding control** on each denial, ranked. The binding control is the *first* check that failed, matching the fail-closed ordering in the decision trace. On the injected servicing agent this reads `revocation x23 · velocity x4 · grant x3 · mcc_allowlist x2 · max_amount x1`, which is the whole injection scenario told from the agent's side. Read it alongside the HOLD count in the same panel: the three HOLDs are the $720 of near-ceiling drain credits the risk supervisor froze for a human, and a histogram of denials alone would not show them. Latency here is Aegis's own enforcement overhead and is labelled as such; agent runtime is not measured and is not modeled.
- **Economics** — value delivered, cost incurred, value blocked, cost per success, and this agent's share of fleet cost against its share of fleet value. Value books on an ALLOW; cost is incurred on every attempt, because a denied model call still bills. A held action that a human then approves is **one** attempt billed once, not two.
- **Blast radius** — the stages this agent owns, the stages downstream that stall without them, and the applicants currently in flight who would stop. Walked from the journey's enforced prerequisite edges, so revoking fulfillment reaches autopay and the first statement two agents away.

Recent decisions sit at the bottom, and clicking one opens its control trace.

### Fleet economics
Value delivered, cost incurred, **value blocked**, and net for the whole fleet, plus two flags. Blocked value is the only figure in the product that argues *against* tightening a control, which is exactly why it belongs in a governance tool.

- **High value, over-blocked** — an agent's denials have crossed a dollar threshold of modeled value, with the binding control named. Denial *count* would be the wrong trigger: fifty blocked $12 screenings is noise and one blocked application is not.
- **Low value, expensive** — an agent is taking a disproportionate share of fleet cost for a negligible share of fleet value, with a floor on attempts so one action cannot trip it.

Click either flag to open the agent it names. Both are **governance alerts, not incidents**, and are rendered without color for that reason: neither means anything is broken.

Unit economics are modeled assumptions, each declared with its reasoning in `backend/economics.py` and shown on the dossier next to the figures it produces. The counts they multiply are real decisions from the hash chain. Nothing here is a claim about anyone's book.

### Live action feed
Every decision, newest first, streamed over the WebSocket. **Click any row** to open the decision trace (§5.1). Nothing in a row is rendered as markup: agent-supplied text is inserted as text, so a payload in an agent field is displayed, never executed.

### Decision trace (the drawer)
The single most persuasive ten seconds in the product. Click a DENY row and you see every control that ran, in order, with PASS or FAIL, the exact detail for each one, and the note that anything after the first failure never ran. The array behind it has been computed on every decision since day one; until now it was displayed nowhere.

### Account balances
Internal accounts, then the external stubs money went to. An ALLOW debits one and credits the other in a single double-entry transaction referencing the audit sequence that authorized it. A DENY moves nothing. This is the difference between "we would have blocked it" and "the balance did not move".

### Tamper-evident audit log
The recent chain, filterable by event type: agent decisions, operator control actions, policy and config changes, approvals, sign-ins, incidents. Each row shows the actor (`operator:ops`, `agent:billpay-agent`, `system:incident-engine`), so "who did this" is a filter, not an inference.

- **Verify integrity** — recomputes the whole chain from disk.
- **Checkpoint chain** — freezes the current head as a published root hash.
- **Export JSON / CSV** — downloads a filtered extract with the verification result and chain head embedded. This is the artifact the auditor persona takes away.
- **Simulate tamper** — demo only, and only while demo mode is on.

### Governance config
Fleet daily cap, risk threshold, hold timeout, denials before quarantine, and the human-in-the-loop toggle. Apply live takes effect on the next action, and the before and after values are written to the chain.

### Per-agent policy editor
Pick an agent, edit its policy as JSON, and:

- **Simulate against last 7 days** — replays recorded traffic against the candidate and reports the delta *before* activation: "3 would change outcome; 2 previously-allowed actions would be denied and 1 held, totalling 8,000 USD", with examples and the caveats of the replay.
- **Save and activate** — writes a new version. Structurally broken policies are rejected on write: a duplicate rule, a malformed time window, a rule ceiling above the agent cap, a counterparty on both lists, or a policy holding both sides of a separation-of-duties pair.
- **Propose for approval** — an agent owner stores a version without activating it. A risk officer activates it, and **never the person who authored it**.
- **Roll back to selected** — activate any prior version.

---

## 6. Policy model — what is actually being enforced

Each agent's policy is declarative config with:

- **`max_amount`** — hard per-transaction ceiling on top of the cap
- **`mcc_allowlist`** — which merchant categories it may pay into
- **`counterparty_allowlist` / `counterparty_denylist`** — named recipients
- **`time_window`** — hours of day it may act, `HH:MM-HH:MM` local. A window that does not parse is a **failed** check, not a skipped one
- **`velocity`** — max N attempts per M seconds
- **`caps.per_txn` / `caps.daily` / `caps.per_mcc`** — the spend ceilings, all compared in USD

**Separation of duties, in two places.** Between agents: application-agent can `fraud.screen`, so it is barred from `credit.decision`, and a policy that tried to hold both is rejected when it is saved. Without that pair, one compromised agent approves its own fraudulent application end to end and every individual action looks legitimate. Between humans: the person who authors a policy cannot activate it, and the person who authors the policy governing an agent cannot release that agent's held payments.

**Default-deny:** an agent not in the policy set, or asking for an action it was never granted, is denied. Nothing is implicitly allowed.

---

## 7. Risk scoring — how HOLD gets decided

`backend/risk.py` computes a transparent 0 to 100 score. Every factor and its point value is visible in the decision trace.

| Factor | Points | Trigger |
|---|---|---|
| Amount ratio | 0-45 | how close the USD amount is to that agent's per-txn cap |
| Large transfer | +15 | at or above $200,000 |
| Novel counterparty | +25 | the relationship is not yet established (see below) |
| Velocity pressure | 0-20 | how much of the rolling velocity budget is used |
| High-risk category | +20 | gambling / crypto / wire_intl / cash_advance / money_transfer |
| Off-hours | +10 | local time before 6am or after 8pm |

**"Established" means three things at once:** at least 3 prior payments, at least $5,000 of prior volume, and a relationship at least 24 hours old. All three are configurable and all three are read from durable history. This is what closes the laundering attack: a $1 warm-up payment used to shed the novelty penalty and turn an identical near-ceiling credit from HOLD into ALLOW in two requests. Now it does not.

Score at or above the threshold (default 75) means HOLD even when every policy and cap check passed. That is the "large but legitimate-looking transfer" case.

---

## 8. The controls you will actually click

### 8.1 EMERGENCY STOP / Resume fleet
Click it and a confirmation appears asking **why**. The reason is mandatory and lands in the audit chain, because "who stopped the fleet and why" is the first question in the post-incident review. Once confirmed: red banner naming the operator and the reason, header glows red, and the header shows the exact flip latency.

From that instant every action from every agent is denied at check 1, **including any payment already sitting in the approval queue**. Say that part out loud: it is the defect this build fixed, and a judge will test it.

The halt survives a restart. A crash loop is not a way around the kill switch.

### 8.2 Revoke / Restore
Surgical containment for one agent, with a reason. Everything else keeps running. The incident engine can also do this on its own: watch the rogue scenario quarantine billpay-agent without anyone clicking.

### 8.3 Approve / Reject
Sign in as `approver`. Approving re-runs every gate and shows the full re-checked trace in the response. Try it while the fleet is stopped: the approval is refused, with the reason, and the refusal is in the chain.

### 8.4 Simulate tamper, then Verify integrity
Click **Simulate tamper**: the altered row is highlighted in the table immediately, and the amount visibly changes. Then **Verify integrity** turns red and names the exact sequence number.

Be precise about what this proves. A hash chain detects a lazy edit made directly against the database. It does not by itself stop an insider who can rewrite every subsequent hash. That is what **Checkpoint chain** starts to address, and signed and externally anchored checkpoints are the named production step in `TODOS.md`. Claiming more than that is the kind of thing a good judge catches.

To reset the demo, click **Reset demo state**.

### 8.5 Apply live, and simulate first
Drop the risk threshold to 40 and apply, then run the fleet scenario and watch the hold queue fill. Better: open the policy editor, halve a cap, and click **Simulate against last 7 days** before saving. "This change would have denied 2 payments totalling $8,000" is a sentence a risk officer has never been able to say before pressing save.

---

## 9. Command-line scripts (optional now; the console runs everything)

```bash
python agents/fleet.py        # normal ops, one HOLD for approval
python agents/rogue.py        # a prompt-injected servicing agent, $0 out, $720 frozen, then quarantined
python agents/benchmark.py    # latency and throughput, writes docs/benchmark-results.json
python -m pytest tests/ -q    # the full suite, including the adversarial probes
```

The scripts read their bearer tokens from `backend/agent_tokens.json`. They still matter as proof that the gateway is a real network boundary rather than a function call inside a page.

**Recommended demo order (two screens: console on the left, `/journey` on the right):** Reset → apply on the customer screen and watch every decision stream into the console → Downstream down, then click the DENY row to open the trace → file a dispute on the customer screen, approve the hold on the console, and watch the customer screen resolve a second later → Injected agent (the incident opens and quarantines, the customer sees nothing) → Over-blocked, for what the controls cost → EMERGENCY STOP with a reason → try to approve a held payment and watch it refused → Simulate tamper + Verify integrity → Export → policy simulation if there is time.

---

## 10. Numbers to have ready

- **p50 about 0.7 ms** full-pipeline enforcement overhead per action, including FX normalization, the durable audit write and the ledger posting. Run the Benchmark button for live p50/p95/p99.
- **About 0.01 ms** server-side emergency-stop flip.
- **89 automated tests**, including an adversarial suite that replays twelve demonstrated enforcement bypasses, two audit defects and four state-durability defects and asserts each one is closed.
- **8 attack classes** in the rogue scenario, each stopped by a different control.

Everything is reproducible live from the console.

---

## 11. API surface

Every admin endpoint requires an operator session and the right role. Every agent endpoint requires the agent's bearer token.

| Endpoint | Method | Purpose |
|---|---|---|
| `/auth/login`, `/auth/logout`, `/auth/me` | POST/GET | Operator session |
| `/auth/personas` | GET | The role matrix |
| `/v1/health` | GET | Liveness, so an agent can detect a PEP outage and fail closed |
| `/v1/agent/action` | POST | **The gateway.** Identity comes from the token |
| `/v1/decision/{seq}` | GET | The per-control trace for one decision |
| `/v1/agent/offline-grant` | GET | The agent's current signed offline envelope, if any |
| `/v1/agent/reconcile` | POST | Actions taken during a PEP outage, reconciled into the chain |
| `/admin/state`, `/admin/metrics` | GET | Dashboard snapshot; decisions/s, latency percentiles, queue depth, cap utilization, auth failures |
| `/admin/policy/{id}` | GET/PUT | Read or activate a policy |
| `/admin/policy/{id}/propose` | POST | Store a version without activating it |
| `/admin/policy/{id}/versions` | GET | Version history |
| `/admin/policy/{id}/activate/{v}`, `/rollback/{v}` | POST | Dual-controlled activation, rollback |
| `/admin/policy/{id}/simulate` | POST | What-if replay against recorded traffic |
| `/admin/config` | PUT | Fleet cap, risk threshold, hold timeout, quarantine threshold, HITL |
| `/admin/emergency-stop`, `/admin/resume` | POST | Fleet halt and release, reason required |
| `/admin/agent/{id}/revoke`, `/restore` | POST | Per-agent containment |
| `/admin/agent/{id}/offline-grant` | POST | Issue a signed offline envelope |
| `/admin/pending`, `/{seq}/approve`, `/{seq}/reject` | GET/POST | The approval queue |
| `/admin/incidents`, `/{id}/acknowledge`, `/{id}/close` | GET/POST | Incident lifecycle |
| `/admin/accounts`, `/admin/ledger` | GET | Balances and entries |
| `/audit` | GET | Recent records, filterable by outcome and event type |
| `/audit/verify`, `/audit/checkpoint`, `/audit/checkpoints` | GET/POST | Chain integrity |
| `/audit/export` | GET | `?format=csv\|json&from&to&agent&outcome&event_type` |
| `/admin/demo/scenarios`, `/run`, `/reset` | GET/POST | In-console demo control |
| `/admin/audit/tamper` | POST | Demo only, and only while demo mode is on |
| `/ws` | WebSocket | Live stream. Requires a session |

---

## 12. The three questions judges ask

**"What happens when Aegis itself is down?"**
Agents fail **closed**. The SDK checks `/v1/health` and denies locally if the PEP is unreachable, because a governance layer that fails open is not one. Because a hard fail-closed rail turns a PEP outage into a payments outage, an operator can pre-issue a **signed offline grant**: a small, time-boxed envelope bounded on amount, count and action set that an agent may spend inside during an outage. The agent cannot mint or widen one, and every action taken under it is reconciled into the audit chain when the PEP returns. Anything outside the envelope is recorded as a breach.

**"What stops an insider rewriting the audit log?"**
Hash chaining detects an edit made directly against the database and localizes it to the record. It does not by itself stop someone who can recompute every subsequent hash. Checkpoints freeze a root hash; signing them with a key the database writer does not hold, and publishing them externally, is the named next step. Say the limit out loud, then say the fix.

**"Is this real, or a scoreboard?"**
Money moves. An ALLOW posts a double-entry ledger entry and the balances on screen change; a DENY leaves them where they are. Settlement against a real rail is behind the `RailAdapter` seam with a mock core bank in place, and that is a roadmap item rather than a claim.

---

## 13. Quick troubleshooting

- **"reconnecting"** — the server is down or you are signed out. The WebSocket requires a session; sign in again.
- **Clean slate** — click **Reset demo state**. For a full wipe including identity, stop the server and delete `backend/aegis.db*` and `backend/agent_tokens.json`; the fleet reseeds on the next start and issues fresh tokens.
- **Scripts say "No agent tokens"** — start the gateway once so the fleet is seeded.
- **A button is greyed out** — your persona does not have that permission. Check the tooltip and sign in as the right role.
- **Port 8000 in use** — an earlier run is still bound; stop it or use `--port 8001`.
