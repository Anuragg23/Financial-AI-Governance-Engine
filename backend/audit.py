"""Tamper-evident audit log.

Append-only and hash-chained: each record embeds the hash of the previous
record, and its own hash covers its content plus that previous hash. Changing
any past record breaks every hash after it, so `verify_chain` pinpoints the
first tampered entry. This is the bank-grade auditability signal and maps to
NIST AI RMF (Measure / Manage — traceable, verifiable records).

The chain now covers the **control plane as well as the data plane**. Before
this change an auditor could see every invoice an agent paid and nothing about
who raised the fleet cap, who stopped the fleet, or who released a held
payment — which is the half a regulator actually cares about. Every record
carries `actor_type`, `actor_id` and `event_type`, so "who did this" is a query
rather than an inference.

Recent records are cached in memory for fast serving; the durable copy in
SQLite is the source of truth and is what `verify_chain` re-reads.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import deque
from typing import Optional

from models import ActorType, AuditRecord, EventType, Outcome
from store import Store

GENESIS_HASH = "0" * 64
MEMORY_WINDOW = 2000    # records kept hot for the dashboard feed

# Fields covered by the hash (order-independent: we sort keys).
_HASHED_FIELDS = (
    "seq", "timestamp", "actor_type", "actor_id", "event_type", "agent_id",
    "action", "amount", "currency", "amount_usd", "counterparty", "mcc",
    "outcome", "reason", "policy_id", "policy_version", "risk_score",
    "request_id", "prev_hash",
)


def _plain(value):
    return value.value if hasattr(value, "value") else value


def compute_hash(record: dict) -> str:
    payload = {k: _plain(record.get(k)) for k in _HASHED_FIELDS}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AuditWriteFailure(Exception):
    """The durable write failed. The pipeline must fail closed on this: an
    action Aegis cannot record is an action Aegis does not permit."""


class AuditLog:
    def __init__(self, store: Store):
        self._store = store
        self._lock = threading.Lock()
        all_records = store.load_audit()
        self._records: deque[AuditRecord] = deque(all_records[-MEMORY_WINDOW:],
                                                  maxlen=MEMORY_WINDOW)
        self._last_hash = all_records[-1].hash if all_records else GENESIS_HASH
        self._next_seq = all_records[-1].seq + 1 if all_records else 1
        self._write_failures = 0
        # The one record `tamper_record` most recently altered, and its original
        # values, so a stray page refresh can put it back rather than leaving a
        # corrupted-looking row in the log for whoever opens the console next.
        self._last_tamper: Optional[dict] = None

    @property
    def last_hash(self) -> str:
        return self._last_hash

    @property
    def next_seq(self) -> int:
        return self._next_seq

    @property
    def write_failures(self) -> int:
        return self._write_failures

    # -- append ------------------------------------------------------------
    def append(self, *, agent_id: str, action: str, amount: float, currency: str,
               counterparty: Optional[str], mcc: Optional[str], outcome: Outcome,
               reason: str, policy_id: Optional[str], risk_score: int,
               timestamp: Optional[float] = None, amount_usd: float = 0.0,
               actor_type: ActorType = ActorType.AGENT, actor_id: str = "",
               event_type: EventType = EventType.DECISION, policy_version: int = 0,
               request_id: Optional[str] = None, model: str = "",
               input_tokens: int = 0, output_tokens: int = 0,
               token_cost_usd: float = 0.0) -> AuditRecord:
        with self._lock:
            base = {
                "seq": self._next_seq,
                "timestamp": timestamp or time.time(),
                "actor_type": _plain(actor_type),
                "actor_id": actor_id or agent_id,
                "event_type": _plain(event_type),
                "agent_id": agent_id,
                "action": action,
                "amount": amount,
                "currency": currency,
                "amount_usd": amount_usd,
                "counterparty": counterparty,
                "mcc": mcc,
                "outcome": _plain(outcome),
                "reason": reason,
                "policy_id": policy_id,
                "policy_version": policy_version,
                "risk_score": risk_score,
                "request_id": request_id,
                "prev_hash": self._last_hash,
            }
            # Covered by the hash only through _HASHED_FIELDS, which deliberately
            # excludes token telemetry: the chain proves the decision, not the
            # agent's model spend.
            base["hash"] = compute_hash(base)
            record = AuditRecord(**base, model=model, input_tokens=input_tokens,
                                 output_tokens=output_tokens,
                                 token_cost_usd=token_cost_usd)
            try:
                self._store.append_audit(record)
            except Exception as exc:                # durability is the control
                self._write_failures += 1
                raise AuditWriteFailure(str(exc)) from exc
            self._records.append(record)
            self._last_hash = record.hash
            self._next_seq += 1
            return record

    def append_event(self, *, actor_type: ActorType, actor_id: str,
                     event_type: EventType, agent_id: str, action: str, reason: str,
                     outcome: Outcome = Outcome.ALLOW, amount: float = 0.0,
                     currency: str = "USD", counterparty: Optional[str] = None,
                     policy_version: int = 0) -> AuditRecord:
        """Record a control-plane event: who stopped the fleet, who changed a cap,
        who released a payment. Same chain, same verification."""
        return self.append(
            agent_id=agent_id, action=action, amount=amount, currency=currency,
            amount_usd=amount, counterparty=counterparty, mcc=None, outcome=outcome,
            reason=reason, policy_id=agent_id or None, risk_score=0,
            actor_type=actor_type, actor_id=actor_id, event_type=event_type,
            policy_version=policy_version)

    # -- verification ------------------------------------------------------
    def verify_chain(self) -> dict:
        """Recompute the whole chain. Returns ok + the first broken seq, if any."""
        records = self._store.load_audit()  # re-read from disk to catch tampering
        prev = GENESIS_HASH
        for r in records:
            d = r.model_dump()
            if d["prev_hash"] != prev:
                return {"ok": False, "broken_seq": r.seq, "count": len(records),
                        "detail": f"prev_hash mismatch at seq {r.seq}"}
            expected = compute_hash(d)
            if expected != r.hash:
                return {"ok": False, "broken_seq": r.seq, "count": len(records),
                        "detail": f"content hash mismatch at seq {r.seq} (record was altered)"}
            prev = r.hash
        return {"ok": True, "broken_seq": None,
                "detail": f"all {len(records)} records verified", "count": len(records)}

    def checkpoint(self, note: str = "") -> dict:
        """Freeze the current chain head as a checkpoint. Publishing these
        externally is the documented production step that makes a wholesale
        chain rewrite detectable, not just a lazy edit."""
        seq = self._next_seq - 1
        self._store.save_checkpoint(seq, self._last_hash, note)
        return {"seq": seq, "root_hash": self._last_hash, "note": note}

    def checkpoints(self) -> list[dict]:
        return self._store.checkpoints()

    # -- reads -------------------------------------------------------------
    def records(self, limit: int = 200, outcome: Optional[str] = None,
                event_type: Optional[str] = None) -> list[AuditRecord]:
        recs = list(self._records)
        if outcome:
            recs = [r for r in recs if _plain(r.outcome) == outcome]
        if event_type:
            recs = [r for r in recs if _plain(r.event_type) == event_type]
        return recs[-limit:][::-1]  # newest first

    def record(self, seq: int) -> Optional[AuditRecord]:
        for r in reversed(self._records):
            if r.seq == seq:
                return r
        hits = self._store.query_audit(limit=1_000_000)
        return next((r for r in hits if r.seq == seq), None)

    def counts(self) -> dict:
        """Aggregated in SQL. Missing outcomes default to zero — this used to be
        `out[outcome] += 1` with no default, so one unexpected value raised a
        KeyError inside /admin/state and took every dashboard panel down at once."""
        try:
            return self._store.audit_counts()
        except Exception:
            return {"ALLOW": 0, "DENY": 0, "HOLD": 0, "total": 0, "degraded": True}

    def query(self, **kw) -> list[AuditRecord]:
        return self._store.query_audit(**kw)

    def recent_velocity_events(self, window_seconds: int = 300,
                               now: Optional[float] = None) -> list[tuple[str, float, bool]]:
        """(agent_id, timestamp, allowed) for the recent past, used to rebuild the
        velocity windows at startup so a restart is not a free rate-limit reset."""
        now = now or time.time()
        out = []
        for r in self._store.query_audit(since=now - window_seconds,
                                         event_type=EventType.DECISION.value):
            out.append((r.agent_id, r.timestamp, _plain(r.outcome) == "ALLOW"))
        return out

    # -- demo --------------------------------------------------------------
    def tamper_record(self, seq: int) -> Optional[int]:
        """Demo: silently corrupt one stored record, chosen by the operator,
        in the DB WITHOUT recomputing its hash, so verify_chain flags exactly
        that seq.

        The in-memory copy is updated too. Previously only SQLite was written
        while the dashboard rendered from memory, so the most dramatic beat in
        the demo visibly did nothing."""
        for r in self._records:
            if r.seq != seq:
                continue
            d = r.model_dump()
            original = {"amount": d.get("amount"), "amount_usd": d.get("amount_usd"),
                       "reason": d.get("reason")}
            if d.get("amount"):
                d["amount"] = round(d["amount"] + 999_999.0, 2)  # attacker inflates a payment
                d["amount_usd"] = round((d.get("amount_usd") or d["amount"]) + 999_999.0, 2)
            d["reason"] = (d.get("reason") or "") + " [ALTERED]"
            self._store.overwrite_audit_raw(r.seq, d)
            r.amount = d["amount"]
            r.amount_usd = d["amount_usd"]
            r.reason = d["reason"]
            self._last_tamper = {"seq": r.seq, **original}
            return r.seq
        return None

    def tamper_last_allow(self) -> Optional[int]:
        """Demo only: same as `tamper_record`, targeted at the most recent ALLOW
        record, for a caller with no specific seq in mind."""
        for r in reversed(self._records):
            if _plain(r.outcome) == "ALLOW":
                return self.tamper_record(r.seq)
        return None

    def untamper(self) -> Optional[int]:
        """Undo the most recent `tamper_record`, restoring its exact original
        values (and, since nothing here ever touched the stored hash, its
        original hash is valid again too — `verify_chain` reports it clean).

        Called once per page load, so a stray refresh mid-demo never leaves a
        record with an inflated amount and an '[ALTERED]' reason sitting in
        the log with no context for whoever opens the console next."""
        pending = self._last_tamper
        self._last_tamper = None
        if pending is None:
            return None
        seq = pending["seq"]
        for r in self._records:
            if r.seq != seq:
                continue
            d = r.model_dump()
            d["amount"] = pending["amount"]
            d["amount_usd"] = pending["amount_usd"]
            d["reason"] = pending["reason"]
            self._store.overwrite_audit_raw(r.seq, d)
            r.amount = d["amount"]
            r.amount_usd = d["amount_usd"]
            r.reason = d["reason"]
            return seq
        return None

    def reset(self) -> None:
        """Clear the in-memory chain after a demo reset truncated the table."""
        self._records.clear()
        self._last_hash = GENESIS_HASH
        self._next_seq = 1
        self._write_failures = 0
        self._last_tamper = None
