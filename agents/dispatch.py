"""Aegis Safety Dispatch — the operator console for stopped pipelines, in a terminal.

A pipeline that hands control to a human is only as good as the surface the
human answers on. This is that surface, kept deliberately small: it shows the
queue, it prints the frozen context behind one ticket, and it submits a verdict.
It is also the reference implementation of the protocol — everything here goes
through the same authenticated endpoints and the same published input schema a
web console or a pager integration would use, so if this works, they work.

    python agents/dispatch.py list
    python agents/dispatch.py show itk-1a2b3c4d
    python agents/dispatch.py watch
    python agents/dispatch.py resolve itk-1a2b3c4d APPROVE --notes "verified with risk"
    python agents/dispatch.py resolve itk-1a2b3c4d CORRECT_AND_RETRY \\
        --hint "The payee is Amex Card Services, not the applicant."
    python agents/dispatch.py resolve itk-1a2b3c4d OVERRIDE --amount 5000 \\
        --notes "released at the amount the invoice actually supports"

Credentials come from the environment (AEGIS_OPERATOR / AEGIS_OPERATOR_PASSWORD)
or --user/--password. Resolving needs the approval permission; EMERGENCY_STOP
additionally needs the fleet-operator permission, and the server enforces both —
this client only reports what it is told.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Optional

import httpx

BASE = os.environ.get("AEGIS_BASE_URL", "http://127.0.0.1:8000").rstrip("/")

VERDICTS = ("APPROVE", "OVERRIDE", "CORRECT_AND_RETRY", "ABORT", "EMERGENCY_STOP")

_DIM = "\033[2m"
_BOLD = "\033[1m"
_RESET = "\033[0m"
_TONE = {"critical": "\033[91m", "high": "\033[93m"}
_VERDICT_TONE = {"APPROVE": "\033[92m", "OVERRIDE": "\033[96m",
                 "CORRECT_AND_RETRY": "\033[93m", "ABORT": "\033[91m",
                 "EMERGENCY_STOP": "\033[91m"}


def login(client: httpx.Client, user: str, password: str) -> dict[str, str]:
    r = client.post(f"{BASE}/auth/login", json={"username": user, "password": password})
    if r.status_code != 200:
        sys.exit(f"[dispatch] login failed for '{user}': HTTP {r.status_code} {r.text[:200]}")
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _get(client: httpx.Client, headers: dict, path: str) -> dict:
    r = client.get(f"{BASE}{path}", headers=headers)
    if r.status_code != 200:
        sys.exit(f"[dispatch] GET {path}: HTTP {r.status_code} {r.text[:300]}")
    return r.json()


def _age(ts: Optional[float]) -> str:
    if not ts:
        return "-"
    secs = max(0.0, time.time() - ts)
    if secs < 90:
        return f"{secs:.0f}s"
    return f"{secs / 60:.0f}m"


def _countdown(expires_at: Optional[float]) -> str:
    if not expires_at:
        return "-"
    left = expires_at - time.time()
    return "EXPIRED" if left <= 0 else (f"{left:.0f}s" if left < 90 else f"{left / 60:.0f}m")


# --------------------------------------------------------------------------
# The queue
# --------------------------------------------------------------------------
def cmd_list(client: httpx.Client, headers: dict, args) -> int:
    data = _get(client, headers, "/admin/interventions")
    persona = data.get("persona") or {}
    tickets = data.get("open") or []
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    print(f"\n{_BOLD}{persona.get('role', 'Aegis Safety Dispatch')}{_RESET}")
    print(f"{_DIM}{persona.get('mandate', '')}{_RESET}\n")
    if not tickets:
        print("  No pipeline is waiting on a human. Nothing to triage.\n")
        return 0
    print(f"  {'TICKET':<18} {'TRIGGER':<20} {'AGENT':<19} {'STAGE':<15} "
          f"{'HELD':>6} {'TTL':>8}")
    print(f"  {'-' * 18} {'-' * 20} {'-' * 19} {'-' * 15} {'-' * 6} {'-' * 8}")
    for t in tickets:
        tone = _TONE.get(t.get("severity", ""), "")
        print(f"  {t['ticket_id']:<18} {tone}{t['trigger']:<20}{_RESET} "
              f"{t.get('agent_id', ''):<19} {(t.get('stage') or '-'):<15} "
              f"{_age(t.get('timestamp')):>6} {_countdown(t.get('expires_at')):>8}")
    print(f"\n  {len(tickets)} waiting. `show <ticket>` for the full context.\n")
    return 0


def cmd_watch(client: httpx.Client, headers: dict, args) -> int:
    """Poll the queue and announce new tickets. The blocking listener, for an
    operator who wants a terminal open rather than a dashboard."""
    seen: set[str] = set()
    print(f"{_BOLD}Aegis Safety Dispatch{_RESET} - watching {BASE} "
          f"(every {args.interval:.0f}s, Ctrl-C to stop)\n")
    try:
        while True:
            for t in _get(client, headers, "/admin/interventions").get("open", []):
                if t["ticket_id"] in seen:
                    continue
                seen.add(t["ticket_id"])
                tone = _TONE.get(t.get("severity", ""), "")
                print(f"{tone}[HANDOFF]{_RESET} {t['ticket_id']} {t['trigger']} "
                      f"| {t.get('agent_id')} | {t.get('action')} "
                      f"| {t.get('trigger_reason', '')[:110]}", flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n[dispatch] stopped watching.")
    return 0


# --------------------------------------------------------------------------
# One ticket, in full
# --------------------------------------------------------------------------
def cmd_show(client: httpx.Client, headers: dict, args) -> int:
    ticket = _get(client, headers, f"/admin/interventions/{args.ticket_id}")
    if args.json:
        print(json.dumps(ticket, indent=2))
        return 0
    snap = ticket.get("snapshot") or {}
    tone = _TONE.get(ticket.get("severity", ""), "")

    print(f"\n{_BOLD}{ticket['ticket_id']}{_RESET}  {tone}{ticket['trigger']}{_RESET}"
          f"  {_DIM}opened {_age(ticket.get('timestamp'))} ago, "
          f"expires in {_countdown(ticket.get('expires_at'))}{_RESET}")
    print(f"  {ticket.get('trigger_reason', '')}\n")

    print(f"{_BOLD}  Frozen state{_RESET}")
    print(f"    pipeline    {snap.get('pipeline_id') or '-'}"
          f"   stage {snap.get('stage_key') or '-'} "
          f"({snap.get('stage_label') or '-'}), attempt {snap.get('attempt')}")
    print(f"    agent       {snap.get('agent_id')} - {snap.get('agent_role') or '-'}")
    amount = snap.get("amount") or 0.0
    print(f"    action      {snap.get('action')}"
          + (f"  {amount:,.2f} {snap.get('currency')}" if amount else "")
          + (f" -> {snap['counterparty']}" if snap.get("counterparty") else ""))
    conf = snap.get("confidence")
    print(f"    confidence  {conf if conf is not None else 'not reported'}"
          f"   risk {snap.get('risk_score')}"
          + (f"   hold seq {ticket['hold_seq']}" if ticket.get("hold_seq") else ""))
    if snap.get("hazard_note"):
        print(f"    hazard      {snap['hazard_note']}")

    failed = [c for c in snap.get("checks", []) if not c.get("passed")]
    if failed:
        print(f"\n{_BOLD}  Controls that did not pass{_RESET}")
        for c in failed:
            print(f"    - {c['name']}: {c.get('detail', '')[:110]}")
    if snap.get("risk_factors"):
        print(f"\n{_BOLD}  Risk factors{_RESET}")
        for f in snap["risk_factors"]:
            print(f"    +{f.get('points')} {f.get('name')}: {str(f.get('detail'))[:100]}")
    if snap.get("reasoning_trace"):
        print(f"\n{_BOLD}  What the agents said on the way here{_RESET}")
        for r in snap["reasoning_trace"]:
            print(f"    {_DIM}{r.get('stage') or '-':<14}{_RESET} "
                  f"{r.get('agent_id')}: {str(r.get('reasoning'))[:100]}")
    if snap.get("references"):
        print(f"\n{_BOLD}  References{_RESET}")
        for ref in snap["references"]:
            print(f"    {ref.get('label')}: {BASE}{ref.get('href')}")

    print(f"\n{_BOLD}  Recommended actions{_RESET}")
    for rec in ticket.get("recommendations", []):
        mark = " (recommended)" if rec.get("recommended") else ""
        colour = _VERDICT_TONE.get(rec["verdict"], "")
        print(f"    {colour}{rec['verdict']}{_RESET}{mark} - {rec.get('label')}")
        print(f"      {_DIM}{rec.get('detail', '')}{_RESET}")
    print(f"\n  {_DIM}Answer with: python agents/dispatch.py resolve "
          f"{ticket['ticket_id']} <VERDICT>{_RESET}\n")
    return 0


def cmd_schema(client: httpx.Client, headers: dict, args) -> int:
    """The contract an operator interface must satisfy, straight off the ticket."""
    ticket = _get(client, headers, f"/admin/interventions/{args.ticket_id}")
    print(json.dumps(ticket.get("input_schema", {}), indent=2))
    return 0


# --------------------------------------------------------------------------
# The verdict
# --------------------------------------------------------------------------
def cmd_resolve(client: httpx.Client, headers: dict, args) -> int:
    verdict = args.verdict.upper()
    if verdict not in VERDICTS:
        sys.exit(f"[dispatch] unknown verdict '{args.verdict}'. One of: {', '.join(VERDICTS)}")
    params = {k: v for k, v in (("amount", args.amount), ("currency", args.currency),
                                ("counterparty", args.counterparty), ("mcc", args.mcc))
              if v is not None}
    body = {"verdict": verdict, "notes": args.notes, "hint": args.hint, "params": params}

    if verdict == "EMERGENCY_STOP" and not args.yes:
        print(f"{_TONE['critical']}EMERGENCY_STOP halts every agent in the fleet, "
              f"not just this pipeline.{_RESET}")
        if input("  Type 'halt the fleet' to confirm: ").strip() != "halt the fleet":
            print("[dispatch] not confirmed; nothing was sent.")
            return 1

    r = client.post(f"{BASE}/admin/interventions/{args.ticket_id}/resolve",
                    headers=headers, json=body)
    if r.status_code == 422:
        # The published schema rejected this body. Say so precisely: the whole
        # point of shipping the schema is that a bad verdict fails here rather
        # than halfway through a pipeline.
        sys.exit(f"[dispatch] the resolution did not satisfy the ticket's input "
                 f"schema:\n{json.dumps(r.json(), indent=2)}")
    if r.status_code != 200:
        sys.exit(f"[dispatch] HTTP {r.status_code}: {r.text[:400]}")

    out = r.json()
    colour = _VERDICT_TONE.get(verdict, "")
    print(f"\n  {colour}{verdict}{_RESET} recorded on {out['ticket_id']} "
          f"after {out.get('held_seconds', 0):.1f}s held.")
    if out.get("applied_deltas"):
        print(f"  Released with: " + ", ".join(
            f"{k}={v}" for k, v in sorted(out["applied_deltas"].items())))
    if out.get("effect_outcome"):
        print(f"  Gateway: {out['effect_outcome']} - {out.get('effect_reason', '')[:160]}")
    print(f"  {_DIM}The pipeline resumes on its next poll.{_RESET}\n")
    return 0


def cmd_telemetry(client: httpx.Client, headers: dict, args) -> int:
    data = _get(client, headers, "/admin/interventions/telemetry")
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    hold = data.get("hold_seconds") or {}
    print(f"\n{_BOLD}  Handoff telemetry{_RESET}")
    print(f"    {data['total']} tickets - {data['open']} open, "
          f"{data['resolved']} resolved, {data['expired']} expired unanswered")
    print(f"    time held: mean {hold.get('mean', 0):.1f}s, "
          f"p50 {hold.get('p50', 0):.1f}s, max {hold.get('max', 0):.1f}s")
    for title, key in (("by trigger", "by_trigger"), ("by verdict", "by_verdict"),
                       ("by operator", "by_operator")):
        rows = data.get(key) or {}
        if rows:
            print(f"    {title}: " + ", ".join(f"{k}={v}" for k, v in sorted(rows.items())))
    print()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="dispatch", description="Aegis Safety Dispatch & Tactical Supervisor console.")
    p.add_argument("--user", default=os.environ.get("AEGIS_OPERATOR", "approver"))
    p.add_argument("--password", default=os.environ.get("AEGIS_OPERATOR_PASSWORD", ""))
    sub = p.add_subparsers(dest="command", required=True)

    ls = sub.add_parser("list", help="the open handoff queue")
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(fn=cmd_list)

    watch = sub.add_parser("watch", help="block and announce new handoffs as they open")
    watch.add_argument("--interval", type=float, default=2.0)
    watch.set_defaults(fn=cmd_watch)

    show = sub.add_parser("show", help="the full frozen context behind one ticket")
    show.add_argument("ticket_id")
    show.add_argument("--json", action="store_true")
    show.set_defaults(fn=cmd_show)

    schema = sub.add_parser("schema", help="the required input schema for a decision")
    schema.add_argument("ticket_id")
    schema.set_defaults(fn=cmd_schema)

    res = sub.add_parser("resolve", help="submit a verdict")
    res.add_argument("ticket_id")
    res.add_argument("verdict", help=" | ".join(VERDICTS))
    res.add_argument("--notes", default="", help="why. This is what the auditor reads.")
    res.add_argument("--hint", default="", help="CORRECT_AND_RETRY: context for the agent")
    res.add_argument("--amount", type=float, default=None, help="OVERRIDE: new amount")
    res.add_argument("--currency", default=None, help="OVERRIDE: new currency")
    res.add_argument("--counterparty", default=None, help="OVERRIDE: new payee")
    res.add_argument("--mcc", default=None, help="OVERRIDE: new merchant category")
    res.add_argument("--yes", action="store_true", help="skip the EMERGENCY_STOP prompt")
    res.set_defaults(fn=cmd_resolve)

    tel = sub.add_parser("telemetry", help="how the handoff layer is performing")
    tel.add_argument("--json", action="store_true")
    tel.set_defaults(fn=cmd_telemetry)
    return p


def main() -> None:
    args = build_parser().parse_args()
    if not args.password:
        sys.exit("[dispatch] no operator password. Set AEGIS_OPERATOR_PASSWORD "
                 "or pass --password.")
    with httpx.Client(timeout=30) as client:
        headers = login(client, args.user, args.password)
        sys.exit(args.fn(client, headers, args))


if __name__ == "__main__":
    main()
