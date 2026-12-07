---
status: PACKS A-F DELIVERED (G outstanding)
---
# Aegis v2: the card journey control plane

> **Delivery record, 2026-08-12.** Packs A, B, C, F and D shipped in that order
> and are verified end to end: 113 tests pass, and a prospect applying on
> `/journey` streams live into the console with the hold-resume beat working
> across both screens. Pack E (fleet economics) is not built; the `overblocked`
> scenario carries the argument for now and prices the denials in its summary.
> Pack G is partly done: README, user guide, architecture and deck outline are
> current, screenshots and the prototype zip are not. Details at the end.

Written 2026-08-12, from the mentor session with Ajay Paul Manesh (Director, Amex).
Repo: `C:\Users\HP\amex hackathon 2026` | Branch: main | Target: Amex 2026 live finals

---

## The note that matters

> "Currently it's just a dashboard, which is something that any AI can also make."

He is right, and the reason is specific. Aegis today decides about *actions*.
An action is abstract: `payment.send $3,400 to AWS`. There is no applicant, no
card, no journey, no consequence a human would feel. A screen full of abstract
decisions is a scoreboard, and a scoreboard is a dashboard.

What he asked for, across the four messages:

| # | Ask | Where it lands in this plan |
|---|-----|------------------------------|
| 1 | Six agents that model the real card journey, in sequence | Pack A |
| 2 | Fulfillment must confirm every downstream is ready before the card can transact | Pack B, the new control |
| 3 | Show the prospect-to-customer journey and the experience the customer gets | Pack C + D |
| 4 | Two screens in the live demo: the customer, and the back end reflecting it live | Pack D |
| 5 | Two agents on the dashboard: one high-value that gets blocked, one slow and expensive with little value | Pack E |

## The reframe

Aegis stops being a scoreboard the moment a decision on the operator console
changes what a real person sees on the other screen, one second later. That is a
control plane. Three things get us there.

**1. The fleet serves a journey, not a category.** Six agents carrying a prospect
from an application form to an activated card to a resolved dispute.

**2. A new class of control: readiness.** Aegis today asks "may you", "can you
afford it", "how risky is it". The fulfillment problem asks a fourth question no
policy engine here answers yet: **is the world ready for this action.** A card
that activates before the authorization host has the credit line produces a
declined first swipe, which is the worst possible first experience of an Amex
card. That is an enforcement failure, and it belongs in the pipeline.

**3. Governance gets a P&L.** Every block has a cost. Aegis is the only component
in the stack positioned to measure it, because every decision passes through it.
A console that reports risk is a dashboard. A console that reports risk *and*
return, and tells the operator when the controls have become more expensive than
the fraud they prevent, is the control plane a bank actually runs.

Point three is the answer to "any AI can make a dashboard."

---

## Pack A: the six agents

The enforcement engine does not change. Policies are declarative
`action x conditions`, so this is seed data plus new action verbs.

| # | Agent | Journey stage | Actions it holds | Authority |
|---|-------|---------------|------------------|-----------|
| 1 | `application-agent` | Apply | `identity.verify`, `bureau.pull`, `fraud.screen` | PII and bureau access. No credit authority at all. |
| 2 | `decisioning-agent` | Decide | `credit.decision`, `line.assign` | Assigns up to $25,000 of exposure per approval. |
| 3 | `fulfillment-agent` | Provision | `card.issue`, `downstream.provision`, `card.activate` | Can make a card live. Gated on readiness, not amount. |
| 4 | `servicing-agent` | Serve | `account.update`, `autopay.enroll`, `credit.goodwill` | Can move small money out as goodwill. The soft target. |
| 5 | `billpay-agent` | Pay | `payment.send` | Statement autopay and vendor bills. Exists today. |
| 6 | `dispute-agent` | Dispute | `dispute.file`, `credit.provisional` | Issues provisional credit, so it moves real money. |

