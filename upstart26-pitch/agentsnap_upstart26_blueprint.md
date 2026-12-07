# AgentSnap: UpStart '26 Seoul Pitch Blueprint
**Track:** Fintech / AI-ML · **Stage:** Pilot (3 design partners, pre-revenue) · **Format:** 10 slides
**Founders:** Aarin & Aarav · IIT Kanpur '27 · agentsnap.in

---

## The narrative spine (read this before the slides)

One sentence you should be able to say at any point in the pitch:
> **AI agents now move real money at machine speed. Security built for deterministic software cannot govern probabilistic ones, so every consequential tool call needs an independent, inline gate. We built it: sub-millisecond, fail-closed, tamper-evident.**

The secret (Thiel framing): everyone is racing to build agents, and nobody can credibly police their own. The judge cannot work for the agent vendor. That one structural fact is the moat, the wedge, and the distribution edge, because every agent vendor becomes a channel instead of a rival.

The mechanism (PG framing): never say "AI safety platform." Say what physically happens. A tool call arrives signed, gets ALLOW, HOLD, or DENY in 0.7 ms, and money moves only on ALLOW. The bad action never happens.

Numbers are real, from the working system: p50 0.7 ms enforcement, 0.01 ms kill switch, 245 automated tests (including 12 replayed bypasses, all closed), $0 out of $7,200 in the live injection demo, Top 6 of 11,000+ teams at the Amex Hackathon 2026.

**Design system for the deck:** white content slides, near-black navy ink `#0A1020`, one electric-blue accent `#1B6DF3` (matches the shield logo), mono type for all numbers, dark navy title and close slides. Semantic color only for verdicts: green ALLOW, amber HOLD, red DENY. One motif carried everywhere: the three verdict chips. No em dashes anywhere.

---

## Slide 1: Title & The Secret

**Headline:** `AgentSnap` with the descriptor `The zero-trust control plane for financial AI agents`
**Layout:** Dark navy full-bleed. Shield logo top-center, wordmark, descriptor, then the secret as the only large copy. Verdict chips as motif. Footer: founders + event tag.
**Core message:** Agent platforms log and alert. AgentSnap enforces, inline, before execution.

- The secret, in two lines: "Everyone is building agents. No one can be the judge of their own."
- Tagline: AGENT PLATFORMS LOG AND ALERT. AGENTSNAP ENFORCES.
- Aarin & Aarav · IIT Kanpur '27 · UpStart '26 Seoul · Fintech / AI-ML

**Presenter note:** "Every consequential action an agent takes gets ALLOW, DENY, or HOLD for a human, in under a millisecond, and the bad action simply never happens."

---

## Slide 2: The Problem

**Headline:** `Agents already move money. Nothing checks them first.`
**Layout:** Left column: three "No ___" statements stacked. Right column: 2x2 wall of real incident tiles, one big Gartner stat beneath. Sources in fine print.
**Core message:** Agents already move real money, and every public failure happened after the logs were written.

- **No gate.** Nothing accepts or denies an action before it executes. Logs and alerts come after.
- **No boundaries.** Spend, scope and velocity are unbounded, at machine speed.
- **No trail.** When money is lost, there is no tamper-proof record of who allowed what.

**Incident tiles:** LIABLE (Air Canada: tribunal held it liable for a refund policy its bot invented) · $1 CAR (Chevrolet: dealership bot sold a $76K car for one dollar) · CHURN (Cursor: support bot invented a policy, paying users left) · DB WIPED (Replit: agent deleted a production database during a code freeze).
**Big stat:** `>40%` of agentic AI projects will be canceled by 2027. Gartner names inadequate risk controls among the causes.

**Presenter note:** "The trace was beautiful in every one of these cases, and the damage was already done. That is the state of the art we're replacing."

---

## Slide 3: The Shift

**Headline:** `Logins get checked. Individual actions don't.`
**Layout:** Two contrast columns, three paired rows with arrows: "Built for deterministic code" (muted, left) vs "What agents actually do" (ink, right). Closing line full width.
**Core message:** IAM answers "who are you" once. Agents need "should you do this exact thing" answered at every call.

