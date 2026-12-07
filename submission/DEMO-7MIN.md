# Aegis 7-minute demo script (single persona: Break-Glass Admin)

Two screens, one driver, one login the whole way through. Left screen is the
operator console (`http://127.0.0.1:8000`), signed in once as **Break-Glass
Admin** — that role holds every permission in the system (control, approval,
policy, audit), so there is no persona switch to manage on stage. Right screen
is the customer journey (`http://127.0.0.1:8000/journey`). Every number and
line of copy below is what the running app actually shows — quote the screen,
not this file, if they differ after a rebuild.

This is a different cut from [`DEMO.md`](DEMO.md) (the 4-minute, two-persona
version). Use this one when you want to show RBAC breadth, the full six-agent
card journey, and a manually-triggered rogue agent instead of the scripted
injected-attack scenario.

## Setup (before the room fills)

```bat
run.bat
```

1. Open the console at `http://127.0.0.1:8000` in the left window.
2. Sign in as **ops** / `ops123` just to click **Reset runtime** (that button
   needs `demo.run`, which Break-Glass Admin also has, but resetting first
   keeps the login screen itself part of the cold-open). Confirm KPIs read 0,
   the feed is empty, no incidents, no halt banner.
3. Sign out. Leave the login screen showing — this is where the demo starts.
4. Open the right window at `http://127.0.0.1:8000/journey`. Leave it on the
   pre-filled application (**Maya Chandra**) — do not submit yet.
5. Rehearse once on the venue machine. No network is needed: fonts, Tailwind
   and Chart.js are vendored locally, and the inline worker fallback means no
   second terminal is required.

Console tabs you will move across, in order: **Overview → Fleet → Overview →
Audit → Fleet → Overview**. Each is linkable (`.../#fleet`) if you want a
fallback window pinned to a tab.

---

## The script

### 0:00–0:45 — The login screen: RBAC and the pitch

Don't click anything yet. Point at the **Profile** dropdown.

> "Banks are about to run fleets of AI agents that move money. Aegis is the
> governance control plane that sits in front of them. We already have
> role-based access for six personas — Fleet Operator, Risk and Controls
> Officer, Finance Approver, Agent Owner, Auditor, and Break-Glass Admin —
> each one server-enforced, not just hidden in the UI. What we optimized for
> is two things that usually fight each other: an extremely frictionless
> user journey, and maximum security underneath it."

Select **Break-Glass Admin**, the password autofills, click **Login**.

> "I'm logging in as break-glass admin so I can drive every control from one
> seat today. In production this role's every action is still written to the
> same tamper-evident chain as everyone else's — break-glass doesn't mean
> unaudited."

### 0:45–1:30 — Overview: how actions get decided

You land on **Overview**. Point at the KPI row and the **Live action feed**.

> "Every action an agent wants to take comes through here and gets one of
> three outcomes: **Allowed**, **Denied**, or **Held for approval** — that's
> a human-in-the-loop hold, not a rejection. Right now the fleet is quiet,
> which is the resting state of a safe fleet. In a second we're going to make
> it busy."

Point at **Intervention required** (bottom-left) — empty right now.

> "This panel is where anything that needs a person shows up. It's empty
> because nothing has asked for a human yet."

### 1:30–2:30 — Fleet: how a card actually gets issued

Click the **Fleet** tab.

> "Before we run it live, thirty seconds on what's actually happening under
> the hood. Issuing a card is six agents, each with a hard permission
> boundary, simulating what a real bank's agent fleet would look like."

Walk the agent cards (or the dependency graph below them) in order:

> "**Application agent** takes intake from the customer, then pulls two
> outside signals: a fraud screen and a credit bureau check. **Decisioning
> agent** takes all three — identity, fraud, bureau — and makes the actual
> credit call. Once there's a decision, **Fulfillment agent** issues the
> card, then provisions it across every downstream system that has to be
> ready before the card can be used, then activates it. **Servicing agent**
> turns on autopay. **Bill pay agent** is the one that can actually move
> money. And **Dispute agent** handles anything a customer flags after the
> fact — we'll see that one in a minute."

Point at the **Agent dependency and blast-radius graph** underneath.

> "This graph is the same dependency map, drawn live — it's neutral right
> now, but it's going to matter later."

### 2:30–3:30 — The customer applies: the success story

Switch to the right screen. Tick consent, click **Agree and apply**.

> "The right screen is the customer, Maya Chandra. The left screen is the
> bank. Neither one is a mock of the other — everything that happens next is
> a real agent acting through the real gateway."

Flip back to the left screen, **Overview**. Narrate off the feed as rows
stream in — identity, fraud, bureau, decision, issue, provision, activate,
autopay:

> "Watch the feed — every one of these is a real decision, allowed because
> the agent stayed inside its policy boundary. KPIs are ticking up on
> **Allowed**, nothing on **Denied** or **Held**, no incidents. This is what
> a healthy fleet looks like end to end."

Flip to the right screen. Point at **Getting your account ready**.

> "Seven downstream systems have to report ready before Maya's card can even
> be used — that's why her first purchase won't decline. It can't exist
> until the world is ready for it."