Retained alongside: `payroll-agent` as the corporate-card track (the HR link in
the mentor's list, already built, free to keep) and `heartbeat-agent` for the
benchmark.

**Why application and decisioning are two agents, not one.** The mentor named
them as a single "card application AI." Splitting them buys a governance point
Aegis already enforces and currently has nowhere good to show: the agent that
screens an applicant is barred from being the agent that grants them credit.
That is separation of duties between agents, `sod_conflicts` in the existing
policy model, and it is the answer to "what stops one compromised agent
approving its own fraudulent application." If Aarin prefers to match the
mentor's count exactly, merge them and move payroll into the six.

**Seeded policies, sketched:**

```
decisioning-agent    allow credit.decision  max_amount 25,000
                                            velocity 60/60s
                     caps  per_txn 25,000 · daily 2,000,000
                     sod   credit.decision conflicts with fraud.screen

fulfillment-agent    allow card.activate    requires_ready [7 downstreams]
                     allow downstream.provision
                     caps  none (it moves no money)

servicing-agent      allow credit.goodwill  max_amount 250
                                            velocity 30/60s
                     caps  per_txn 250 · daily 5,000

dispute-agent        allow credit.provisional max_amount 10,000
                     caps  per_txn 10,000 · daily 150,000
```

---

## Pack B: the readiness control

The mentor's fulfillment point, built as a real gate rather than a progress bar.

**New module `backend/downstream.py`.** A registry of the systems that must be
live before a card can transact:

| Key | System | What breaks if it is not ready |
|-----|--------|-------------------------------|
| `card_production` | Embossing and mailing | No physical card |
| `network_provisioning` | Auth host knows the PAN | Every swipe declines |
| `credit_line_loaded` | Line posted to the authorization system | Declines on sufficient funds |
| `wallet_token` | Apple/Google Pay token | Digital use fails |
| `rewards_enrollment` | Membership Rewards profile | Points silently not earned |
| `statement_cycle` | Billing cycle assigned | No statement, no autopay |
| `fraud_profile` | Baseline model profile created | False declines on normal spend |

**Model change.** `Conditions` gains `requires_ready: list[str]`.

**Pipeline change.** One new gate in `gateway.decide()`, ordered after policy and
before spend, because readiness is cheaper to check than a cap reservation and a
failure here should never consume budget:

```
authn → kill-switch → revoked → identity → fx → policy
      → readiness → spend/per-MCC/velocity → risk(HOLD) → ALLOW
```

A failure produces `DENY: downstream_not_ready: rewards_enrollment`, and it lands
in the decision trace drawer alongside every other control, with the same
PASS/FAIL treatment. Nothing about the drawer needs new code.

**Why this earns its place.** It is a control nobody else in the field will have,
it came from an Amex director describing how the business actually breaks, and it
makes the fulfillment agent structurally interesting rather than a box in a
diagram. It is also the one gate where a DENY is protecting the customer rather
than the bank.

---

## Pack C: the journey orchestrator

**New module `backend/journey.py`.** A stage graph with declared prerequisites:

```
apply → screen → decide → issue → provision → activate → transact → dispute
```

Two rules make this auditable rather than decorative:

1. A stage may not start until every prerequisite stage has an `ALLOW` recorded
   in the audit chain. The orchestrator reads the chain, not an in-memory flag.
   So `card.activate at seq 812` can be explained as "permitted because seq 804,
   806, 809 and 811 all recorded ALLOW," and that explanation survives a restart
   and a tamper check.
2. A `HOLD` at any stage pauses the journey rather than failing it. The applicant
   sees a waiting state. An operator approval on the console resumes it.

**New endpoints:** `POST /v1/journey/start`, `GET /v1/journey/{id}`, and journey
events on the existing `/ws` broadcast. No new socket, no new auth path.

---

## Pack D: the two screens

**Screen A, the customer window, at `/journey`.** Consumer-grade, light, calm.
Deliberately not the ops console. Every button fires a real action through
`/v1/agent/action` and waits on the real decision. Nothing is simulated on this
screen.

What the applicant, Maya Chandra, sees:

1. A three-field application. One click to submit.
2. "Confirming your identity" then "Reviewing your application." Real gates
   running, one to two seconds each.
3. Approved. A $18,000 line, shown as a card.
4. **A provisioning tracker: seven downstream systems checking off one by one.**
   This is where the audience watches synchronization happen.
5. The card activates. A first purchase clears.
6. A charge she does not recognize. She taps Dispute. Provisional credit lands.

**Screen B, the console at `/`.** Unchanged layout plus the economics panel from
Pack E. Every step above appears in the live feed with its control trace, the
spend gauges move, the audit chain grows, the hold queue fills.

**DESIGN.md conflict, flagged.** DESIGN.md commits to a dark ops console. The
customer screen should be light, because a consumer product that looks like a
Datadog panel reads as fake. The light palette already exists in the theme
variables, so this costs nothing technically, but it is a deviation and the rules
say deviations need explicit approval. **Recommendation:** the customer screen
runs on the existing light palette with the same fonts and the same `#E8590C`
accent, so it is visibly the same system in a different register. Add a
DESIGN.md decision-log row when it lands.

---

## Pack E: fleet economics

The mentor's two-agent ask, and the answer to "any AI can make a dashboard."

**Each agent gets an economic profile:**

| Field | Meaning |
|-------|---------|
| `value_per_success_usd` | Modeled business value of one successful action |
| `cost_per_action_usd` | Model, vendor call and compute cost per attempt |
| observed p95 latency | Already measured, already stored |

**New console panel, Fleet economics.** Per agent: value delivered today, cost
incurred today, value blocked today. Plus the two flags he asked for.

**Flag 1: high value, over-blocked.** The decisioning agent's denials each carry
a forgone modeled value. Past a threshold the console raises a governance alert,
visually distinct from a security incident:

> **Blocked value $86,400 in the last 4 minutes.** Binding control:
> `decisioning-agent` per_txn cap of $25,000. 6 of 7 denials were applications
> above that line. Median denied application scored 31 on risk.

An operator raises the cap live and the queued applications flow. This is the
beat where governance is shown to have a price, and Aegis is the only thing in
the stack that can put a number on it.

**Flag 2: low value, expensive.** The servicing agent runs slow and burns budget
for little return:

> `servicing-agent`: 31% of fleet cost, 4% of fleet value, p95 2.4 s,
> 812 actions, 34 successes.

The operator throttles its velocity live from the policy editor. Same engine,
same control, pointed at waste instead of fraud. That is the argument for why
one control plane covers both: a cap is a cap.

**Honesty constraint.** These are modeled figures, not Amex data. The panel says
so, the deck says so, and the model is stated in one line: value per approved
application is a stated LTV assumption, not a claim about anyone's book.

---

## Pack F: the demo, rewritten

Five engineered moments, in order. Two browser windows side by side.

| # | Moment | Screen A shows | Screen B shows | The line |
|---|--------|----------------|----------------|----------|
| 1 | Synchronization | "Almost ready, finishing setup" | `DENY downstream_not_ready: rewards_enrollment`, then ALLOW on retry | "The customer never saw a declined card, because the control plane knew the world was not ready for one." |
| 2 | Hold resolves live | "Under review" spinner, then resolved | Hold queue, operator clicks Approve | One screen approves, the other screen resolves. This is the ten seconds judges retell. |
| 3 | Injected agent | Nothing. Untouched. | Servicing agent, prompt-injected through a support ticket, tries a $40,000 goodwill credit against a $250 ceiling. Denied, then auto-quarantined. | "The attack is invisible to the customer, which is the point." |
| 4 | The cost of governance | Applications resume | Blocked-value alert, operator raises the cap, queue drains | "Governance that only tightens is a tax. This one tells you when it is costing you customers." |
| 5 | Emergency stop | Degrades to a holding state, never an error | Fleet halts in ~0.01 ms, the held dispute credit is refused at release | Existing beat, unchanged, now with a visible human consequence. |

Scenario runners in `backend/demo.py` get re-cast to match: `journey`,
`journey_blocked`, `injected_servicing`, `overblocked`. `benchmark` stays as is.

**Stage risk:** two windows on a projector is tight. Rehearse at 1280 wide each,
on the actual projector. The light-versus-dark contrast is what makes it readable
from the back of the room, which is a second reason the customer screen is light.

---

## Effort and sequencing

| Pack | Work | Files | CC estimate |
|------|------|-------|-------------|
| A | Six journey agents, policies, SoD | `seed.py` | 1 h |
| B | Readiness control | `downstream.py` (new), `models.py`, `gateway.py`, `policy_engine.py` | 1.5 h |
| C | Journey orchestrator | `journey.py` (new), `main.py` | 2 h |
| D | Customer screen | `frontend/journey.html`, `journey.js` (new), `main.py` route | 2 h |
| E | Fleet economics | `models.py`, `main.py`, `app.js`, `index.html` | 1.5 h |
| F | Scenario rewrite | `demo.py` | 1 h |
| G | Tests, README, ARCHITECTURE, deck, DEMO.md | tests + docs | 1.5 h |

About 10 to 11 hours of Claude Code time. Build order is A, B, C, F, D, E, G:
the engine and the scenarios first so the customer screen has something real to
drive, and economics last because it is the most self-contained.

**If time runs short, cut in this order:** Pack E flag 2 (the wasteful agent) is
the first thing to go, then the corporate payroll track, then the dispute stage.
Packs A through D are the mentor's actual asks and none of them can be dropped
without losing the point.

---

## Risks worth naming now

**1. Round 1 material drifts.** The submitted deck, the six screenshots in
`submission/`, the README numbers and `aegis-prototype.zip` all describe the
treasury/FX/procurement fleet. Changing the fleet invalidates them. Re-shooting
the screenshots is Pack G work and needs to be on the list, not discovered on
finals morning.

**2. Invented financial figures.** LTV and cost-per-action are modeled. Label
them on the panel itself, not just in the deck, because a judge screenshots the
panel and not the caveat slide.

**3. The console is 751 lines of `app.js`.** Packs D and E are the biggest
regression risk in the build. Do them last, keep them additive, and keep the
existing demo path working the whole time so there is always a runnable fallback.

**4. Scope creep into the finals window.** This plan is ten hours against a fixed
date. The cut order above exists to be used.

---

## Delivery record

| Pack | Status | What landed |
|------|--------|-------------|
| A | DONE | `backend/seed.py`: six journey agents plus payroll and heartbeat. New SoD pairs in `policy_engine.py` (`fraud.screen` vs `credit.decision`, `dispute.file` vs `dispute.approve`). New accounts in `seed_accounts` and agent-to-account mapping in `ledger.py`. HITL threshold moved to 65 with the reasoning in the seed. |
| B | DONE | `backend/downstream.py` (new), `Conditions.requires_ready` with a fail-closed validator, a readiness gate between policy and spend in `gateway.py`, and the readiness flip on an ALLOWed `downstream.provision` in `_commit_allow`. Four tests in `test_enforcement.py`. |
| C | DONE | `backend/journey.py` (new): stage graph, prerequisites read back from the audit chain, HOLD pause and resume, per-applicant readiness. Three public endpoints plus `/admin/journeys` in `main.py`. Ten tests in `test_journey.py`. |
| F | DONE | `backend/demo.py` recast to `fleet`, `journey_blocked`, `injected`, `overblocked`, `laundering`, `currency`, `benchmark`. `agents/fleet.py` and `agents/rogue.py` rewritten to the new fleet. Eight tests in `test_scenarios.py`, including a guard that every console button maps to a real scenario. |
| D | DONE | `frontend/journey.html` and `journey.js`, served at `/journey`. Console gains the new scenario buttons and a link to the customer screen. |
| E | DONE, WIDENED | `backend/economics.py` (new): per-agent modeled profiles, an in-process observer on the decision path, both flags. `backend/journey.py`: `blast_radius()` over the prerequisite graph. Console gains a Fleet economics panel and, going beyond the plan, an **agent dossier** behind every agent card (`/admin/agent/{id}/dossier`): authority review, binding-control histogram, economics, blast radius, recent decisions. Revoke's confirmation now states what it strands. 25 tests in `test_economics.py`. |
| G | PARTLY DONE | README, user guide, ARCHITECTURE and deck outline updated. **Outstanding: re-shoot `submission/screenshots/`, rebuild `aegis-prototype.zip`, write `DEMO.md` with stage timings.** |

### Decisions taken during the build, worth knowing

**The HITL threshold moved from 75 to 65.** A near-ceiling provisional credit to
a cardmember with no payment history scored 69, which is exactly the case that
should reach a human, and at 75 it did not. It sits in `seed_config()` where a
risk officer can see it. The knock-on: a billpay payment at 80% of its
per-transaction cap to a new counterparty now holds, which is correct and meant
one cap test had to turn HITL off to measure the cap rather than the risk gate.

**The servicing agent's budget was cut to $1,000/day and 10 actions/minute.**
At the original $5,000 and 30/minute, the injection scenario ended with half its
attempts allowed, because a $100 goodwill credit to an arbitrary party is inside
policy. The agent an injected support ticket can reach gets the smallest budget
in the fleet. It now moves $0 and is auto-quarantined.

**`overblocked` changes a live control, so it records the change in the chain.**
It writes a `policy.cap_changed` event on the way in and on the way out, and
restores the cap in a `finally`. A demo that quietly rewrites policy and puts
nothing in the audit log is the exact behaviour this product exists to catch.

**Agent runtime is deliberately not modeled.** The mentor asked for a "slow"
agent, and the honest version of slow here is **cost per success**, which falls
out of real denial rates. Aegis measures its own enforcement overhead; it does
not measure how long an agent took to think, and inventing a p95 for one would
have put a fabricated number next to a measured one on the same panel.

**The binding-control histogram does not survive a restart.** The per-control
trace is computed on every decision but not persisted on the audit record, so a
rebuilt tally carries counts and money and attributes its denials to `unknown`.
Named in `economics.py` and pinned by a test rather than quietly papered over.
Persisting the trace is the fix and it is an audit-schema change, not a patch.

**Known gap, named rather than hidden.** `journey_id` in request metadata is
agent-asserted, so an agent could point at another applicant's fully-provisioned
journey to slip an activation through. The production answer is a signed stage
token minted by the orchestrator. The field is recorded in the audit chain, so
a mismatch is detectable after the fact. Written up in `downstream.py`.

## What this changes about the pitch

Old one-liner: "the enforcement layer that lets a bank run agent fleets without
betting the bank."

New one-liner: **"the control plane that lets Amex put agents in front of a
customer, because it knows what every decision costs on both sides."**

The old line sells insurance. The new one sells the thing that makes the fleet
deployable at all, which is what the sponsor is actually shopping for.
