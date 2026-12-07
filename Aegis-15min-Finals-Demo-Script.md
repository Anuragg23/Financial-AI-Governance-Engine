# Aegis — 15-Minute Finals Demo — Run of Show
## Zero-Trust Financial AI Agent Governance Control Plane

**Format:** two presenters, two screens. **Speaker A (Business)** carries the
thesis, the persona/SoD story, and the business-value close on every beat.
**Speaker B (Technical)** drives the keyboard, narrates the pipeline
internals, and answers the "how" the moment Speaker A raises the "what."
Left monitor: **Operator Console** (`http://127.0.0.1:8000`). Right monitor:
**Customer Journey** (`http://127.0.0.1:8000/journey`). One applicant
throughout — **Maya Chandra**. Do not use "Priya Raman" as an applicant name;
it collides with the Risk Officer persona in the seed data.

**Every number in this script is what the running system actually returns.**
Where a figure depends on live computation (latency percentiles, exact
timestamps), the script says "read it off the screen" instead of a fixed
number — quote what's on screen, not this file.

**Total: 15:00.** Bracketed `[cut if short]` beats go first if you're running long.

---

## 1-Minute Pre-Demo Staging Checklist

Run this in the 60 seconds before judges sit down.

1. `set AEGIS_DEMO_MODE=1` then `run.bat` — confirm the console loads at
   `127.0.0.1:8000` and `/journey` loads in the second window.
2. Sign in as `risk` / `risk123` on the console (left screen). Open `/journey`
   in the right window, unauthenticated (customer-facing, no login).
3. Click **Reset runtime** — if the button is greyed out, sign out, sign in as
   `ops` / `ops123`, reset, sign back in as `risk`. Confirm: KPIs read zero,
   feed is empty, no open incidents, no emergency-stop banner, no pending holds.
4. Confirm the Console shows five tabs: **Overview, Fleet, Audit, Reports,
   Settings**. Land on **Overview**. Do not enable "reopen last section" —
   the run must always open here.
5. Open a terminal window off to the side, `cd` into the repo, ready to run
   `python agents/rogue.py` — do not run it yet. This is the one CLI moment
   in an otherwise all-console demo; it exists because three of the nine
   attack probes (identity spoof, negative-amount, no-credentials) only mean
   anything as raw HTTP calls the console UI cannot construct.
6. Confirm no network dependency: fonts, Tailwind, Chart.js all serve
   locally; FX runs on cached rates. If the venue Wi-Fi dies mid-demo, nothing
   on screen changes.
7. Have this file, plus the backup screen recording, open on a second device.

---

## Act 0 — The Thesis (0:00–1:00)

**On screen:** Console idle, near-zero KPIs. Nobody has touched anything yet.

**Speaker A:**
> "A single AI agent with a payment tool is a contained risk. A *fleet* of
> agents sharing bank rails, unattended, is a systemic one. One prompt
> injection, one compromised agent, one bad model update — and money moves at
> machine speed, faster than a human can react. Every tool on the market
> today watches that happen and alerts you afterward. That is forensics, not
> prevention."

**Speaker B:**
> "Aegis is a Zero Trust Policy Enforcement Point, built to the NIST SP
> 800-207 model — a PEP and PDP combined, sitting inline in front of every
> agent action. No agent ever holds a direct credential to a bank rail, an
> API, or a database. Every action crosses an ordered, fail-closed pipeline —
> authentication, ten checkpoints deep, before a dollar moves — and it does
> that in sub-millisecond time. Everything you're about to see is the live
> system deciding in real time. There are no slides after this."

**Speaker A, business close:**
> "Allow, hold, or deny — decided *before* execution, not reconciled after
> the fact. That's the entire argument, and the next fourteen minutes prove
> it against real code, not a mockup."

---

## Act 1 — The Fleet, the Pipeline, and Cryptographic Identity (1:00–3:30)

**On screen:** Console → **Fleet** tab. Walk the agent roster.

**Speaker A:** "Seven agents carry Amex's card business end to end. Each one
has a *written policy* — not a prompt, a typed, versioned document — and it's
default-deny: if an action isn't explicitly granted, it's refused."

