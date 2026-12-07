"""Downstream readiness, the fourth question Aegis asks.

Every other control here answers a question about the actor: may you do this,
can you afford it, how risky does it look. Readiness answers a question about
the world: **are the systems this action depends on actually live yet.**

The failure it prevents is specific and expensive. A card that activates before
the authorization host holds its credit line produces a declined first swipe.
Nothing in a permission model or a spend cap catches that, because the agent had
every right to activate the card and the action moved no money. It is still the
worst possible first experience of a card, and it is an enforcement failure.

So `card.activate` carries `requires_ready` in its policy, and the gateway denies
it until every named system reports ready for that applicant. This is the one
gate in Aegis where a DENY protects the customer rather than the bank.

**How a system becomes ready.** Only by an ALLOWed `downstream.provision` action
naming it, committed through the full pipeline. An agent cannot mark a system
ready by asserting it; it has to get permission first, and the readiness flip is
a consequence of an audited decision. See `Gateway._commit_allow`.

**Durability.** Readiness now lives in the `downstream_readiness` table, keyed by
subject. A server restart mid-activation no longer reverts a half-provisioned
card to "nothing ready", which was one of the two ephemeral states that could
make the customer screen contradict the record. In-memory mode (no store) is
kept for the gateway's own default and the test fixtures.

**Known gap, named rather than hidden.** The subject a request belongs to comes
from `metadata.journey_id`, which the agent asserts. An agent could point at a
different applicant's fully-provisioned journey to slip an activation through.
The production answer is a signed stage token minted by the orchestrator rather
than a free-text field; the demo keeps the field and records it in the audit
chain, so the mismatch is at least detectable after the fact.
"""
from __future__ import annotations

import threading
from typing import Optional

# The systems that must be live before a card can transact. The value is what
# the customer experiences if the card goes live without it, which is the only
# justification a control like this needs.
DOWNSTREAM_SYSTEMS: dict[str, str] = {
    "card_production": "Card production and mailing (no physical card)",
    "network_provisioning": "Authorization network knows the PAN (every swipe declines)",
    "credit_line_loaded": "Credit line posted to the authorization host (declines on funds)",
    "wallet_token": "Digital wallet token provisioned (Apple/Google Pay fails)",
    "rewards_enrollment": "Membership Rewards profile (points silently not earned)",
    "statement_cycle": "Billing cycle assigned (no statement, no autopay)",
    "fraud_profile": "Baseline fraud profile (false declines on normal spend)",
}

# What `card.activate` requires. Named separately from the registry so a policy
# can require a subset without the list drifting out of the catalogue.
ACTIVATION_REQUIRES: list[str] = list(DOWNSTREAM_SYSTEMS)


def unknown_systems(names: list[str]) -> list[str]:
    """Names that are not in the catalogue. A policy referencing one of these
    would be a control that can never pass, so it is rejected on write rather
    than discovered when a card fails to activate."""
    return [n for n in names if n not in DOWNSTREAM_SYSTEMS]


class DownstreamRegistry:
    """Per-subject readiness state. The subject is a journey id, so two
    applicants provision independently and one applicant's finished setup cannot
    activate another's card.

    With a store, every write is persisted and every read reflects the table, so
    the state survives a restart. Without one (the gateway default and the test
    fixtures) it is a plain in-memory registry with identical semantics."""

    def __init__(self, store=None) -> None:
        self.store = store
        self._ready: dict[str, dict[str, float]] = {}
        self._failed: dict[str, dict[str, str]] = {}
        self._lock = threading.RLock()

    # -- writes ------------------------------------------------------------
    def mark_ready(self, subject: str, system: str, now: float) -> None:
        if system not in DOWNSTREAM_SYSTEMS:
            return
        with self._lock:
            self._ready.setdefault(subject, {})[system] = now
            self._failed.get(subject, {}).pop(system, None)
        if self.store is not None:
            self.store.mark_downstream(subject, system, ready_at=now, failed_reason=None)

    def mark_failed(self, subject: str, system: str, reason: str) -> None:
        """A downstream that reported back unhealthy. Kept distinct from 'not yet
        provisioned' so the console can tell a slow system from a broken one."""
        if system not in DOWNSTREAM_SYSTEMS:
            return
        with self._lock:
            self._failed.setdefault(subject, {})[system] = reason
            self._ready.get(subject, {}).pop(system, None)
        if self.store is not None:
            self.store.mark_downstream(subject, system, ready_at=None, failed_reason=reason)

    # -- reads -------------------------------------------------------------
    def _state(self, subject: str) -> tuple[dict[str, float], dict[str, str]]:
        """Ready and failed maps for a subject. Read through the store when there
        is one, so a restart keeps a half-provisioned card exactly where it was."""
        if self.store is not None:
            rows = self.store.downstream_for(subject)
            ready = {s: v["ready_at"] for s, v in rows.items() if v["ready_at"] is not None}
            failed = {s: v["failed_reason"] for s, v in rows.items()
                      if v["failed_reason"] is not None}
            return ready, failed
        with self._lock:
            return dict(self._ready.get(subject, {})), dict(self._failed.get(subject, {}))

    def missing(self, subject: str, required: list[str]) -> list[str]:
        ready, _ = self._state(subject)
        return [s for s in required if s not in ready]

    def check(self, subject: str, required: list[str]) -> tuple[bool, str, list[str]]:
        """(passed, human detail, missing systems). Fail-closed: an unknown
        subject has nothing ready, so the first activation attempt always denies
        until provisioning has actually run."""
        ready, failed = self._state(subject)
        missing = [s for s in required if s not in ready]
        if not missing:
            return True, f"all {len(required)} downstream systems ready", []
        detail_bits = []
        for s in missing:
            detail_bits.append(f"{s} ({failed[s]})" if s in failed else s)
        return (False,
                f"{len(missing)} of {len(required)} not ready: " + ", ".join(detail_bits),
                missing)

    def status(self, subject: str) -> list[dict]:
        """Everything the customer screen and the console need to render the
        provisioning tracker."""
        ready, failed = self._state(subject)
        return [{"system": key, "label": label,
                 "ready": key in ready, "at": ready.get(key),
                 "failed_reason": failed.get(key)}
                for key, label in DOWNSTREAM_SYSTEMS.items()]

    # -- lifecycle ---------------------------------------------------------
    def reset(self, subject: Optional[str] = None) -> None:
        with self._lock:
            if subject is None:
                self._ready.clear()
                self._failed.clear()
            else:
                self._ready.pop(subject, None)
                self._failed.pop(subject, None)
        if self.store is not None:
            self.store.clear_downstream(subject)
