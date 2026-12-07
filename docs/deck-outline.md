# Presentation storyboard — Aegis (10–12 slides)

Build this in your slide tool of choice. Each slide: the headline, the visual,
and the one line to say. Lead with the problem and the live demo; keep text thin.

---

**1 · Title**
Aegis — Governance Control Plane for Financial Agent Fleets.
Visual: shield + fleet-of-agents diagram. Say: "The safety layer that lets a
bank run autonomous agents without betting the bank."

**2 · The problem (systemic risk)**
One agent with a payment tool = contained risk. A *fleet* sharing rails,
unattended = systemic risk. A prompt injection or one compromised agent moves
real money at machine speed. Visual: 5 agent icons → shared payment rail → 💥.

**3 · The gap most solutions leave**
Everyone logs and alerts *after* the money moved. That's forensics, not
prevention. Say: "Aegis **enforces** — the bad action never happens."

**4 · Architecture (one slide)**
The control-plane/data-plane diagram from ARCHITECTURE.md. Every action routes
through the Policy Enforcement Point; fail-closed pipeline; every outcome
hash-chained and streamed. Say the pipeline order out loud.

**5 · Pillar 1 — granular permissions**
Default-deny policy per agent: action × resource under conditions + separation
of duties. Visual: the billpay policy JSON, highlighted.

**6 · Pillar 2 — real-time spend caps**
Per-txn / per-agent / per-merchant-category / per-fleet + a velocity window that
counts attempts, all normalized to USD first, all atomic, all durable. Operator
raises a cap live → effective next action. Visual: spend gauges.

**7 · Pillars 3 + 4 — kill switch + tamper-evident log**
Big red button halts the fleet in ~0.01 ms. Hash-chained audit: alter one record,
the chain breaks and we point to the exact row. Visual: the audit table + verify.

**8 · LIVE DEMO (the centerpiece — 3 minutes, two screens, no terminal)**
Console on the left, the customer screen at `/journey` on the right.
1. Apply on the customer screen. Nine stages run, and every one of them appears
   on the console as a governed decision while the applicant reads plain
   English. Same events, two audiences.
2. **Downstream down** → rewards enrolment is unavailable, `card.activate` is
   DENIED, and the customer sees "almost ready" rather than a card that would
   decline on its first swipe. Say: the control plane knew the world was not
   ready. Then click the DENY row for the ordered control trace, PASS/FAIL, and
   the note that nothing after the first failure ran.
3. File a dispute on the customer screen → it HOLDS → the applicant sits on a
   review screen → approve it on the console → the customer resolves a second
   later. **One screen approves, the other resolves. This is the beat judges
   retell.**
4. **Injected agent** → six attacks, each refused by the control that binds on
   it, then a 30-credit drain at $240 — just under the $250 ceiling, which is
   what a real drain does. Say both numbers out loud: **$0 got out, and $720 of
   the $7,200 attempted froze in the approval queue** where a human decides.
   The hard controls cannot see a near-ceiling credit that looks like the
   agent's day job; the risk supervisor can — no payment history plus a
   near-ceiling amount scores over the hold threshold — and velocity then binds
   on the rest before the fleet quarantines the agent by itself. The customer
   screen never flickers. Judges who work in security will ask what happens to
   the frozen credits: they fail closed. A hold nobody answers expires as a
   deny, and that expiry is in the chain too.
5. **Over-blocked** → seven creditworthy applicants denied, $131,500 of credit
   not extended, and the console names the binding control. Say: governance that
   only tightens is a tax, and this is the only place in the stack that can
   price it.
5b. **The two agents, in depth.** Fleet economics raises both flags by itself:
   decisioning is *high value, over-blocked*; servicing is *low value, expensive*
   at 70% of fleet cost for 0% of fleet value. Click either one for its
   **dossier**. On servicing, three things land in ten seconds: `account.update`
   granted and **never used** (a least-privilege finding, computed not claimed);
   the binding-control histogram `revocation x23 · velocity x4 · grant x3 ·
   mcc_allowlist x2 · max_amount x1` beside its three HOLDs, which is the
   injection story told from the agent's side, frozen drain included; and the
   **blast radius**, "revoking this agent stalls autopay
   and the first statement, and Maya Chandra stops where she is." Say: every
   other panel here answers *was this allowed*. This one answers *should this
   agent exist, with this authority, at this cost* — and only the control plane
   can, because it is the only thing that sees the denied actions too.
6. **EMERGENCY STOP** with a reason → then try to approve a payment already
   held. It is refused, and the refusal is in the chain. This is the beat that
   answers "does your kill switch actually stop money?"
7. Simulate tamper → the row turns red → Verify integrity names the record.
8. If there is time: halve a cap in the policy editor and Simulate first —
   "this change would have denied 2 payments totalling $8,000."

**8b · Personas (30 seconds, optional)**
Sign in as the risk officer: the approve buttons are dead. Sign in as the
approver: the cap fields are dead. Separation of duties between humans, enforced
by the server, not by convention.

**9 · It's measured, not hand-waved**
Enforcement overhead **p50 ~0.7 ms** per action, reproducible from the console.
Kill-switch flip ~0.01 ms. **113 automated tests**, and the number that matters:
an adversarial suite that replays **twelve enforcement bypasses we found in our
own build** and asserts every one is closed. Say it plainly: we attacked this
ourselves and wrote the attacks down. Visual: the benchmark bar + the adversarial
test names.

**10 · Honest production path**
Same interfaces, swap the parts: PDP → OPA/Cedar · counters → Redis · audit →
Postgres/WORM · token identity → mTLS/SPIFFE · demo logins → the bank's IdP ·
mock rail → a real one · one worker → gateway fleet + LB.
Say: "We built demo-first, but the seams are real." Then name the three things
we deliberately did NOT build: a live LLM agent, externally anchored signed
checkpoints, and a real payment rail. Naming your own gaps first is what stops a
judge finding them for you.

**10b · What happens when Aegis is down**
Agents fail closed. An operator can pre-issue a signed, bounded, time-boxed
offline grant, and every action taken under it is reconciled into the chain when
the PEP returns. One slide, because it is a top-three jury question.

**11 · NIST AI RMF alignment**
Govern / Map / Measure / Manage — one line each (from NIST-mapping.md). Shows we
speak the bank's risk language.

**12 · Close**
"Trustworthy agent deployment needs a control plane. This is one that enforces,
in under a millisecond, and proves it." Repo + video link.