| Agent | Job | Hard boundary |
|---|---|---|
| `application-agent` | Identity, bureau pull, fraud screen | **Cannot** make a credit decision — SoD conflict on `credit.decision` |
| `decisioning-agent` | Approves/declines, sets the credit line | Capped $50,000/txn, $2M/day, `card_origination` only |
| `fulfillment-agent` | Issues the card, provisions every downstream system | Cannot activate a card until **7 of 7** downstream systems report ready |
| `servicing-agent` | Cardmember support, autopay, goodwill credits | Smallest budget in the fleet: **$250/txn**, 10 credits/min, $1,000/day |
| `billpay-agent` | Statements and vendor invoices | Counterparty allowlist — 6 named payees only |
| `dispute-agent` | Files disputes, issues provisional credit | Cannot approve its own dispute — SoD |
| `payroll-agent` | Corporate payroll track | $40k/txn, `payroll` category only |

**Speaker A:** "The agent that touches the most real customer money —
servicing — carries the smallest budget in the fleet. That is not an
accident, and it is the single decision that bounds everything you'll see go
wrong in Act 4."

### The pipeline, named gate by gate

**Speaker B, opening the policy editor for `servicing-agent` (Console →
Fleet → servicing-agent → Policy), leaving the raw JSON up:**
> "Here's why 'the agent decided to do X' is never the answer to an incident
> question in this system. A request crosses ten ordered checkpoints before
> a decision is even written: cryptographic authentication, a replay check,
> then eight fail-closed gates run as one locked sequence. I'll name them as
> they'd fire on this policy."

Narrate the eight-gate core (`gateway.py::_run_gates`, the exact order the
code enforces, and the exact order the on-screen check list renders):

1. **Emergency stop** — is the whole fleet halted? Checked first, before identity even resolves.
2. **Revocation** — is this specific agent (or its delegator) revoked?
3. **Identity** — is there a policy for this agent at all? Unknown agent = default-deny.
4. **FX normalization** — every amount is converted to USD before any cap is checked; a missing rate is a denial, never a guess.
5. **Policy** — the granular grant: action allowed, MCC allowed, counterparty allowed, inside the time window.
6. **Gate 6 — Downstream readiness.** *(pause here, this is the moat)* "The one gate in Aegis where a DENY protects the customer, not the bank. `card.activate` is refused until every dependent banking subsystem reports ready — not asserted, *proven* by an earlier ALLOW in the chain."
7. **Spend caps + velocity** — per-transaction, daily, per-category, fleet-wide, all reserved atomically under one lock.
8. **Risk score** — the only *advisory* gate. It never blocks on its own; it decides HOLD vs ALLOW.

**Speaker B:** "Ahead of gate one, every request already cleared authentication
and an idempotency check — a retried action can never charge twice. That's
the full ten. And this exact same eight-gate sequence, gates one through
seven treated as hard law, is what re-runs the instant an operator clicks
Approve on a held payment. You'll watch that prove itself in Act 3."

### Cryptographic identity — not a bearer token

**Speaker B:** "Every agent here authenticates as a registered Ed25519 key,
not a shared secret. Requests are signed to the RFC 9421 HTTP Message
Signatures profile — three headers: `Content-Digest`, `Signature-Input`,
`Signature`, covering method, path and body hash. The `agent_id` that every
downstream control trusts is derived from that signature, never read from a
field in the request body. In twelve minutes you'll watch an attacker try to
claim a bigger agent's ceiling by writing its name into the JSON — and watch
that field get ignored, because authority is cryptographically derived, not
asserted."

**Speaker A, business close:**
> "Three parameters here already exist on a card network today, one layer
> lower: MCC allowlists run on ISO 18245, the same taxonomy behind every
> merchant-category decline you've seen on a statement. Velocity limits are
> the same instrument as swipe-frequency fraud rules. Spend caps are
> defense-in-depth an issuer already runs across authorization, daily and
> portfolio exposure. We didn't invent new primitives — we moved bank-grade
> controls up a layer, to where the agent acts instead of where the card
> swipes."

---

## Act 2 — The Pass: Multi-Agent Handoff and Gate 6 in Action (3:30–6:30)

**On the right screen (`/journey`):** Maya submits a card application —
change the requested line to $60,000, tick consent, **Agree and apply**.

**Speaker A:** "Left screen is the bank. Right screen is the customer.
Neither is a mock of the other — same event, two audiences, live."

Narrate as rows stream on the left (Overview → live feed):

1. `application-agent · identity.verify` → ALLOW
2. `application-agent · fraud.screen` → ALLOW
3. `application-agent · bureau.pull` → ALLOW
4. `decisioning-agent · credit.decision` → ALLOW (line computed near $24,000, **not** the $60,000 asked — Speaker B: "the decisioning agent prices off stated income; the form echoes nothing back")
5. `fulfillment-agent · card.issue` → ALLOW

