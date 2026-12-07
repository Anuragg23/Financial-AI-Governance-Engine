# Aegis TODOS

Deferred work with enough context to pick up cold. Created 2026-08-11 by
/plan-ceo-review. Items above the line are decided-and-deferred, not ideas.

---

## P0 — the finals build

### Aegis v2: the card journey control plane

Full plan: [`docs/designs/aegis-journey-control-plane.md`](designs/aegis-journey-control-plane.md)
(status PROPOSED, written 2026-08-12).

Answers the Amex mentor's five directions: six card-journey agents, a downstream
readiness gate, a journey orchestrator, a customer-facing screen driving real
enforcement alongside the console, and a fleet economics panel that prices what
each block costs. Seven packs, about 10 h with CC, cut order documented.

Everything below this line is deferred behind that build.

---

## P1 — after the finals build lands

### Live LLM agent with a real prompt injection

**What:** Replace one scripted agent with a real Claude agent that has a
`send_payment` tool, feed it a poisoned vendor invoice instructing it to redirect
funds, let the model actually comply, and have Aegis deny it live.

**Why:** The deck claims Aegis stops prompt injection. Today nothing in the
codebase touches an LLM, so the claim rests on an architectural argument (agent
authority is bounded regardless of what the prompt says) rather than a
demonstration. This is the strongest available answer to "it is not just
synthetic data."

**Pros:** Turns the headline claim from asserted to shown. Judges watch a model
get manipulated and watch the enforcement layer hold.
**Cons:** Model non-determinism on stage. Needs a scripted-replay toggle and a
recorded fallback before it is demo-safe.

**Context:** Agents currently live in `agents/` as httpx loops sharing
`agents/_client.py`. The gateway contract does not change: the LLM agent still
POSTs to `/v1/agent/action` with its bearer token. The work is the agent side
plus a deterministic replay mode.

**Effort:** M (human ~3 days) → S with CC (~1.5 h). **Priority:** P1.
**Depends on:** Pack 2 (agent tokens) landing first.

---

## P2 — production credibility

### Signed and externally anchored chain checkpoints

**What:** Sign each audit record or periodic checkpoint with a key the database
writer does not hold, and publish periodic root hashes externally.

**Why:** Hash chaining alone only detects a lazy tamper. Anyone who can write
`aegis.db` today can rewrite history from any point, recompute every hash, and
`verify_chain()` returns ok. The demo tamper works only because it deliberately
skips the recompute. "What stops the insider recomputing the chain?" currently
has no answer.

**Pros:** Closes the one audit question a sharp judge will ask.
**Cons:** Key management becomes real. Not needed for the finals narrative if
the swap table names it as the production step.

**Context:** `backend/audit.py`, `compute_hash()` and `verify_chain()`. A
`chain_checkpoints` table is already in the accepted schema for this purpose.

**Effort:** S (human ~2 days) → S with CC (~45 min). **Priority:** P2.

### Prove the production path instead of claiming it

**What:** Implement Postgres as an alternate `Store`, Redis atomic counters as an
alternate `SpendTracker`, and a rail adapter interface with a mock core bank
behind it.

**Why:** The README swap table promises all three. The seams are genuinely clean,
which is the actual engineering point, but implementing both sides converts a
promise into a demonstrated fact and answers the scaling question with a running
config rather than a diagram.

**Pros:** Removes the last "trust us" from the architecture story.
**Cons:** Real surface area for a claim most judges accept on the seam argument
alone.

**Context:** `backend/store.py` and `backend/spend.py` are the swap points.
Neither interface needs to change.

**Effort:** M (human ~4 days) → S with CC (~2 h). **Priority:** P2.

---

## Done

### Put the project under git — DONE 2026-08-11

`git init`, baseline commit, then the hardening work on a `finals-hardening`
branch. There is now history, diff and revert.

### Approach C plus policy simulation — DONE 2026-08-11

The full accepted scope of `docs/designs/aegis-loophole-closure.md` shipped:
twelve enforcement bypasses closed, identity and RBAC, durable state, the audit
and money surfaces, and what-if policy simulation. See that document's delivery
record for the item-by-item mapping.

---

## New, found during the build

### Rotate an agent token without a restart

**What:** `POST /admin/agent/{id}/rotate-token` returning a new token and
invalidating the old one, with the rotation recorded in the chain.

**Why:** The runbook's compromise path currently says "delete
`backend/agent_tokens.json` and restart", which rotates every agent at once and
takes the fleet down to contain one agent. The `agents` table already carries
`token_version`, so the seam exists.

**Effort:** S (~20 min with CC). **Priority:** P2.

### Operator identity from the bank's IdP

**What:** Replace the seeded demo operators with SSO/OIDC behind the same role
matrix.

**Why:** The six personas and the permission matrix are real; the credentials
behind them are seeded demo passwords, which is fine for a hackathon and not for
anything else. The swap point is `auth.Authenticator.login`.

**Effort:** M. **Priority:** P2, before any pilot.
