"""Accounts and a double-entry ledger.

Until now, ALLOW meant the gateway said yes and nothing else happened: no
balance, no settlement, no reversal. That made Aegis a very good decision
function with a scoreboard attached, and it made "the payment provably did not
occur" an argument rather than an observation.

An allowed action now moves money between two accounts in a single transaction:
one debit, one credit, equal and opposite, referencing the audit sequence that
authorized it. A denial moves nothing, which is exactly the point — the balance
on screen is the evidence.

Settlement against a real rail is still out of scope and named as such. The
`RailAdapter` seam below is where a sandbox provider or core-banking connector
attaches, and the mock adapter is the honest stand-in.
"""
from __future__ import annotations

import re
import sys
import threading
import time
from typing import Optional

from models import Account, LedgerEntry

# Which account each agent spends from. The decisioning agent is the interesting
# one: an approved application is not a payment, it is new credit exposure, so it
# books against `card-exposure` rather than an operating balance.
AGENT_SOURCE_ACCOUNT: dict[str, str] = {
    "decisioning-agent": "card-exposure",
    "servicing-agent": "goodwill-reserve",
    "dispute-agent": "dispute-reserve",
    "billpay-agent": "operating",
    "payroll-agent": "payroll",
    # Application intake and fulfilment move no money; their actions post nothing
    # because `post_payment` ignores zero-value amounts.
    "application-agent": "operating",
    "fulfillment-agent": "operating",
    "heartbeat-agent": "operating",
}
DEFAULT_SOURCE = "operating"
_SAFE_ID = re.compile(r"[^a-zA-Z0-9._-]+")


def external_account_id(counterparty: str) -> str:
    return "ext:" + _SAFE_ID.sub("-", counterparty).strip("-").lower()[:48]


class RailAdapter:
    """Where a real payment rail attaches. The mock settles instantly, but its
    result is now load-bearing: `post_payment` calls `settle` BEFORE it books
    the movement and refuses to book anything the rail did not accept. Settlement
    is idempotent on `reference` (the audit sequence), so a retried post returns
    the first settlement rather than paying twice. A real sandbox or core-banking
    connector implements the same interface, async and genuinely fallible."""

    name = "mock-core-bank"

    def __init__(self) -> None:
        self._settled: dict[str, dict] = {}
        self._lock = threading.RLock()

    def settle(self, *, reference: str, debit: str, credit: str,
               amount_usd: float) -> dict:
        with self._lock:
            existing = self._settled.get(reference)
            if existing is not None:
                return existing                # idempotent: never settle twice
            result = {"ok": True, "rail": self.name, "reference": reference,
                      "settled_at": time.time()}
            self._settled[reference] = result
            return result


class Ledger:
    def __init__(self, store, rail: Optional[RailAdapter] = None):
        self.store = store
        self.rail = rail or RailAdapter()

    def ensure_account(self, account_id: str, name: str = "", kind: str = "external",
                       opening_balance: float = 0.0) -> Account:
        acct = self.store.account(account_id)
        if acct is None:
            acct = Account(id=account_id, name=name or account_id, kind=kind,
                           balance=opening_balance)
            self.store.save_account(acct)
        return acct

    def source_for(self, agent_id: str) -> str:
        return AGENT_SOURCE_ACCOUNT.get(agent_id, DEFAULT_SOURCE)

    def post_payment(self, *, audit_seq: int, agent_id: str, counterparty: Optional[str],
                     amount_usd: float, memo: str = "", now: Optional[float] = None
                     ) -> Optional[LedgerEntry]:
        """Record the movement authorized by `audit_seq`. Zero-value actions
        (liveness pings, payee creation) post nothing."""
        if amount_usd <= 0:
            return None
        now = now or time.time()
        debit = self.source_for(agent_id)
        self.ensure_account(debit, debit.replace("-", " ").title(), kind="internal")
        # An internal counterparty (a treasury sweep to 'reserve-account') credits
        # the real internal account; anything else credits an external stub.
        if counterparty and self.store.account(counterparty) is not None:
            credit = counterparty
        else:
            credit = external_account_id(counterparty or "unspecified")
            self.ensure_account(credit, counterparty or "unspecified", kind="external")

        # Settle first, book second. If the rail declines, no balance moves: the
        # decision was already ALLOWed and recorded, but the money is not shown as
        # settled when it is not, which is the whole point of a ledger.
        settlement = self.rail.settle(reference=f"aegis-{audit_seq}", debit=debit,
                                      credit=credit, amount_usd=amount_usd)
        if not settlement.get("ok"):
            print(f"[aegis][RAIL-DECLINED] seq={audit_seq} agent={agent_id} "
                  f"amount_usd={amount_usd} rail={self.rail.name}: no ledger entry booked",
                  file=sys.stderr, flush=True)
            return None
        entry = LedgerEntry(at=now, audit_seq=audit_seq, debit_account=debit,
                            credit_account=credit, amount_usd=amount_usd,
                            memo=memo or f"{agent_id} -> {counterparty or '-'}")
        return self.store.post_ledger_entry(entry)

    def reverse(self, entry_id: int, audit_seq: int, now: Optional[float] = None
                ) -> Optional[LedgerEntry]:
        """Book the opposite entry. Reversal is an entry, never an edit: the
        original stays in the ledger because that is what an auditor needs."""
        original = next((e for e in self.store.ledger_entries(limit=10_000)
                         if e.id == entry_id), None)
        if original is None or original.reversed_by is not None:
            return None
        reversal = LedgerEntry(
            at=now or time.time(), audit_seq=audit_seq,
            debit_account=original.credit_account, credit_account=original.debit_account,
            amount_usd=original.amount_usd, memo=f"reversal of entry {entry_id}")
        return self.store.post_ledger_entry(reversal)

    def accounts(self) -> list[Account]:
        return self.store.accounts()

    def entries(self, limit: int = 100) -> list[LedgerEntry]:
        return self.store.ledger_entries(limit=limit)