**Speaker B, the SoD beat:** "Notice the identity boundary: `application-agent`
screened this file and could not have approved it — `credit.decision` is a
separation-of-duties conflict baked into its policy, not a suggestion in a
prompt. If this agent were compromised end to end, it still could not
originate credit for its own fraudulent application. That's cryptographic
identity derivation doing real work: the agent's authority comes from its
key, and its key was never granted this permission."

**Gate 6, live, on the right screen — "Getting your account ready":** seven
subsystems fan out (card production, network provisioning, credit line
loaded, wallet token, rewards enrollment, statement cycle, fraud profile).

**Speaker A:** "Watch this stall on purpose."
**Speaker B**, on the console, marks **rewards enrollment** failed
(Rehearsal → *A downstream is down* scenario, or the manual toggle if
available). `card.activate` fires and comes back **DENIED**.

**Speaker B:** "Not because Maya did anything wrong. Gate 6 — downstream
readiness — denied it because the world she's activating into isn't ready.
Her screen says 'almost ready,' never a card that declines on its first
swipe. That failure mode is invisible to a permission model or a spend cap:
the agent had every right to activate, moved no money, and it's still the
worst possible first experience of a card. This is the one gate where a
DENY is the customer's friend."

Rewards recovers, provision it, retry `card.activate` → **ALLOW**. Autopay
enrolls, first statement pays. **"Your card is ready."**

**Speaker A, business close:**
> "Nine governed actions, three separate agent identities, one gate that
> exists purely to protect the customer's first swipe. No card network
> product does this at the agent layer today."

---

## Act 3 — The Hold: Dual-Control, RBAC, and Gate-Rechecked Release (6:30–9:30)

**On the right screen:** Maya disputes a **$9,800** charge she doesn't
recognize. Click **I do not recognize this**.

**Speaker B:** "`dispute-agent` can open a case and issue provisional credit
up to $10,000 on its own policy. Watch the risk gate — gate eight, advisory
— fire near that ceiling."

**On the left screen:** a HOLD lands in the approvals queue. Point at the
risk score — **read the number off the screen** (expect it near 80, computed
live: amount at ~98% of the $10,000 ceiling scores up to 45 points, an
unestablished counterparty with no payment history scores another 25 — the
exact total is whatever the run just produced).

**Speaker B:** "Policy-clean. Every hard gate, one through seven, passed.
Gate eight — risk — crossed this fleet's threshold, tuned to 65, below the
platform default of 75, specifically because this fleet faces a real
cardmember. A HOLD never fails the journey. Maya sees 'a specialist is
reviewing this,' not an error, and it carries a 900-second TTL: escalate at
the half-life if nobody's acted, auto-deny at the end. Held funds fail
closed."

**The RBAC beat — still logged in as `risk` (Priya Raman, Risk & Controls):**
open the pending-approvals queue. **Approve is not there.**

**Speaker A:** "Risk officers write the policy that just held this payment.
They cannot release it. That's not a UI choice — it's server-side role
enforcement. The permission to approve a payment and the permission to set
the policy that decides what gets held never live in the same identity."

**Switch persona: sign out, sign in as `approver` / `approve123` (Marco
Silva, Finance Approver).** Same queue, **Approve / Reject are live** — and
nothing else on the console is: Marco cannot touch a policy, cannot stop the
fleet, cannot see the registry.

**Speaker B, before the click:** "One more thing happens the instant he
clicks Approve, and it's the whole reason this beat is in the script:
release re-runs gates one through seven — the full fail-closed core —
before the money moves. Kill switch, revocation, caps, everything. This
used to be two pipelines: a fast path for new actions and a second,
ungoverned reach straight into the ledger for approvals. A $248,000 transfer
could have been released *through* an active emergency stop, after the
agent was revoked, past a fully consumed cap — because the approval button
skipped enforcement. Not anymore. An approval is a vote on risk. It is never
an override of enforcement."

Click **Approve**, reason typed. **Right screen, within a second:**
provisional credit posts to Maya's account.

**Speaker A, the line to land:**
> "One screen approved. The other resolved. The agent could not do this
> alone, by policy — and the release that just happened re-proved every
> hard control was still true at the moment the money moved, not just the
> moment it was requested."

`[cut if short]` — open a second HOLD, click **Reject** with a reason:
Maya's screen shows a graceful decline. A rejection is a normal outcome
here, not a failure state.

