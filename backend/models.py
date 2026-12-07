"""Data models for Aegis — governance control plane for financial agent fleets.

API request/response models use pydantic (validation at the edge).
Policy / config models are also pydantic so the operator dashboard can edit
them live and have the changes validated before they touch the enforcement path.

Validation here is a security control, not hygiene: an unconstrained `amount`
let a negative payment run a spend counter backwards and uncap an agent, so
amount is bounded and non-finite values are rejected at the boundary.
"""
from __future__ import annotations

import math
from enum import Enum
from typing import Any, Optional

from pydantic import (BaseModel, ConfigDict, Field, field_validator,
                      model_validator)

# Hard ceiling on any single action. Nothing legitimate in this fleet is
# larger, and it stops a float overflow from being an interesting attack.
MAX_AMOUNT = 1_000_000_000.0


class Outcome(str, Enum):
    ALLOW = "ALLOW"
    DENY = "DENY"
    HOLD = "HOLD"  # human-in-the-loop: pending operator approval


class Role(str, Enum):
    """Operator personas. Separation of duties is enforced between humans:
    the officer who writes policy is not the approver who releases a payment."""

    AGENT_OWNER = "agent_owner"        # registers agents, requests grants
    RISK_OFFICER = "risk_officer"      # authors policy, sets caps and thresholds
    FLEET_OPERATOR = "fleet_operator"  # emergency stop, revoke, quarantine
    APPROVER = "approver"              # approves or rejects held payments
    AUDITOR = "auditor"                # read, export, verify. No mutation at all
    ADMIN = "admin"                    # break-glass; every action still audited


class ActorType(str, Enum):
    AGENT = "agent"
    OPERATOR = "operator"
    SYSTEM = "system"


class EventType(str, Enum):
    DECISION = "decision"              # an agent action was decided
    CONTROL = "control"                # emergency stop / resume / revoke / restore
    POLICY = "policy"                  # policy or config was changed
    APPROVAL = "approval"              # a hold was approved, rejected or expired
    AUTH = "auth"                      # login, logout, failed authentication
    INCIDENT = "incident"              # incident opened, quarantine applied
    DEMO = "demo"                      # demo reset / scenario run
    INTERVENTION = "intervention"      # a pipeline yielded control to a human


# --------------------------------------------------------------------------
# Enforcement request / response
# --------------------------------------------------------------------------
class ActionRequest(BaseModel):
    """One attempted action by an agent. Every agent action is a request that
    flows through the gateway (the Policy Enforcement Point).

    `agent_id` is NOT trusted from the body on the HTTP path: `main.py`
    overwrites it with the identity derived from the bearer token. It stays on
    the model so the gateway, tests and replay tooling can construct requests
    directly.
    """

    agent_id: str = ""
    action: str
    amount: float = 0.0
    currency: str = "USD"
    counterparty: Optional[str] = None
    mcc: Optional[str] = None          # merchant category (utilities, payroll, ...)
    request_id: Optional[str] = None   # idempotency key; a retry never charges twice
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("amount")
    @classmethod
    def _finite_non_negative(cls, v: float) -> float:
        if v is None or math.isnan(v) or math.isinf(v):
            raise ValueError("amount must be a finite number")
        if v < 0:
            raise ValueError("amount must be non-negative")
        if v > MAX_AMOUNT:
            raise ValueError(f"amount exceeds the absolute ceiling of {MAX_AMOUNT:,.0f}")
        return v

    @field_validator("currency")
    @classmethod
    def _currency_shape(cls, v: str) -> str:
        v = (v or "").strip().upper()
        if not v.isalpha() or len(v) != 3:
            raise ValueError("currency must be a 3-letter ISO code")
        return v


class CheckResult(BaseModel):
    name: str
    passed: bool
    detail: str = ""


