"""Incident engine — the fleet defending itself.

A rogue agent produces a burst of denials. Before this module, that burst
produced thirty rows in a feed and nothing else: a human had to notice and act.
A control plane that can see an attack and cannot respond to it is a dashboard.

When an agent's denials cross a threshold inside a rolling window, Aegis opens
an incident and, if auto-quarantine is enabled, revokes the agent immediately.
Both the incident and the quarantine are written to the audit chain under the
system actor, so the record shows what fired, when, and why.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from typing import Callable, Optional

from models import (ActorType, EventType, GovernanceConfig, Incident,
                    IncidentStatus, Outcome)


class IncidentEngine:
    def __init__(self, store, control, audit, config: GovernanceConfig,
                 on_incident: Optional[Callable[[Incident], None]] = None):
        self.store = store
        self.control = control
        self.audit = audit
        self.config = config
        self.on_incident = on_incident
        self._lock = threading.Lock()
        self._denies: dict[str, deque[float]] = defaultdict(deque)
        self._auth_failures: deque[float] = deque()

    # -- signals -----------------------------------------------------------
    def record_decision(self, agent_id: str, outcome: Outcome, now: float
                        ) -> Optional[Incident]:
        if (outcome.value if hasattr(outcome, "value") else outcome) != "DENY":
            return None
        cfg = self.config
        with self._lock:
            win = self._denies[agent_id]
            win.append(now)
            cutoff = now - cfg.deny_burst_window_seconds
            while win and win[0] < cutoff:
                win.popleft()
            count = len(win)
            if count < cfg.deny_burst_threshold:
                return None
            if self.store.open_incident_for(agent_id, "deny_burst") is not None:
                return None   # already tracking this one; do not spam the chain
            win.clear()
        return self._open(agent_id, "deny_burst",
                          f"{count} denials in {cfg.deny_burst_window_seconds}s", now)

    def record_auth_failure(self, now: float) -> Optional[Incident]:
        with self._lock:
            self._auth_failures.append(now)
            cutoff = now - 60
            while self._auth_failures and self._auth_failures[0] < cutoff:
                self._auth_failures.popleft()
            count = len(self._auth_failures)
            if count < 10:
                return None
            if self.store.open_incident_for("*", "auth_failures") is not None:
                return None
            self._auth_failures.clear()
        return self._open("*", "auth_failures", f"{count} failed authentications in 60s",
                          now, quarantine=False)

    # -- lifecycle ---------------------------------------------------------
    def _open(self, agent_id: str, kind: str, detail: str, now: float,
              quarantine: bool = True) -> Incident:
        quarantined = bool(quarantine and self.config.auto_quarantine_enabled
                           and agent_id != "*")
        inc = Incident(opened_at=now, agent_id=agent_id, kind=kind, detail=detail,
                       auto_quarantined=quarantined)
        inc = self.store.save_incident(inc)

        revoked_keys = []
        if quarantined and not self.control.is_revoked(agent_id):
            revoked_keys = self.control.revoke(agent_id, by="aegis-incident-engine",
                                               reason=f"auto-quarantine: {detail}")
        # The chain names the keys the quarantine killed, not just the agent id:
        # a finding attributed to a cryptographic identity is evidence.
        key_note = ("; signing key " + ", ".join(
            f"{k.key_id} ({k.fingerprint[:12]}…)" for k in revoked_keys) + " revoked"
            if revoked_keys else "")
        try:
            self.audit.append_event(
                actor_type=ActorType.SYSTEM, actor_id="incident-engine",
                event_type=EventType.INCIDENT, agent_id=agent_id,
                action="incident.open", outcome=Outcome.DENY,
                reason=(f"Incident #{inc.id} ({kind}): {detail}"
                        + (" — agent auto-quarantined" if quarantined else "")
                        + key_note))
        except Exception:
            pass   # an audit failure must not swallow the quarantine itself
        if self.on_incident:
            self.on_incident(inc)
        return inc

    def acknowledge(self, incident_id: int, by: str) -> Optional[Incident]:
        return self._set_status(incident_id, IncidentStatus.ACKNOWLEDGED, by)

    def close(self, incident_id: int, by: str) -> Optional[Incident]:
        return self._set_status(incident_id, IncidentStatus.CLOSED, by)

    def _set_status(self, incident_id: int, status: IncidentStatus, by: str
                    ) -> Optional[Incident]:
        for inc in self.store.incidents(limit=500):
            if inc.id == incident_id:
                inc.status = status
                if status == IncidentStatus.CLOSED:
                    inc.closed_at = time.time()
                    inc.closed_by = by
                self.store.save_incident(inc)
                self.audit.append_event(
                    actor_type=ActorType.OPERATOR, actor_id=by,
                    event_type=EventType.INCIDENT, agent_id=inc.agent_id,
                    action=f"incident.{status.value}",
                    reason=f"Incident #{inc.id} marked {status.value} by {by}")
                return inc
        return None

    def open_incidents(self) -> list[Incident]:
        return [i for i in self.store.incidents(limit=200)
                if i.status != IncidentStatus.CLOSED]

    def reset(self) -> None:
        """Drop the rolling denial windows. Without this, a demo reset cleared
        the incident table and the revocations but left the previous rehearsal's
        denials inside the 60-second window, so the next run quarantined the
        agent on its second attempt and every later attack reported 'revoked'
        instead of the control that would actually have stopped it. The
        defence-in-depth beat is the point of that scenario, and it silently
        stopped working on any second run inside a minute."""
        with self._lock:
            self._denies.clear()
            self._auth_failures.clear()