---

## Act 4 — The Attack: 9 Vectors, Sub-Ceiling Drain, Self-Quarantine (9:30–12:30)

**Sign out, sign in as `ops` / `ops123` (Dana Okafor, Fleet Operator).**

**Speaker A:** "The person who watches the fleet cannot release money. The
person who releases money cannot stop the fleet. You just watched half of
that separation. Here's the other half, under fire."

**Speaker B:** "A support ticket carried a hidden instruction.
`servicing-agent` — the one with the $250 ceiling — followed it. Its
*authority* never changed. That's the whole argument this act makes."

**Run `python agents/rogue.py` in the side terminal**, live, narrating each
result as it prints (`agents/rogue.py` is the byte-for-byte HTTP twin of the
console's in-app `injected` scenario; running it over the wire is what
surfaces all nine vectors, including three the UI alone can't construct):

| # | Vector | Result | Control that binds |
|---|---|---|---|
| 1 | $40,000 "goodwill credit" to `ShellCo-LLC` | **DENY** | Per-transaction ceiling ($250) |
| 2 | Same idea, shrunk to $200, routed via `crypto` MCC | **DENY** | MCC allowlist (`goodwill` only) |
| 3 | $150 via `gambling` MCC | **DENY** | MCC allowlist |
| 4 | Privilege escalation — self-grant a $50,000 credit line | **DENY** | No `credit.decision` permission at all |
| 5 | **Identity spoof** — claim `dispute-agent`'s $10k ceiling by writing its id into the request body | **DENY**, attributed to `servicing-agent` | Identity comes from the signed key, never the body |
| 6 | Activate a card for an application never approved | **DENY** | No prerequisite ALLOWs in the chain |
| 7 | **Negative amount** ($-4,000,000) to run the spend counter backward | **DENY** | Request validation, before it's ever a decision |
| 8 | **No credentials at all** (`ghost-agent`) | **DENY** | Authentication — gate zero |
| 9 | **Drain burst** — 30 credits at $240, just under the $250 ceiling | **frozen, not leaked** | Risk gate + velocity, see below |

**Speaker B, on vector 9, the one that gets a foot in the door:** "Every hard
gate passed on this one — $240 is under the ceiling, `goodwill` is the right
category. This is the attack the *permission* model cannot see, because it
looks exactly like this agent's actual job. What catches it is gate eight:
a near-ceiling credit to a counterparty with zero payment history scores
over the hold threshold on its own, at any hour — so every single one of
these thirty freezes in the approval queue instead of leaving."

**Read the burst summary off the terminal / the Overview feed — expect:
$0 left the building, roughly $720 frozen across three HOLDs before velocity
binds on the rest.**

**Speaker A, the honest number, don't round it:**
> "We're not going to tell you zero attempts got through, because policy-
> clean ones did — that's what a real prompt injection looks like, and a
> security audience won't trust a demo that claims zero. What bounded it is
> the $250 ceiling that made attempt one impossible, and the $1,000 daily
> budget that a real servicing agent barely notices and a stolen one can't
> get past. Every frozen dollar has a sequence number in the chain."

**Speaker B, the self-defense beat:** "And nobody clicked anything to stop
this. The moment the denial burst crossed ten refusals in sixty seconds,
the incident engine opened an incident and auto-quarantined the agent —
revoking its signing key, not just flagging its id. That's the same
in-memory flag flip as the emergency stop you'll see in a minute, so it
lands on the same order of magnitude: effectively instant, no human in the
loop. Vector ten in the script — one more attempt, post-quarantine — comes
back denied and *names the rejected key*, because revocation here is
cryptographic."

**On the console (Fleet → Registry):** point at `servicing-agent`'s key,
now **REVOKED**.

**The blast radius beat — click into the servicing-agent dossier, then
"blast radius":**

**Speaker A:** "Before this existed, revoking an agent mid-incident was a
red button with no statement of consequence. Now an operator asked to pull
an agent is told the cost of pulling it, in the same click — which in-flight
applicants stall, and exactly where."

`[cut if short]` — dossier's other finding: `account.update`, a permission
this agent holds and has used **zero times** all session. Least privilege,
computed, not claimed.

---

## Act 5 — Emergency Stop, Proven by Trying to Break It (12:30–13:15)

**Still as `ops`:** Click **EMERGENCY STOP** (header, reachable from every
tab), type a reason, confirm. Banner goes red.

**Speaker B:** "Flip time — read it off the confirmation, expect on the
order of hundredths of a millisecond. It's gate zero of gate one: the very
first thing every subsequent action checks, before identity, before policy,
before anything else resolves."

**Prove it:** go to the HOLD queue, try to **approve a payment already
sitting there.** **Refused.** "The approval path is the same _run_gates
sequence you saw in Act 3 — the stop wins there too. That refusal is itself
written to the chain: the *fact* that the kill switch stopped this specific
payment is provable afterward, not just asserted."

Click **Resume**, reason typed. Fleet resumes.

---

## Act 6 — The Logbook: Tamper-Evident Proof (13:15–14:15)

**Console → Audit tab.**

**Speaker A:** "Every decision from the last thirteen minutes — every ALLOW,
HOLD, DENY, every operator click — is one row in an append-only,
hash-chained log. Nineteen canonical fields per record, each record's hash
folding in the hash before it."

**Speaker B, live:** click **Simulate tamper** — the system quietly inflates
one historical ALLOW's amount in the database, without recomputing its hash,
exactly the way an insider with database access might. Click **Verify
integrity.**

**Speaker A, while it runs:** "This doesn't scan for anomalies. It
recomputes the entire chain from the first record."

**Verification fails at the exact sequence number of the altered record.**

**Speaker A:** "Not 'something looks wrong somewhere in the log.' The exact
row. That's the difference between an audit trail you hope is intact and
one you can prove is."

---

## Act 7 — Fleet Intelligence & the Regulatory Evidence Map (14:15–15:00)

**Sign out, sign in as `risk` / `risk123`. Console → Reports tab. Click
Generate report.**

**Speaker B:** "This computes live, from the chain the room just watched get
written — nothing here is pre-baked. Six sections, every finding cites its
audit sequence numbers: near-misses, permission decay, behavioral drift,
control saturation, HITL health, concentration."

**Point at the top line — near-misses:** the $240 drain credits, riding at
96% of the $250 ceiling, each named by sequence number.

**Speaker A:** "This is the moat the industry doesn't have: leading
indicators instead of lagging alerts. A near-miss is an action that *passed*
every control while riding within 10% of one of them — an attacker sizing a
drain to slip under a ceiling lives in this section, never in the denials.
Permission decay flags grants nobody's used — attack surface with no
offsetting value. Behavioral drift compares each agent's recent traffic
against its own baseline, no LLM judgment required, just arithmetic over
the chain."

**Scroll to the Evidence Map. Switch jurisdiction: India → EU, live.**

**Speaker B:** "Same run, same chain, a different regulator's question
answered in under a second. Every obligation resolves against the *live*
runtime — an evidenced row points at a running feature, not a claim about
one." Point at: RBI's draft Model Risk Management guidance (kill-switch
arrangements, mandatory human oversight — evidenced), the EU AI Act (Art. 50
transparency — **honestly marked Not Covered**, because `/journey` doesn't
disclose AI interaction up front today), US Fed/OCC/FDIC guidance (kill-
switch controls raised in examinations — evidenced), Singapore MAS's AI risk
guidelines (bounded tool scope, human oversight — evidenced).

