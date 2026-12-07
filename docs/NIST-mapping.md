# Aegis ↔ NIST AI Risk Management Framework

The NIST AI RMF organizes AI risk management into four functions: **Govern,
Map, Measure, Manage**. Aegis is concrete infrastructure for each — the controls
that turn "we should govern our agents" into enforced, evidenced practice.

## Govern — policies, accountability, roles
- **Least-privilege policy per agent** (`policy_engine.py`): every agent has an
  explicit, default-deny grant. Nothing is permitted unless written down.
- **Separation of duties**: a conflict matrix prevents any one agent from holding
  a toxic combination of powers.
- **Operator-owned config**: caps, risk threshold, and human-in-the-loop are
  set and changed by a human operator through the dashboard, live.

## Map — context and risk identification
- **Per-action context** is captured (agent, action, amount, counterparty,
  merchant category) and evaluated against policy for that agent's role.
- **Threat model** (see ARCHITECTURE.md) maps concrete agent failure modes —
  prompt injection, compromise, exfiltration, privilege escalation, slow drain —
  to the specific control that stops each.

## Measure — assessment and metrics
- **Enforcement accuracy** is tested: an automated allow/deny + boundary suite
  (17 cases) is the evidence, re-runnable in CI (`pytest tests/`).
- **Latency impact** is measured (`agents/benchmark.py`): p50/p95/p99 overhead
  per action, so the safety layer's cost is a known number, not a guess.
- **Transparent risk scoring** (`risk.py`): a weighted, inspectable score — the
  operator sees exactly which factors drove any HOLD.

## Manage — response, monitoring, recovery
- **Real-time monitoring**: every decision streams to the operator console.
- **Instant response**: per-agent revocation and a fleet-wide emergency stop,
  both fail-closed and effective on the next action (~0.01 ms to flip).
- **Human-in-the-loop escalation**: high-risk-but-clean actions are held for
  operator approval rather than executed.
- **Tamper-evident record** (`audit.py`): a hash-chained log gives an
  after-the-fact account that can be independently verified and, if altered,
  flagged at the exact record — supporting incident response and audit.

## Coverage summary

| Challenge task | RMF function | Aegis component |
|---|---|---|
| Granular per-agent permissions | Govern / Map | `policy_engine.py` |
| Dynamic spend caps in real time | Manage | `spend.py` |
| Revocation + emergency stop | Manage | `control.py` |
| Full action log | Measure / Manage | `audit.py` |
| Operator dashboard | Govern / Manage | `frontend/` |
| Accuracy + latency + auditability | Measure | `tests/`, `benchmark.py`, `audit.verify_chain()` |
