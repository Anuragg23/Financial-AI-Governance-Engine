"""Persistence for Aegis: Postgres in production, SQLite for dev and tests.

Durable store for identity, policy, runtime config, control state, spend,
holds, counterparty history, incidents, accounts, the ledger, FX rates and the
hash-chained audit log. The backend is chosen by the configured database URL:
a postgresql:// DSN selects Postgres (Supabase in the deployed instance), any
other value is treated as a SQLite file path. The SQL in the method bodies is
written once, in the upsert dialect both engines parse; only connection
management and DDL differ per backend.

This file is the single highest-leverage module in the system: everything that
used to be process-local — spend counters, the HOLD queue, seen counterparties,
the emergency-stop flag and the revocation set — lives here. That is what
stops a crash loop from silently resuming a halted fleet.

Concurrency model, shared by both backends: reads run lock-free, writes are
serialized under one process-wide lock (they always were: the write lock
predates Postgres). SQLite gives every thread its own connection; Postgres
uses one dedicated write connection plus a small autocommit pool for reads.
The single-writer assumption also protects the audit chain's in-memory
sequence assignment, which is why agent processes go through HTTP and never
open the database directly.
"""
from __future__ import annotations

import itertools
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

import config
from models import (Account, AgentIdentity, AgentKey, AuditRecord,
                    GovernanceConfig, Hold, HoldStatus, Incident,
                    InterventionTicket, LedgerEntry, Operator, Policy)

# Legacy SQLite path override; tests and local tooling point at temp files
# through this. AEGIS_DATABASE_URL (read via config) wins when set.
DEFAULT_DB = Path(os.environ.get("AEGIS_DB") or Path(__file__).with_name("aegis.db"))

# Bump when the on-disk shape changes in a way older files cannot satisfy.
SCHEMA_VERSION = 2

# Names for shared-cache in-memory databases. itertools.count is atomic under
# the GIL and, unlike id(), never repeats within a process.
_MEMORY_DB_SEQ = itertools.count(1)


class _Rows:
    """Eagerly-fetched result rows with the cursor's read interface."""

    def __init__(self, rows: list):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _Sqlite:
    """Thread-local sqlite3 connections. A single sqlite3.Connection is NOT
    safe to share across threads, and the decision path runs on a threadpool:
    sharing one connection returned partially-populated rows under concurrent
    load. Every thread gets its own connection."""

    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        self._memory = path == ":memory:"
        # An in-memory database is private to its connection unless it is opened
        # in shared-cache mode, so name it and keep one connection alive to own
        # it. The name must be unique for the life of the process: id() is not,
        # because CPython recycles addresses, and a recycled name silently
        # reattaches a fresh Store to a previous one's data.
        self._dsn = (f"file:aegis-mem-{next(_MEMORY_DB_SEQ)}?mode=memory&cache=shared"
                     if self._memory else path)
        self._keeper = self._connect() if self._memory else None

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._dsn, check_same_thread=False, timeout=10.0,
                               uri=self._memory)
        conn.row_factory = sqlite3.Row
        # WAL + NORMAL sync: durable audit writes without a full fsync per
        # commit, which keeps per-action enforcement overhead low.
        if not self._memory:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @property
    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    def execute(self, sql: str, args: tuple = ()):
        return self._conn.execute(sql, args)

    def commit(self) -> None:
        self._conn.commit()

    def run_script(self, script: str) -> None:
        self._conn.executescript(script)

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None
        if self._keeper is not None:
            self._keeper.close()
            self._keeper = None


class _Postgres:
    """One dedicated write connection plus a small autocommit read pool.

    Every write in the Store already runs under the process-wide write lock,
    so a single write connection loses no parallelism and keeps multi-statement
    writes (policy + version, the double-entry post) on one transaction.
    Reads are single statements and each borrows a pooled autocommit
    connection, so they never block behind a write and never hold a
    transaction open. Placeholders are translated from the portable `?` at the
    call site to psycopg's `%s`. Prepared statements are disabled so the store
    works through transaction-mode poolers (Supabase's Supavisor)."""

    def __init__(self, dsn: str):
        import psycopg
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        self._psycopg = psycopg
        self._dsn = dsn
        self._kwargs = {"autocommit": False, "row_factory": dict_row,
                        "prepare_threshold": None}
        self._write_conn = psycopg.connect(dsn, connect_timeout=10, **self._kwargs)
        self._pool = ConnectionPool(
            dsn, min_size=1, max_size=4, open=True, timeout=15,
            kwargs={"autocommit": True, "row_factory": dict_row,
                    "prepare_threshold": None})

    @staticmethod
    def _translate(sql: str) -> str:
        return sql.replace("?", "%s")

    def execute(self, sql: str, args: tuple = ()):
        sql = self._translate(sql)
        if sql.lstrip()[:6].upper() == "SELECT":
            with self._pool.connection() as conn:
                cur = conn.execute(sql, args or None)
                return _Rows(cur.fetchall() if cur.description else [])
        return self._write(sql, args)

    def _write(self, sql: str, args: tuple):
        try:
            return self._write_conn.execute(sql, args or None)
        except self._psycopg.OperationalError:
            # One reconnect attempt: poolers and platform restarts drop idle
            # connections, and the caller holds the write lock, so a fresh
            # connection here is race-free.
            try:
                self._write_conn.close()
            except Exception:
                pass
            self._write_conn = self._psycopg.connect(
                self._dsn, connect_timeout=10, **self._kwargs)
            return self._write_conn.execute(sql, args or None)

    def commit(self) -> None:
        self._write_conn.commit()

    def run_script(self, script: str) -> None:
        # psycopg's extended protocol takes one statement per execute.
        for stmt in script.split(";"):
            if stmt.strip():
                self._write_conn.execute(stmt)

    def close(self) -> None:
        try:
            self._write_conn.close()
        finally:
            self._pool.close()


