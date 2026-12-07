"""The Aegis gateway — the Policy Enforcement Point (PEP).

Every agent action flows through `decide`, which runs the ordered, fail-closed
pipeline and composes the control plane, policy engine, spend tracker, risk
scorer, ledger and audit log.

    authn -> kill-switch -> revoked -> identity -> fx -> policy
          -> readiness -> spend/velocity -> risk(HOLD)
          -> ALLOW + reserve + post + audit

The single most important change in this file: that sequence now lives in
`_run_gates()`, and **the approval path calls it too**. `approve_pending()` used
to reach past every control straight into `spend.reserve`, which made it a
second, ungoverned pipeline. A held $248,000 transfer could be released while
the fleet was emergency-stopped, after the agent had been revoked, and past a
fully consumed cap — all three while the banner said the fleet was stopped.
Operator approval is a vote on risk, never an override of enforcement.
"""
from __future__ import annotations

import sys
import threading
import time
from time import perf_counter
from typing import Optional

import policy_engine
import pricing
import risk as risk_mod
from audit import AuditLog, AuditWriteFailure
from control import ControlPlane
from downstream import DownstreamRegistry
from fx import FXTable, MissingRate
from intervention import InterventionEngine
from models import (ActionRequest, ActorType, CheckResult, DecisionResponse,
                    EventType, GovernanceConfig, Hold, HoldStatus, Outcome,
                    OverrideParams, Policy)
from risk import CounterpartyStats
from spend import SpendTracker


class GateResult:
    """Outcome of the shared gate sequence. `allowed` means every hard control
    passed; the risk score is advisory and decides HOLD vs ALLOW separately."""

    def __init__(self, allowed: bool, reason: str, checks: list[CheckResult],
                 amount_usd: float, risk_score: int = 0, factors: Optional[list] = None,
                 policy: Optional[Policy] = None, velocity=None):
        self.allowed = allowed
        self.reason = reason
        self.checks = checks
        self.amount_usd = amount_usd
        self.risk_score = risk_score
        self.factors = factors or []
        self.policy = policy
        self.velocity = velocity


