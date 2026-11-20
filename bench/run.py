"""Per-replica capacity benchmark.

    uv run python -m bench.run    # 1 and 4 server processes, three paths

Measures the paths this code owns: the framework floor, an authenticated database read, and a
question answered from the answer cache. The model is out of scope; its throughput is set by
the provider and the caller's quota.

The server is pinned to CPUs 0-3 and the load generator (oha, in a container) to CPUs 4-7, so
the client doesn't take the server's CPU. That split assumes 0-3 and 4-7 are different physical
cores; check `lscpu -e` on a new machine. Postgres and Redis are not pinned. Rate limits are
lifted, but the limiter still runs on every request. Each path gets a warm-up run and then
RUNS measured runs, and the table reports medians: one 15 s run on a laptop varies by 10%.

Nothing here may call the model, since a cache miss would spend real quota. Requests carry a
dummy key, the server's HTTP egress goes to a dead proxy, and the run fails if the server's
metrics show any model call."""

import asyncio
import hashlib
import json
import os
import secrets
import statistics
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from redis.asyncio import Redis
from sqlalchemy import delete

from app.core.settings import get_settings
from app.db.models import DocStatus, Document
from app.db.session import SessionLocal, engine
from app.rag.cache import cache_key

PORT, DURATION, CONNECTIONS, RUNS = 8010, "15s", 64, 3
OHA = "ghcr.io/hatoo/oha:1.16.0"
QUESTION = "What is the quality factor of a series RLC circuit?"
OUT = Path(__file__).with_name("results.md")


async def seed(token: str) -> str:
    """A ready document in a fresh workspace, and a cached answer for QUESTION about it under the
    workspace's library version, as a first computed answer would have left it."""
    settings = get_settings()
    workspace = hashlib.sha256(token.encode()).hexdigest()
    async with SessionLocal() as s:
        doc = Document(
            workspace_id=workspace,
            filename="bench.pdf",
            content_hash=secrets.token_hex(16),
            storage_key="x",
            status=DocStatus.ready,
            title="Bench",
        )
        s.add(doc)
        await s.commit()
        key = cache_key(workspace, "bench", [doc.id], QUESTION, "standard", settings)
    passage = {
        "n": 1,
        "chunk_ids": [],
        "document_id": str(doc.id),
        "title": "Bench",
        "heading_path": ["Bench", "Resonance"],
        "page_start": 25,
        "page_end": 27,
        "kind": "text",
        "text": "Q = (1/R) sqrt(L/C). " * 40,
        "score": 9.0,
        "images": [],
    }
    payload = {
        "answer": "The quality factor is $Q = \\frac{1}{R}\\sqrt{L/C}$ [1]. " * 8,
        "passages": [passage] * 6,
        "queries": [QUESTION],
        "candidates": 40,
    }
    cache = Redis.from_url(settings.cache_redis_url)
    await cache.set(f"lib:{workspace}", "bench", ex=3600)
    await cache.set(key, json.dumps(payload), ex=3600)
    await cache.aclose()
    await engine.dispose()  # pooled connections belong to this event loop; unseed runs in another
    return str(doc.id)


async def unseed() -> None:
    async with SessionLocal() as s:
        await s.execute(delete(Document).where(Document.filename == "bench.pdf"))
        await s.commit()
    await engine.dispose()


def serve(workers: int) -> subprocess.Popen:
    unlimited = json.dumps({k: [1e9, 10**9] for k in ("model", "upload", "read")})
    env = os.environ | {
        "SYNAPTIX_ENV": "prod",
        "SYNAPTIX_LOG_LEVEL": "WARNING",
        "SYNAPTIX_RATE_LIMITS": unlimited,
        "SYNAPTIX_IP_RATE_LIMITS": unlimited,  # every request comes from 127.0.0.1
        "SYNAPTIX_METRICS_PORT": "9110",
        "HTTPS_PROXY": "http://127.0.0.1:9",  # nothing listens here, so egress fails locally
        "HTTP_PROXY": "http://127.0.0.1:9",
    }
    cmd = [
        "taskset",
        "-c",
        "0-3",
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--port",
        str(PORT),
        "--workers",
        str(workers),
        "--no-access-log",
    ]
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/readyz", timeout=1)
            return proc
        except OSError:
            time.sleep(0.5)
    proc.kill()
    raise RuntimeError("server did not become ready")


