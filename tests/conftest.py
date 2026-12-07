"""Shared fixtures.

The database path is redirected before any Aegis module is imported, so tests
never touch the demo database that the console and the agent scripts use.
"""
import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="aegis-tests-"))
os.environ["AEGIS_DB"] = str(_TMP / "test.db")
os.environ.setdefault("AEGIS_SECRET", "test-pepper")
# Pin the rest of the environment so a developer's .env can never leak into the
# suite: an empty AEGIS_DATABASE_URL falls back to the AEGIS_DB temp file above
# (tests must not hit a real Postgres), and demo mode stays available because
# the scenario suite exercises the rehearsal endpoints.
os.environ["AEGIS_DATABASE_URL"] = ""
os.environ["AEGIS_ENV"] = "dev"
os.environ["AEGIS_DEMO_MODE"] = "1"

import pytest  # noqa: E402

import auth as auth_mod  # noqa: E402
from audit import AuditLog  # noqa: E402
from control import ControlPlane  # noqa: E402
from fx import FXTable  # noqa: E402
from gateway import Gateway  # noqa: E402
from incidents import IncidentEngine  # noqa: E402
from ledger import Ledger  # noqa: E402
from models import ActionRequest, GovernanceConfig  # noqa: E402
from seed import seed_accounts, seed_config, seed_policies  # noqa: E402
from spend import SpendTracker  # noqa: E402
from store import Store  # noqa: E402


def build_gateway(db_path=":memory:", fleet_cap=3_000_000, threshold=None, hitl=True,
                  economics=None, **config_kw):
    """A complete, wired gateway on its own database.

    `threshold` defaults to the shipped value rather than a literal, so the
    suite exercises the configuration the server actually runs. A test that
    needs a specific threshold still passes one explicitly."""
    threshold = seed_config().risk_threshold if threshold is None else threshold
    store = Store(db_path)
    policies = {p.agent_id: p for p in seed_policies()}
    if store.is_empty():
        for p in policies.values():
            store.save_policy(p)
        for acct in seed_accounts():
            store.save_account(acct)
    else:
        policies = store.load_policies()
    config = GovernanceConfig(fleet_daily_cap=fleet_cap, risk_threshold=threshold,
                              hitl_enabled=hitl, **config_kw)
    store.save_config(config)
    control = ControlPlane(store)
    spend = SpendTracker(config.fleet_daily_cap, store)
    audit = AuditLog(store)
    ledger = Ledger(store)
    incidents = IncidentEngine(store, control, audit, config)
    if economics is not None:
        # A restart rebuilds the tallies from the chain, so a gateway pointed at
        # an existing database starts with the economics that database implies.
        economics.rebuild(audit.query(limit=200_000))
    return Gateway(policies=policies, spend=spend, control=control, audit=audit,
                   config=config, store=store, fx=FXTable(), ledger=ledger,
                   incidents=incidents, economics=economics)


def req(agent_id, action, **kw):
    return ActionRequest(agent_id=agent_id, action=action, **kw)


@pytest.fixture
def gw():
    return build_gateway()


@pytest.fixture
def tmp_db(tmp_path):
    return str(tmp_path / "aegis-restart.db")


@pytest.fixture(scope="session")
def app_client():
    """A live app with seeded operators and agent tokens."""
    from fastapi.testclient import TestClient
    import main

    from store import DEFAULT_DB
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(DEFAULT_DB) + suffix)
        if p.exists():
            p.unlink()
    with TestClient(main.app) as client:
        yield client, main


@pytest.fixture
def agent_tokens(app_client):
    from seed import load_agent_tokens
    return load_agent_tokens()


def login(client, username, password):
    r = client.post("/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}
