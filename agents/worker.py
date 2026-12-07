"""Run one agent worker, for per-process deployment.

Production runs one of these per agent (a Render worker service, a container, a
systemd unit), each with AEGIS_AGENT_TOKEN and optionally ANTHROPIC_API_KEY in
its own environment. Locally, agents/fleet.py runs them all in one process.

    python agents/worker.py servicing-agent
    AEGIS_AGENT_TOKEN=... python agents/worker.py servicing-agent
"""
from __future__ import annotations

import sys

from runtime import AgentWorker, load_token


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit("usage: python agents/worker.py <agent_id>")
    agent_id = sys.argv[1]
    token = load_token(agent_id)
    if not token:
        sys.exit(f"[worker] no token for {agent_id}. Set AEGIS_AGENT_TOKEN or start "
                 "the gateway once so the fleet is seeded.")
    AgentWorker(agent_id, token).run_forever()


if __name__ == "__main__":
    main()
