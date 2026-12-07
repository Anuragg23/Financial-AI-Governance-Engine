"""The agent task queue: how work reaches the fleet.

The journey engine no longer calls the gateway itself. It enqueues a task per
stage, and an agent worker claims that task, decides how to act, and submits the
action back through the same authenticated `/v1/agent/action` endpoint every
other agent uses. The engine then advances by observing the outcome the worker
recorded. This is what makes the agents real actors over a network boundary
rather than functions the server calls on its own thread.

Two executors consume the same queue:

* **External workers** (`agents/worker.py`), one process per agent, each holding
  that agent's bearer token and, when a key is present, reasoning with a Claude
  model about the task before submitting. This is the production shape and the
  live-demo shape: the back-end screen shows their decisions landing.
* **The inline fallback**, used only when no worker claims a task within a short
  grace window. It runs the action in-process so a rehearsal with no workers, or
  a venue with no network, still tells the whole story. It is off the moment a
  real worker is present, and the console labels which executor acted.

Task states: pending -> claimed -> running -> (allowed | held | denied | error).
`held` is terminal for the task; the HOLD's own lifecycle then lives on the
gateway, and the journey waits on it exactly as before.
"""
from __future__ import annotations

import json
from typing import Optional

from models import ActionRequest

TERMINAL = {"allowed", "held", "denied", "error"}
OUTCOME_TO_STATUS = {"ALLOW": "allowed", "HOLD": "held", "DENY": "denied"}


def request_from_task(task: dict, agent_id: str) -> ActionRequest:
    """Build the enforcement request a worker submits for a claimed task. The
    action, journey and readiness subject are fixed by the task; the agent
    supplies its reasoning and may vary amount/counterparty within its grant,
    which is exactly the surface the gateway governs."""
    params = _params(task)
    metadata = {"journey_id": task.get("journey_id") or "",
                "applicant": params.get("applicant", "")}
    if params.get("system"):
        metadata["system"] = params["system"]
    return ActionRequest(
        agent_id=agent_id, action=task["action"],
        amount=float(task.get("amount") or 0.0),
        currency=task.get("currency") or "USD",
        counterparty=task.get("counterparty"), mcc=task.get("mcc"),
        metadata=metadata)


def _params(task: dict) -> dict:
    raw = task.get("params_json") or "{}"
    try:
        return json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (json.JSONDecodeError, TypeError):
        return {}


def public_task(task: dict) -> dict:
    """The worker-facing view of a task. Only what the agent needs to act: no
    internal ids beyond its own task handle, no other agents' work."""
    params = _params(task)
    return {
        "task_id": task["id"],
        "journey_id": task.get("journey_id") or "",
        "stage_key": task.get("stage_key") or "",
        "agent_id": task["agent_id"],
        "action": task["action"],
        "amount": float(task.get("amount") or 0.0),
        "currency": task.get("currency") or "USD",
        "counterparty": task.get("counterparty"),
        "mcc": task.get("mcc"),
        "applicant": params.get("applicant", ""),
        "system": params.get("system"),
        "instruction": params.get("instruction", ""),
    }