# ---------------------------------------------------------------------------
# Postgres migrations. Versioned and append-only: a deployed database is
# never dropped and recreated. Types mirror the SQLite schema (REAL becomes
# DOUBLE PRECISION, AUTOINCREMENT becomes IDENTITY); booleans stay INTEGER so
# both backends bind the same parameters.
# ---------------------------------------------------------------------------
PG_MIGRATIONS: list[tuple[int, str]] = [
    (1, """
    CREATE TABLE IF NOT EXISTS policies (
        agent_id TEXT PRIMARY KEY,
        policy_json TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS policy_versions (
        agent_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        policy_json TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        created_by TEXT NOT NULL DEFAULT 'seed',
        PRIMARY KEY (agent_id, version)
    );
    CREATE TABLE IF NOT EXISTS config (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        config_json TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS audit (
        seq BIGINT PRIMARY KEY,
        timestamp DOUBLE PRECISION NOT NULL,
        agent_id TEXT NOT NULL,
        actor_type TEXT NOT NULL DEFAULT 'agent',
        actor_id TEXT NOT NULL DEFAULT '',
        event_type TEXT NOT NULL DEFAULT 'decision',
        outcome TEXT NOT NULL,
        record_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_audit_agent_ts ON audit (agent_id, timestamp);
    CREATE INDEX IF NOT EXISTS idx_audit_outcome ON audit (outcome);
    CREATE INDEX IF NOT EXISTS idx_audit_event ON audit (event_type);
    CREATE TABLE IF NOT EXISTS agents (
        agent_id TEXT PRIMARY KEY,
        name TEXT NOT NULL DEFAULT '',
        owner TEXT NOT NULL DEFAULT '',
        token_hash TEXT NOT NULL,
        token_version INTEGER NOT NULL DEFAULT 1,
        created_at DOUBLE PRECISION NOT NULL,
        active INTEGER NOT NULL DEFAULT 1
    );
    CREATE INDEX IF NOT EXISTS idx_agents_token ON agents (token_hash);
    CREATE TABLE IF NOT EXISTS operators (
        username TEXT PRIMARY KEY,
        display_name TEXT NOT NULL DEFAULT '',
        role TEXT NOT NULL,
        password_hash TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL
    );
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        username TEXT NOT NULL,
        role TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        expires_at DOUBLE PRECISION NOT NULL
    );
    CREATE TABLE IF NOT EXISTS control_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        halted INTEGER NOT NULL DEFAULT 0,
        halted_at DOUBLE PRECISION,
        halt_reason TEXT NOT NULL DEFAULT '',
        halted_by TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS revocations (
        agent_id TEXT PRIMARY KEY,
        revoked_at DOUBLE PRECISION NOT NULL,
        revoked_by TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS spend_ledger (
        day TEXT NOT NULL,
        scope_type TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        amount_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
        PRIMARY KEY (day, scope_type, scope_key)
    );
    CREATE TABLE IF NOT EXISTS counterparties (
        agent_id TEXT NOT NULL,
        counterparty TEXT NOT NULL,
        first_seen DOUBLE PRECISION NOT NULL,
        last_seen DOUBLE PRECISION NOT NULL,
        payment_count INTEGER NOT NULL DEFAULT 0,
        total_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
        PRIMARY KEY (agent_id, counterparty)
    );
    CREATE TABLE IF NOT EXISTS holds (
        seq BIGINT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        escalates_at DOUBLE PRECISION NOT NULL,
        expires_at DOUBLE PRECISION NOT NULL,
        hold_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_holds_status ON holds (status);
    CREATE TABLE IF NOT EXISTS incidents (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        opened_at DOUBLE PRECISION NOT NULL,
        agent_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        incident_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_incidents_status ON incidents (status);
    CREATE TABLE IF NOT EXISTS accounts (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'internal',
        currency TEXT NOT NULL DEFAULT 'USD',
        balance DOUBLE PRECISION NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS ledger_entries (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        at DOUBLE PRECISION NOT NULL,
        audit_seq BIGINT NOT NULL,
        debit_account TEXT NOT NULL,
        credit_account TEXT NOT NULL,
        amount_usd DOUBLE PRECISION NOT NULL,
        memo TEXT NOT NULL DEFAULT '',
        reversed_by BIGINT
    );
    CREATE INDEX IF NOT EXISTS idx_ledger_seq ON ledger_entries (audit_seq);
    CREATE TABLE IF NOT EXISTS fx_rates (
        currency TEXT PRIMARY KEY,
        usd_per_unit DOUBLE PRECISION NOT NULL,
        updated_at DOUBLE PRECISION NOT NULL
    );
    CREATE TABLE IF NOT EXISTS chain_checkpoints (
        seq BIGINT PRIMARY KEY,
        root_hash TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        note TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS idempotency (
        request_id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        audit_seq BIGINT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        response_json TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS offline_grants (
        grant_id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        grant_json TEXT NOT NULL,
        issued_at DOUBLE PRECISION NOT NULL,
        expires_at DOUBLE PRECISION NOT NULL,
        consumed_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
        consumed_count INTEGER NOT NULL DEFAULT 0
    );
    """),
    (2, """
    CREATE TABLE IF NOT EXISTS journeys (
        id TEXT PRIMARY KEY,
        applicant TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'queued',
        journey_json TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        updated_at DOUBLE PRECISION NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_journeys_status ON journeys (status, created_at);
    CREATE TABLE IF NOT EXISTS downstream_readiness (
        subject TEXT NOT NULL,
        system TEXT NOT NULL,
        ready_at DOUBLE PRECISION,
        failed_reason TEXT,
        PRIMARY KEY (subject, system)
    );
    CREATE TABLE IF NOT EXISTS agent_tasks (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        journey_id TEXT NOT NULL DEFAULT '',
        stage_key TEXT NOT NULL DEFAULT '',
        agent_id TEXT NOT NULL,
        action TEXT NOT NULL,
        amount DOUBLE PRECISION NOT NULL DEFAULT 0,
        currency TEXT NOT NULL DEFAULT 'USD',
        counterparty TEXT,
        mcc TEXT,
        params_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'pending',
        decision_seq BIGINT,
        outcome TEXT,
        reason TEXT NOT NULL DEFAULT '',
        agent_reasoning TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        token_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
        claimed_by TEXT NOT NULL DEFAULT '',
        claimed_at DOUBLE PRECISION,
        created_at DOUBLE PRECISION NOT NULL,
        updated_at DOUBLE PRECISION NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_tasks_claimable ON agent_tasks (agent_id, status, id);
    CREATE INDEX IF NOT EXISTS idx_tasks_journey ON agent_tasks (journey_id, id);
    """),
    (3, """
    CREATE TABLE IF NOT EXISTS intervention_tickets (
        ticket_id TEXT PRIMARY KEY,
        pipeline_id TEXT NOT NULL DEFAULT '',
        agent_id TEXT NOT NULL DEFAULT '',
        trigger_kind TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'open',
        hold_seq BIGINT,
        opened_at DOUBLE PRECISION NOT NULL,
        resolved_at DOUBLE PRECISION,
        ticket_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_tickets_status ON intervention_tickets (status, opened_at);
    CREATE INDEX IF NOT EXISTS idx_tickets_pipeline ON intervention_tickets (pipeline_id);
    """),
    (4, """
    CREATE TABLE IF NOT EXISTS agent_keys (
        key_id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        public_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        revoked_at DOUBLE PRECISION,
        revoked_by TEXT NOT NULL DEFAULT '',
        revoked_reason TEXT NOT NULL DEFAULT '',
        delegated_by TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_agent_keys_agent ON agent_keys (agent_id);
    """),
]