class Gateway:
    def __init__(self, *, policies: dict[str, Policy], spend: SpendTracker,
                 control: ControlPlane, audit: AuditLog, config: GovernanceConfig,
                 store=None, fx: Optional[FXTable] = None, ledger=None,
                 incidents=None, downstream: Optional[DownstreamRegistry] = None,
                 economics=None, intervention: Optional[InterventionEngine] = None):
        self.policies = policies
        self.spend = spend
        self.control = control
        self.audit = audit
        self.config = config
        self.store = store
        self.fx = fx or FXTable()
        self.ledger = ledger
        self.incidents = incidents
        self.economics = economics
        self.downstream = downstream or DownstreamRegistry()
        # The handoff layer. Built here when not supplied so every gateway has
        # one: a hold with no ticket behind it is the old, contextless queue.
        self.intervention = intervention or InterventionEngine(
            store=store, audit=audit, config=config, policies=policies)
        self.intervention.bind(self)
        self._lock = threading.RLock()
        # HOLD queue: seq -> Hold. Durable; rehydrated from the store at startup.
        self.pending: dict[int, Hold] = {}
        if store is not None:
            for hold in store.load_open_holds():
                self.pending[hold.seq] = hold

    # ---- helpers ---------------------------------------------------------
    @staticmethod
    def _scope_of(req: ActionRequest) -> tuple[str, Optional[dict]]:
        """Whose authority governs this request. Normally the acting agent's
        own; for a request signed with a delegated key it is the delegator's,
        so the delegate can never exceed the delegator's scope. `_delegation`
        is written by the server after signature verification and stripped
        from anything a client sends — an agent cannot assert a mandate."""
        delegation = None
        if isinstance(req.metadata, dict):
            candidate = req.metadata.get("_delegation")
            if isinstance(candidate, dict) and candidate.get("delegated_by"):
                delegation = candidate
        return (delegation["delegated_by"] if delegation else req.agent_id), delegation

    @staticmethod
    def _credential_of(req: ActionRequest) -> Optional[dict]:
        """Which signing key authenticated this request, if one did. Written by
        the server after verification; used so a denial can name the key."""
        if isinstance(req.metadata, dict):
            candidate = req.metadata.get("_credential")
            if isinstance(candidate, dict) and candidate.get("key_id"):
                return candidate
        return None

    @staticmethod
    def _telemetry(req: ActionRequest) -> tuple[str, int, int, float]:
        """Agent-reported model usage, if the worker attached any. Priced here so
        the cost lands on the audit record and in economics from one source."""
        t = req.metadata.get("telemetry") if isinstance(req.metadata, dict) else None
        if not isinstance(t, dict):
            return "", 0, 0, 0.0
        model = str(t.get("model") or "")
        try:
            in_tok = int(t.get("input_tokens") or 0)
            out_tok = int(t.get("output_tokens") or 0)
        except (TypeError, ValueError):
            return "", 0, 0, 0.0
        return model, in_tok, out_tok, pricing.cost_usd(model, in_tok, out_tok)

    def _velocity_for(self, policy: Policy, action: str):
        rule = policy_engine.find_rule(policy, action)
        return rule.conditions.velocity if rule else None

    @staticmethod
    def _readiness_subject(req: ActionRequest) -> str:
        """Which applicant's provisioning state this action is about. Falls back
        to the agent id so a readiness-gated action outside a journey still has a
        stable subject and still fails closed rather than reading someone else's
        state. `journey_id` is agent-asserted; see the note in downstream.py."""
        return str(req.metadata.get("journey_id") or f"agent:{req.agent_id}")

    def _counterparty_stats(self, agent_id: str, counterparty: Optional[str]
                            ) -> Optional[CounterpartyStats]:
        if not counterparty or self.store is None:
            return None
        row = self.store.counterparty(agent_id, counterparty)
        if row is None:
            return None
        return CounterpartyStats(payment_count=row["payment_count"],
                                 total_usd=row["total_usd"],
                                 first_seen=row["first_seen"], last_seen=row["last_seen"])

    def _finalize(self, req: ActionRequest, outcome: Outcome, reason: str,
                  checks: list[CheckResult], risk_score: int, t0: float,
                  now: float, amount_usd: float, policy_version: int = 0,
                  actor_type: ActorType = ActorType.AGENT, actor_id: str = "",
                  event_type: EventType = EventType.DECISION) -> DecisionResponse:
        model, in_tok, out_tok, tok_cost = self._telemetry(req)
        # policy_id names the policy that actually governed: the delegator's
        # for a mandate request, the agent's own otherwise.
        scope_id, _ = self._scope_of(req)
        try:
            rec = self.audit.append(
                agent_id=req.agent_id, action=req.action, amount=req.amount,
                currency=req.currency, counterparty=req.counterparty, mcc=req.mcc,
                outcome=outcome, reason=reason, policy_id=scope_id,
                risk_score=risk_score, timestamp=now, amount_usd=amount_usd,
                actor_type=actor_type, actor_id=actor_id or req.agent_id,
                event_type=event_type, policy_version=policy_version,
                request_id=req.request_id, model=model, input_tokens=in_tok,
                output_tokens=out_tok, token_cost_usd=tok_cost)
            seq = rec.seq
        except AuditWriteFailure as exc:
            # An action Aegis cannot record is an action Aegis does not permit.
            # This used to raise out of the pipeline as a 500 with no decision and
            # no trace anywhere.
            print(f"[aegis][AUDIT-WRITE-FAILURE] {time.strftime('%Y-%m-%d %H:%M:%S')} "
                  f"agent={req.agent_id} action={req.action} amount={req.amount} "
                  f"intended={outcome} error={exc}", file=sys.stderr, flush=True)
            outcome = Outcome.DENY
            reason = "Audit log unavailable, failing closed (action not permitted)"
            checks = checks + [CheckResult(name="audit_durability", passed=False,
                                           detail=str(exc))]
            seq = None
        return DecisionResponse(
            outcome=outcome, reason=reason, agent_id=req.agent_id, action=req.action,
            amount=req.amount, currency=req.currency, amount_usd=amount_usd,
            counterparty=req.counterparty, mcc=req.mcc, risk_score=risk_score,
            policy_id=scope_id, checks=checks, seq=seq,
            latency_ms=round((perf_counter() - t0) * 1000, 4), timestamp=now,
            request_id=req.request_id)

    # ---- the shared gate sequence ---------------------------------------
    def _run_gates(self, req: ActionRequest, now: float) -> GateResult:
        """Every hard control, in order, fail-closed. Called by the action path
        AND by the approval path, which is what makes an approval unable to
        outrun the kill switch, a revocation or a consumed cap."""
        scope_id, delegation = self._scope_of(req)
        credential = self._credential_of(req)

        # 1. Emergency stop.
        if self.control.is_halted():
            return GateResult(False, "Fleet emergency-stopped", [CheckResult(
                name="emergency_stop", passed=False,
                detail=self.control.halt_reason() or "fleet halted")], req.amount)

        # 2. Per-agent revocation. A delegated request dies with either party:
        # the mandate is worth nothing once the delegator is revoked.
        for who in dict.fromkeys((req.agent_id, scope_id)):
            if self.control.is_revoked(who):
                reason = self.control.revocation_reason(who)
                key_note = (f" (signing key {credential['key_id']} "
                            f"{credential.get('fingerprint', '')[:12]}… rejected)"
                            if credential else "")
                return GateResult(
                    False, f"Agent '{who}' is revoked{key_note}",
                    [CheckResult(name="revocation", passed=False,
                                 detail=(reason or "agent revoked") + key_note)],
                    req.amount)

        # 3. Identity: unknown agent -> default deny. Under a delegated key the
        # governing policy is the DELEGATOR's: the delegate acts inside the
        # mandate's scope, never its own.
        policy = self.policies.get(scope_id)
        if policy is None:
            return GateResult(False, f"Unknown agent '{scope_id}' (default-deny)",
                              [CheckResult(name="identity", passed=False,
                                           detail="no policy for agent")], req.amount)
        identity_detail = (
            f"policy v{policy.version} for '{scope_id}' "
            f"(delegated: {req.agent_id} acting under {scope_id}'s mandate)"
            if delegation else f"policy v{policy.version} for '{req.agent_id}'")
        checks = [CheckResult(name="emergency_stop", passed=True, detail="fleet running"),
                  CheckResult(name="revocation", passed=True, detail="agent active"),
                  CheckResult(name="identity", passed=True, detail=identity_detail)]

        # 4. Currency normalization. A missing rate is a denial, never a guess.
        try:
            amount_usd = self.fx.to_usd(req.amount, req.currency)
        except MissingRate as exc:
            checks.append(CheckResult(name="fx_normalize", passed=False, detail=str(exc)))
            return GateResult(False, f"No FX rate for '{req.currency}', failing closed",
                              checks, req.amount, policy=policy)
        checks.append(CheckResult(
            name="fx_normalize", passed=True,
            detail=(f"{req.amount:,.2f} {req.currency} = {amount_usd:,.2f} USD"
                    if req.currency != "USD" else f"{amount_usd:,.2f} USD")))

        # 5. Policy (granular permissions), evaluated against the USD figure.
        pol_ok, pol_reason, pol_checks = policy_engine.evaluate(policy, req, now, amount_usd)
        checks += pol_checks
        if not pol_ok:
            return GateResult(False, pol_reason, checks, amount_usd, policy=policy)

        # 6. Downstream readiness. Ordered after policy and before spend on
        # purpose: readiness is cheaper to evaluate than a cap reservation, and
        # an action that cannot legally happen yet must never consume budget.
        rule = policy_engine.find_rule(policy, req.action)
        required = rule.conditions.requires_ready if rule else None
        if required:
            subject = self._readiness_subject(req)
            ready_ok, ready_detail, missing = self.downstream.check(subject, required)
            checks.append(CheckResult(name="downstream_ready", passed=ready_ok,
                                      detail=ready_detail))
            if not ready_ok:
                return GateResult(
                    False,
                    f"Downstream systems not ready: {', '.join(missing)}",
                    checks, amount_usd, policy=policy)

        # 7. Spend caps (per-txn, daily, per-MCC, fleet) + velocity. A mandate
        # spends the DELEGATOR's budget: counters run under the scope agent, so
        # delegation is never a second, uncounted wallet.
        velocity = self._velocity_for(policy, req.action)
        spend_ok, spend_reason, spend_checks = self.spend.check(
            scope_id, amount_usd, req.mcc, policy.caps, velocity, now)
        checks += spend_checks
        if not spend_ok:
            return GateResult(False, spend_reason, checks, amount_usd, policy=policy,
                              velocity=velocity)

        # 8. Risk scoring (advisory: decides HOLD vs ALLOW, never overrides above).
        vcount = self.spend.snapshot(scope_id, velocity, now)["velocity_count"]
        vmax = velocity.max_count if velocity else 0
        score, factors = risk_mod.score(
            req, policy.caps, self._counterparty_stats(req.agent_id, req.counterparty),
            vcount, vmax, now, self.config, amount_usd)
        checks.append(CheckResult(
            name="risk_score", passed=score < self.config.risk_threshold,
            detail=f"score {score} vs threshold {self.config.risk_threshold} :: "
                   + ("; ".join(f"{f.name}+{f.points}" for f in factors) or "no factors")))
        return GateResult(True, "All controls passed", checks, amount_usd, score,
                          factors, policy, velocity)

    # ---- commit ----------------------------------------------------------
    def _commit_allow(self, req: ActionRequest, amount_usd: float, seq: Optional[int],
                      now: float) -> None:
        # A downstream becomes ready only as a consequence of an ALLOWed,
        # audited provisioning action. An agent cannot assert readiness; it has
        # to pass every control first, which is what keeps the readiness gate
        # from being self-certified by the agent it constrains.
        if req.action == "downstream.provision":
            system = req.metadata.get("system")
            if isinstance(system, str):
                self.downstream.mark_ready(self._readiness_subject(req), system, now)
        scope_id, _ = self._scope_of(req)
        self.spend.reserve(scope_id, amount_usd, req.mcc, now)
        if req.counterparty and self.store is not None:
            self.store.record_counterparty(req.agent_id, req.counterparty, amount_usd, now)
        if self.ledger is not None and seq is not None:
            self.ledger.post_payment(audit_seq=seq, agent_id=req.agent_id,
                                     counterparty=req.counterparty,
                                     amount_usd=amount_usd, now=now)

    # ---- the pipeline ----------------------------------------------------
    def decide(self, req: ActionRequest, now: Optional[float] = None) -> DecisionResponse:
        now = now or time.time()
        t0 = perf_counter()

        # Idempotency: a retried action must not charge twice.
        if req.request_id and self.store is not None:
            cached = self.store.find_idempotent(req.request_id, req.agent_id)
            if cached is not None:
                cached = dict(cached)
                cached["replayed"] = True
                cached["latency_ms"] = round((perf_counter() - t0) * 1000, 4)
                return DecisionResponse(**cached)

        self.expire_holds(now)

        with self._lock:
            # Attempts count under the governing scope, so a mandate cannot be
            # used to sidestep the delegator's velocity window.
            self.spend.record_attempt(self._scope_of(req)[0], now)
            gate = self._run_gates(req, now)
            pv = gate.policy.version if gate.policy else 0

            # Intervention triggers are evaluated on the *pass* path only. An
            # action that failed a hard control is already denied, and putting
            # it in front of a human would be inviting them to overrule
            # enforcement rather than to judge risk.
            matches = []
            if gate.allowed:
                matches = self.intervention.evaluate(
                    req, risk_score=gate.risk_score, amount_usd=gate.amount_usd)
            # With the handoff layer switched off, the original risk-threshold
            # hold still stands on its own. Turning off context must never turn
            # off the control the context was describing.
            legacy_hold = (not self.config.intervention_enabled
                           and self.config.hitl_enabled
                           and gate.risk_score >= self.config.risk_threshold)

            if not gate.allowed:
                resp = self._finalize(req, Outcome.DENY, gate.reason, gate.checks, 0,
                                      t0, now, gate.amount_usd, pv)
            elif matches or legacy_hold:
                reason = (f"Held for operator intervention "
                          f"[{matches[0].trigger.value}]: {matches[0].reason}"
                          if matches else
                          f"Held for operator approval (risk {gate.risk_score} >= "
                          f"{self.config.risk_threshold})")
                resp = self._finalize(req, Outcome.HOLD, reason, gate.checks,
                                      gate.risk_score, t0, now, gate.amount_usd, pv)
                if resp.seq is not None:
                    self._create_hold(req, resp.seq, gate, now, matches)
            else:
                resp = self._finalize(req, Outcome.ALLOW, "Approved", gate.checks,
                                      gate.risk_score, t0, now, gate.amount_usd, pv)
                if resp.outcome == Outcome.ALLOW:
                    self._commit_allow(req, gate.amount_usd, resp.seq, now)

        if self.incidents is not None:
            self.incidents.record_decision(req.agent_id, resp.outcome, now)
        if self.economics is not None:
            model, in_tok, out_tok, tok_cost = self._telemetry(req)
            self.economics.record(req.agent_id, req.action, resp.outcome,
                                  latency_ms=resp.latency_ms, checks=resp.checks,
                                  now=now, token_cost_usd=tok_cost,
                                  input_tokens=in_tok, output_tokens=out_tok)
        if req.request_id and self.store is not None and resp.seq is not None:
            self.store.save_idempotent(req.request_id, req.agent_id, resp.seq,
                                       resp.model_dump(mode="json"))
        return resp

    # ---- HOLD lifecycle --------------------------------------------------
    def _create_hold(self, req: ActionRequest, seq: int, gate: GateResult,
                     now: float, matches=()) -> Hold:
        ttl = self.config.hold_ttl_seconds
        hold = Hold(seq=seq, agent_id=req.agent_id, request=req,
                    risk_score=gate.risk_score,
                    factors=[f.__dict__ for f in gate.factors],
                    created_at=now, escalates_at=now + ttl / 2, expires_at=now + ttl,
                    trigger=matches[0].trigger.value if matches else None)
        self.pending[seq] = hold
        if matches:
            # The ticket carries the frozen context a human needs; the hold
            # stays the thing that is actually released. One TTL governs both,
            # taken from the hold, so the two can never disagree about when
            # nobody answered.
            ticket = self.intervention.open_for_hold(
                hold=hold, matches=list(matches), checks=gate.checks,
                amount_usd=gate.amount_usd, now=now)
            hold.ticket_id = ticket.ticket_id
        if self.store is not None:
            self.store.save_hold(hold)
        return hold

    def expire_holds(self, now: Optional[float] = None) -> list[Hold]:
        """Escalate at half TTL, auto-deny at full TTL. A hold nobody acts on used
        to sit in memory forever and vanish on restart, which is an unbounded
        implicit approval queue with no owner."""
        now = now or time.time()
        changed: list[Hold] = []
        expired_tickets: list[Hold] = []
        with self._lock:
            for seq, hold in list(self.pending.items()):
                if now >= hold.expires_at:
                    hold.status = HoldStatus.EXPIRED
                    hold.resolved_at = now
                    hold.resolved_by = "aegis-timeout"
                    hold.resolution_reason = (
                        f"No operator decision within {self.config.hold_ttl_seconds}s; "
                        "auto-denied (fail-closed)")
                    self.pending.pop(seq, None)
                    self._persist_hold(hold)
                    self._audit_hold_event(hold, Outcome.DENY, "hold.expired",
                                           hold.resolution_reason, now)
                    if self.economics is not None:
                        self.economics.resolve_hold(
                            hold.agent_id, hold.request.action, Outcome.DENY,
                            checks=[CheckResult(name="hold_timeout", passed=False,
                                                detail=hold.resolution_reason)],
                            now=now)
                    expired_tickets.append(hold)
                    changed.append(hold)
                elif (hold.status == HoldStatus.PENDING and now >= hold.escalates_at):
                    hold.status = HoldStatus.ESCALATED
                    self._persist_hold(hold)
                    self._audit_hold_event(
                        hold, Outcome.HOLD, "hold.escalated",
                        f"No decision after {self.config.hold_ttl_seconds // 2}s; "
                        "escalated to a second approver", now)
                    changed.append(hold)
        # Outside the lock on purpose: reconcile reaches into the ticket queue,
        # and the ticket queue reaches back into this gateway when a human
        # resolves one. Taking both locks in both orders is a deadlock.
        if expired_tickets or self.intervention.open_tickets():
            self.intervention.reconcile(now)
        return changed

    def _persist_hold(self, hold: Hold) -> None:
        if self.store is not None:
            self.store.save_hold(hold)

    def _audit_hold_event(self, hold: Hold, outcome: Outcome, action: str,
                          reason: str, now: float) -> None:
        try:
            self.audit.append(
                agent_id=hold.agent_id, action=action, amount=hold.request.amount,
                currency=hold.request.currency, counterparty=hold.request.counterparty,
                mcc=hold.request.mcc, outcome=outcome, reason=reason,
                policy_id=hold.agent_id, risk_score=hold.risk_score, timestamp=now,
                amount_usd=hold.request.amount, actor_type=ActorType.SYSTEM,
                actor_id="hold-timer", event_type=EventType.APPROVAL)
        except AuditWriteFailure:
            pass

    def approve_pending(self, seq: int, operator: str = "operator",
                        now: Optional[float] = None,
                        override: Optional[OverrideParams] = None
                        ) -> Optional[DecisionResponse]:
        """Release a held action — if, and only if, every hard control still
        passes at release time. The human is voting on risk, not overriding
        enforcement, so a fleet halted since the hold was created still denies.

        `override` lets the operator release *different* parameters: a smaller
        amount, a corrected payee. It is deliberately narrow. `OverrideParams`
        forbids unknown fields, so an override can never rewrite `agent_id` or
        `action`, and the rebuilt request is re-validated and then run through
        the identical gate sequence. An override is a different proposal, not a
        way past the pipeline."""
        now = now or time.time()
        t0 = perf_counter()
        with self._lock:
            hold = self.pending.get(seq)
            if hold is None:
                return None
            req = hold.request
            deltas = override.deltas() if override is not None else {}
            if deltas:
                # model_validate rather than model_copy: copy skips validators,
                # and the amount ceiling and currency shape are controls.
                req = ActionRequest.model_validate(req.model_dump() | deltas)
            self.spend.record_attempt(self._scope_of(req)[0], now)
            gate = self._run_gates(req, now)
            pv = gate.policy.version if gate.policy else 0

            if not gate.allowed:
                hold.status = HoldStatus.REFUSED
                hold.resolved_at = now
                hold.resolved_by = operator
                hold.resolution_reason = gate.reason
                self.pending.pop(seq, None)
                self._persist_hold(hold)
                if self.economics is not None:
                    self.economics.resolve_hold(req.agent_id, req.action, Outcome.DENY,
                                                checks=gate.checks, now=now)
                return self._finalize(
                    req, Outcome.DENY,
                    f"Approval by {operator} refused at release: {gate.reason}",
                    gate.checks + [CheckResult(name="operator_approval", passed=True,
                                               detail=f"approved by {operator}")],
                    hold.risk_score, t0, now, gate.amount_usd, pv,
                    actor_type=ActorType.OPERATOR, actor_id=operator,
                    event_type=EventType.APPROVAL)

            changed = (", ".join(f"{k}={v}" for k, v in sorted(deltas.items()))
                       if deltas else "")
            hold.status = HoldStatus.APPROVED
            hold.resolved_at = now
            hold.resolved_by = operator
            hold.resolution_reason = (
                "approved by operator, all gates re-checked"
                + (f"; released with operator parameters ({changed})" if changed else ""))
            self.pending.pop(seq, None)
            self._persist_hold(hold)
            resp = self._finalize(
                req, Outcome.ALLOW,
                f"Approved by {operator} (was held at risk {hold.risk_score}; "
                + (f"operator override {changed}; " if changed else "")
                + "all gates re-checked at release)",
                gate.checks + [CheckResult(name="operator_approval", passed=True,
                                           detail=f"approved by {operator}")],
                hold.risk_score, t0, now, gate.amount_usd, pv,
                actor_type=ActorType.OPERATOR, actor_id=operator,
                event_type=EventType.APPROVAL)
            if resp.outcome == Outcome.ALLOW:
                self._commit_allow(req, gate.amount_usd, resp.seq, now)
                # Point the record at the release, not at the hold. A stage whose
                # prerequisite reads the audit chain would otherwise find the
                # HOLD record forever and refuse to run everything downstream of
                # an action a human had already approved.
                hold.released_seq = resp.seq
                self._persist_hold(hold)
            if self.economics is not None:
                self.economics.resolve_hold(req.agent_id, req.action, resp.outcome,
                                            checks=resp.checks, now=now)
            return resp

    def reject_pending(self, seq: int, operator: str = "operator",
                       now: Optional[float] = None, reason: str = ""
                       ) -> Optional[DecisionResponse]:
        """Close a held action without releasing it. `reason` distinguishes the
        ways that happens — a plain refusal, a corrected retry, an abort — so
        the chain records which of them this was."""
        now = now or time.time()
        t0 = perf_counter()
        with self._lock:
            hold = self.pending.get(seq)
            if hold is None:
                return None
            hold.status = HoldStatus.REJECTED
            hold.resolved_at = now
            hold.resolved_by = operator
            hold.resolution_reason = reason or "rejected by operator"
            self.pending.pop(seq, None)
            self._persist_hold(hold)
            req = hold.request
            if self.economics is not None:
                self.economics.resolve_hold(
                    req.agent_id, req.action, Outcome.DENY,
                    checks=[CheckResult(name="operator_approval", passed=False,
                                        detail=f"rejected by {operator}")], now=now)
            return self._finalize(
                req, Outcome.DENY,
                f"Closed by {operator} without release (was held, risk "
                f"{hold.risk_score}): {hold.resolution_reason}",
                [CheckResult(name="operator_approval", passed=False,
                             detail=hold.resolution_reason)],
                hold.risk_score, t0, now, req.amount, 0,
                actor_type=ActorType.OPERATOR, actor_id=operator,
                event_type=EventType.APPROVAL)

    def pending_list(self) -> list[dict]:
        return [{"seq": h.seq, "agent_id": h.agent_id, "risk": h.risk_score,
                 "req": h.request.model_dump(mode="json"), "factors": h.factors,
                 "status": h.status.value, "created_at": h.created_at,
                 "escalates_at": h.escalates_at, "expires_at": h.expires_at,
                 "trigger": h.trigger, "ticket_id": h.ticket_id}
                for h in sorted(self.pending.values(), key=lambda x: x.seq)]

    def reset(self) -> None:
        self.pending.clear()
        self.intervention.reset()
        # Provisioning state is runtime state. A rehearsal that left every
        # downstream ready would silently disable the readiness gate for the
        # next run, which is the one failure mode that makes the demo lie.
        self.downstream.reset()