- IAM grants identity once, at login → agents run probabilistic workflows under that identity
- Firewalls guard the perimeter → the dangerous traffic is already authorized
- SIEM logs and alerts after the fact → machine-speed money is gone before a human reads it

**Closing line:** *The check has to move from the login to every single tool call.*

**Presenter note:** "Authorization moves from the login to the individual action. Whoever owns that checkpoint owns the category."

---

## Slide 4: The Solution

**Headline:** `We approve, hold, or deny every action before it runs.`
**Layout:** Center gate diagram: AI AGENTS → [AgentSnap gate] → MONEY & APIs. Three verdict cards below. Controls strip in small mono caps. Independence line closes.
**Core message:** Every consequential action is decided before it executes. Default-deny, fail-closed, sub-millisecond.

- **ALLOW.** Within policy and budget. The action runs, with the spend reserved first.
- **HOLD.** High risk. It waits for a named human. If nobody answers, it expires as a deny.
- **DENY.** Outside policy. The action never happens.

**Controls strip:** DYNAMIC SPEND CAPS · VELOCITY LIMITS · FOUR-EYES HOLDS · REVOKE · AUTO-QUARANTINE · KILL SWITCH
**Independence line:** *The layer that judges agents cannot belong to the agent vendor.*

**Presenter note:** "Deterministic core, no LLM in the decision path, so an auditor can re-derive any verdict. And a platform that builds agents can never credibly be the thing that limits them."

---

## Slide 5: Architecture

**Headline:** `Each decision takes 0.7 ms and lands in a tamper-proof log.`
**Layout:** Top: the enforcement pipeline as chips (signed identity → kill switch → policy → spend & velocity → risk → verdict → hash-chain audit). Middle: three measured-stat tiles. Bottom: four fleet-intelligence chips, then the live-demo strip.
**Core message:** Enforcement is measured, not promised. And the control plane is the only component that sees every attempt, allowed and denied, so it learns what nothing else can.

- `0.7 ms` p50 full enforcement path · `0.01 ms` fleet kill switch · `245` automated tests including 12 replayed bypasses, all closed
- Fleet intelligence: permission decay (unused grants surface for pruning) · drift baselines · auto-quarantine · near-miss radar
- Live proof: rogue agent attempts `$7,200` → `$0` gets out, `$720` frozen for human review, agent quarantines itself

**Presenter note:** "We attacked our own system twelve ways, wrote the attacks down as tests, and every verdict lands in a hash chain a regulator can verify to the exact record."

---

## Slide 6: Market

**Headline:** `The agent market grows 7x by 2030. These are our buyers.`
**Layout:** Left: two-bar comparison, $7.8B (2025) to $52.6B (2030). Right: two supporting stats, then three buyer cards. Closing line at bottom.
**Core message:** We start where a wrong tool call is a regulatory event.

- AI agents market: `$7.8B → $52.6B` by 2030 (MarketsandMarkets) · `33%` of enterprise software agentic by 2028 · `15%` of work decisions autonomous (Gartner)
- **Who buys:** fintech & neobank platform teams (the wedge) · autonomous finance ops: AP/AR, treasury, disputes · agentic commerce & trading rails
- **Closing line:** None of these deployments has an approval layer today. That is the gap we fill.

**Presenter note:** "Gartner's 40% cancellation stat from slide 2 is the unlock: the projects that survive will be the governed ones."

---

## Slide 7: Business Model

**Headline:** `We charge per fleet, per verified call, and for compliance reports.`
**Layout:** Three pricing cards (recurring / usage / enterprise), middle card dark for emphasis. One flywheel sentence below.
**Core message:** B2B SaaS where revenue scales with the customer's own agent adoption.

- **Gateway subscription.** Access to the control plane, tiered by fleet size and environment. The entry point.
- **Metered verification.** Priced per tool call verified. Revenue grows with the customer's own agent count.
- **Compliance license.** Evidence maps, examiner-ready exports, audit attestation. The artifact procurement and insurers ask for.

