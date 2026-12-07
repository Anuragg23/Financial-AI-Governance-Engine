"""Dynamic spend caps and velocity limits, enforced in real time.

Atomic check-and-reserve counters, per scope:
  - per-transaction ceiling (from policy caps)
  - per-agent rolling daily total
  - per-agent per-MCC rolling daily ceiling
  - per-fleet rolling daily total
  - rolling velocity window

Three things changed here after the loophole audit:

1. **Every figure is USD.** Callers pass an FX-normalized amount, so 5,000 KWD
   can no longer slide past a $5,000 ceiling.
2. **Per-MCC ceilings are enforced, not merely counted.** `_mcc_daily` used to be
   incremented and displayed and compared to nothing, while the README sold
   per-MCC caps as a pillar.
3. **Attempts and allows are counted separately.** The velocity window used to be
   appended to only on reserve, so a denied request cost nothing and an attacker
   could run unlimited free reconnaissance while the rate control read zero.
   Velocity is now enforced against *attempts*.

Counters are held in memory for the hot path and written through to SQLite, so a
restart no longer resets every daily cap to zero while the audit log still shows
the spend. In production this is the swap point for Redis atomic counters.
"""
from __future__ import annotations

import time
from collections import defaultdict, deque

from models import Caps, CheckResult, Velocity


def _day_key(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now))