def load(path: str, token: str, body: str | None = None) -> dict:
    cmd = [
        "docker",
        "run",
        "--rm",
        "--network",
        "host",
        "--cpuset-cpus",
        "4-7",
        OHA,
        "--no-tui",
        "--output-format",
        "json",
        "-z",
        DURATION,
        "-c",
        str(CONNECTIONS),
        "-H",
        f"x-workspace: {token}",
        "-H",
        "x-gemini-key: bench-dummy-key-never-sent",
    ]
    if body:
        cmd += ["-m", "POST", "-T", "application/json", "-d", body]
    out = subprocess.run(
        [*cmd, f"http://127.0.0.1:{PORT}{path}"], capture_output=True, text=True, check=True
    )
    r = json.loads(out.stdout)
    pct = r["latencyPercentiles"]
    return {
        "rps": r["summary"]["requestsPerSec"],
        "p50": pct["p50"] * 1000,
        "p99": pct["p99"] * 1000,
        "ok": r["summary"]["successRate"],
        "codes": r.get("statusCodeDistribution", {}),
    }


def measure(name: str, path: str, token: str, body: str | None) -> dict:
    load(path, token, body)  # warm-up: pools, caches and connections
    runs = [load(path, token, body) for _ in range(RUNS)]
    for r in runs:
        assert set(r["codes"]) == {"200"}, f"{name}: non-200 responses {r['codes']}"
    rps = [r["rps"] for r in runs]
    return {
        "rps": statistics.median(rps),
        "low": min(rps),
        "high": max(rps),
        "p50": statistics.median(r["p50"] for r in runs),
        "p99": statistics.median(r["p99"] for r in runs),
        "ok": min(r["ok"] for r in runs),
    }


def assert_no_model_calls() -> None:
    """A model call means a request missed the cache, so the numbers would not be the cached
    path's either."""
    metrics = urllib.request.urlopen("http://127.0.0.1:9110/metrics", timeout=5).read().decode()
    calls = [line for line in metrics.splitlines() if line.startswith("synaptix_llm_calls_total{")]
    assert not calls, f"the benchmark attempted model calls: {calls}"


def cpu_model() -> str:
    for line in Path("/proc/cpuinfo").read_text().splitlines():
        if line.startswith("model name"):
            return line.split(":", 1)[1].strip()
    return "unknown CPU"


def main() -> None:
    token = secrets.token_urlsafe(32)
    doc = asyncio.run(seed(token))
    scenarios = [
        ("framework floor", "/healthz", None),
        ("authenticated DB read", "/api/v1/documents", None),
        (
            "cached answer",
            "/api/v1/query",
            json.dumps({"question": QUESTION, "document_ids": [doc]}),
        ),
    ]
    rows = []
    try:
        for workers in (1, 4):
            server = serve(workers)
            try:
                for name, path, body in scenarios:
                    r = measure(name, path, token, body)
                    rows.append((workers, name, r))
                    print(
                        f"{workers} proc  {name:24} {r['rps']:6.0f} rps "
                        f"({r['low']:.0f}-{r['high']:.0f})  p50 {r['p50']:6.1f} ms  "
                        f"p99 {r['p99']:6.1f} ms  ok {r['ok']:.3f}",
                        flush=True,
                    )
                assert_no_model_calls()
            finally:
                server.terminate()
                server.wait()
    finally:
        asyncio.run(unseed())

    lines = [
        "| processes | path | req/s | req/s range | p50 ms | p99 ms | success |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    lines += [
        f"| {w} | {n} | {r['rps']:.0f} | {r['low']:.0f}-{r['high']:.0f} | {r['p50']:.1f} "
        f"| {r['p99']:.1f} | {r['ok']:.3f} |"
        for w, n, r in rows
    ]
    OUT.write_text(
        f"{time.strftime('%Y-%m-%d')}, {cpu_model()}. Server on CPUs 0-3, {OHA.rsplit('/', 1)[1]} "
        f"on CPUs 4-7, {CONNECTIONS} connections. Medians of {RUNS} runs of {DURATION} after a "
        "warm-up run.\n\n" + "\n".join(lines) + "\n"
    )
    print(f"\nwritten to {OUT}")


if __name__ == "__main__":
    main()