**Flywheel line:** *Every verified call deepens the audit chain. Nobody rips out their own regulatory record.*

**Presenter note:** "Buyers price us against the incident, the exam finding, and the deployment a risk officer won't sign off. Not against a seat."

---

## Slide 8: Traction

**Headline:** `Working product. Three design partners. No revenue yet.`
**Layout:** Four proof tiles in a row. One honesty line at the bottom, stated, not hidden.
**Core message:** The technology was judged under adversarial conditions and now runs as a prototype in an operational environment with three design partners.

- **Top 6 / 11,000+ teams.** Amex Hackathon 2026. The enforcement core was built and judged live there.
- **3 design partners.** Fintech, NBFC and open-finance fleets. The plane runs in their environment and we write policy together.
- **4 exec conversations.** A Singapore open-finance CPO, an Account Aggregator CEO and two AI-platform CTOs. Each one changed the product.

**Honesty line:** *Zero revenue today. We say that in the room. Pilots convert to paid against a named incident, not a promise.*

**Presenter note:** "Provenance in one line: this codebase beat eleven thousand teams before it had a landing page."

---

## Slide 9: Go-To-Market

**Headline:** `Paid pilots first. Then one line of config per fleet.`
**Layout:** Left: NOW / NEXT / THEN steps. Right: corridor card with Seoul, Singapore, India. Closing line at bottom.
**Core message:** Depth first with regulated fintech fleets, then one-line integration makes the gate standard infrastructure.

- **NOW.** Convert design partners to paid pilots: three regulated fleets, priced against the incident, the exam finding, the blocked sign-off.
- **NEXT.** Ship the MCP proxy. Enforcement moves onto the wire, and adding a fleet becomes one line of config, not a rebuild.
- **THEN.** Sell the evidence. Insurers and procurement already ask for the audit artifact, and every quarter of history deepens switching cost.

**The corridor:** Seoul is the beachhead (fintechs ship agents fast, regulators watch closely, UpStart is how we get in the room). Singapore and India are already in motion through live design conversations.
**Closing line:** *We never build agents, so every agent vendor is a channel, not a competitor.*

**Presenter note:** "Korea is the right beachhead because fast agent adoption plus strict regulators is exactly the market that needs an independent gate first."

---

## Slide 10: The Vision & The Ask

**Headline:** `Every agent that moves money will need a gate. We're building it.`
**Layout:** Dark navy close, mirroring slide 1. Vision line large, three ask cards beneath, closing line, logo and contacts in footer.
**Core message:** AgentSnap is the approval layer for the agentic era of finance.

- **Capital.** Pre-seed round. Runway to the first regulated fleet in production, governed and paying. *(Say the amount out loud; it stays off the slide until final.)*
- **Access.** Intros to first buyers: Korean fintech platform teams, plus fintech-infra VCs and angels.
- **Milestone.** One real fleet. Governed. Paying. In production.

**Closing line:** *Agents earn real authority only when something independent can refuse them.*
**Contact:** aarin@agentsnap.in · aarav@agentsnap.in

**Presenter note:** "Close on the mission, then offer the demo: the rogue agent frozen mid-attack, the kill switch, the tamper caught at the exact record, all offline from one laptop in five minutes."

---

## Delivery notes (not slides)

1. **The one open item:** the raise amount on slide 10. Decide the number before submitting. Everything else on the deck is real and defensible.
2. **Test count:** the deck uses 245 (current README). If the demo build you bring shows a different number, say the live number on stage. Never let a slide out-claim the demo.
3. **If asked "why won't LangChain or OpenAI build this":** the answer is structural, not technical. A platform that runs the agents cannot be their judge. That is also why vendors distribute us.
4. **If asked about Korea specifically:** don't invent local stats. The honest answer is the corridor argument on slide 9, plus "that is exactly what we're here to build with UpStart."
5. **Demo beat to retell:** $7,200 attempted → $0 out → $720 frozen for a human → agent quarantines itself. Say the numbers out loud, in that order.