# SQLite keeps its self-contained DDL: local files are disposable dev state.
_SQLITE_DDL = """
    CREATE TABLE IF NOT EXISTS policies (
        agent_id TEXT PRIMARY KEY,
        policy_json TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS policy_versions (
        agent_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        policy_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        created_by TEXT NOT NULL DEFAULT 'seed',
        PRIMARY KEY (agent_id, version)
    );
    CREATE TABLE IF NOT EXISTS config (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        config_json TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS audit (
        seq INTEGER PRIMARY KEY,
        timestamp REAL NOT NULL,
        agent_id TEXT NOT NULL,
        actor_type TEXT NOT NULL DEFAULT 'agent',
        actor_id TEXT NOT NULL DEFAULT '',
        event_type TEXT NOT NULL DEFAULT 'decision',
        outcome TEXT NOT NULL,
        record_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_audit_agent_ts ON audit (agent_id, timestamp);
    CREATE INDEX IF NOT EXISTS idx_audit_outcome ON audit (outcome);
    CREATE INDEX IF NOT EXISTS idx_audit_event ON audit (event_type);

    CREATE TABLE IF NOT EXISTS agents (
        agent_id TEXT PRIMARY KEY,
        name TEXT NOT NULL DEFAULT '',
        owner TEXT NOT NULL DEFAULT '',
        token_hash TEXT NOT NULL,
        token_version INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        active INTEGER NOT NULL DEFAULT 1
    );
    CREATE INDEX IF NOT EXISTS idx_agents_token ON agents (token_hash);

    CREATE TABLE IF NOT EXISTS agent_keys (
        key_id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        public_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        created_at REAL NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        revoked_at REAL,
        revoked_by TEXT NOT NULL DEFAULT '',
        revoked_reason TEXT NOT NULL DEFAULT '',
        delegated_by TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_agent_keys_agent ON agent_keys (agent_id);

    CREATE TABLE IF NOT EXISTS operators (
        username TEXT PRIMARY KEY,
        display_name TEXT NOT NULL DEFAULT '',
        role TEXT NOT NULL,
        password_hash TEXT NOT NULL,
        created_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        username TEXT NOT NULL,
        role TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS control_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        halted INTEGER NOT NULL DEFAULT 0,
        halted_at REAL,
        halt_reason TEXT NOT NULL DEFAULT '',
        halted_by TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS revocations (
        agent_id TEXT PRIMARY KEY,
        revoked_at REAL NOT NULL,
        revoked_by TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT ''
    );

    CREATE TABLE IF NOT EXISTS spend_ledger (
        day TEXT NOT NULL,
        scope_type TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        amount_usd REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (day, scope_type, scope_key)
    );
    CREATE INDEX IF NOT EXISTS idx_spend_day ON spend_ledger (day, scope_type, scope_key);

    CREATE TABLE IF NOT EXISTS counterparties (
        agent_id TEXT NOT NULL,
        counterparty TEXT NOT NULL,
        first_seen REAL NOT NULL,
        last_seen REAL NOT NULL,
        payment_count INTEGER NOT NULL DEFAULT 0,
        total_usd REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (agent_id, counterparty)
    );

    CREATE TABLE IF NOT EXISTS holds (
        seq INTEGER PRIMARY KEY,
        agent_id TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at REAL NOT NULL,
        escalates_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        hold_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_holds_status ON holds (status);

    CREATE TABLE IF NOT EXISTS incidents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        opened_at REAL NOT NULL,
        agent_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        incident_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_incidents_status ON incidents (status);

    CREATE TABLE IF NOT EXISTS accounts (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'internal',
        currency TEXT NOT NULL DEFAULT 'USD',
        balance REAL NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS ledger_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at REAL NOT NULL,
        audit_seq INTEGER NOT NULL,
        debit_account TEXT NOT NULL,
        credit_account TEXT NOT NULL,
        amount_usd REAL NOT NULL,
        memo TEXT NOT NULL DEFAULT '',
        reversed_by INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_ledger_seq ON ledger_entries (audit_seq);

    CREATE TABLE IF NOT EXISTS fx_rates (
        currency TEXT PRIMARY KEY,
        usd_per_unit REAL NOT NULL,
        updated_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS chain_checkpoints (
        seq INTEGER PRIMARY KEY,
        root_hash TEXT NOT NULL,
        created_at REAL NOT NULL,
        note TEXT NOT NULL DEFAULT ''
    );

    CREATE TABLE IF NOT EXISTS idempotency (
        request_id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        audit_seq INTEGER NOT NULL,
        created_at REAL NOT NULL,
        response_json TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS offline_grants (
        grant_id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        grant_json TEXT NOT NULL,
        issued_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        consumed_usd REAL NOT NULL DEFAULT 0,
        consumed_count INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS journeys (
        id TEXT PRIMARY KEY,
        applicant TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'queued',
        journey_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_journeys_status ON journeys (status, created_at);

    CREATE TABLE IF NOT EXISTS downstream_readiness (
        subject TEXT NOT NULL,
        system TEXT NOT NULL,
        ready_at REAL,
        failed_reason TEXT,
        PRIMARY KEY (subject, system)
    );

    CREATE TABLE IF NOT EXISTS agent_tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        journey_id TEXT NOT NULL DEFAULT '',
        stage_key TEXT NOT NULL DEFAULT '',
        agent_id TEXT NOT NULL,
        action TEXT NOT NULL,
        amount REAL NOT NULL DEFAULT 0,
        currency TEXT NOT NULL DEFAULT 'USD',
        counterparty TEXT,
        mcc TEXT,
        params_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'pending',
        decision_seq INTEGER,
        outcome TEXT,
        reason TEXT NOT NULL DEFAULT '',
        agent_reasoning TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        token_cost_usd REAL NOT NULL DEFAULT 0,
        claimed_by TEXT NOT NULL DEFAULT '',
        claimed_at REAL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_tasks_claimable ON agent_tasks (agent_id, status, id);
    CREATE INDEX IF NOT EXISTS idx_tasks_journey ON agent_tasks (journey_id, id);

    CREATE TABLE IF NOT EXISTS intervention_tickets (
        ticket_id TEXT PRIMARY KEY,
        pipeline_id TEXT NOT NULL DEFAULT '',
        agent_id TEXT NOT NULL DEFAULT '',
        trigger_kind TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'open',
        hold_seq INTEGER,
        opened_at REAL NOT NULL,
        resolved_at REAL,
        ticket_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_tickets_status ON intervention_tickets (status, opened_at);
    CREATE INDEX IF NOT EXISTS idx_tickets_pipeline ON intervention_tickets (pipeline_id);
"""


