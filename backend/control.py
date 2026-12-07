"""Revocation and emergency stop — the kill switch.

Two independent controls, both checked FIRST in the enforcement pipeline
(fail-closed):
  - global emergency stop: halts the entire fleet instantly
  - per-agent revocation: disables one agent

State is held in memory for a read on every request (a flip takes effect on the
very next action) and written through to SQLite on every change. That
write-through is the point: previously the halt flag and the revocation set were
process-local, so a crash loop silently resumed an emergency-stopped fleet and
cleared every revocation. The kill switch was defeated by restarting the
process. Now the state survives the process.
"""
from __future__ import annotations

import threading
import time
from typing import Optional


class ControlPlane:
    def __init__(self, store=None) -> None:
        self._lock = threading.Lock()
        self.store = store
        self._halted: bool = False
        self._halted_at: Optional[float] = None
        self._halt_reason: str = ""
        self._halted_by: str = ""
        self._revoked: dict[str, dict] = {}
        # Rogue is a lighter mark than revocation: the agent keeps its keys and
        # its authority, but the journey engine substitutes an off-policy action
        # for whatever that agent was about to do, so the demo shows a fleet
        # catching a compromised agent mid-flight rather than a key being pulled
        # in advance. Memory-only and cleared on every reload, the same as a
        # scenario run — it is a rehearsal toggle, not a durable governance
        # record like a revocation.
        self._rogue: dict[str, dict] = {}
        if store is not None:
            self.reload()

    def reload(self) -> None:
        """Rehydrate from the durable store. Called at startup, which is exactly
        the moment the old in-memory version forgot everything."""
        state = self.store.load_control_state()
        self._halted = state["halted"]
        self._halted_at = state["halted_at"]
        self._halt_reason = state["halt_reason"]
        self._halted_by = state.get("halted_by", "")
        self._revoked = state["revoked"]
        self._rogue = {}

    # -- emergency stop ----------------------------------------------------
    def emergency_stop(self, reason: str = "operator emergency stop",
                       by: str = "operator") -> float:
        with self._lock:
            self._halted = True
            self._halted_at = time.time()
            self._halt_reason = reason
            self._halted_by = by
        if self.store is not None:
            self.store.save_control_state(halted=True, halted_at=self._halted_at,
                                          halt_reason=reason, halted_by=by)
        return self._halted_at

    def resume(self, by: str = "operator") -> None:
        with self._lock:
            self._halted = False
            self._halted_at = None
            self._halt_reason = ""
            self._halted_by = by
        if self.store is not None:
            self.store.save_control_state(halted=False, halted_at=None,
                                          halt_reason="", halted_by=by)

    def is_halted(self) -> bool:
        return self._halted

    def halt_reason(self) -> str:
        return self._halt_reason

    # -- per-agent revocation ---------------------------------------------
    def revoke(self, agent_id: str, by: str = "operator", reason: str = "") -> list:
        """Revoke an agent, and with it every signing key it holds. Revocation
        is cryptographic, not just a flag: the registry marks the keys
        inactive, the stored reason names each rejected key, and the next
        signature from any of them is refused. Returns the deactivated keys so
        the caller's audit record can name them too."""
        at = time.time()
        keys = []
        if self.store is not None:
            try:
                keys = self.store.set_agent_keys_active(
                    agent_id, False, by=by, reason="agent-revoked", at=at)
            except Exception:
                keys = []          # a keyless agent still revokes instantly
        if keys:
            named = ", ".join(f"{k.key_id} ({k.fingerprint[:12]}…)" for k in keys)
            reason = (reason + "; " if reason else "") + f"signing key {named} rejected"
        with self._lock:
            self._revoked[agent_id] = {"at": at, "by": by, "reason": reason}
        if self.store is not None:
            self.store.add_revocation(agent_id, at, by, reason)
        return keys

    def restore(self, agent_id: str, by: str = "operator") -> None:
        with self._lock:
            self._revoked.pop(agent_id, None)
        if self.store is not None:
            self.store.remove_revocation(agent_id)
            try:
                # Only keys the revocation itself deactivated come back; a key
                # retired on its own stays retired.
                self.store.set_agent_keys_active(agent_id, True, by=by)
            except Exception:
                pass

    def is_revoked(self, agent_id: str) -> bool:
        return agent_id in self._revoked

    def revocation_reason(self, agent_id: str) -> str:
        return self._revoked.get(agent_id, {}).get("reason", "")

    # -- rogue agent (demo) -------------------------------------------------
    def make_rogue(self, agent_id: str, by: str = "operator", reason: str = "") -> None:
        with self._lock:
            self._rogue[agent_id] = {"at": time.time(), "by": by, "reason": reason}

    def clear_rogue(self, agent_id: str) -> None:
        with self._lock:
            self._rogue.pop(agent_id, None)

    def is_rogue(self, agent_id: str) -> bool:
        return agent_id in self._rogue

    def rogue_reason(self, agent_id: str) -> str:
        return self._rogue.get(agent_id, {}).get("reason", "")

    # -- status for dashboard ---------------------------------------------
    def status(self) -> dict:
        return {
            "halted": self._halted,
            "halted_at": self._halted_at,
            "halt_reason": self._halt_reason,
            "halted_by": self._halted_by,
            "revoked": sorted(self._revoked),
            "revoked_detail": {k: dict(v) for k, v in self._revoked.items()},
            "rogue": sorted(self._rogue),
            "rogue_detail": {k: dict(v) for k, v in self._rogue.items()},
        }
