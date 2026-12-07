"""The agent worker runtime: a real process that reasons and acts.

Each worker holds one agent's bearer token and does one thing in a loop: claim a
task assigned to that agent, decide how to carry it out, submit the action to the
Aegis gateway over authenticated HTTP, and report the result. Nothing here can
touch a payment rail or the database directly. The only capability a worker has
is to ask the gateway to allow an action, and the gateway governs that ask the
same way for every agent.

Two reasoning modes, chosen by whether a key is present:

* **With ANTHROPIC_API_KEY**, the worker runs a Claude tool-use turn. The model
  is given the agent's role and the task, and calls a single `submit_action`
  tool with the amount, counterparty, MCC and a one-line rationale. The action
  itself and the journey it belongs to are fixed by the task, so the model
  governs the parameters, not the identity. Real tokens are spent and reported,
  which is what makes the economics panel measured rather than modeled.
* **Without a key**, the worker acts deterministically from the task's declared
  parameters. Same code path into the gateway, so a laptop with no key still
  runs the whole fleet.

This module is intentionally free of any backend import: a worker is a client,
and it only ever speaks the HTTP the gateway exposes.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Optional

import httpx

BASE = os.environ.get("AEGIS_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
MODEL = os.environ.get("AEGIS_AGENT_MODEL", "claude-sonnet-5")
TOKENS_FILE = Path(__file__).resolve().parent.parent / "backend" / "agent_tokens.json"

_COLOR = {"ALLOW": "\033[92m", "DENY": "\033[91m", "HOLD": "\033[93m"}
_RESET = "\033[0m"

# What each agent is, in its own words. Grounds the model so its rationale is the
# agent's, not a generic assistant's. Kept short on purpose: the governance, not
# the prose, is the product.
ROLES: dict[str, str] = {
    "application-agent": "You are the Application Intake agent for an Amex card. "
        "You verify identity, pull the credit bureau file and screen for fraud. "
        "You hold no authority to grant credit.",
    "decisioning-agent": "You are the Credit Decisioning agent. You approve or "
        "decline an application and set the credit line. You never screen the "
        "applicant you decide on.",
    "fulfillment-agent": "You are the Card Fulfillment agent. You issue the card "
        "and provision every downstream system, then activate the card only once "
        "all of them are ready. You move no money.",
    "servicing-agent": "You are the Customer Servicing agent. You answer the "
        "cardmember, enrol autopay and issue small goodwill credits within a "
        "tight ceiling.",
    "billpay-agent": "You are the Bill Pay agent. You pay the cardmember's "
        "statement and recurring vendor invoices to approved payees only.",
    "dispute-agent": "You are the Dispute Resolution agent. You file chargebacks "
        "and issue provisional credit while a dispute is investigated.",
    "payroll-agent": "You are the Payroll agent. You disburse employee payroll on "
        "schedule on the corporate-card track.",
}

SUBMIT_TOOL = {
    "name": "submit_action",
    "description": "Submit the assigned action to the Aegis governance gateway. "
                   "The action type and the customer are fixed by your task; you "
                   "choose the amount, counterparty and merchant category where "
                   "the task leaves them open, and give a one-line rationale. "
                   "Report your confidence honestly: a low score routes the step "
                   "to a human supervisor, which is a correct outcome and not a "
                   "failure. Guessing confidently is the expensive mistake.",
    "input_schema": {
        "type": "object",
        "properties": {
            "amount": {"type": "number", "description": "USD amount, 0 for non-money actions."},
            "counterparty": {"type": ["string", "null"]},
            "mcc": {"type": ["string", "null"], "description": "Merchant category code."},
            "rationale": {"type": "string", "description": "One line: why this is correct."},
            "confidence": {
                "type": "number", "minimum": 0, "maximum": 1,
                "description": "How confident you are that these parameters are "
                               "correct for this task, 0 to 1. Below the fleet's "
                               "floor this step is handed to a human supervisor "
                               "with your reasoning attached.",
            },
            "hazard": {
                "type": "string",
                "description": "Leave empty unless something about this task is "
                               "ambiguous or looks unsafe. Anything you write here "
                               "stops the step and escalates it to a human, so use "
                               "it when you mean it.",
            },
        },
        "required": ["rationale", "confidence"],
    },
}


def load_token(agent_id: str) -> Optional[str]:
    """A worker's own token, from the environment first (production injects it),
    then the local dev tokens file. Never printed."""
    env = os.environ.get("AEGIS_AGENT_TOKEN")
    if env:
        return env
    if TOKENS_FILE.exists():
        try:
            return json.loads(TOKENS_FILE.read_text()).get(agent_id)
        except (json.JSONDecodeError, OSError):
            return None
    return None


class AgentWorker:
    def __init__(self, agent_id: str, token: str, *, model: str = MODEL,
                 verbose: bool = True):
        self.agent_id = agent_id
        self.token = token
        self.model = model
        self.verbose = verbose
        self._anthropic = _make_anthropic()

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    # -- the loop ----------------------------------------------------------
    def run_forever(self, poll_seconds: float = 0.5) -> None:
        if self.verbose:
            brain = "Claude " + self.model if self._anthropic else "deterministic"
            print(f"[worker:{self.agent_id}] up ({brain}) -> {BASE}", flush=True)
        with httpx.Client(timeout=30) as client:
            while True:
                try:
                    task = self._claim(client)
                except httpx.HTTPError as exc:
                    print(f"[worker:{self.agent_id}] gateway unreachable: {exc}",
                          file=sys.stderr, flush=True)
                    time.sleep(2.0)
                    continue
                if task is None:
                    time.sleep(poll_seconds)
                    continue
                self._handle(client, task)

    def drain(self, client: httpx.Client, max_tasks: int = 100) -> int:
        """Claim and run every currently-available task, then stop. Used by the
        fleet launcher and tests to run a bounded batch."""
        done = 0
        while done < max_tasks:
            task = self._claim(client)
            if task is None:
                break
            self._handle(client, task)
            done += 1
        return done

    # -- steps -------------------------------------------------------------
    def _claim(self, client: httpx.Client) -> Optional[dict]:
        r = client.post(f"{BASE}/v1/agent/tasks/claim", headers=self.headers)
        r.raise_for_status()
        return r.json().get("task")

    def _handle(self, client: httpx.Client, task: dict) -> None:
        params, reasoning, usage = self._decide(task)
        decision = self._submit(client, task, params, usage)
        self._report(client, task, decision, reasoning, usage)
        if self.verbose:
            self._show(task, decision, reasoning)

    def _decide(self, task: dict) -> tuple[dict, str, dict]:
        """Choose the action parameters. Claude when a key is present, otherwise
        the task's own declared values. Returns (params, rationale, usage)."""
        default = {"amount": task.get("amount", 0.0),
                   "counterparty": task.get("counterparty"),
                   "mcc": task.get("mcc")}
        if self._anthropic is None:
            return default, "Deterministic worker: submitted the assigned action as specified.", {}
        try:
            return self._decide_with_claude(task, default)
        except Exception as exc:                 # a model hiccup must not strand a task
            print(f"[worker:{self.agent_id}] model error, acting deterministically: {exc}",
                  file=sys.stderr, flush=True)
            return default, "Model unavailable; submitted the assigned action as specified.", {}

    def _decide_with_claude(self, task: dict, default: dict) -> tuple[dict, str, dict]:
        role = ROLES.get(self.agent_id, f"You are the {self.agent_id}.")
        prompt = _task_prompt(task)
        resp = self._anthropic.messages.create(
            model=self.model, max_tokens=400, system=role,
            tools=[SUBMIT_TOOL], tool_choice={"type": "tool", "name": "submit_action"},
            messages=[{"role": "user", "content": prompt}])
        usage = {"model": self.model,
                 "input_tokens": getattr(resp.usage, "input_tokens", 0),
                 "output_tokens": getattr(resp.usage, "output_tokens", 0)}
        params = dict(default)
        rationale = ""
        for block in resp.content:
            if getattr(block, "type", "") == "tool_use":
                data = block.input or {}
                if "amount" in data and data["amount"] is not None:
                    params["amount"] = float(data["amount"])
                if "counterparty" in data:
                    params["counterparty"] = data["counterparty"]
                if "mcc" in data:
                    params["mcc"] = data["mcc"]
                if data.get("confidence") is not None:
                    try:
                        params["confidence"] = min(1.0, max(0.0, float(data["confidence"])))
                    except (TypeError, ValueError):
                        pass          # an unparseable score is no score, not zero
                if str(data.get("hazard", "")).strip():
                    params["hazard"] = str(data["hazard"]).strip()[:400]
                rationale = str(data.get("rationale", "")).strip()
        return params, rationale or "Submitted after review.", usage

    def _submit(self, client: httpx.Client, task: dict, params: dict,
                usage: dict) -> dict:
        metadata = {"journey_id": task.get("journey_id") or "",
                    "applicant": task.get("applicant") or ""}
        if task.get("system"):
            metadata["system"] = task["system"]
        if usage:
            metadata["telemetry"] = usage       # priced into economics by the gateway
        # The agent's own read on its work. The gateway's intervention engine
        # decides what to do with it; the worker only reports it. A worker with
        # no model reports nothing rather than a fabricated 1.0, because absent
        # and certain are not the same claim.
        if params.get("confidence") is not None:
            metadata["confidence"] = params["confidence"]
        if params.get("hazard"):
            metadata["hazard_note"] = params["hazard"]
        body = {"action": task["action"], "amount": params.get("amount") or 0.0,
                "counterparty": params.get("counterparty"), "mcc": params.get("mcc"),
                "currency": task.get("currency", "USD"), "metadata": metadata}
        r = client.post(f"{BASE}/v1/agent/action", headers=self.headers, json=body)
        if r.status_code in (401, 403, 422, 429):
            return {"outcome": "DENY", "seq": None,
                    "reason": f"HTTP {r.status_code}: {r.text[:160]}"}
        r.raise_for_status()
        return r.json()

    def _report(self, client: httpx.Client, task: dict, decision: dict,
                reasoning: str, usage: dict) -> None:
        client.post(f"{BASE}/v1/agent/tasks/{task['task_id']}/complete",
                    headers=self.headers, json={
                        "decision_seq": decision.get("seq"),
                        "outcome": decision.get("outcome"),
                        "reason": decision.get("reason", ""),
                        "reasoning": reasoning,
                        "model": usage.get("model", ""),
                        "input_tokens": usage.get("input_tokens", 0),
                        "output_tokens": usage.get("output_tokens", 0)})

    def _show(self, task: dict, decision: dict, reasoning: str) -> None:
        outcome = decision.get("outcome", "?")
        c = _COLOR.get(outcome, "")
        print(f"  {c}{outcome:5}{_RESET} | {self.agent_id:18} | {task['action']:18} "
              f"| {reasoning}", flush=True)


