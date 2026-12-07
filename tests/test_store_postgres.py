"""Postgres backend parity.

Runs the Store against a real Postgres when AEGIS_TEST_PG_URL is set (point it
at the Supabase project or any scratch database); silently skips otherwise so
the default suite stays offline. Tests are additive and clean up their own
rows: they never call reset_runtime, because the target may be a shared
database.
"""
import os
import time

import pytest

PG_URL = os.environ.get("AEGIS_TEST_PG_URL", "")
pytestmark = pytest.mark.skipif(not PG_URL, reason="AEGIS_TEST_PG_URL not set")

from models import (Account, AuditRecord, ActorType, EventType, Incident,  # noqa: E402
                    IncidentStatus, LedgerEntry, Outcome)
from seed import seed_policies  # noqa: E402
from store import Store  # noqa: E402

MARK = f"pgtest-{int(time.time())}"


@pytest.fixture(scope="module")
def pg():
    store = Store(PG_URL)
    assert store.backend == "postgres"
    yield store
    db = store._db
    for sql in (
        "DELETE FROM policies WHERE agent_id LIKE 'pgtest-%'",
        "DELETE FROM policy_versions WHERE agent_id LIKE 'pgtest-%'",
        "DELETE FROM counterparties WHERE agent_id LIKE 'pgtest-%'",
        "DELETE FROM spend_ledger WHERE scope_key LIKE 'pgtest-%'",
        "DELETE FROM incidents WHERE agent_id LIKE 'pgtest-%'",
        "DELETE FROM ledger_entries WHERE memo LIKE 'pgtest-%'",
        "DELETE FROM accounts WHERE id LIKE 'pgtest-%'",
        "DELETE FROM sessions WHERE username LIKE 'pgtest-%'",
        "DELETE FROM audit WHERE agent_id LIKE 'pgtest-%'",
    ):
        db.execute(sql)
    db.commit()
    store.close()


def test_policy_roundtrip(pg):
    policy = seed_policies()[0].model_copy(update={"agent_id": f"{MARK}-agent"})
    pg.save_policy(policy)
    loaded = pg.load_policies()[f"{MARK}-agent"]
    assert loaded.caps == policy.caps


def test_counterparty_upsert_accumulates(pg):
    agent = f"{MARK}-cp"
    pg.record_counterparty(agent, "acme", 10.0, 1.0)
    pg.record_counterparty(agent, "acme", 5.0, 2.0)
    row = pg.counterparty(agent, "acme")
    assert row["payment_count"] == 2 and row["total_usd"] == 15.0


def test_spend_upsert_accumulates(pg):
    day = "1970-01-01"
    key = f"{MARK}-spend"
    pg.add_spend(day, [("agent", key, 7.0)])
    pg.add_spend(day, [("agent", key, 3.0)])
    amounts = {k: v for _, k, v in pg.load_spend(day)}
    assert amounts[key] == 10.0


def test_incident_returning_id(pg):
    inc = Incident(opened_at=time.time(), agent_id=f"{MARK}-inc", kind="parity",
                   status=IncidentStatus.OPEN, summary="parity check")
    saved = pg.save_incident(inc)
    assert saved.id and pg.open_incident_for(f"{MARK}-inc", "parity").id == saved.id


def test_double_entry_moves_balances(pg):
    a, b = f"{MARK}-a", f"{MARK}-b"
    pg.save_account(Account(id=a, name="A", balance=100.0))
    pg.save_account(Account(id=b, name="B", balance=0.0))
    entry = pg.post_ledger_entry(LedgerEntry(
        at=time.time(), audit_seq=0, debit_account=a, credit_account=b,
        amount_usd=25.0, memo=f"{MARK}-move"))
    assert entry.id
    assert pg.account(a).balance == 75.0 and pg.account(b).balance == 25.0


def test_audit_append_and_query(pg):
    agent = f"{MARK}-audit"
    rec = AuditRecord(seq=int(time.time() * 1000) % 2_000_000_000,
                      timestamp=time.time(), agent_id=agent,
                      actor_type=ActorType.AGENT, actor_id=agent,
                      event_type=EventType.DECISION, outcome=Outcome.ALLOW,
                      action="noop.ping", reason="parity", prev_hash="", hash="")
    pg.append_audit(rec)
    got = pg.query_audit(agent_id=agent, limit=10)
    assert got and got[-1].seq == rec.seq


def test_session_roundtrip_and_purge(pg):
    user = f"{MARK}-op"
    pg.save_session("hash-" + MARK, user, "admin", 1.0, 2.0)
    assert pg.session("hash-" + MARK)["username"] == user
    pg.purge_expired_sessions(now=3.0)
    assert pg.session("hash-" + MARK) is None
