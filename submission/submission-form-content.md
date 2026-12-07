# Round 1 submission — copy-paste content

Everything below maps 1:1 onto the submission form fields.

---

## Title (form field 1)

```
Aegis — The Governance Control Plane for Financial AI Agents
```

(If the field allows a longer subtitle, use:
`Aegis — The Governance Control Plane for Financial AI Agents: enforce every agent action in under a millisecond, prove it with a tamper-evident audit trail`)

---

## Description (form field 2 — paste as-is; it supports formatting)

**Aegis is the enforcement layer that lets a bank run fleets of autonomous AI agents without betting the bank.** Every action an agent takes — a payment, a payee creation, an internal transfer — passes through a Policy Enforcement Point that decides in **under a millisecond** whether it is permitted, within budget and low-risk, records the outcome in a **tamper-evident hash-chained audit log**, and streams it live to an operator console with a **fleet-wide emergency stop**.

**The problem (challenge: Governance Layer for Financial Agents).** One agent with a payment tool is a contained risk. A *fleet* sharing payment rails, unattended, is a systemic one: a single prompt injection, compromised agent or bad model update moves real money at machine speed. Today's tooling observes and alerts *after* execution — that is forensics, not prevention. **Aegis enforces before execution: the bad action never happens.**

**How it covers every requirement in the problem statement:**

- **Granular per-agent permissions** — default-deny policy per agent (action × amount × merchant category × counterparty × time window × velocity), plus separation of duties: an agent that creates payees can structurally never approve payments.
- **Dynamic spend caps, real-time** — atomic check-and-reserve across per-transaction, per-agent daily, per-fleet, per-category and rolling-velocity limits; a live cap edit binds the very next action.
- **Revocation + emergency stop** — per-agent revoke and a global kill switch, checked first in the pipeline, fail-closed; flip measured at ~0.01 ms.
- **Complete action log** — append-only hash chain; any alteration breaks the chain and is localized to the exact record.
- **Operator dashboard** — live decision feed, policy/cap editor, human-in-the-loop HOLD approvals for high-risk actions, one-click audit verification, emergency stop.

**Built and measured, not just proposed** (Round 1 doesn't require a prototype — ours is attached):

- **0.59 ms** median enforcement overhead per action (p95 0.93, p99 1.16) · **~1,700 decisions/s** on a single engine
- **17/17** automated enforcement tests passing · **5/5** rogue-agent attack classes blocked (over-cap drain, unlisted counterparty, high-risk category, privilege escalation, velocity burst)
- Emergency stop halts the whole fleet in **~0.01 ms**; a simulated insider edit of the log is caught at the exact sequence number

**Why it fits American Express.** Trust is the franchise — Aegis extends it to the agent era on three surfaces: **(1)** govern internal agent fleets today (automation savings without tail risk); **(2)** extend the commercial spend-controls franchise to customers' AI agents transacting on Amex rails (new revenue on existing rails); **(3)** own the agent-ready network as agentic-commerce standards form. It complements existing fraud ML — transaction scoring stays; Aegis governs *agent authority*. API-first gateway, no rip-and-replace, controls mapped to the NIST AI Risk Management Framework.

**Tech stack:** Python + FastAPI gateway (the PEP) · declarative policy engine with an OPA/Cedar-ready `evaluate()` seam · atomic spend counters (Redis-ready) · SQLite-WAL hash-chained audit (Postgres + WORM-ready) · WebSocket operator console. Runs with one command; the attached archive contains full source, tests, benchmark and prototype screenshots.

---

## Theme (form field 3)

Pick the theme the "Governance Layer for Financial Agents" problem statement is listed under. If themes are generic, choose in this order of preference:

1. Anything named **Agentic AI / AI Agents**
2. **Responsible AI / AI Governance / Trust & Safety**
3. **Generative AI / AI & ML**
4. **FinTech / Payments innovation** (only if no AI theme exists)

---

## Presentation upload (form field 4 — required)

`submission/Aegis-Round1-Submission.pptx`  (14 slides, ~1.3 MB, opens in PowerPoint)

---

## Custom attachment (form field 5 — optional but recommended)

`submission/aegis-prototype.zip` — full runnable source, tests, benchmark results and dashboard screenshots.

---

## One-line pitch (if the form or a later stage asks)

> Most agent-safety tools log and alert after the money moved. Aegis is a policy enforcement point for money: every agent action is allowed, held or denied in under a millisecond, hash-chain audited, with a fleet-wide kill switch — built, tested 17/17, and measured.
