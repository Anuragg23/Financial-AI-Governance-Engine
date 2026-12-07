"""Launch the whole agent fleet as real worker processes.

Each of the six journey agents (plus payroll) gets its own worker thread, each
holding that agent's own token, each claiming and running its own tasks. Start
this alongside the gateway and then drive traffic from the customer screen at
/journey: the workers pick up every stage and act, and the back-end console
shows their decisions land in real time. This is the two-screen live demo.

    python agents/fleet.py

With ANTHROPIC_API_KEY set, the workers reason with Claude and their token spend
feeds the economics panel. Without it they act deterministically, so the demo
still runs on a laptop with no key and no network to the model.
"""
from __future__ import annotations

import sys
import threading

from runtime import AgentWorker, load_token

FLEET = ["application-agent", "decisioning-agent", "fulfillment-agent",
         "servicing-agent", "billpay-agent", "dispute-agent", "payroll-agent"]


def main() -> None:
    workers = []
    for agent_id in FLEET:
        token = load_token(agent_id)
        if not token:
            print(f"[fleet] no token for {agent_id}; start the gateway once so the "
                  "fleet is seeded, or inject AEGIS_AGENT_TOKEN.", file=sys.stderr)
            continue
        workers.append(AgentWorker(agent_id, token))

    if not workers:
        sys.exit("[fleet] no agents could authenticate; nothing to run.")

    print(f"[fleet] starting {len(workers)} workers. Drive the journey at /journey.\n")
    threads = [threading.Thread(target=w.run_forever, daemon=True) for w in workers]
    for t in threads:
        t.start()
    try:
        while True:
            for t in threads:
                t.join(timeout=1.0)
    except KeyboardInterrupt:
        print("\n[fleet] shutting down.")


if __name__ == "__main__":
    main()
