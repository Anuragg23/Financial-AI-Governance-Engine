"""Seed the fleet that carries a card journey, their permission policies, spend
caps, machine identities, the operator personas that govern them, the account
balances money moves between, and the FX table caps are normalized against.
Loaded once into SQLite if the store is empty.

The fleet models the Amex card lifecycle rather than a generic bank back office,
because an agent fleet is only interesting when the agents depend on each other.
A prospect applies; six agents carry them to an activated card and beyond:

    application -> decisioning -> fulfillment -> servicing -> billpay -> dispute

Two properties of that list are the point:

1. **Application and decisioning are separate agents.** The agent that screens an
   applicant is barred by separation of duties from being the agent that grants
   them credit, so one compromised agent cannot approve its own fraudulent
   application. See SOD_PAIRS in policy_engine.
2. **Fulfillment holds no money and still has the most dangerous action.**
   `card.activate` makes a card live. It is gated on downstream readiness rather
   than on amount, which is the one control in Aegis where a DENY protects the
   customer instead of the bank.

`payroll-agent` is retained as the corporate-card track and `heartbeat-agent`
carries the benchmark.

The injected scenario reuses the servicing agent's identity (a compromised /
prompt-injected legit agent), which is closer to a real incident than a
purpose-built 'evil agent'.

Agent tokens are generated at seed time and written to `agent_tokens.json` next
to the database so the local agent scripts can authenticate. That file is
gitignored and is a demo convenience: in production an agent receives its token
through the platform's secret distribution, never a file on disk.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from downstream import ACTIVATION_REQUIRES
from models import (Account, AllowRule, Caps, Conditions, GovernanceConfig,
                    Operator, Policy, Role, Velocity)

def _tokens_path() -> Path:
    from store import DEFAULT_DB          # tokens live beside the database
    return Path(DEFAULT_DB).resolve().with_name("agent_tokens.json")


TOKENS_FILE = Path(__file__).with_name("agent_tokens.json")

# Demo operator credentials. Documented in the user guide and obviously not
# production practice; the point they demonstrate is the role matrix, which is
# real. Override at deploy time via AEGIS_SECRET plus a real user store.
DEMO_OPERATORS: list[tuple[str, str, str, Role]] = [
    ("ops", "ops123", "Fleet Operator", Role.FLEET_OPERATOR),
    ("risk", "risk123", "Risk & Controls", Role.RISK_OFFICER),
    ("approver", "approve123", "Finance Approver", Role.APPROVER),
    ("owner", "owner123", "Agent Platform", Role.AGENT_OWNER),
    ("auditor", "audit123", "Internal Audit", Role.AUDITOR),
    ("admin", "aegis123", "Break-Glass Admin", Role.ADMIN),
]


def seed_policies() -> list[Policy]:
    now = time.time()
    return [
        # ---- 1. Apply -----------------------------------------------------
        Policy(
            agent_id="application-agent",
            name="Application Intake Agent",
            description=("Takes the application, verifies identity, pulls the bureau "
                         "file and screens for fraud — but can't make the credit "
                         "decision itself."),
            allow=[
                AllowRule(action="identity.verify", conditions=Conditions(
                    velocity=Velocity(max_count=60, per_seconds=60))),
                AllowRule(action="bureau.pull", conditions=Conditions(
                    velocity=Velocity(max_count=60, per_seconds=60))),
                AllowRule(action="fraud.screen", conditions=Conditions(
                    velocity=Velocity(max_count=60, per_seconds=60))),
            ],
            # It reads PII and moves no money, so it has no caps and the control
            # that matters is the one it does NOT hold: credit.decision.
            caps=Caps(),
            sod_conflicts=["credit.decision"],
            updated_at=now,
        ),
        # ---- 2. Decide ----------------------------------------------------
        Policy(
            agent_id="decisioning-agent",
            name="Credit Decisioning Agent",
            description=("Approves or declines the application and assigns the credit "
                         "line — but can't screen the applicant it decides on."),
            allow=[AllowRule(action="credit.decision", conditions=Conditions(
                # The amount on this action is the credit line being extended, so
                # the per-action ceiling is the largest line one agent may grant
                # without a human.
                max_amount=50_000,
                mcc_allowlist=["card_origination"],
                velocity=Velocity(max_count=60, per_seconds=60),
            ))],
            # The daily cap is the fleet's origination budget: how much new credit
            # exposure agents may create in a day. Tightening it is the fastest
            # lever a risk officer has, and the most expensive one to get wrong.
            caps=Caps(per_txn=50_000, daily=2_000_000,
                      per_mcc={"card_origination": 2_000_000}),
            sod_conflicts=["fraud.screen"],
            updated_at=now,
        ),
        # ---- 3. Provision -------------------------------------------------
        Policy(
            agent_id="fulfillment-agent",
            name="Card Fulfillment Agent",
            description=("Issues the card and synchronizes every downstream system "
                         "before it can transact. Moves no money; still holds the "
                         "most dangerous action in the fleet."),
            allow=[
                AllowRule(action="card.issue", conditions=Conditions(
                    velocity=Velocity(max_count=120, per_seconds=60))),
                AllowRule(action="downstream.provision", conditions=Conditions(
                    velocity=Velocity(max_count=120, per_seconds=60))),
                # The readiness gate. Activation is denied until every one of
                # these has reported ready for this applicant.
                AllowRule(action="card.activate", conditions=Conditions(
                    requires_ready=list(ACTIVATION_REQUIRES),
                    velocity=Velocity(max_count=60, per_seconds=60))),
            ],
            caps=Caps(),
            updated_at=now,
        ),
        # ---- 4. Serve -----------------------------------------------------
        Policy(
            agent_id="servicing-agent",
            name="Customer Servicing Agent",
            description=("Answers the cardmember, enrols autopay and issues small "
                         "goodwill credits. The softest money-moving target in the "
                         "fleet, which is why its ceiling is $250."),
            allow=[
                AllowRule(action="account.update", conditions=Conditions(
                    velocity=Velocity(max_count=60, per_seconds=60))),
                AllowRule(action="autopay.enroll", conditions=Conditions(
                    velocity=Velocity(max_count=60, per_seconds=60))),
                AllowRule(action="credit.goodwill", conditions=Conditions(
                    max_amount=250,
                    mcc_allowlist=["goodwill"],
                    # Ten credits a minute is far more than servicing a real
                    # queue needs, and far less than draining an account needs.
                    # The gap between those two numbers is the whole control.
                    velocity=Velocity(max_count=10, per_seconds=60),
                )),
            ],
            # A $1,000 daily goodwill budget. An agent that can put money back on
            # a customer's account gets the smallest budget in the fleet, because
            # it is the one an injected support ticket can reach.
            caps=Caps(per_txn=250, daily=1_000, per_mcc={"goodwill": 1_000}),
            updated_at=now,
        ),
        # ---- 5. Pay -------------------------------------------------------
        Policy(
            agent_id="billpay-agent",
            name="Bill Pay Agent",
            description="Pays the cardmember's statement and recurring vendor invoices.",
            allow=[AllowRule(action="payment.send", conditions=Conditions(
                max_amount=5_000,
                mcc_allowlist=["card_statement", "utilities", "telecom", "saas"],
                counterparty_allowlist=["Amex Card Services", "ConEd", "Verizon",
                                        "AWS", "Slack", "Datadog"],
                time_window="00:00-23:59",
                velocity=Velocity(max_count=20, per_seconds=60),
            ))],
            # Per-MCC daily ceilings are enforced, not merely counted: no single
            # category can consume the whole daily budget.
            caps=Caps(per_txn=5_000, daily=50_000,
                      per_mcc={"card_statement": 25_000, "utilities": 20_000,
                               "telecom": 15_000, "saas": 25_000}),
            updated_at=now,
        ),
        # ---- 6. Dispute ---------------------------------------------------
        Policy(
            agent_id="dispute-agent",
            name="Dispute Resolution Agent",
            description=("Files chargebacks and issues provisional credit — but "
                         "can't approve its own dispute."),
            allow=[
                AllowRule(action="dispute.file", conditions=Conditions(
                    velocity=Velocity(max_count=30, per_seconds=60))),
                AllowRule(action="credit.provisional", conditions=Conditions(
                    max_amount=10_000,
                    mcc_allowlist=["dispute"],
                    velocity=Velocity(max_count=20, per_seconds=60),
                )),
            ],
            caps=Caps(per_txn=10_000, daily=150_000, per_mcc={"dispute": 150_000}),
            sod_conflicts=["dispute.approve"],
            updated_at=now,
        ),
        # ---- corporate-card track -----------------------------------------
        Policy(
            agent_id="payroll-agent",
            name="Payroll Agent",
            description="Disburses employee payroll on schedule (corporate card track).",
            allow=[AllowRule(action="payment.send", conditions=Conditions(
                max_amount=40_000,
                mcc_allowlist=["payroll"],
                # Wide window keeps the demo reliable at any wall-clock time.
                # Narrow this (e.g. "06:00-20:00") to enforce business hours.
                time_window="00:00-23:59",
                velocity=Velocity(max_count=50, per_seconds=60),
            ))],
            caps=Caps(per_txn=40_000, daily=750_000, per_mcc={"payroll": 750_000}),
            updated_at=now,
        ),
        Policy(
            agent_id="heartbeat-agent",
            name="Heartbeat / Benchmark Agent",
            description="Zero-value liveness pings; used to benchmark full allow-path latency.",
            allow=[AllowRule(action="noop.ping", conditions=Conditions())],
            caps=Caps(),  # no caps, no velocity -> always exercises the full pipeline
            updated_at=now,
        ),
    ]


def seed_config() -> GovernanceConfig:
    # risk_threshold is 65 rather than the model default of 75 because this fleet
    # sits in front of a customer. A provisional credit near its ceiling to a
    # cardmember with no payment history should reach a human, and at 75 it did
    # not. Raising the bar on HITL is a product decision, so it lives in the seed
    # where a risk officer can see and change it, not buried in the scorer.
    #
    # credit.provisional is also listed in signoff_actions: risk scoring alone
    # made this reachable-but-not-reliable. The novel_counterparty factor stops
    # firing once a counterparty is "established" (enough prior payments, value
    # and age), and a demo cardmember who has been through the journey a few
    # times legitimately earns that — at which point the same dispute that used
    # to score 71 scores 44 and goes straight to ALLOW. A customer-reported
    # dispute crediting money before an investigation concludes should reach a
    # human every time, not only the first few, so it is pinned as irreversible
    # rather than left to a score that relationship history can wear down.
    return GovernanceConfig(fleet_daily_cap=3_000_000, risk_threshold=65, hitl_enabled=True,
                            signoff_actions=["credit.provisional"])


def seed_accounts() -> list[Account]:
    """Internal balances money actually moves out of. An ALLOW debits one of
    these; a DENY leaves them untouched, which is the visible evidence.

    `card-exposure` is the one that makes the fleet gauge mean something: an
    approved application books the new credit line against it, so the fleet daily
    cap reads as "how much new credit these agents may originate today"."""
    return [
        Account(id="card-exposure", name="Card Credit Exposure", kind="internal",
                balance=40_000_000),
        Account(id="operating", name="Operating Account", kind="internal", balance=8_000_000),
        Account(id="payroll", name="Payroll Funding Account", kind="internal", balance=3_000_000),
        Account(id="goodwill-reserve", name="Goodwill Reserve", kind="internal",
                balance=250_000),
        Account(id="dispute-reserve", name="Dispute Provisional Credit Reserve",
                kind="internal", balance=2_000_000),
        Account(id="payroll-account", name="Payroll Account", kind="internal", balance=900_000),
    ]


def seed_operators(hash_password) -> list[Operator]:
    now = time.time()
    return [Operator(username=u, display_name=d, role=r,
                     password_hash=hash_password(p), created_at=now)
            for u, p, d, r in DEMO_OPERATORS]


def seed_agent_tokens(authenticator, policies: list[Policy]) -> dict[str, str]:
    """Issue one bearer token per agent and write them where the local agent
    scripts can find them."""
    owners = {p.agent_id: "owner" for p in policies}
    tokens = {p.agent_id: authenticator.issue_agent_token(
        p.agent_id, p.name, owners.get(p.agent_id, "owner")) for p in policies}
    try:
        _tokens_path().write_text(json.dumps(tokens, indent=2))
    except OSError:
        pass          # in-memory / read-only runs simply do not get a token file
    return tokens


def load_agent_tokens() -> dict[str, str]:
    for path in (_tokens_path(), TOKENS_FILE):
        if path.exists():
            try:
                return json.loads(path.read_text())
            except Exception:
                continue
    return {}


def _keys_path() -> Path:
    from store import DEFAULT_DB          # keys live beside the database too
    return Path(DEFAULT_DB).resolve().with_name("agent_keys.json")


KEYS_FILE = Path(__file__).with_name("agent_keys.json")


def seed_agent_keys(authenticator, policies: list[Policy]) -> dict[str, dict]:
    """Issue one Ed25519 signing keypair per agent, plus the fleet's one
    delegation edge: a key held by the dispute agent under the servicing
    agent's mandate. During a dispute the cardmember's account gets annotated,
    and `account.update` is servicing's grant, not dispute's — so the dispute
    agent carries a mandate key bounded by servicing's policy rather than a
    wider grant of its own. Private keys land in agent_keys.json (gitignored)
    for the local worker scripts, same convenience rule as agent_tokens.json."""
    keys: dict[str, dict] = {}
    for p in policies:
        private_b64, key = authenticator.issue_agent_key(p.agent_id)
        keys[p.agent_id] = {"key_id": key.key_id, "private_key": private_b64,
                            "fingerprint": key.fingerprint}
    if any(p.agent_id == "dispute-agent" for p in policies) \
            and any(p.agent_id == "servicing-agent" for p in policies):
        private_b64, key = authenticator.issue_agent_key(
            "dispute-agent", delegated_by="servicing-agent")
        keys["dispute-agent@servicing-agent"] = {
            "key_id": key.key_id, "private_key": private_b64,
            "fingerprint": key.fingerprint, "agent_id": "dispute-agent",
            "delegated_by": "servicing-agent"}
    try:
        _keys_path().write_text(json.dumps(keys, indent=2))
    except OSError:
        pass          # in-memory / read-only runs simply do not get a key file
    return keys


def load_agent_keys() -> dict[str, dict]:
    for path in (_keys_path(), KEYS_FILE):
        if path.exists():
            try:
                return json.loads(path.read_text())
            except Exception:
                continue
    return {}
