"""Load test (G2): 50 concurrent streams; is the gateway's p95 overhead under 50 ms?

    uv run python -m tomato.loadtest.run --concurrency 50 --requests 1000

Needs: the mock LLM on :9000, the gateway on :8000 pointed at it (GROQ_BASE_URL=http://127.0.0.1:9000/v1),
ENABLE_EVAL_HOOKS=true (to create a load-test team), and the trace worker (for the server-side numbers).

Two independent measurements, so one can check the other:
  A. OUTSIDE (client): the same load twice, DIRECT to the mock and THROUGH the gateway.
     gateway p95 − direct p95 = what the gateway adds, as an app would feel it
     (time to first token, and total time including relaying every chunk).
  B. INSIDE (traces): the gateway's own overhead_ms per request (its time before the first chunk,
     not counting the provider), p50/p95/max, read from the traces table.
"""

import argparse
import asyncio
import json
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path

import asyncpg
import httpx

from tomato.shared.config import get_settings

BODY = {"model": "groq/gpt-oss-20b", "stream": True,
        "messages": [{"role": "user", "content": "My order 1042 came cold. Can I get a refund?"}]}


@dataclass
class Sample:
    ok: bool
    ttft_ms: float = 0.0
    total_ms: float = 0.0
    request_id: str | None = None
    error: str | None = None
    stages: dict[str, float] = field(default_factory=dict)  # from the gateway's Server-Timing header


def parse_server_timing(header: str | None) -> dict[str, float]:
    stages = {}
    for part in (header or "").split(","):
        name, _, dur = part.strip().partition(";dur=")
        if name and dur:
            stages[name] = float(dur)
    return stages


@dataclass
class Phase:
    name: str
    samples: list[Sample] = field(default_factory=list)
    wall_s: float = 0.0

    @property
    def ok(self) -> list[Sample]:
        return [s for s in self.samples if s.ok]

    def pct(self, attr: str, p: float) -> float:
        values = sorted(getattr(s, attr) for s in self.ok)
        if not values:
            return float("nan")
        k = (len(values) - 1) * p / 100
        lo, hi = int(k), min(int(k) + 1, len(values) - 1)
        return values[lo] + (values[hi] - values[lo]) * (k - lo)


async def one_stream(client: httpx.AsyncClient, url: str, headers: dict) -> Sample:
    started = time.perf_counter()
    ttft = None
    try:
        async with client.stream("POST", url, json=BODY, headers=headers) as response:
            if response.status_code != 200:
                await response.aread()
                return Sample(False, error=f"HTTP {response.status_code}: {response.text[:120]}")
            async for line in response.aiter_lines():
                if not line.startswith("data: "):
                    continue
                if ttft is None:
                    ttft = (time.perf_counter() - started) * 1000
                if line == "data: [DONE]":
                    break
                if '"error"' in line[:20]:
                    return Sample(False, error=line[:120])
            return Sample(True, ttft or 0.0, (time.perf_counter() - started) * 1000, response.headers.get("x-request-id"),
                          stages=parse_server_timing(response.headers.get("server-timing")))
    except httpx.HTTPError as error:
        return Sample(False, error=f"{type(error).__name__}: {error}")


async def run_phase(name: str, url: str, headers: dict, concurrency: int, total: int) -> Phase:
    """Closed loop: `concurrency` workers, each starts its next stream as soon as one ends."""
    phase = Phase(name)
    remaining = total
    limits = httpx.Limits(max_connections=concurrency + 10, max_keepalive_connections=concurrency + 10)
    async with httpx.AsyncClient(timeout=60, limits=limits) as client:
        async def worker():
            nonlocal remaining
            while remaining > 0:
                remaining -= 1
                phase.samples.append(await one_stream(client, url, headers))
        started = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        phase.wall_s = time.perf_counter() - started
    return phase


async def trace_overheads(request_ids: list[str], wait_s: float = 20) -> list[float]:
    """Read overhead_ms for our requests from the traces table (the trace worker writes them async)."""
    conn = await asyncpg.connect(get_settings().database_url.replace("+asyncpg", ""))
    try:
        deadline = time.time() + wait_s
        while True:
            rows = await conn.fetch("SELECT overhead_ms FROM traces WHERE id = ANY($1::uuid[]) AND overhead_ms IS NOT NULL",
                                    request_ids)
            if len(rows) >= len(request_ids) or time.time() > deadline:
                return [r["overhead_ms"] for r in rows]
            await asyncio.sleep(1)
    finally:
        await conn.close()


