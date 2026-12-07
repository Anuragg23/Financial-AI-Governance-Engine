"""The agent worker runs real tasks through the real gateway.

These tests drive the actual AgentWorker (deterministic mode, no API key) against
the live app over the TestClient transport: it claims a task, submits the action
to /v1/agent/action, and reports the outcome. This is the end-to-end proof that
the fleet acts over the authenticated boundary rather than in-process.
"""
import sys
import time
from pathlib import Path

import pytest

_AGENTS = Path(__file__).resolve().parent.parent / "agents"
if str(_AGENTS) not in sys.path:
    sys.path.insert(0, str(_AGENTS))

import runtime  # noqa: E402


@pytest.fixture
def worker_env(app_client, agent_tokens, monkeypatch):
    """Point the worker's HTTP calls at relative paths so the TestClient routes
    them, and guarantee deterministic (no-model) behavior."""
    monkeypatch.setattr(runtime, "BASE", "")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    client, main = app_client
    return client, main, agent_tokens


def _enqueue(main, agent_id, action, **kw):
    return main.S.store.enqueue_task(
        journey_id=kw.get("journey_id", ""), stage_key=kw.get("stage_key", "t"),
        agent_id=agent_id, action=action, amount=kw.get("amount", 0.0),
        currency=kw.get("currency", "USD"), counterparty=kw.get("counterparty"),
        mcc=kw.get("mcc"), params_json="{}", now=time.time())


def test_worker_claims_and_allows_a_valid_task(worker_env):
    client, main, tokens = worker_env
    task_id = _enqueue(main, "billpay-agent", "payment.send", amount=100,
                       counterparty="Amex Card Services", mcc="card_statement")
    worker = runtime.AgentWorker("billpay-agent", tokens["billpay-agent"], verbose=False)
    ran = worker.drain(client)
    assert ran == 1
    task = main.S.store.task(task_id)
    assert task["status"] == "allowed"
    assert task["outcome"] == "ALLOW"
    assert task["decision_seq"] is not None
    # The action really went through the gateway: it is in the audit chain.
    assert main.S.audit.record(task["decision_seq"]).action == "payment.send"


def test_worker_reports_a_governed_denial(worker_env):
    client, main, tokens = worker_env
    # A payee that is not on the billpay allowlist: the gateway denies, and the
    # worker records that denial against its task rather than crashing.
    task_id = _enqueue(main, "billpay-agent", "payment.send", amount=100,
                       counterparty="ShellCo-LLC", mcc="card_statement")
    worker = runtime.AgentWorker("billpay-agent", tokens["billpay-agent"], verbose=False)
    worker.drain(client)
    task = main.S.store.task(task_id)
    assert task["status"] == "denied"
    assert task["outcome"] == "DENY"


def test_a_worker_cannot_claim_another_agents_task(worker_env):
    client, main, tokens = worker_env
    _enqueue(main, "dispute-agent", "dispute.file")
    # The servicing agent's worker drains its own queue and finds nothing: the
    # claim is filtered by the token-derived identity.
    worker = runtime.AgentWorker("servicing-agent", tokens["servicing-agent"],
                                 verbose=False)
    assert worker.drain(client) == 0


def test_worker_records_reasoning_on_the_task(worker_env):
    client, main, tokens = worker_env
    task_id = _enqueue(main, "billpay-agent", "payment.send", amount=50,
                       counterparty="Amex Card Services", mcc="card_statement")
    worker = runtime.AgentWorker("billpay-agent", tokens["billpay-agent"], verbose=False)
    worker.drain(client)
    task = main.S.store.task(task_id)
    assert task["agent_reasoning"]          # the deterministic rationale is stored
    assert task["claimed_by"] == "worker:billpay-agent"
