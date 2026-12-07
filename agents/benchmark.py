"""Latency + throughput benchmark for the governance layer.

Answers the challenge's "low-latency impact on agent operations" directly:
how much overhead does routing every action through the PEP add?

Uses the zero-value heartbeat agent so we measure the FULL allow-path pipeline
(all six stages incl. reserve) without tripping caps or velocity. Reports both
server-side decision time (pure enforcement cost) and client round-trip, plus a
concurrent throughput number. Writes docs/benchmark-results.json for the deck.

    python agents/benchmark.py
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import httpx

from _client import _headers

BASE = "http://127.0.0.1:8000"
AGENT = {"agent_id": "heartbeat-agent", "action": "noop.ping", "amount": 0}
HEADERS = _headers("heartbeat-agent")
OUT = Path(__file__).resolve().parent.parent / "docs" / "benchmark-results.json"


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(round((p / 100) * (len(s) - 1)))))
    return s[k]


def summarize(name: str, values: list[float]) -> dict:
    return {
        "name": name, "n": len(values),
        "min": round(min(values), 4), "p50": round(pct(values, 50), 4),
        "p95": round(pct(values, 95), 4), "p99": round(pct(values, 99), 4),
        "max": round(max(values), 4), "mean": round(sum(values) / len(values), 4),
    }


def sequential(n: int, warmup: int) -> tuple[dict, dict]:
    server, client = [], []
    with httpx.Client(timeout=10) as c:
        for i in range(n + warmup):
            t0 = time.perf_counter()
            r = c.post(f"{BASE}/v1/agent/action", json=AGENT, headers=HEADERS)
            rt = (time.perf_counter() - t0) * 1000
            if i >= warmup:
                server.append(r.json()["latency_ms"])
                client.append(rt)
    return summarize("server_decision_ms", server), summarize("client_roundtrip_ms", client)


async def concurrent(total: int, concurrency: int) -> dict:
    # Semaphore caps in-flight requests at `concurrency` while all coroutines
    # overlap under one gather (no per-batch barrier).
    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
    sem = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(timeout=10, limits=limits) as c:
        async def one():
            async with sem:
                r = await c.post(f"{BASE}/v1/agent/action", json=AGENT, headers=HEADERS)
                return r.json()["latency_ms"]
        t0 = time.perf_counter()
        results = await asyncio.gather(*[one() for _ in range(total)])
        elapsed = time.perf_counter() - t0
    summ = summarize("concurrent_server_ms", results)
    summ["throughput_rps"] = round(total / elapsed, 1)
    summ["concurrency"] = concurrency
    return summ


def main() -> None:
    print("\n=== Aegis governance-layer benchmark ===")
    print("Measuring per-action enforcement overhead (full allow path)...\n")
    server, client = sequential(n=2000, warmup=200)
    conc = asyncio.run(concurrent(total=2000, concurrency=32))
    engine_rps = round(1000 / server["p50"]) if server["p50"] else 0

    print(f"  HEADLINE — governance decision overhead per action:")
    print(f"    p50 {server['p50']:.3f}ms · p95 {server['p95']:.3f}ms · p99 {server['p99']:.3f}ms\n")
    for s in (server, client, conc):
        print(f"  {s['name']:22} n={s['n']:5} "
              f"p50={s['p50']:.3f}  p95={s['p95']:.3f}  p99={s['p99']:.3f}  "
              f"max={s['max']:.3f} ms")
    print(f"\n  enforcement-engine capacity: ~{engine_rps:,} decisions/s (1 / p50 decision)")
    print(f"  end-to-end HTTP throughput:  {conc['throughput_rps']:,} req/s "
          f"@ concurrency {conc['concurrency']} (single localhost worker)")

    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(
        {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
         "headline_decision_overhead_ms": {"p50": server["p50"], "p95": server["p95"], "p99": server["p99"]},
         "engine_decisions_per_sec": engine_rps,
         "sequential_server": server, "sequential_client": client,
         "concurrent": conc}, indent=2))
    print(f"\n  wrote {OUT}\n")


if __name__ == "__main__":
    main()