def row(label: str, direct: float | None, gateway: float) -> str:
    if direct is None:
        return f"  {label:<26}{'':>12}{gateway:>12.1f}"
    return f"  {label:<26}{direct:>12.1f}{gateway:>12.1f}{gateway - direct:>+12.1f}"


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--gateway", default="http://127.0.0.1:8000")
    parser.add_argument("--mock", default="http://127.0.0.1:9000")
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--out", default=str(Path(__file__).resolve().parents[4] / "docs" / "load-test-latest.json"))
    args = parser.parse_args()
    c, n = args.concurrency, args.requests

    async with httpx.AsyncClient(timeout=10) as http:
        for _ in range(60):  # wait up to 30 s for the gateway (and its workers) to be up
            try:
                await http.get(f"{args.gateway}/healthz")
                break
            except httpx.HTTPError:
                await asyncio.sleep(0.5)
        team = await http.post(f"{args.gateway}/api/eval/team", json={"rpm": 1_000_000})
        if team.status_code != 200:
            raise SystemExit(f"Can't create a load-test team ({team.status_code}). Start the gateway with ENABLE_EVAL_HOOKS=true.")
        key = team.json()["api_key"]
    gw_headers = {"Authorization": f"Bearer {key}", "X-Tomato-Cache": "off"}
    gw_url, mock_url = f"{args.gateway}/v1/chat/completions", f"{args.mock}/v1/chat/completions"

    print(f"Warm-up ({c} streams each way)...")
    await run_phase("warmup-direct", mock_url, {}, c, c)
    await run_phase("warmup-gateway", gw_url, gw_headers, c, c)

    print(f"Direct to the mock LLM: {n} streams, {c} at a time...")
    direct = await run_phase("direct", mock_url, {}, c, n)
    print(f"Through the gateway:    {n} streams, {c} at a time...")
    gateway = await run_phase("gateway", gw_url, gw_headers, c, n)

    ids = [s.request_id for s in gateway.ok if s.request_id]
    print("Reading the gateway's own overhead from the traces table...")
    overheads = sorted(await trace_overheads(ids))

    def p(values: list[float], q: float) -> float:
        return statistics.quantiles(values, n=100, method="inclusive")[int(q) - 1] if len(values) > 1 else float("nan")

    errors = [s.error for s in gateway.samples if not s.ok]
    print()
    print(f"{n} streams, {c} concurrent · gateway errors: {len(errors)} · "
          f"throughput: direct {len(direct.ok) / direct.wall_s:.0f}/s, gateway {len(gateway.ok) / gateway.wall_s:.0f}/s")
    print(f"  {'ms':<26}{'direct':>12}{'gateway':>12}{'added':>12}")
    for label, attr, q in [("first token p50", "ttft_ms", 50), ("first token p95", "ttft_ms", 95),
                           ("whole stream p50", "total_ms", 50), ("whole stream p95", "total_ms", 95)]:
        print(row(label, direct.pct(attr, q), gateway.pct(attr, q)))
    stage_names = list(dict.fromkeys(name for s in gateway.ok for name in s.stages))
    if stage_names:
        print(f"\n  Where the gateway's time goes before the first token (Server-Timing, ms):")
        print(f"    {'stage':<22}{'p50':>9}{'p95':>9}{'max':>9}")
        for name in stage_names:
            vals = sorted(s.stages.get(name, 0.0) for s in gateway.ok)
            print(f"    {name:<22}{p(vals, 50):>9.1f}{p(vals, 95):>9.1f}{vals[-1]:>9.1f}")
    if overheads:
        print(f"\n  Gateway overhead from traces ({len(overheads)} of {len(ids)} requests):")
        print(f"    p50 {p(overheads, 50):.1f} ms · p95 {p(overheads, 95):.1f} ms · p99 {p(overheads, 99):.1f} ms · max {overheads[-1]:.1f} ms")
    else:
        print("\n  No traces found: is the trace worker running? (uv run python -m tomato.traces.worker)")
    if errors:
        print(f"\n  First errors: {errors[:3]}")

    added_p95 = gateway.pct("ttft_ms", 95) - direct.pct("ttft_ms", 95)
    trace_p95 = p(overheads, 95) if len(overheads) > 1 else None
    passed = not errors and added_p95 < 50 and (trace_p95 is None or trace_p95 < 50)
    print(f"\nG2 target (p95 overhead < 50 ms with {c} concurrent streams): {'PASS' if passed else 'FAIL'}")

    result = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "concurrency": c, "requests": n, "errors": len(errors),
        "direct": {k: round(direct.pct(a, q), 1) for k, a, q in [("ttft_p50", "ttft_ms", 50), ("ttft_p95", "ttft_ms", 95), ("total_p50", "total_ms", 50), ("total_p95", "total_ms", 95)]},
        "gateway": {k: round(gateway.pct(a, q), 1) for k, a, q in [("ttft_p50", "ttft_ms", 50), ("ttft_p95", "ttft_ms", 95), ("total_p50", "total_ms", 50), ("total_p95", "total_ms", 95)]},
        "trace_overhead_ms": {"count": len(overheads), "p50": round(p(overheads, 50), 1), "p95": round(p(overheads, 95), 1),
                              "p99": round(p(overheads, 99), 1), "max": round(overheads[-1], 1)} if len(overheads) > 1 else None,
        "pass": passed,
    }
    Path(args.out).write_text(json.dumps(result, indent=2))
    print(f"Saved: {args.out}")


if __name__ == "__main__":
    asyncio.run(main())