class DecisionResponse(BaseModel):
    outcome: Outcome
    reason: str
    agent_id: str
    action: str
    amount: float = 0.0
    currency: str = "USD"
    amount_usd: float = 0.0            # normalized; caps are always compared in USD
    counterparty: Optional[str] = None
    mcc: Optional[str] = None
    risk_score: int = 0
    policy_id: Optional[str] = None
    checks: list[CheckResult] = Field(default_factory=list)
    seq: Optional[int] = None          # audit sequence number
    latency_ms: float = 0.0
    timestamp: float = 0.0
    request_id: Optional[str] = None
    replayed: bool = False             # true when served from the idempotency cache


# --------------------------------------------------------------------------
# Policy model (per-agent, declarative — Cedar/OPA-inspired)
# --------------------------------------------------------------------------
class Velocity(BaseModel):
    max_count: int = Field(gt=0)
    per_seconds: int = Field(gt=0)


class Conditions(BaseModel):
    max_amount: Optional[float] = Field(default=None, ge=0)
    mcc_allowlist: Optional[list[str]] = None
    counterparty_allowlist: Optional[list[str]] = None
    counterparty_denylist: Optional[list[str]] = None
    time_window: Optional[str] = None       # "HH:MM-HH:MM" (local)
    velocity: Optional[Velocity] = None
    # Downstream systems that must report ready before this action is permitted.
    # Unlike every other condition here, this one asks about the world rather
    # than the actor: see downstream.py.
    requires_ready: Optional[list[str]] = None

    @field_validator("requires_ready")
    @classmethod
    def _systems_known(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        """A typo here would be a control that can never pass, so a card would
        never activate and the reason would be a string nobody recognizes.
        Reject it on write, the same way a malformed time window is rejected."""
        if v is None:
            return v
        from downstream import unknown_systems   # local import: avoids a cycle
        unknown = unknown_systems(v)
        if unknown:
            raise ValueError(f"unknown downstream system(s): {sorted(unknown)}")
        return v

    @field_validator("time_window")
    @classmethod
    def _window_parses(cls, v: Optional[str]) -> Optional[str]:
        """A malformed window used to disable the control silently. Reject it on
        write so a typo in the policy editor can never weaken enforcement."""
        if v is None:
            return v
        from policy_engine import parse_window  # local import: avoids a cycle
        if parse_window(v) is None:
            raise ValueError("time_window must look like 'HH:MM-HH:MM' in 24h local time")
        return v


class AllowRule(BaseModel):
    action: str
    conditions: Conditions = Field(default_factory=Conditions)


class Caps(BaseModel):
    per_txn: Optional[float] = Field(default=None, ge=0)
    daily: Optional[float] = Field(default=None, ge=0)
    # Per merchant-category daily ceilings, e.g. {"crypto": 0, "saas": 25000}.
    # These are enforced, not merely counted.
    per_mcc: dict[str, float] = Field(default_factory=dict)

    @field_validator("per_mcc")
    @classmethod
    def _mcc_caps_non_negative(cls, v: dict[str, float]) -> dict[str, float]:
        for k, amount in v.items():
            if amount is None or math.isnan(amount) or math.isinf(amount) or amount < 0:
                raise ValueError(f"per-MCC cap for '{k}' must be a finite, non-negative number")
        return v


class Policy(BaseModel):
    agent_id: str
    name: str = ""
    description: str = ""
    allow: list[AllowRule] = Field(default_factory=list)
    deny_actions: list[str] = Field(default_factory=list)
    caps: Caps = Field(default_factory=Caps)
    # Actions this agent is NOT allowed to also perform, for separation of duties.
    # Derived from the global SoD matrix at seed time, but stored per-agent so the
    # dashboard can show it.
    sod_conflicts: list[str] = Field(default_factory=list)
    version: int = 1
    updated_at: float = 0.0
    updated_by: str = "seed"

    @model_validator(mode="after")
    def _no_duplicate_rules(self) -> "Policy":
        """Rule matching is first-match-wins, so a duplicate action is a silently
        dead rule. Reject it at write time rather than shipping a control that
        looks present and never runs."""
        seen: set[str] = set()
        for r in self.allow:
            if r.action in seen:
                raise ValueError(f"duplicate allow rule for action '{r.action}'")
            seen.add(r.action)
        overlap = seen & set(self.deny_actions)
        if overlap:
            raise ValueError(f"action(s) both allowed and denied: {sorted(overlap)}")
        return self

    def allowed_actions(self) -> set[str]:
        return {r.action for r in self.allow}


# --------------------------------------------------------------------------
# Audit
# --------------------------------------------------------------------------
class AuditRecord(BaseModel):
    seq: int
    timestamp: float
    actor_type: ActorType = ActorType.AGENT
    actor_id: str = ""                 # agent id, or operator id for control-plane events
    event_type: EventType = EventType.DECISION
    agent_id: str                      # subject of the event
    action: str
    amount: float = 0.0
    currency: str = "USD"
    amount_usd: float = 0.0
    counterparty: Optional[str] = None
    mcc: Optional[str] = None
    outcome: Outcome
    reason: str
    policy_id: Optional[str] = None
    policy_version: int = 0
    risk_score: int = 0
    request_id: Optional[str] = None
    # Agent-reported reasoning telemetry. Metadata, not decision content, so it is
    # NOT covered by the hash: the chain proves what was decided, and these say
    # what the agent spent to ask. Economics prices real cost from them.
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    token_cost_usd: float = 0.0
    prev_hash: str
    hash: str


# --------------------------------------------------------------------------
# Holds (human-in-the-loop queue), durable and time-bounded
# --------------------------------------------------------------------------
class HoldStatus(str, Enum):
    PENDING = "pending"
    ESCALATED = "escalated"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    REFUSED = "refused"      # approved by a human but re-check failed at release


class Hold(BaseModel):
    seq: int
    agent_id: str
    request: ActionRequest
    risk_score: int
    factors: list[dict] = Field(default_factory=list)
    created_at: float
    expires_at: float
    escalates_at: float
    status: HoldStatus = HoldStatus.PENDING
    resolved_at: Optional[float] = None
    resolved_by: Optional[str] = None
    resolution_reason: str = ""
    # Why the pipeline yielded, and the operator ticket carrying the context.
    # Optional so holds written before the intervention layer still load.
    trigger: Optional[str] = None
    ticket_id: Optional[str] = None
    # The audit sequence of the *release*. The held record says HOLD forever;
    # the ALLOW that let the action happen is a later, separate record. Anything
    # downstream that asks "was this permitted" has to be pointed at that one.
    released_seq: Optional[int] = None


# --------------------------------------------------------------------------
# Operator intervention (human-in-the-loop handoff)
# --------------------------------------------------------------------------
# A HOLD says an action is waiting. A ticket says *why the pipeline stopped*,
# what state it stopped in, and what a human may do about it. The two are bound
# one-to-one when a held action opens a ticket; a ticket can also exist without
# a hold, because a pipeline can stop for reasons that never reached the
# gateway at all (an unhandled exception, a retry loop that will not converge).
class InterventionTrigger(str, Enum):
    """Why Aegis handed control back to a person. Ordered by severity in
    `TRIGGER_PRECEDENCE` below, which decides which one heads a ticket when an
    action matches several."""

    SAFETY_FLAG = "safety_flag"                  # risk supervisor or agent hazard
    IRREVERSIBLE_ACTION = "irreversible_action"  # needs explicit human sign-off
    LOW_CONFIDENCE = "low_confidence"            # agent's own confidence below floor
    FALLBACK_ERROR = "fallback_error"            # unhandled exception in the pipeline
    LOOP_THRESHOLD = "loop_threshold"            # too many attempts at one stage


# Most severe first. A $250k payment the agent is also unsure about is a safety
# ticket that mentions the confidence, not a confidence ticket.
TRIGGER_PRECEDENCE: tuple[InterventionTrigger, ...] = (
    InterventionTrigger.FALLBACK_ERROR,
    InterventionTrigger.SAFETY_FLAG,
    InterventionTrigger.IRREVERSIBLE_ACTION,
    InterventionTrigger.LOOP_THRESHOLD,
    InterventionTrigger.LOW_CONFIDENCE,
)


class InterventionVerdict(str, Enum):
    """What the operator decided. These are the only four ways a held pipeline
    moves again, plus the fifth that stops the world."""

    APPROVE = "APPROVE"                      # accept the proposed step, resume
    OVERRIDE = "OVERRIDE"                    # resume with different parameters
    CORRECT_AND_RETRY = "CORRECT_AND_RETRY"  # hand the agent a hint, re-run the step
    ABORT = "ABORT"                          # stop this pipeline, safely
    EMERGENCY_STOP = "EMERGENCY_STOP"        # stop this pipeline AND the fleet


class TicketStatus(str, Enum):
    OPEN = "open"
    RESOLVED = "resolved"
    EXPIRED = "expired"       # nobody answered inside the TTL; failed closed


class RecommendedAction(BaseModel):
    """One of the 2-3 choices Aegis puts in front of the operator, already
    filled in. The point is that triage is a click on a prepared option rather
    than free-text authoring under time pressure."""

    verdict: InterventionVerdict
    label: str
    detail: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    recommended: bool = False


class OverrideParams(BaseModel):
    """The only fields an operator may change when resuming a held action.

    `extra="forbid"` is the control, not tidiness: without it an override body
    could carry `agent_id` or `action` and an approver would be able to make one
    agent act as another, or turn a bureau pull into a payment. Identity and
    capability are the policy's to decide; the operator votes on parameters."""

    model_config = ConfigDict(extra="forbid")

    amount: Optional[float] = None
    currency: Optional[str] = None
    counterparty: Optional[str] = None
    mcc: Optional[str] = None

    @field_validator("amount")
    @classmethod
    def _amount_sane(cls, v: Optional[float]) -> Optional[float]:
        if v is None:
            return v
        if math.isnan(v) or math.isinf(v):
            raise ValueError("amount must be a finite number")
        if v < 0:
            raise ValueError("amount must be non-negative")
        if v > MAX_AMOUNT:
            raise ValueError(f"amount exceeds the absolute ceiling of {MAX_AMOUNT:,.0f}")
        return v

    @field_validator("currency")
    @classmethod
    def _currency_shape(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = v.strip().upper()
        if not v.isalpha() or len(v) != 3:
            raise ValueError("currency must be a 3-letter ISO code")
        return v

    def deltas(self) -> dict[str, Any]:
        return {k: v for k, v in self.model_dump().items() if v is not None}


class OperatorResolution(BaseModel):
    """The required input schema for an operator decision. Published on every
    ticket as JSON Schema so a console, a CLI or a pager integration all submit
    the same shape and are validated the same way."""

    verdict: InterventionVerdict
    notes: str = Field(default="", max_length=1000)
    # OVERRIDE only: the alternate parameters, bounded by OverrideParams.
    params: OverrideParams = Field(default_factory=OverrideParams)
    # CORRECT_AND_RETRY only: what the agent should take into account.
    hint: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def _verdict_carries_its_input(self) -> "OperatorResolution":
        if self.verdict == InterventionVerdict.OVERRIDE and not self.params.deltas():
            raise ValueError("OVERRIDE requires at least one changed parameter")
        if self.verdict == InterventionVerdict.CORRECT_AND_RETRY and not self.hint.strip():
            raise ValueError("CORRECT_AND_RETRY requires a hint for the agent")
        return self


class ContextSnapshot(BaseModel):
    """The frozen pipeline state at the moment of handoff.

    An operator triaging a stopped pipeline should never have to go and find
    context: what the agent was doing, what it was working from, what it had
    already decided, and what the enforcement pipeline saw. This is that, in
    one payload.

    `references` are deep links rather than image frames. Aegis governs money
    movement, not a camera, so the visual artifacts a supervisor needs are the
    decision trace, the audit record and the customer's own journey screen."""

    pipeline_id: str = ""              # the journey this belongs to
    stage_key: str = ""
    stage_label: str = ""
    attempt: int = 1
    # Active sub-agent state.
    agent_id: str = ""
    agent_role: str = ""
    action: str = ""
    amount: float = 0.0
    currency: str = "USD"
    amount_usd: float = 0.0
    counterparty: Optional[str] = None
    mcc: Optional[str] = None
    # Last telemetry and inputs.
    confidence: Optional[float] = None
    hazard_note: str = ""
    risk_score: int = 0
    risk_factors: list[dict] = Field(default_factory=list)
    checks: list[CheckResult] = Field(default_factory=list)
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    # Recent reasoning traces, newest last, and everything the pipeline already did.
    reasoning_trace: list[dict] = Field(default_factory=list)
    stage_history: list[dict] = Field(default_factory=list)
    decision_seq: Optional[int] = None
    audit_hash: str = ""
    references: list[dict] = Field(default_factory=list)


class InterventionTicket(BaseModel):
    """The operator handoff payload, and the record of how it was answered."""

    ticket_id: str
    timestamp: float                       # opened_at
    pipeline_id: str = ""
    trigger: InterventionTrigger
    trigger_reason: str = ""
    all_triggers: list[InterventionTrigger] = Field(default_factory=list)
    severity: str = "high"                 # high | critical
    agent_id: str = ""
    hold_seq: Optional[int] = None         # the held action, when there is one
    snapshot: ContextSnapshot = Field(default_factory=ContextSnapshot)
    recommendations: list[RecommendedAction] = Field(default_factory=list)
    input_schema: dict[str, Any] = Field(default_factory=dict)
    expires_at: Optional[float] = None

    status: TicketStatus = TicketStatus.OPEN
    # -- resolution and telemetry -----------------------------------------
    resolved_at: Optional[float] = None
    operator_id: str = ""
    verdict: Optional[InterventionVerdict] = None
    notes: str = ""
    hint: str = ""
    applied_deltas: dict[str, Any] = Field(default_factory=dict)
    held_seconds: float = 0.0              # how long a human took
    effect_outcome: Optional[Outcome] = None   # what the gateway did on release
    effect_reason: str = ""
    effect_seq: Optional[int] = None
    pipeline_outcome: str = ""             # where the pipeline ended up, after

    def digest(self) -> dict:
        """The queue view: enough to triage without shipping the whole payload."""
        return {"ticket_id": self.ticket_id, "timestamp": self.timestamp,
                "pipeline_id": self.pipeline_id, "trigger": self.trigger.value,
                "trigger_reason": self.trigger_reason, "severity": self.severity,
                "agent_id": self.agent_id, "action": self.snapshot.action,
                "stage": self.snapshot.stage_key, "hold_seq": self.hold_seq,
                "amount_usd": self.snapshot.amount_usd,
                "confidence": self.snapshot.confidence,
                "status": self.status.value, "expires_at": self.expires_at,
                "verdict": self.verdict.value if self.verdict else None,
                "operator_id": self.operator_id,
                "held_seconds": round(self.held_seconds, 3)}


# --------------------------------------------------------------------------
# Incidents
# --------------------------------------------------------------------------
class IncidentStatus(str, Enum):
    OPEN = "open"
    ACKNOWLEDGED = "acknowledged"
    CLOSED = "closed"


class Incident(BaseModel):
    id: int = 0
    opened_at: float
    agent_id: str
    kind: str                    # deny_burst | auth_failures | cap_exhaustion
    detail: str
    severity: str = "high"
    status: IncidentStatus = IncidentStatus.OPEN
    auto_quarantined: bool = False
    closed_at: Optional[float] = None
    closed_by: Optional[str] = None


# --------------------------------------------------------------------------
# Money: accounts and a double-entry ledger. ALLOW now moves a balance.
# --------------------------------------------------------------------------
class Account(BaseModel):
    id: str
    name: str
    kind: str = "internal"       # internal | external
    currency: str = "USD"
    balance: float = 0.0


class LedgerEntry(BaseModel):
    id: int = 0
    at: float
    audit_seq: int
    debit_account: str
    credit_account: str
    amount_usd: float
    memo: str = ""
    reversed_by: Optional[int] = None


# --------------------------------------------------------------------------
# Identity
# --------------------------------------------------------------------------
class AgentIdentity(BaseModel):
    agent_id: str
    name: str = ""
    owner: str = ""
    token_hash: str = ""
    token_version: int = 1
    created_at: float = 0.0
    active: bool = True


class AgentKey(BaseModel):
    """One registered Ed25519 signing key. The public half and its fingerprint
    are the registry; the private half is returned once at issuance and never
    stored, same rule as bearer tokens. `delegated_by` marks a mandate key:
    requests signed with it are evaluated against the delegator's policy, so
    the delegate can never exceed the delegator's scope."""
    key_id: str
    agent_id: str
    public_key: str                    # base64 raw Ed25519 public bytes
    fingerprint: str                   # sha256 of the raw public bytes, hex
    created_at: float = 0.0
    active: bool = True
    revoked_at: Optional[float] = None
    revoked_by: str = ""
    revoked_reason: str = ""           # 'agent-revoked' keys reactivate on restore
    delegated_by: str = ""             # empty = the agent acts on its own authority


class Operator(BaseModel):
    username: str
    display_name: str = ""
    role: Role
    password_hash: str = ""
    created_at: float = 0.0


class LoginRequest(BaseModel):
    username: str
    password: str


class OfflineGrant(BaseModel):
    """A short-lived, signed spending envelope an agent may use only while the
    PEP is unreachable. Bounded in amount, count, action set and time, and
    reconciled into the audit chain when the PEP returns."""

    grant_id: str
    agent_id: str
    max_total_usd: float
    max_count: int
    actions: list[str]
    issued_at: float
    expires_at: float
    signature: str = ""


# --------------------------------------------------------------------------
# Runtime config the operator can tune live
# --------------------------------------------------------------------------
class GovernanceConfig(BaseModel):
    fleet_daily_cap: float = Field(default=3_000_000.0, ge=0)
    risk_threshold: int = Field(default=75, ge=0, le=100)   # >= threshold -> HOLD
    hitl_enabled: bool = True
    # Hold lifecycle. Escalate to a second approver at half TTL, auto-deny at TTL.
    hold_ttl_seconds: int = Field(default=900, gt=0)
    # Counterparty is "known" only after this many allowed payments, totalling at
    # least this much, with the first one at least this old. A $1 warm-up payment
    # can no longer launder a $248,000 transfer past the risk threshold.
    novelty_min_payments: int = Field(default=3, ge=1)
    novelty_min_total_usd: float = Field(default=5_000.0, ge=0)
    novelty_min_age_seconds: int = Field(default=86_400, ge=0)
    # Operator intervention. The handoff layer is on by default, but the two
    # triggers that could stop a pipeline that used to run are deliberately
    # inert until something opts in:
    #   * low confidence fires only when an agent actually reports a confidence,
    #     which a deterministic worker never does;
    #   * sign-off fires only for actions an operator has explicitly listed.
    # Shipping either one "on for everything" would hold every statement
    # payment in the fleet on the first deploy, which is a policy change
    # disguised as a feature.
    intervention_enabled: bool = True
    confidence_floor: float = Field(default=0.75, ge=0.0, le=1.0)
    signoff_actions: list[str] = Field(default_factory=list)
    # How many times one pipeline stage may be retried before the loop itself
    # becomes the reason to fetch a human.
    max_stage_attempts: int = Field(default=3, gt=0)
    # Incident engine: N denials inside the window auto-quarantines the agent.
    deny_burst_threshold: int = Field(default=10, gt=0)
    deny_burst_window_seconds: int = Field(default=60, gt=0)
    auto_quarantine_enabled: bool = True
    # Demo-only endpoints (tamper simulation, scenario runners) exist only when on.
    demo_mode: bool = True