class SpendTracker:
    def __init__(self, fleet_daily_cap: float, store=None):
        self.fleet_daily_cap = fleet_daily_cap
        self.store = store
        self._day = _day_key(time.time())
        self._agent_daily: dict[str, float] = defaultdict(float)
        self._mcc_daily: dict[str, float] = defaultdict(float)
        self._agent_mcc_daily: dict[tuple[str, str], float] = defaultdict(float)
        self._fleet_daily: float = 0.0
        self._attempts: dict[str, deque[float]] = defaultdict(deque)
        self._allows: dict[str, deque[float]] = defaultdict(deque)
        if store is not None:
            self._load_day(self._day)

    # -- durability --------------------------------------------------------
    def _load_day(self, day: str) -> None:
        self._agent_daily.clear()
        self._mcc_daily.clear()
        self._agent_mcc_daily.clear()
        self._fleet_daily = 0.0
        for scope_type, scope_key, amount in self.store.load_spend(day):
            if scope_type == "agent":
                self._agent_daily[scope_key] = amount
            elif scope_type == "mcc":
                self._mcc_daily[scope_key] = amount
            elif scope_type == "agent_mcc":
                agent_id, _, mcc = scope_key.partition("|")
                self._agent_mcc_daily[(agent_id, mcc)] = amount
            elif scope_type == "fleet":
                self._fleet_daily = amount

    def rehydrate_velocity(self, events: list[tuple[str, float, bool]], now: float) -> None:
        """Rebuild the velocity windows from recorded history at startup, so a
        restart is not a free velocity reset. `events` is (agent_id, ts, allowed)."""
        for agent_id, ts, allowed in events:
            self._attempts[agent_id].append(ts)
            if allowed:
                self._allows[agent_id].append(ts)
        for agent_id in list(self._attempts):
            self._attempts[agent_id] = deque(sorted(self._attempts[agent_id]))
            self._allows[agent_id] = deque(sorted(self._allows[agent_id]))

    # -- day rollover ------------------------------------------------------
    def _roll(self, now: float) -> None:
        d = _day_key(now)
        if d != self._day:
            self._day = d
            if self.store is not None:
                self._load_day(d)
            else:
                self._agent_daily.clear()
                self._mcc_daily.clear()
                self._agent_mcc_daily.clear()
                self._fleet_daily = 0.0

    @staticmethod
    def _window_count(win: "deque[float]", per_seconds: int, now: float) -> int:
        cutoff = now - per_seconds
        while win and win[0] < cutoff:
            win.popleft()
        return len(win)

    def _attempt_count(self, agent_id: str, per_seconds: int, now: float) -> int:
        return self._window_count(self._attempts[agent_id], per_seconds, now)

    def _allow_count(self, agent_id: str, per_seconds: int, now: float) -> int:
        return self._window_count(self._allows[agent_id], per_seconds, now)

    # -- checks (read-only) ------------------------------------------------
    def check(self, agent_id: str, amount_usd: float, mcc: str | None,
              caps: Caps, velocity: Velocity | None, now: float
              ) -> tuple[bool, str, list[CheckResult]]:
        self._roll(now)
        checks: list[CheckResult] = []

        if caps.per_txn is not None:
            ok = amount_usd <= caps.per_txn
            checks.append(CheckResult(name="cap_per_txn", passed=ok,
                detail=f"{amount_usd:,.2f} USD <= per-txn {caps.per_txn:,.2f}" if ok
                else f"{amount_usd:,.2f} USD exceeds per-txn cap {caps.per_txn:,.2f}"))
            if not ok:
                return False, f"Per-transaction cap exceeded ({amount_usd:,.2f} > {caps.per_txn:,.2f})", checks

        if caps.daily is not None:
            projected = self._agent_daily[agent_id] + amount_usd
            ok = projected <= caps.daily
            checks.append(CheckResult(name="cap_agent_daily", passed=ok,
                detail=f"day total {projected:,.2f} <= {caps.daily:,.2f}" if ok
                else f"day total would reach {projected:,.2f}, cap {caps.daily:,.2f}"))
            if not ok:
                return False, f"Agent daily cap exceeded ({projected:,.2f} > {caps.daily:,.2f})", checks

        # Per-MCC daily ceiling. A cap of 0 for a category is a hard block on it.
        if mcc and caps.per_mcc:
            ceiling = caps.per_mcc.get(mcc)
            if ceiling is not None:
                projected = self._agent_mcc_daily[(agent_id, mcc)] + amount_usd
                ok = projected <= ceiling
                checks.append(CheckResult(name="cap_mcc_daily", passed=ok,
                    detail=f"mcc '{mcc}' day total {projected:,.2f} <= {ceiling:,.2f}" if ok
                    else f"mcc '{mcc}' day total would reach {projected:,.2f}, cap {ceiling:,.2f}"))
                if not ok:
                    return False, (f"Per-MCC daily cap exceeded for '{mcc}' "
                                   f"({projected:,.2f} > {ceiling:,.2f})"), checks

        projected_fleet = self._fleet_daily + amount_usd
        ok = projected_fleet <= self.fleet_daily_cap
        checks.append(CheckResult(name="cap_fleet_daily", passed=ok,
            detail=f"fleet total {projected_fleet:,.2f} <= {self.fleet_daily_cap:,.2f}" if ok
            else f"fleet total would reach {projected_fleet:,.2f}, cap {self.fleet_daily_cap:,.2f}"))
        if not ok:
            return False, f"Fleet-wide daily cap exceeded ({projected_fleet:,.2f} > {self.fleet_daily_cap:,.2f})", checks

        if velocity is not None:
            count = self._attempt_count(agent_id, velocity.per_seconds, now)
            ok = count < velocity.max_count
            checks.append(CheckResult(name="velocity", passed=ok,
                detail=f"{count}/{velocity.max_count} attempts in {velocity.per_seconds}s" if ok
                else f"velocity limit hit ({count} >= {velocity.max_count} attempts in {velocity.per_seconds}s)"))
            if not ok:
                return False, f"Velocity limit exceeded ({count} >= {velocity.max_count} attempts per {velocity.per_seconds}s)", checks

        return True, "Within all spend caps", checks

    # -- commit ------------------------------------------------------------
    def record_attempt(self, agent_id: str, now: float) -> None:
        """Every decision costs velocity budget, allowed or not. Denied probes are
        no longer free reconnaissance."""
        self._attempts[agent_id].append(now)

    def reserve(self, agent_id: str, amount_usd: float, mcc: str | None, now: float) -> None:
        self._roll(now)
        self._agent_daily[agent_id] += amount_usd
        self._fleet_daily += amount_usd
        entries = [("agent", agent_id, amount_usd), ("fleet", "fleet", amount_usd)]
        if mcc:
            self._mcc_daily[mcc] += amount_usd
            self._agent_mcc_daily[(agent_id, mcc)] += amount_usd
            entries.append(("mcc", mcc, amount_usd))
            entries.append(("agent_mcc", f"{agent_id}|{mcc}", amount_usd))
        self._allows[agent_id].append(now)
        if self.store is not None:
            self.store.add_spend(self._day, entries)

    def set_fleet_cap(self, cap: float) -> None:
        self.fleet_daily_cap = cap

    # -- snapshots for dashboard gauges ------------------------------------
    def agent_spent(self, agent_id: str) -> float:
        return self._agent_daily.get(agent_id, 0.0)

    def agent_mcc_spent(self, agent_id: str) -> dict[str, float]:
        return {mcc: v for (aid, mcc), v in self._agent_mcc_daily.items() if aid == agent_id}

    def snapshot(self, agent_id: str, velocity: Velocity | None = None,
                 now: float | None = None) -> dict:
        now = now or time.time()
        per_s = velocity.per_seconds if velocity else 60
        return {
            "agent_daily": self._agent_daily.get(agent_id, 0.0),
            "fleet_daily": self._fleet_daily,
            "velocity_count": self._attempt_count(agent_id, per_s, now) if velocity else 0,
            "allow_count": self._allow_count(agent_id, per_s, now) if velocity else 0,
        }

    def fleet_snapshot(self) -> dict:
        return {
            "fleet_daily": self._fleet_daily,
            "fleet_cap": self.fleet_daily_cap,
            "by_mcc": dict(self._mcc_daily),
            "by_agent": dict(self._agent_daily),
            "day": self._day,
        }