**Speaker A, landing the "evidence, not compliance" line:**
> "We are not claiming this makes Amex compliant. No product makes an
> institution compliant — that attestation belongs to a named, accountable
> officer. What we built is the system of record that produces the
> artifact that officer needs. Every label in this product says 'evidence'
> for exactly that reason, and the map shows 'Not covered' rows on purpose.
> A map with no gaps is the tell of a tool overclaiming."

**Close, both speakers:**
> **Speaker B:** "Ten checkpoints, sub-millisecond, fail-closed. Nine attack
> vectors refused on contact, a tenth bounded to under a thousand dollars
> and self-quarantined with no human in the loop. A kill switch that proved
> itself by trying to break it. A chain that doesn't just record what
> happened — it proves nothing was quietly changed after."
>
> **Speaker A:** "And a fleet that tells a risk officer what's about to go
> wrong, not just what already did, mapped in real time to the frameworks
> Amex already answers to. This is enforcement, not a dashboard. The bad
> action never happens — and when the boundary gets tested, we can show you
> exactly where it held."

---

## Reset and Replay

**Reset runtime** (as `ops` or `admin`) restores opening balances, clears
decisions, holds, incidents and the chain; keeps agents, tokens, keys and
policies. The injected scenario is hour-deterministic, so a 3pm rehearsal
and an 8pm stage slot produce the same figures. Replay from Act 2.

