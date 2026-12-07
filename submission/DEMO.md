# Aegis finals demo script

Two screens, about four minutes, one driver. Console on the left as the bank,
customer screen on the right as Maya. One persona switch, scripted below. Every
number spoken is computed by the run, so quote what the screen says, not this
file.

## Setup (before the room fills)

```bat
set AEGIS_DEMO_MODE=1
run.bat
```

1. Left window: `http://127.0.0.1:8000`, signed in as **Finance approver**
   (`approver` / `approve123`).
2. Right window: `http://127.0.0.1:8000/journey`.
3. On the console, click **Reset runtime** (needs ops or admin: do the reset
   signed in as `ops`, then sign back in as `approver`). KPIs read 0, feed
   empty, no incidents, no e-stop banner.
4. The console has five tabs: **Overview** (traffic, approvals, feed, backend
   writes), **Fleet** (agents, registry, economics, spend), **Audit**,
   **Reports**, **Settings**. The script names the tab for each beat. Each is
   linkable (`.../#audit`), so a second window can sit on a different tab. Do
   not turn on "reopen on the last section" in Settings before a demo: the run
   should always open on Overview.
5. Rehearse this script once on the venue machine. The demo needs no network:
   fonts, Tailwind and Chart.js are served locally, FX runs on cached rates,
   and the workers' inline fallback means no second terminal is required.

## The script

**0:00. The wedge.** "Banks are about to run fleets of AI agents that move
money. Aegis is the enforcement layer that decides, in under a millisecond,
what each agent may do. Everything you will see is a real decision against a
real policy, written to a tamper-evident chain." The console is calm and near
zero. A calm screen is the resting state of a safe fleet; say so.

**0:20. The customer applies.** On the right screen, fill nothing: the form is
pre-filled with a synthetic applicant. Change one thing, the requested line, to
the maximum $60,000. Tick consent, **Agree and apply**. Say: "the left screen
is the bank, the right screen is the customer, and neither is a mock of the
other."

**0:30 to 1:20. The fleet carries it.** Narrate off the left screen as rows
stream in: identity, fraud screen, bureau pull, credit decision, card issue.
Three beats to land while it runs:
- The approved line comes back near $24,000, not the $60,000 asked for. The
  decisioning agent computes it from stated income; the form echoes nothing.
- The **Backend writes** panel: task inserts, worker claims, audit appends
  with hashes, ledger postings with balances. "This is the database changing
  underneath the demo, live."
- **Getting your account ready** on the right: seven downstream systems must
  report ready before activation is even permitted. "The card cannot decline
  on first swipe, because it cannot exist until the world is ready for it."
Wait for "Your card is ready": autopay on, first statement paid.

**1:20 to 2:00. The dispute. This is the beat the jury retells.** On the right,
Maya finds a $9,800 charge she does not recognize. Click **I do not recognize
this**. On the left, a HOLD lands in the approvals queue at risk ~81 with its
factors named. The customer sits on "a specialist is reviewing this", not a
spinner. Click **Approve**. The right screen resolves in about a second:
provisional credit is back on her account. "One screen approved, the other
resolved. The agent could not do this alone, by policy."

**2:00. The persona switch.** Sign out, sign in as **Fleet operator**
(`ops` / `ops123`). Say it while typing: "the person who watches the fleet
cannot release money, and the person who releases money cannot stop the fleet.
That separation is enforced server-side, not hidden in the UI."

**2:20 to 3:10. The attack.** On **Overview**, run **Injected agent** from the
Rehearsal bar.
Narrate the six named attacks as the DENYs stream: over the ceiling, wrong
category, high-risk category, privilege escalation, another agent's ceiling,
unapproved activation. Then the drain: 30 credits at $240, riding just under
the $250 ceiling, indistinguishable from the agent's day job. Quote the
summary line: **$0 left the building; $720 froze in the approval queue**
where a human decides, velocity bound on the rest, and the denial burst
quarantined the agent with nobody clicking anything. The quarantine revoked
the agent's signing key, not just its id: the next denial names the rejected
key. Point at the open incident and the frozen holds on Overview, then switch
to **Fleet**, where the Registry panel shows that key flipped to REVOKED. The
Overview tab keeps the incident count next to its name while you are away from
it. "Held funds fail closed: a hold nobody answers expires as a deny, in the
chain."

