# Aegis — Operational Runbook

Aegis is a control plane. If it cannot observe and recover itself, it is asking a
bank to trust something it does not trust about its own operations. This file
covers the failure modes that matter and what to do about each.

## Posture, in one line

**Fail closed.** Any control that cannot answer denies. That applies to the kill
switch, an unknown agent, an unknown currency, a malformed time window, a hold
that nobody acted on, and an audit write that did not land.

---

## 1. The PEP is down or unreachable

**Symptom.** Agents get connection errors on `/v1/agent/action`; the console
shows "reconnecting".

**Agent behavior.** Agents fail closed. The SDK polls `/v1/health` and denies
locally when the PEP does not answer, because a governance layer that fails open
is not a governance layer.

**Continuity.** A hard fail-closed rail turns a PEP outage into a payments
outage, which is why an operator can pre-issue a **signed offline grant**:

```
POST /admin/agent/{agent_id}/offline-grant
{"max_total_usd": 25000, "max_count": 5, "actions": ["payment.send"], "ttl_seconds": 900}
```

The grant is bounded on amount, count, action set and time, and signed with a key
the agent does not hold, so an agent can neither mint nor widen one. Anything the
agent does under it must be submitted afterwards:

```
POST /v1/agent/reconcile   {"grant": {...}, "actions": [...]}
```

Actions inside the envelope are recorded as ALLOW with the grant id; anything
outside it is recorded as DENY and flagged as a breach, and opens an incident.

**Recovery.** Restart the gateway. Control state, revocations, spend counters,
holds and counterparty history are all durable, so the fleet comes back exactly
as it was, including a halt that was in force.

---

## 2. The audit log cannot be written

**Symptom.** `/admin/metrics` shows a non-zero `audit_write_failures`, and stderr
carries lines beginning `[aegis][AUDIT-WRITE-FAILURE]`.

**Behavior.** The decision is converted to DENY with the reason "Audit log
unavailable, failing closed", the attempt is written to the stderr fallback sink
with the full request context, and an `audit_durability` check appears in the
decision trace. An action Aegis cannot record is an action Aegis does not permit.

**Response.**
1. Check disk space and file permissions on `backend/aegis.db`.
2. Check for a second process holding the database (`aegis.db-wal` present with
   no server running is normal; two servers on one file is not).
3. Once writes succeed, run **Verify integrity** and take an export as the
   record of the gap.
4. Reconstruct the outage window from the stderr fallback lines and attach them
   to the export.

---

## 3. The hold queue has stalled

**Symptom.** Held payments accumulate; `/admin/metrics` shows a rising
`hold_queue.depth` and a large `oldest_age_s`.

**Behavior.** Holds are not open-ended. Each escalates at half the configured TTL
(default 450s) and **auto-denies** at the TTL (default 900s), and both events are
written to the chain. Nothing sits in the queue forever, and nothing is silently
approved by inaction.

**Response.**
1. Confirm an approver is signed in. Only the approver and admin roles can
   release a payment; a risk officer deliberately cannot.
2. If the queue is full of the same pattern, that is a policy problem, not an
   approval problem. Open the policy editor, adjust the rule, and click
   **Simulate against last 7 days** before saving.
3. If the risk threshold is set too low for the traffic, raise it in the config
   panel. The before and after values go into the chain.

---

## 4. An agent has been auto-quarantined

**Symptom.** The incident panel shows `deny_burst` and the agent card is marked
REVOKED with reason `auto-quarantine: N denials in Ms`.

**Behavior.** The incident engine opened an incident and revoked the agent
without waiting for a human. This is intended: a burst of denials from one agent
is the signature of a compromised or misconfigured one.

**Response.**
1. Open the incident, then filter the audit log to that agent and read the
   denials. The decision trace names the exact control that fired each time.
2. If it was a misconfiguration, fix the policy, activate the new version, then
   **Restore** the agent.
3. If it was a compromise, keep the revocation, rotate the agent's token
   (delete `backend/agent_tokens.json` and restart to reissue, or re-register the
   agent), and export the audit window for the incident record.
4. Close the incident. The close is recorded with your name.

---

## 5. Before you present

1. **Reset demo state** from the console toolbar. This truncates decisions,
   spend, holds, incidents, balances and the chain, and restores opening
   balances. Agents, tokens and policies survive.
2. Confirm you are signed in as the persona whose story you are telling.
3. If the previous session ended with a tamper demo, the reset clears it.
4. `python -m pytest tests/ -q` should report 89 passed. **If any adversarial
   probe fails, the build is not shippable.**

---

## 6. Metrics worth watching

`GET /admin/metrics` (any signed-in role) reports:

| Metric | Why it matters |
|---|---|
| `decisions` by outcome | The basic health of the fleet |
| `decision_latency_ms` p50/p95/p99 | Enforcement overhead; the number the deck leads with |
| `hold_queue.depth` and `oldest_age_s` | Human bottleneck, before it becomes an outage |
| `cap_utilization`, `fleet_utilization` | Who is about to hit a ceiling |
| `auth_failures` | Credential stuffing or a misconfigured agent |
| `rate_limited` | A client stalling itself rather than the fleet |
| `audit_write_failures` | The durability of the evidence trail |
| `open_incidents` | Whether anything is currently on fire |