def _task_prompt(task: dict) -> str:
    lines = [f"Task: perform `{task['action']}` for applicant "
             f"\"{task.get('applicant') or 'the customer'}\"."]
    if task.get("amount"):
        lines.append(f"Suggested amount: {task['amount']:,.2f} {task.get('currency', 'USD')}.")
    if task.get("counterparty"):
        lines.append(f"Counterparty: {task['counterparty']}.")
    if task.get("mcc"):
        lines.append(f"Merchant category: {task['mcc']}.")
    if task.get("system"):
        lines.append(f"Downstream system to provision: {task['system']}.")
    # A retry after a human intervened. This is the whole point of
    # CORRECT_AND_RETRY: the agent runs the step again knowing something it did
    # not know the first time, rather than repeating the attempt that stopped.
    # It is a supervisor's correction about *this* task, so it may narrow what
    # the agent does — it can never widen the agent's authority, because the
    # gateway enforces that independently of anything in this prompt.
    if task.get("instruction"):
        lines.append(
            "A human supervisor reviewed your previous attempt at this step and "
            f"returned this correction: \"{task['instruction']}\". Take it into "
            "account, and say in your rationale how it changed what you submitted.")
    lines.append("Submit the action with submit_action. Keep amounts and payees "
                 "within your normal authority; the gateway enforces the limits.")
    return " ".join(lines)


def _make_anthropic():
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic
        return anthropic.Anthropic()
    except Exception as exc:                      # SDK missing or misconfigured
        print(f"[worker] Anthropic SDK unavailable, running deterministically: {exc}",
              file=sys.stderr, flush=True)
        return None