**3:10 to 3:30. The dossier.** Still on **Fleet**, click the servicing agent.
Three findings, ten
seconds: a granted action it has never used (least privilege, computed not
claimed), the binding-control histogram (the whole attack told from the
agent's side), and the blast radius of revoking it. Then **Fleet economics**:
one agent over-blocked with dollars named, one agent expensive for nothing.
"Governance that can only tighten is a tax. This screen argues both ways."
One more sentence, pointing ahead: "and the report we are about to generate
will show you the $240 credits that got through, riding at 96% of the
ceiling."

**3:30 to 3:50. The e-stop.** Hit **EMERGENCY STOP** (it lives in the header,
so it is reachable from every tab), type a reason, confirm. Banner goes red,
every subsequent action denies. Back on **Overview**, try to approve a held
item: refused, the stop wins. **Resume fleet**. "The kill switch is a governed
action like everything else. It has a name and a reason in the chain."

**3:50 to 4:00. The proof.** On **Reports**, **Generate report**: the fleet report computes
live from the run the room just watched, and the top line is the near-miss
section naming the $240 drain credits at 96% of the $250 ceiling, each with
its sequence number. Scroll to the **Evidence map** and switch the
jurisdiction once, India to EU: same run, same chain, a different
regulator's question answered in under a second, with the gaps named in
plain text. Switch to **Audit** and **Verify integrity**: the chain checks
clean. **Simulate tamper**: verification now fails and names the exact
record. **Export.**
Close: "every claim you just watched is a row in this chain, and the report
you just saw computed did not exist until I clicked. Nothing we said was
narration."

## Reset and replay

**Reset runtime** (as ops) restores opening balances, clears decisions, holds,
incidents and the chain, and keeps agents, tokens and policies. The injected
scenario is deterministic at any hour of day, so a rehearsal at 3pm and a
stage slot at 8pm produce the same numbers. Replay from 0:20.

## If something breaks

- Gateway unreachable mid-demo: the console says so in a strip rather than
  freezing; restart `run.bat`, sign in, Reset runtime, resume from 0:20.
- Customer screen stalls on a stage: the inline executor picks any unclaimed
  task up within ~2 seconds; if it does not, Reset runtime and restart the
  application. Total cost: about 30 seconds.
- Full failure: the backup screen recording, on the phone and on a drive.

## The eleven questions, one line each

1. *What if Aegis goes down?* Agents fail closed: the SDK denies locally when
   the gateway stops answering, and offline grants are signed and bounded.
2. *Insider rewrites the database?* Hash chaining localizes a lazy tamper
   (shown live); signed external checkpoints are the production step, named
   on the roadmap, and `chain_checkpoints` already exists in the schema.
3. *Why not build this in-house?* The same reason banks buy HSMs: the
   enforcement layer must be separate from the thing it governs.
4. *Real agents or scripts?* Both. Workers claim tasks from a queue and act
   through the same gateway over HTTP, signing requests with per-agent
   Ed25519 keys (bearer tokens remain as the fallback); with an API key
   they reason with Claude, without one they act deterministically. The
   rehearsal scenarios are labeled as rehearsal.
5. *What is real today vs roadmap?* Everything on screen is enforced live:
   233 tests, and the swap table in the README names the honest seams.
6. *Scale?* Sub-millisecond p50 decision overhead in-process; 500-decision
   benchmark runs from the console. The PDP is OPA/Cedar-swappable.
7. *Postgres or toy storage?* Both backends behind one store interface:
   Supabase Postgres in prod with versioned migrations, SQLite for dev and
   the offline stage demo. The footer states which one is live.
8. *Prompt injection defense?* Authority does not change when the prompt
   does. The injected scenario is that argument, executed.
9. *Why these six agents?* They are the Amex card journey, per the mentor
   directive: application, fulfillment, bill pay, dispute, payroll,
   servicing, prerequisite-linked.
10. *What did AI write?* AI-assisted build, human-owned design decisions:
    the enforcement ordering, the fail-closed defaults, the economics model
    and the demo are decisions, and there is a list.
11. *Are you saying this makes us compliant?* No — it makes the evidence
    exist. The control owner still attests. Have this ready verbatim: every
    label in the product says "evidence" for exactly this reason, and the
    map shows Not covered rows on purpose.