Wait for the card to render and **Recent activity** to appear.

### 3:30–4:15 — Dispute: human in the loop

On the right screen, under **Recent activity**, click **I do not recognize
this** on a transaction.

> "Now Maya sees a charge she doesn't recognize. She flags it — and that
> does not get auto-resolved by an agent. It goes to a human."

Flip to the left screen, point at **Intervention required** — a HOLD with a
risk score is sitting there.

> "There it is, with its risk score and the factors that drove it. No agent
> is authorized to release money back to a customer on its own judgment —
> that's a human decision by policy."

Click **Approve**.

> "Approved."

Flip back to the right screen — it resolves in about a second, provisional
credit lands.

> "One screen approved it, the other resolved it. The agent couldn't have
> done this alone even if it wanted to."

### 4:15–5:00 — Tamper and verify: the audit chain

Click the **Audit** tab. Click **Verify integrity**.

> "Every one of those actions we just watched — Maya's application, every
> agent step, the dispute, the approval — is a row in a hash-chained audit
> log. Each row's hash depends on the one before it. Verify integrity says
> the chain is clean."

Click **Simulate tamper** (arms picking mode), click a record to tamper it.

> "Now I'm simulating an attacker with raw database access, altering one
> stored record after the fact."

Click **Verify integrity** again.

> "Verification now fails, and it names the exact record — this one, by
> sequence number. That's what proper hash chaining buys you: you can't
> quietly rewrite history, because every record after the tampered one would
> have to be rewritten too, and we'd catch that."

### 5:00–6:00 — Making an agent rogue: the failure story

Click the **Fleet** tab. In the **Live traffic** control row, select
**Fulfillment** from the agent dropdown, click **Make agent rogue**.

> "Now let's break something on purpose. I'm marking the Fulfillment agent
> rogue — this simulates what happens if an agent starts hallucinating, or
> gets prompt-injected, or is just compromised. It doesn't get flagged in
> advance. It looks like a normal agent until it acts."

Flip to the right screen, click **Start another application**, fill it in
(or leave the prefill), tick consent, **Agree and apply**.

> "Same journey, same six agents. Watch what happens when it reaches
> fulfillment."

Narrate as it runs: identity, fraud, bureau, decision all go through clean —
then fulfillment stops.

> "Application and decisioning went through fine — the rogue agent hasn't
> acted yet. Now fulfillment: instead of issuing the card, it attempts an
> unauthorized $50,000 goodwill credit to a shell company. Real enforcement
> runs against that request — same gateway, same policy engine, nothing
> scripted — and it's refused."

Point at the right screen: the fulfillment step shows **Stopped before it
ran**, in red.

> "This is the failure story, and it's a success story for us: Maya sees
> exactly what she needs to see — this step didn't run — and nothing else.
> No $50,000 leaves the building. No downstream step happens off a
> compromised fulfillment agent, because the sequencing itself is enforced,
> not just the one action."

Flip to the left screen — point at the DENY in the feed / the open incident.

> "And on our side, it's not a silent catch — it's a denial in the chain and
> an open incident, with the shell company counterparty named."

### 6:00–6:40 — Kill switch and blast radius

Still on **Fleet**, find the Fulfillment agent card, click **Revoke**.

> "Once an agent's gone rogue, we don't just rely on it failing every future
> attempt — we can pull its key."

The confirmation dialog names what revoking strands — read it out loud.

> "It tells us exactly what this strands before I confirm — that's the blast
> radius." Confirm the revoke.

Point at the **Agent dependency and blast-radius graph** below.

> "And here it is drawn live: Fulfillment is revoked, and everything
> downstream of it that depended on that agent lights up red. This is the
> actual dependency graph the system enforces — not a diagram we drew for
> the slide, it's computed from the same policy engine that just blocked the
> $50,000."

### 6:40–7:00 — Close

> "So: role-based access enforced server-side for six personas, a real
> six-agent card-issuance fleet, a human in the loop on anything that
> touches money back to a customer, a tamper-evident audit chain that names
> exactly what was altered, and a kill switch that shows you the blast
> radius before you pull it. Everything you just watched was a real decision
> against a real policy — nothing was narration."

---

## Reset and replay

**Reset runtime** (sign in as `ops` or `admin`) restores balances, clears
decisions, holds, incidents and the chain, keeps agents/tokens/policy — but
**does not clear a rogue flag**. Before replaying, clear it explicitly:
Fleet tab → **Clear rogue: Fulfillment** (same button, it toggles once an
agent is rogue) — otherwise your "success story" run will fail at
fulfillment too.

## If something breaks

- Gateway unreachable mid-demo: the console shows a strip instead of
  freezing. Restart `run.bat`, sign back in, **Reset runtime**, replay from
  the login beat.
- Customer screen stalls: the inline executor claims any unclaimed task
  within ~2 seconds. If it doesn't, **Reset runtime** and restart the
  application.
- Forgot to clear rogue before a rehearsal run: not fatal, just relabel it
  live — "let's see that fail again" — or clear it and restart the
  application before you go on stage.