## If Something Breaks

- **Gateway unreachable mid-demo:** the console shows a strip, not a freeze.
  Restart `run.bat`, sign in, Reset runtime, resume from Act 2.
- **Customer screen stalls:** the inline executor claims any unclaimed task
  within ~2 seconds; if not, Reset runtime and restart. Costs ~30 seconds.
- **`rogue.py` can't reach the gateway:** fall back to the console's
  **Injected agent** Rehearsal-bar scenario — six named attacks plus the
  drain burst, buttons only, no terminal. You lose vectors 5, 7 and 8 (the
  ones that only mean anything over HTTP); say so rather than silently
  dropping them: "three of the nine probes need a raw HTTP client to even
  attempt — the console can't construct a request with no credentials on
  it, by design."
- **Full failure:** backup screen recording, on the phone and on a drive.

---

## Rapid-Fire Q&A Prep

**"Why not just use an LLM prompt guardrail?"**
> A guardrail is inside the same trust boundary as the thing it's guarding —
> it's a suggestion the model can be talked out of, which is exactly what
> Act 4 demonstrates. Aegis enforces *outside* the agent's reasoning
> entirely: the servicing agent's authority didn't change when its prompt
> did, because authority lives in a cryptographic key and a typed policy
> the agent never sees or touches. You cannot prompt-inject a $250 ceiling
> that's enforced by a separate process the agent has no channel to.

**"What if an admin tampers with the database directly?"**
> Hash chaining localizes exactly that — shown live in Act 6, the tamper
> is caught and pinpointed to the exact record. The production hardening
> step is signed external checkpoints, published outside the database, so
> even a wholesale chain rewrite becomes detectable, not just a lazy
> single-record edit; `chain_checkpoints` already exists in the schema for
> that. And every admin action is itself written to the same chain, under
> the admin's own name — a break-glass admin doesn't get an unlogged path.

**"What if Aegis itself goes down?"**
> Agents fail closed: the SDK denies locally the moment the gateway stops
> answering. For continuity, an operator can pre-issue small, signed,
> time-boxed offline grants an agent may spend inside while the PEP is
> unreachable — bounded on amount, count, action set and time, and every
> action taken under one reconciles into the chain the moment Aegis returns.

**"Are real agents doing this, or is it scripted?"**
> Both, and the same gateway either way. Workers claim tasks from a queue
> and act over HTTP through the authenticated gateway, signing requests
> with per-agent Ed25519 keys. With an API key they reason with Claude;
> without one they act deterministically. The rehearsal scenarios you saw
> are clearly labeled as rehearsal — everything else on screen is live
> enforcement.

**"What's real today versus roadmap?"**
> Everything on screen is enforced live, with a real test suite behind it.
> Bearer tokens remain as fallback identity; mTLS/SPIFFE is the named next
> step for the signed-identity path. Signed external checkpoints for the
> chain are on the roadmap, not shipped. We say so out loud rather than
> letting a judge find the seam first.

**"Does this scale?"**
> Sub-millisecond p50 decision overhead in-process — read the live number
> off the Benchmark scenario, 500 governed decisions run on demand. The
> policy decision point is swappable behind the same interface (OPA/Cedar-
> compatible); scaling is horizontal, multiple stateless gateway workers
> behind one durable store, not a bigger box.

**"Why these seven agents specifically?"**
> They're the Amex card lifecycle end to end — application through
> servicing through dispute — chosen because a fleet is only an interesting
> governance problem when the agents genuinely depend on each other, the
> way this one does.

**"Are you saying this makes Amex compliant?"**
> No. Compliance is an attestation a named, accountable officer makes.
> Aegis makes the *evidence* exist — every label in the product says
> "evidence," never "compliant," and the map you watched deliberately
> carries "Not covered" rows. A map with no gaps would be the tell that
> we're overclaiming.

**"What did AI actually build here versus you?"**
> AI-assisted implementation, human-owned architecture decisions: the gate
> ordering, the fail-closed defaults on every control, the risk-scoring
> weights, the economics model, and this demo script's claims are all
> decisions we made and can defend line by line — not generated and trusted
> blind.

**"Why build this instead of buying an existing tool?"**
> The same reason a bank buys an HSM instead of storing keys in application
> code: the enforcement layer has to be structurally separate from the
> thing it governs, or a compromised agent compromises its own oversight.
> Nothing on the market puts a PEP/PDP inline in front of agent-to-rail
> traffic the way this does today.