class Store:
    def __init__(self, path: str | Path | None = None):
        target = str(path) if path is not None else config.database_url()
        self.path = target
        self._write_lock = threading.RLock()
        if config.is_postgres_url(target):
            self.backend = "postgres"
            self._db = _Postgres(target)
            self._migrate_pg()
        else:
            self.backend = "sqlite"
            self._db = _Sqlite(target)
            self._migrate_sqlite()

    # -- schema ------------------------------------------------------------
    def _migrate_sqlite(self) -> None:
        db = self._db
        db.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)")
        row = db.execute("SELECT version FROM schema_version").fetchone()
        current = row["version"] if row else 0

        existing = {r["name"] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if current < SCHEMA_VERSION and ("audit" in existing or "policies" in existing):
            # The audit record shape (and therefore its hash coverage) changed.
            # Carrying old records forward would make verify_chain fail for a
            # reason that is not tampering, which is worse than starting clean.
            # A local SQLite file is dev state; the documented reset applies.
            db.run_script(
                "DROP TABLE IF EXISTS audit;"
                "DROP TABLE IF EXISTS policies;"
                "DROP TABLE IF EXISTS config;"
            )

        db.run_script(_SQLITE_DDL)
        db.execute("DELETE FROM schema_version")
        db.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
        db.commit()

    def _migrate_pg(self) -> None:
        """Versioned, append-only. A deployed database is never dropped."""
        db = self._db
        with self._write_lock:
            db.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                       "version INTEGER PRIMARY KEY, applied_at DOUBLE PRECISION NOT NULL)")
            db.commit()
            applied = {r["version"] for r in db.execute(
                "SELECT version FROM schema_migrations").fetchall()}
            for version, ddl in PG_MIGRATIONS:
                if version in applied:
                    continue
                db.run_script(ddl)
                db.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (?,?)",
                           (version, time.time()))
                db.commit()

    def _commit(self) -> None:
        self._db.commit()

    def is_empty(self) -> bool:
        return self._db.execute("SELECT COUNT(*) AS n FROM policies").fetchone()["n"] == 0

    # -- policies ----------------------------------------------------------
    def save_policy(self, policy: Policy) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO policies (agent_id, policy_json) VALUES (?, ?) "
                "ON CONFLICT(agent_id) DO UPDATE SET policy_json = excluded.policy_json",
                (policy.agent_id, policy.model_dump_json()))
            self._db.execute(
                "INSERT INTO policy_versions "
                "(agent_id, version, policy_json, created_at, created_by) VALUES (?,?,?,?,?) "
                "ON CONFLICT(agent_id, version) DO UPDATE SET "
                "policy_json = excluded.policy_json, created_at = excluded.created_at, "
                "created_by = excluded.created_by",
                (policy.agent_id, policy.version, policy.model_dump_json(),
                 policy.updated_at or time.time(), policy.updated_by))
            self._commit()

    def load_policies(self) -> dict[str, Policy]:
        cur = self._db.execute("SELECT policy_json FROM policies")
        out: dict[str, Policy] = {}
        for row in cur.fetchall():
            p = Policy.model_validate_json(row["policy_json"])
            out[p.agent_id] = p
        return out

    def save_policy_version(self, policy: Policy, created_by: str) -> None:
        """Store a version WITHOUT activating it. This is how a proposal from an
        agent owner waits for a risk officer to activate it."""
        with self._write_lock:
            self._db.execute(
                "INSERT INTO policy_versions "
                "(agent_id, version, policy_json, created_at, created_by) VALUES (?,?,?,?,?) "
                "ON CONFLICT(agent_id, version) DO UPDATE SET "
                "policy_json = excluded.policy_json, created_at = excluded.created_at, "
                "created_by = excluded.created_by",
                (policy.agent_id, policy.version, policy.model_dump_json(),
                 policy.updated_at or time.time(), created_by))
            self._commit()

    def policy_versions(self, agent_id: str) -> list[dict]:
        cur = self._db.execute(
            "SELECT version, created_at, created_by, policy_json FROM policy_versions "
            "WHERE agent_id = ? ORDER BY version DESC", (agent_id,))
        return [{"version": r["version"], "created_at": r["created_at"],
                 "created_by": r["created_by"],
                 "policy": json.loads(r["policy_json"])} for r in cur.fetchall()]

    def policy_at_version(self, agent_id: str, version: int) -> Optional[Policy]:
        row = self._db.execute(
            "SELECT policy_json FROM policy_versions WHERE agent_id = ? AND version = ?",
            (agent_id, version)).fetchone()
        return Policy.model_validate_json(row["policy_json"]) if row else None

    def next_policy_version(self, agent_id: str) -> int:
        row = self._db.execute(
            "SELECT MAX(version) AS v FROM policy_versions WHERE agent_id = ?",
            (agent_id,)).fetchone()
        return (row["v"] or 0) + 1

    # -- config ------------------------------------------------------------
    def save_config(self, config_obj: GovernanceConfig) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO config (id, config_json) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET config_json = excluded.config_json",
                (config_obj.model_dump_json(),))
            self._commit()

    def load_config(self) -> Optional[GovernanceConfig]:
        row = self._db.execute("SELECT config_json FROM config WHERE id = 1").fetchone()
        return GovernanceConfig.model_validate_json(row["config_json"]) if row else None

    # -- audit -------------------------------------------------------------
    def append_audit(self, record: AuditRecord) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO audit (seq, timestamp, agent_id, actor_type, actor_id, "
                "event_type, outcome, record_json) VALUES (?,?,?,?,?,?,?,?)",
                (record.seq, record.timestamp, record.agent_id,
                 record.actor_type.value, record.actor_id, record.event_type.value,
                 record.outcome.value, record.model_dump_json()))
            self._commit()

    def load_audit(self) -> list[AuditRecord]:
        cur = self._db.execute("SELECT record_json FROM audit ORDER BY seq ASC")
        return [AuditRecord.model_validate_json(r["record_json"]) for r in cur.fetchall()]

    def load_audit_since(self, since: float) -> list[AuditRecord]:
        cur = self._db.execute(
            "SELECT record_json FROM audit WHERE timestamp >= ? ORDER BY seq ASC", (since,))
        return [AuditRecord.model_validate_json(r["record_json"]) for r in cur.fetchall()]

    def query_audit(self, *, since: Optional[float] = None, until: Optional[float] = None,
                    agent_id: Optional[str] = None, outcome: Optional[str] = None,
                    event_type: Optional[str] = None, limit: int = 10_000
                    ) -> list[AuditRecord]:
        sql = "SELECT record_json FROM audit WHERE 1=1"
        args: list[Any] = []
        if since is not None:
            sql += " AND timestamp >= ?"; args.append(since)
        if until is not None:
            sql += " AND timestamp <= ?"; args.append(until)
        if agent_id:
            sql += " AND agent_id = ?"; args.append(agent_id)
        if outcome:
            sql += " AND outcome = ?"; args.append(outcome)
        if event_type:
            sql += " AND event_type = ?"; args.append(event_type)
        sql += " ORDER BY seq ASC LIMIT ?"
        args.append(limit)
        return [AuditRecord.model_validate_json(r["record_json"])
                for r in self._db.execute(sql, tuple(args)).fetchall()]

    def audit_counts(self) -> dict[str, int]:
        """Aggregate in SQL. The previous in-memory O(n) recount ran once a second
        forever and grew without bound during a benchmark."""
        out = {"ALLOW": 0, "DENY": 0, "HOLD": 0}
        for r in self._db.execute(
                "SELECT outcome, COUNT(*) AS n FROM audit GROUP BY outcome").fetchall():
            out[r["outcome"]] = out.get(r["outcome"], 0) + r["n"]
        out["total"] = sum(v for k, v in out.items() if k != "total")
        return out

    def overwrite_audit_raw(self, seq: int, record: dict[str, Any]) -> None:
        """Demo only: write a record WITHOUT recomputing its hash, so the
        integrity verifier can catch the tamper."""
        with self._write_lock:
            self._db.execute("UPDATE audit SET record_json = ? WHERE seq = ?",
                             (json.dumps(record), seq))
            self._commit()

    def save_checkpoint(self, seq: int, root_hash: str, note: str = "") -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO chain_checkpoints (seq, root_hash, created_at, note) "
                "VALUES (?,?,?,?) ON CONFLICT(seq) DO UPDATE SET "
                "root_hash = excluded.root_hash, created_at = excluded.created_at, "
                "note = excluded.note",
                (seq, root_hash, time.time(), note))
            self._commit()

    def checkpoints(self) -> list[dict]:
        return [dict(r) for r in self._db.execute(
            "SELECT * FROM chain_checkpoints ORDER BY seq DESC").fetchall()]

    # -- agents / identity -------------------------------------------------
    def save_agent(self, agent: AgentIdentity) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO agents (agent_id, name, owner, token_hash, "
                "token_version, created_at, active) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(agent_id) DO UPDATE SET name = excluded.name, "
                "owner = excluded.owner, token_hash = excluded.token_hash, "
                "token_version = excluded.token_version, "
                "created_at = excluded.created_at, active = excluded.active",
                (agent.agent_id, agent.name, agent.owner, agent.token_hash,
                 agent.token_version, agent.created_at or time.time(), int(agent.active)))
            self._commit()

    def agent_by_token_hash(self, token_hash: str) -> Optional[AgentIdentity]:
        row = self._db.execute(
            "SELECT * FROM agents WHERE token_hash = ? AND active = 1",
            (token_hash,)).fetchone()
        return self._row_to_agent(row) if row else None

    def agent(self, agent_id: str) -> Optional[AgentIdentity]:
        row = self._db.execute("SELECT * FROM agents WHERE agent_id = ?",
                               (agent_id,)).fetchone()
        return self._row_to_agent(row) if row else None

    def agents(self) -> list[AgentIdentity]:
        return [self._row_to_agent(r) for r in
                self._db.execute("SELECT * FROM agents ORDER BY agent_id").fetchall()]

    @staticmethod
    def _row_to_agent(row) -> AgentIdentity:
        return AgentIdentity(agent_id=row["agent_id"], name=row["name"], owner=row["owner"],
                             token_hash=row["token_hash"], token_version=row["token_version"],
                             created_at=row["created_at"], active=bool(row["active"]))

    # -- agent signing keys ------------------------------------------------
    def save_agent_key(self, key: AgentKey) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO agent_keys (key_id, agent_id, public_key, fingerprint, "
                "created_at, active, revoked_at, revoked_by, revoked_reason, "
                "delegated_by) VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(key_id) DO UPDATE SET active = excluded.active, "
                "revoked_at = excluded.revoked_at, revoked_by = excluded.revoked_by, "
                "revoked_reason = excluded.revoked_reason",
                (key.key_id, key.agent_id, key.public_key, key.fingerprint,
                 key.created_at or time.time(), int(key.active), key.revoked_at,
                 key.revoked_by, key.revoked_reason, key.delegated_by))
            self._commit()

    def agent_key(self, key_id: str) -> Optional[AgentKey]:
        row = self._db.execute("SELECT * FROM agent_keys WHERE key_id = ?",
                               (key_id,)).fetchone()
        return self._row_to_agent_key(row) if row else None

    def agent_keys(self, agent_id: Optional[str] = None) -> list[AgentKey]:
        if agent_id:
            cur = self._db.execute(
                "SELECT * FROM agent_keys WHERE agent_id = ? ORDER BY created_at",
                (agent_id,))
        else:
            cur = self._db.execute(
                "SELECT * FROM agent_keys ORDER BY agent_id, created_at")
        return [self._row_to_agent_key(r) for r in cur.fetchall()]

    def set_agent_keys_active(self, agent_id: str, active: bool, *, by: str = "",
                              reason: str = "", at: Optional[float] = None
                              ) -> list[AgentKey]:
        """Flip every key an agent holds. Deactivation records who and why;
        reactivation (restore after an operational revoke) only touches keys
        that were deactivated for that reason, so an individually retired key
        stays retired."""
        at = at or time.time()
        with self._write_lock:
            if active:
                keys = [k for k in self.agent_keys(agent_id)
                        if not k.active and k.revoked_reason == "agent-revoked"]
                for k in keys:
                    k.active = True
                    k.revoked_at = None
                    k.revoked_by = ""
                    k.revoked_reason = ""
                    self.save_agent_key(k)
            else:
                keys = [k for k in self.agent_keys(agent_id) if k.active]
                for k in keys:
                    k.active = False
                    k.revoked_at = at
                    k.revoked_by = by
                    k.revoked_reason = reason or "agent-revoked"
                    self.save_agent_key(k)
            return keys

    @staticmethod
    def _row_to_agent_key(row) -> AgentKey:
        return AgentKey(key_id=row["key_id"], agent_id=row["agent_id"],
                        public_key=row["public_key"], fingerprint=row["fingerprint"],
                        created_at=row["created_at"], active=bool(row["active"]),
                        revoked_at=row["revoked_at"], revoked_by=row["revoked_by"],
                        revoked_reason=row["revoked_reason"],
                        delegated_by=row["delegated_by"])

    # -- operators / sessions ---------------------------------------------
    def save_operator(self, op: Operator) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO operators (username, display_name, role, "
                "password_hash, created_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(username) DO UPDATE SET "
                "display_name = excluded.display_name, role = excluded.role, "
                "password_hash = excluded.password_hash, created_at = excluded.created_at",
                (op.username, op.display_name, op.role.value, op.password_hash,
                 op.created_at or time.time()))
            self._commit()

    def operator(self, username: str) -> Optional[Operator]:
        row = self._db.execute("SELECT * FROM operators WHERE username = ?",
                               (username,)).fetchone()
        return Operator(**dict(row)) if row else None

    def operators(self) -> list[Operator]:
        return [Operator(**dict(r)) for r in
                self._db.execute("SELECT * FROM operators ORDER BY username").fetchall()]

    def save_session(self, token_hash: str, username: str, role: str,
                     created_at: float, expires_at: float) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO sessions (token_hash, username, role, created_at, "
                "expires_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(token_hash) DO UPDATE SET username = excluded.username, "
                "role = excluded.role, created_at = excluded.created_at, "
                "expires_at = excluded.expires_at",
                (token_hash, username, role, created_at, expires_at))
            self._commit()

    def session(self, token_hash: str) -> Optional[dict]:
        row = self._db.execute("SELECT * FROM sessions WHERE token_hash = ?",
                               (token_hash,)).fetchone()
        return dict(row) if row else None

    def delete_session(self, token_hash: str) -> None:
        with self._write_lock:
            self._db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            self._commit()

    def purge_expired_sessions(self, now: float) -> None:
        with self._write_lock:
            self._db.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            self._commit()

    # -- control state -----------------------------------------------------
    def load_control_state(self) -> dict:
        row = self._db.execute("SELECT * FROM control_state WHERE id = 1").fetchone()
        revoked = {r["agent_id"]: {"at": r["revoked_at"], "by": r["revoked_by"],
                                   "reason": r["reason"]}
                   for r in self._db.execute("SELECT * FROM revocations").fetchall()}
        if row is None:
            return {"halted": False, "halted_at": None, "halt_reason": "",
                    "halted_by": "", "revoked": revoked}
        return {"halted": bool(row["halted"]), "halted_at": row["halted_at"],
                "halt_reason": row["halt_reason"], "halted_by": row["halted_by"],
                "revoked": revoked}

    def save_control_state(self, *, halted: bool, halted_at: Optional[float],
                           halt_reason: str, halted_by: str) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO control_state (id, halted, halted_at, halt_reason, "
                "halted_by) VALUES (1,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET halted = excluded.halted, "
                "halted_at = excluded.halted_at, halt_reason = excluded.halt_reason, "
                "halted_by = excluded.halted_by",
                (int(halted), halted_at, halt_reason, halted_by))
            self._commit()

    def add_revocation(self, agent_id: str, at: float, by: str, reason: str) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO revocations (agent_id, revoked_at, revoked_by, reason) "
                "VALUES (?,?,?,?) ON CONFLICT(agent_id) DO UPDATE SET "
                "revoked_at = excluded.revoked_at, revoked_by = excluded.revoked_by, "
                "reason = excluded.reason",
                (agent_id, at, by, reason))
            self._commit()

    def remove_revocation(self, agent_id: str) -> None:
        with self._write_lock:
            self._db.execute("DELETE FROM revocations WHERE agent_id = ?", (agent_id,))
            self._commit()

    # -- spend -------------------------------------------------------------
    def load_spend(self, day: str) -> list[tuple[str, str, float]]:
        return [(r["scope_type"], r["scope_key"], r["amount_usd"]) for r in
                self._db.execute(
                    "SELECT scope_type, scope_key, amount_usd FROM spend_ledger WHERE day = ?",
                    (day,)).fetchall()]

    def add_spend(self, day: str, entries: Iterable[tuple[str, str, float]]) -> None:
        with self._write_lock:
            for scope_type, scope_key, amount in entries:
                self._db.execute(
                    "INSERT INTO spend_ledger (day, scope_type, scope_key, amount_usd) "
                    "VALUES (?,?,?,?) ON CONFLICT(day, scope_type, scope_key) "
                    "DO UPDATE SET amount_usd = spend_ledger.amount_usd + excluded.amount_usd",
                    (day, scope_type, scope_key, amount))
            self._commit()

    # -- counterparties ----------------------------------------------------
    def load_counterparties(self) -> dict[tuple[str, str], dict]:
        out: dict[tuple[str, str], dict] = {}
        for r in self._db.execute("SELECT * FROM counterparties").fetchall():
            out[(r["agent_id"], r["counterparty"])] = {
                "first_seen": r["first_seen"], "last_seen": r["last_seen"],
                "payment_count": r["payment_count"], "total_usd": r["total_usd"]}
        return out

    def counterparty(self, agent_id: str, counterparty: str) -> Optional[dict]:
        """One row, on the hot path. Loading the whole table per decision was the
        kind of thing that only shows up under a benchmark."""
        row = self._db.execute(
            "SELECT first_seen, last_seen, payment_count, total_usd FROM counterparties "
            "WHERE agent_id = ? AND counterparty = ?", (agent_id, counterparty)).fetchone()
        return dict(row) if row else None

    def record_counterparty(self, agent_id: str, counterparty: str,
                            amount_usd: float, now: float) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO counterparties (agent_id, counterparty, first_seen, last_seen, "
                "payment_count, total_usd) VALUES (?,?,?,?,1,?) "
                "ON CONFLICT(agent_id, counterparty) DO UPDATE SET "
                "last_seen = excluded.last_seen, "
                "payment_count = counterparties.payment_count + 1, "
                "total_usd = counterparties.total_usd + excluded.total_usd",
                (agent_id, counterparty, now, now, amount_usd))
            self._commit()

    # -- holds -------------------------------------------------------------
    def save_hold(self, hold: Hold) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO holds (seq, agent_id, status, created_at, "
                "escalates_at, expires_at, hold_json) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(seq) DO UPDATE SET agent_id = excluded.agent_id, "
                "status = excluded.status, created_at = excluded.created_at, "
                "escalates_at = excluded.escalates_at, expires_at = excluded.expires_at, "
                "hold_json = excluded.hold_json",
                (hold.seq, hold.agent_id, hold.status.value, hold.created_at,
                 hold.escalates_at, hold.expires_at, hold.model_dump_json()))
            self._commit()

    def load_open_holds(self) -> list[Hold]:
        return [Hold.model_validate_json(r["hold_json"]) for r in self._db.execute(
            "SELECT hold_json FROM holds WHERE status IN ('pending','escalated') "
            "ORDER BY seq ASC").fetchall()]

    def load_hold(self, seq: int) -> Optional[Hold]:
        row = self._db.execute("SELECT hold_json FROM holds WHERE seq = ?", (seq,)).fetchone()
        return Hold.model_validate_json(row["hold_json"]) if row else None

    def holds_history(self, limit: int = 100) -> list[Hold]:
        return [Hold.model_validate_json(r["hold_json"]) for r in self._db.execute(
            "SELECT hold_json FROM holds ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()]

    def all_holds(self) -> list[Hold]:
        """Every hold ever, any status. The HITL-health section of the fleet
        report reads the whole queue history, not just what is open."""
        return [Hold.model_validate_json(r["hold_json"]) for r in self._db.execute(
            "SELECT hold_json FROM holds ORDER BY seq ASC").fetchall()]

    # -- operator intervention tickets -------------------------------------
    def save_ticket(self, ticket: InterventionTicket) -> None:
        """Durable from the moment it opens. A handoff that only lived in memory
        would lose its context on the one restart that matters: the one that
        happened because the pipeline stopped."""
        with self._write_lock:
            self._db.execute(
                "INSERT INTO intervention_tickets (ticket_id, pipeline_id, agent_id, "
                "trigger_kind, status, hold_seq, opened_at, resolved_at, ticket_json) "
                "VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(ticket_id) DO UPDATE SET status = excluded.status, "
                "hold_seq = excluded.hold_seq, resolved_at = excluded.resolved_at, "
                "ticket_json = excluded.ticket_json",
                (ticket.ticket_id, ticket.pipeline_id, ticket.agent_id,
                 ticket.trigger.value, ticket.status.value, ticket.hold_seq,
                 ticket.timestamp, ticket.resolved_at, ticket.model_dump_json()))
            self._commit()

    def ticket(self, ticket_id: str) -> Optional[InterventionTicket]:
        row = self._db.execute(
            "SELECT ticket_json FROM intervention_tickets WHERE ticket_id = ?",
            (ticket_id,)).fetchone()
        return InterventionTicket.model_validate_json(row["ticket_json"]) if row else None

    def open_tickets(self) -> list[InterventionTicket]:
        return [InterventionTicket.model_validate_json(r["ticket_json"])
                for r in self._db.execute(
                    "SELECT ticket_json FROM intervention_tickets WHERE status = 'open' "
                    "ORDER BY opened_at ASC").fetchall()]

    def tickets_history(self, limit: int = 100) -> list[InterventionTicket]:
        return [InterventionTicket.model_validate_json(r["ticket_json"])
                for r in self._db.execute(
                    "SELECT ticket_json FROM intervention_tickets "
                    "ORDER BY opened_at DESC LIMIT ?", (limit,)).fetchall()]

    def tickets_for_pipeline(self, pipeline_id: str) -> list[InterventionTicket]:
        return [InterventionTicket.model_validate_json(r["ticket_json"])
                for r in self._db.execute(
                    "SELECT ticket_json FROM intervention_tickets WHERE pipeline_id = ? "
                    "ORDER BY opened_at ASC", (pipeline_id,)).fetchall()]

    # -- incidents ---------------------------------------------------------
    def save_incident(self, inc: Incident) -> Incident:
        with self._write_lock:
            if inc.id:
                self._db.execute(
                    "UPDATE incidents SET status = ?, incident_json = ? WHERE id = ?",
                    (inc.status.value, inc.model_dump_json(), inc.id))
            else:
                cur = self._db.execute(
                    "INSERT INTO incidents (opened_at, agent_id, kind, status, incident_json) "
                    "VALUES (?,?,?,?,?) RETURNING id",
                    (inc.opened_at, inc.agent_id, inc.kind, inc.status.value, "{}"))
                # fetchall, not fetchone: sqlite3 must step the statement to
                # completion before the connection can run the next one.
                inc.id = int(cur.fetchall()[0]["id"])
                self._db.execute("UPDATE incidents SET incident_json = ? WHERE id = ?",
                                 (inc.model_dump_json(), inc.id))
            self._commit()
        return inc

    def incidents(self, status: Optional[str] = None, limit: int = 100) -> list[Incident]:
        sql = "SELECT incident_json FROM incidents"
        args: list[Any] = []
        if status:
            sql += " WHERE status = ?"; args.append(status)
        sql += " ORDER BY id DESC LIMIT ?"; args.append(limit)
        return [Incident.model_validate_json(r["incident_json"])
                for r in self._db.execute(sql, tuple(args)).fetchall()]

    def open_incident_for(self, agent_id: str, kind: str) -> Optional[Incident]:
        row = self._db.execute(
            "SELECT incident_json FROM incidents WHERE agent_id = ? AND kind = ? "
            "AND status != 'closed' ORDER BY id DESC LIMIT 1", (agent_id, kind)).fetchone()
        return Incident.model_validate_json(row["incident_json"]) if row else None

    # -- accounts / ledger -------------------------------------------------
    def save_account(self, acct: Account) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO accounts (id, name, kind, currency, balance) "
                "VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                "name = excluded.name, kind = excluded.kind, "
                "currency = excluded.currency, balance = excluded.balance",
                (acct.id, acct.name, acct.kind, acct.currency, acct.balance))
            self._commit()

    def accounts(self) -> list[Account]:
        return [Account(**dict(r)) for r in
                self._db.execute("SELECT * FROM accounts ORDER BY kind, id").fetchall()]

    def account(self, account_id: str) -> Optional[Account]:
        row = self._db.execute("SELECT * FROM accounts WHERE id = ?",
                               (account_id,)).fetchone()
        return Account(**dict(row)) if row else None

    def post_ledger_entry(self, entry: LedgerEntry) -> LedgerEntry:
        """Double-entry: one debit, one credit, same amount, one transaction."""
        with self._write_lock:
            cur = self._db.execute(
                "INSERT INTO ledger_entries (at, audit_seq, debit_account, credit_account, "
                "amount_usd, memo) VALUES (?,?,?,?,?,?) RETURNING id",
                (entry.at, entry.audit_seq, entry.debit_account, entry.credit_account,
                 entry.amount_usd, entry.memo))
            entry.id = int(cur.fetchall()[0]["id"])
            self._db.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?",
                             (entry.amount_usd, entry.debit_account))
            self._db.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?",
                             (entry.amount_usd, entry.credit_account))
            self._commit()
        return entry

    def ledger_entries(self, limit: int = 100) -> list[LedgerEntry]:
        return [LedgerEntry(**dict(r)) for r in self._db.execute(
            "SELECT * FROM ledger_entries ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]

    # -- fx ----------------------------------------------------------------
    def save_rate(self, currency: str, usd_per_unit: float) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO fx_rates (currency, usd_per_unit, updated_at) "
                "VALUES (?,?,?) ON CONFLICT(currency) DO UPDATE SET "
                "usd_per_unit = excluded.usd_per_unit, updated_at = excluded.updated_at",
                (currency.upper(), usd_per_unit, time.time()))
            self._commit()

    def load_rates(self) -> dict[str, float]:
        return {r["currency"]: r["usd_per_unit"] for r in
                self._db.execute("SELECT currency, usd_per_unit FROM fx_rates").fetchall()}

    # -- idempotency -------------------------------------------------------
    def find_idempotent(self, request_id: str, agent_id: str) -> Optional[dict]:
        row = self._db.execute(
            "SELECT response_json FROM idempotency WHERE request_id = ? AND agent_id = ?",
            (request_id, agent_id)).fetchone()
        return json.loads(row["response_json"]) if row else None

    def save_idempotent(self, request_id: str, agent_id: str, audit_seq: int,
                        response: dict) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO idempotency (request_id, agent_id, audit_seq, "
                "created_at, response_json) VALUES (?,?,?,?,?) "
                "ON CONFLICT(request_id) DO NOTHING",
                (request_id, agent_id, audit_seq, time.time(), json.dumps(response)))
            self._commit()

    # -- offline grants ----------------------------------------------------
    def save_offline_grant(self, grant_id: str, agent_id: str, grant_json: str,
                           issued_at: float, expires_at: float) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO offline_grants (grant_id, agent_id, grant_json, "
                "issued_at, expires_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(grant_id) DO UPDATE SET agent_id = excluded.agent_id, "
                "grant_json = excluded.grant_json, issued_at = excluded.issued_at, "
                "expires_at = excluded.expires_at",
                (grant_id, agent_id, grant_json, issued_at, expires_at))
            self._commit()

    def offline_grants(self, agent_id: Optional[str] = None) -> list[dict]:
        sql = "SELECT * FROM offline_grants"
        args: list[Any] = []
        if agent_id:
            sql += " WHERE agent_id = ?"; args.append(agent_id)
        sql += " ORDER BY issued_at DESC"
        return [dict(r) for r in self._db.execute(sql, tuple(args)).fetchall()]

    def consume_offline_grant(self, grant_id: str, amount_usd: float) -> None:
        with self._write_lock:
            self._db.execute(
                "UPDATE offline_grants SET consumed_usd = consumed_usd + ?, "
                "consumed_count = consumed_count + 1 WHERE grant_id = ?",
                (amount_usd, grant_id))
            self._commit()

    # -- journeys (durable, replaces the in-memory dict) -------------------
    def save_journey(self, journey_id: str, applicant: str, status: str,
                     journey_json: str, created_at: float, now: float) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO journeys (id, applicant, status, journey_json, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET applicant = excluded.applicant, "
                "status = excluded.status, journey_json = excluded.journey_json, "
                "updated_at = excluded.updated_at",
                (journey_id, applicant, status, journey_json, created_at, now))
            self._commit()

    def load_journey(self, journey_id: str) -> Optional[dict]:
        row = self._db.execute("SELECT * FROM journeys WHERE id = ?",
                               (journey_id,)).fetchone()
        return dict(row) if row else None

    def journeys(self, limit: int = 200) -> list[dict]:
        return [dict(r) for r in self._db.execute(
            "SELECT * FROM journeys ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()]

    def delete_journey(self, journey_id: str) -> None:
        with self._write_lock:
            self._db.execute("DELETE FROM journeys WHERE id = ?", (journey_id,))
            self._commit()

    def oldest_finished_journey(self, statuses: tuple[str, ...]) -> Optional[str]:
        placeholders = ",".join("?" for _ in statuses)
        row = self._db.execute(
            f"SELECT id FROM journeys WHERE status IN ({placeholders}) "
            "ORDER BY created_at ASC LIMIT 1", tuple(statuses)).fetchone()
        return row["id"] if row else None

    def count_active_journeys(self, active_statuses: tuple[str, ...]) -> int:
        placeholders = ",".join("?" for _ in active_statuses)
        row = self._db.execute(
            f"SELECT COUNT(*) AS n FROM journeys WHERE status IN ({placeholders})",
            tuple(active_statuses)).fetchone()
        return row["n"]

    # -- downstream readiness (durable) ------------------------------------
    def mark_downstream(self, subject: str, system: str, ready_at: Optional[float],
                        failed_reason: Optional[str]) -> None:
        with self._write_lock:
            self._db.execute(
                "INSERT INTO downstream_readiness (subject, system, ready_at, failed_reason) "
                "VALUES (?,?,?,?) ON CONFLICT(subject, system) DO UPDATE SET "
                "ready_at = excluded.ready_at, failed_reason = excluded.failed_reason",
                (subject, system, ready_at, failed_reason))
            self._commit()

    def downstream_for(self, subject: str) -> dict[str, dict]:
        return {r["system"]: {"ready_at": r["ready_at"], "failed_reason": r["failed_reason"]}
                for r in self._db.execute(
                    "SELECT system, ready_at, failed_reason FROM downstream_readiness "
                    "WHERE subject = ?", (subject,)).fetchall()}

    def clear_downstream(self, subject: Optional[str] = None) -> None:
        with self._write_lock:
            if subject is None:
                self._db.execute("DELETE FROM downstream_readiness")
            else:
                self._db.execute("DELETE FROM downstream_readiness WHERE subject = ?",
                                 (subject,))
            self._commit()

    # -- agent task queue --------------------------------------------------
    def enqueue_task(self, *, journey_id: str, stage_key: str, agent_id: str,
                     action: str, amount: float, currency: str,
                     counterparty: Optional[str], mcc: Optional[str],
                     params_json: str, now: float) -> int:
        with self._write_lock:
            cur = self._db.execute(
                "INSERT INTO agent_tasks (journey_id, stage_key, agent_id, action, "
                "amount, currency, counterparty, mcc, params_json, status, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?) "
                "RETURNING id",
                (journey_id, stage_key, agent_id, action, amount, currency,
                 counterparty, mcc, params_json, now, now))
            task_id = int(cur.fetchall()[0]["id"])
            self._commit()
        return task_id

    def claim_next_task(self, agent_id: str, worker: str, now: float) -> Optional[dict]:
        """Atomically hand the oldest pending task for this agent to a worker.
        Safe without SKIP LOCKED: every write serializes under the write lock,
        so no two claims can select the same candidate."""
        with self._write_lock:
            row = self._db.execute(
                "SELECT id FROM agent_tasks WHERE agent_id = ? AND status = 'pending' "
                "ORDER BY id ASC LIMIT 1", (agent_id,)).fetchone()
            if row is None:
                return None
            task_id = row["id"]
            self._db.execute(
                "UPDATE agent_tasks SET status = 'claimed', claimed_by = ?, "
                "claimed_at = ?, updated_at = ? WHERE id = ?",
                (worker, now, now, task_id))
            self._commit()
            return self.task(task_id)

    def try_claim_task(self, task_id: int, worker: str, now: float) -> bool:
        """Claim one specific task only if it is still pending. Used by the inline
        fallback so it can never steal a task an external worker already took: the
        conditional UPDATE runs under the write lock, so exactly one claimer wins."""
        with self._write_lock:
            cur = self._db.execute(
                "UPDATE agent_tasks SET status = 'running', claimed_by = ?, "
                "claimed_at = ?, updated_at = ? WHERE id = ? AND status = 'pending'",
                (worker, now, now, task_id))
            self._commit()
            return (getattr(cur, "rowcount", 0) or 0) > 0

    def task(self, task_id: int) -> Optional[dict]:
        row = self._db.execute("SELECT * FROM agent_tasks WHERE id = ?",
                               (task_id,)).fetchone()
        return dict(row) if row else None

    def complete_task(self, task_id: int, *, status: str, decision_seq: Optional[int],
                      outcome: Optional[str], reason: str, agent_reasoning: str,
                      model: str, input_tokens: int, output_tokens: int,
                      token_cost_usd: float, now: float) -> None:
        with self._write_lock:
            self._db.execute(
                "UPDATE agent_tasks SET status = ?, decision_seq = ?, outcome = ?, "
                "reason = ?, agent_reasoning = ?, model = ?, input_tokens = ?, "
                "output_tokens = ?, token_cost_usd = ?, updated_at = ? WHERE id = ?",
                (status, decision_seq, outcome, reason, agent_reasoning, model,
                 input_tokens, output_tokens, token_cost_usd, now, task_id))
            self._commit()

    def tasks_for_journey(self, journey_id: str) -> list[dict]:
        return [dict(r) for r in self._db.execute(
            "SELECT * FROM agent_tasks WHERE journey_id = ? ORDER BY id ASC",
            (journey_id,)).fetchall()]

    def reclaim_stale_tasks(self, older_than: float, now: float) -> int:
        """Return claimed-but-unfinished tasks to the pool. A worker that dies
        mid-task must not strand a journey; the task becomes claimable again."""
        with self._write_lock:
            cur = self._db.execute(
                "UPDATE agent_tasks SET status = 'pending', claimed_by = '', "
                "claimed_at = NULL, updated_at = ? WHERE status IN ('claimed','running') "
                "AND claimed_at < ?", (now, older_than))
            self._commit()
            return getattr(cur, "rowcount", 0) or 0

    # -- demo reset --------------------------------------------------------
    def reset_runtime(self) -> None:
        """Truncate everything that accumulates across rehearsals. Identity,
        policy and config survive; decisions, money and state do not."""
        tables = ["audit", "spend_ledger", "counterparties", "holds", "incidents",
                  "ledger_entries", "revocations", "idempotency",
                  "chain_checkpoints", "offline_grants", "control_state",
                  "journeys", "downstream_readiness", "agent_tasks",
                  "intervention_tickets"]
        with self._write_lock:
            for table in tables:
                self._db.execute(f"DELETE FROM {table}")
            self._commit()

    def close(self) -> None:
        self._db.close()
