"""Reproducible 2-Worker + Redis multi-node concurrency benchmark for polymer-kb.

Launches a real multi-process uvicorn gateway wired with a shared Redis URL
and validates:
  1. Distinct OS worker PID distribution across concurrent requests.
  2. Shared Redis token-bucket rate limiting convergence across workers.
  3. Shared Redis authentication-failure flood throttling across workers.
  4. Probe/metrics authentication and per-route Prometheus histogram output.
  5. P50 / P95 / P99 latency statistics with JSON and Markdown reports.

Usage:
    python scripts/bench_multiworker_redis.py \\
        --redis-url redis://127.0.0.1:6379/0 \\
        --workers 2 \\
        --concurrency 30 \\
        --output-json data/bench_w14c.json \\
        --output-md data/bench_w14c.md
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import secrets
import socket
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 3)


def _summarize_latencies(latencies_ms: list[float]) -> dict[str, float]:
    return {
        "count": float(len(latencies_ms)),
        "p50_ms": _percentile(latencies_ms, 50.0),
        "p95_ms": _percentile(latencies_ms, 95.0),
        "p99_ms": _percentile(latencies_ms, 99.0),
        "max_ms": round(max(latencies_ms), 3) if latencies_ms else 0.0,
    }


def _create_bench_service() -> Any:
    from polymer_kb.api.schemas import (
        HealthResponse,
        ReadinessResponse,
        ResolveEntityResponse,
        RouteDecisionPayload,
        RoutedQueryResponse,
    )

    class _BenchService:
        default_verify_answer = False

        def health(self) -> HealthResponse:
            return HealthResponse(status="ok", service="polymer-kb-bench")

        def readiness(self) -> ReadinessResponse:
            return ReadinessResponse(
                status="ready",
                postgres_ok=True,
                index_ok=True,
                retrieval_backend="milvus",
                documents_ready=1,
                active_blocks=1,
                searchable_properties=1,
                outbox_pending=0,
            )

        def resolve_material_entity(self, query: str, **_kwargs: Any) -> ResolveEntityResponse:
            # Small sleep encourages both OS workers to serve concurrent requests.
            time.sleep(0.04)
            return ResolveEntityResponse(query=query, matches=[])

        def routed_query(self, req: Any) -> RoutedQueryResponse:
            route = RouteDecisionPayload(
                mode="A",
                triggered_mode_a=True,
                trigger_reasons=["bench"],
                has_mechanism_intent=False,
                routing_enabled=True,
            )
            return RoutedQueryResponse(query=req.query, route=route, abstained=False)

        def close(self) -> None:
            return None

    return _BenchService()


def create_bench_app() -> Any:
    """Factory imported by multi-worker uvicorn child processes."""

    from polymer_kb.api.app import create_app
    from polymer_kb.api.auth import AuthPolicy, AuthPrincipal

    reader_key = os.environ["BENCH_READER_KEY"]
    admin_key = os.environ["BENCH_ADMIN_KEY"]
    probe_token = os.environ["BENCH_PROBE_TOKEN"]
    metrics_token = os.environ["BENCH_METRICS_TOKEN"]
    redis_url = os.environ["GATEWAY_REDIS_URL"]
    burst = int(os.environ.get("GATEWAY_LLM_RATE_LIMIT_BURST", "10"))
    rpm = int(os.environ.get("GATEWAY_LLM_RATE_LIMIT_PER_MIN", "60"))

    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            reader_key: AuthPrincipal(
                caller_id="bench-reader",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
            admin_key: AuthPrincipal(
                caller_id="bench-admin",
                role="admin",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
        },
    )
    app = create_app(
        _create_bench_service(),
        auth_policy=policy,
        enable_mcp_http=False,
        trusted_proxies="127.0.0.1/32",
        redis_url=redis_url,
        llm_rate_limit_per_min=rpm,
        llm_rate_limit_burst=burst,
        max_concurrent_llm=64,
        max_queue_depth=128,
        audit_log_enabled=False,
        probe_token=probe_token,
        metrics_token=metrics_token,
        upload_reap_interval_s=0.0,
        outbox_bg_sync_enabled=False,
    )

    class _WorkerPidHeaderMiddleware:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
            if scope.get("type") != "http":
                await self.inner(scope, receive, send)
                return

            async def _send(message: dict[str, Any]) -> None:
                if message.get("type") == "http.response.start":
                    headers = list(message.get("headers") or [])
                    headers.append((b"x-bench-worker-pid", str(os.getpid()).encode("ascii")))
                    message = {**message, "headers": headers}
                await send(message)

            await self.inner(scope, receive, _send)

    app.add_middleware(_WorkerPidHeaderMiddleware)
    return app


async def _wait_until_ready(base_url: str, timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    async with httpx.AsyncClient(base_url=base_url, timeout=2.0) as client:
        while time.monotonic() < deadline:
            try:
                resp = await client.get("/healthz")
                if resp.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)
    raise TimeoutError(f"Benchmark server did not become ready within {timeout_s}s")


async def _run_benchmark(
    *,
    base_url: str,
    reader_key: str,
    probe_token: str,
    metrics_token: str,
    concurrency: int,
    rate_burst: int,
    auth_fail_rpm: int,
) -> dict[str, Any]:
    async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
        # 1. Worker PID distribution across concurrent requests
        pid_tasks = [
            client.get(
                "/api/v1/entities/resolve",
                params={"query": f"PA66-{i}"},
                headers={"X-API-Key": reader_key},
            )
            for i in range(max(12, concurrency))
        ]
        pid_started = time.perf_counter()
        pid_resps = await asyncio.gather(*pid_tasks)
        pid_elapsed_ms = (time.perf_counter() - pid_started) * 1000.0
        pid_counts = Counter(r.headers.get("x-bench-worker-pid", "unknown") for r in pid_resps)
        pid_statuses = Counter(r.status_code for r in pid_resps)

        # 2. Shared Redis token-bucket rate limit convergence
        rl_latencies: list[float] = []

        async def _post_query(idx: int) -> httpx.Response:
            t0 = time.perf_counter()
            r = await client.post(
                "/api/v1/query",
                json={"query": f"PA66 GF30 tensile #{idx}"},
                headers={"X-API-Key": reader_key},
            )
            rl_latencies.append((time.perf_counter() - t0) * 1000.0)
            return r

        rl_resps = await asyncio.gather(*[_post_query(i) for i in range(concurrency)])
        rl_statuses = Counter(r.status_code for r in rl_resps)
        rl_retry_after_present = sum(
            1 for r in rl_resps if r.status_code == 429 and int(r.headers.get("retry-after", "0")) >= 1
        )
        rl_pids = Counter(r.headers.get("x-bench-worker-pid", "unknown") for r in rl_resps)

        # 3. Probe & metrics authorization + Prometheus format assertions (BEFORE auth-fail flood!)
        ready_unauth = (await client.get("/readyz")).status_code
        ready_probe = (
            await client.get("/readyz", headers={"X-Probe-Token": probe_token})
        ).status_code
        metrics_reader = (
            await client.get("/metrics", headers={"X-API-Key": reader_key})
        ).status_code
        metrics_token_resp = await client.get(
            "/metrics", headers={"X-Metrics-Token": metrics_token}
        )
        prom_text = metrics_token_resp.text if metrics_token_resp.status_code == 200 else ""

        # 4. Shared Redis auth-failure flood throttling (isolated source IP via trusted proxy)
        flood_ip = "198.51.100.77"
        bad_requests = auth_fail_rpm + 10
        bad_resps = await asyncio.gather(
            *[
                client.get(
                    "/api/v1/entities/resolve",
                    params={"query": "probe"},
                    headers={
                        "X-API-Key": f"bad-key-{i}",
                        "X-Forwarded-For": flood_ip,
                    },
                )
                for i in range(bad_requests)
            ]
        )
        bad_statuses = Counter(r.status_code for r in bad_resps)

        # 5. Anti-flood survivability: probe & metrics tokens must remain 200 under IP ban
        readyz_probe_under_ban = (
            await client.get(
                "/readyz",
                headers={"X-Probe-Token": probe_token, "X-Forwarded-For": flood_ip},
            )
        ).status_code
        metrics_token_under_ban = (
            await client.get(
                "/metrics",
                headers={"X-Metrics-Token": metrics_token, "X-Forwarded-For": flood_ip},
            )
        ).status_code

        return {
            "timestamp_utc": datetime.now(UTC).isoformat(),
            "concurrency": concurrency,
            "configured_rate_burst": rate_burst,
            "configured_auth_fail_rpm": auth_fail_rpm,
            "worker_distribution": {
                "distinct_pids": len([k for k in pid_counts if k != "unknown"]),
                "pid_counts": dict(pid_counts),
                "status_counts": {str(k): v for k, v in pid_statuses.items()},
                "wall_time_ms": round(pid_elapsed_ms, 3),
            },
            "shared_rate_limit": {
                "status_counts": {str(k): v for k, v in rl_statuses.items()},
                "retry_after_headers_on_429": rl_retry_after_present,
                "pid_counts": dict(rl_pids),
                "latency": _summarize_latencies(rl_latencies),
            },
            "shared_auth_fail_limiter": {
                "sent": bad_requests,
                "status_counts": {str(k): v for k, v in bad_statuses.items()},
                "readyz_probe_under_ip_ban_status": readyz_probe_under_ban,
                "metrics_token_under_ip_ban_status": metrics_token_under_ban,
            },
            "probes_and_metrics": {
                "readyz_unauth_status": ready_unauth,
                "readyz_probe_token_status": ready_probe,
                "metrics_reader_status": metrics_reader,
                "metrics_token_status": metrics_token_resp.status_code,
                "readyz_probe_under_ip_ban_status": readyz_probe_under_ban,
                "metrics_token_under_ip_ban_status": metrics_token_under_ban,
                "has_per_route_http_duration": (
                    "polymer_kb_http_request_duration_seconds_bucket" in prom_text
                    and 'path_group="/api/v1/query"' in prom_text
                ),
                "has_upload_queue_metric": "polymer_kb_upload_queue_jobs" in prom_text,
            },
        }


def _render_markdown(report: dict[str, Any]) -> str:
    wd = report["worker_distribution"]
    rl = report["shared_rate_limit"]
    af = report["shared_auth_fail_limiter"]
    pm = report["probes_and_metrics"]
    lat = rl["latency"]
    return "\n".join(
        [
            "# Wave 14-C Multi-Worker + Redis Benchmark Report",
            "",
            f"- Timestamp (UTC): `{report['timestamp_utc']}`",
            f"- Workers requested: `{report.get('workers')}` (observed distinct PIDs: `{wd['distinct_pids']}`)",
            f"- Concurrency: `{report['concurrency']}`",
            "",
            "## 1. Worker PID Distribution",
            f"- PID counts: `{wd['pid_counts']}`",
            f"- HTTP statuses: `{wd['status_counts']}`",
            f"- Wall time: `{wd['wall_time_ms']} ms`",
            "",
            "## 2. Shared Redis Rate Limiting Convergence",
            f"- Configured burst: `{report['configured_rate_burst']}`",
            f"- HTTP statuses: `{rl['status_counts']}`",
            f"- `Retry-After` on 429: `{rl['retry_after_headers_on_429']}`",
            f"- PID counts: `{rl['pid_counts']}`",
            f"- Latency: P50=`{lat['p50_ms']} ms`, P95=`{lat['p95_ms']} ms`, P99=`{lat['p99_ms']} ms`, max=`{lat['max_ms']} ms`",
            "",
            "## 3. Probes & Prometheus Metrics (pre-flood)",
            f"- `/readyz` unauthenticated: `{pm['readyz_unauth_status']}`",
            f"- `/readyz` with `X-Probe-Token`: `{pm['readyz_probe_token_status']}`",
            f"- `/metrics` with reader key: `{pm['metrics_reader_status']}`",
            f"- `/metrics` with `X-Metrics-Token`: `{pm['metrics_token_status']}`",
            f"- Per-route HTTP duration histogram present: `{pm['has_per_route_http_duration']}`",
            f"- Upload queue gauge present: `{pm['has_upload_queue_metric']}`",
            "",
            "## 4. Shared Redis Auth-Fail Throttling & Anti-Flood Survivability",
            f"- Configured RPM: `{report['configured_auth_fail_rpm']}`, sent: `{af['sent']}`",
            f"- HTTP statuses: `{af['status_counts']}`",
            f"- `/readyz` with `X-Probe-Token` under IP ban: `{af['readyz_probe_under_ip_ban_status']}`",
            f"- `/metrics` with `X-Metrics-Token` under IP ban: `{af['metrics_token_under_ip_ban_status']}`",
            "",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="2-Worker + Redis concurrency benchmark.")
    parser.add_argument("--redis-url", required=True, help="Redis URL (e.g. redis://127.0.0.1:6379/0)")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--concurrency", type=int, default=30)
    parser.add_argument("--rate-burst", type=int, default=10)
    parser.add_argument("--rate-rpm", type=int, default=6)
    parser.add_argument("--auth-fail-rpm", type=int, default=10)
    parser.add_argument("--output-json", default=None)
    parser.add_argument("--output-md", default=None)
    args = parser.parse_args(argv)

    port = args.port or _free_port()
    reader_key = f"bench-reader-{secrets.token_hex(8)}"
    admin_key = f"bench-admin-{secrets.token_hex(8)}"
    probe_token = f"bench-probe-{secrets.token_hex(8)}"
    metrics_token = f"bench-metrics-{secrets.token_hex(8)}"

    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    extra_pp = os.pathsep.join([str(_SRC_DIR), str(Path(__file__).resolve().parent)])
    env["PYTHONPATH"] = f"{extra_pp}{os.pathsep}{existing_pp}" if existing_pp else extra_pp
    env.update(
        {
            "GATEWAY_REDIS_URL": args.redis_url,
            "GATEWAY_AUTH_MODE": "api_key",
            "GATEWAY_LLM_RATE_LIMIT_BURST": str(args.rate_burst),
            "GATEWAY_LLM_RATE_LIMIT_PER_MIN": str(args.rate_rpm),
            "GATEWAY_AUTH_FAIL_RATE_LIMIT_RPM": str(args.auth_fail_rpm),
            "GATEWAY_PROBE_TOKEN": probe_token,
            "GATEWAY_METRICS_TOKEN": metrics_token,
            "BENCH_READER_KEY": reader_key,
            "BENCH_ADMIN_KEY": admin_key,
            "BENCH_PROBE_TOKEN": probe_token,
            "BENCH_METRICS_TOKEN": metrics_token,
        }
    )

    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "bench_multiworker_redis:create_bench_app",
        "--factory",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--workers",
        str(args.workers),
        "--log-level",
        "warning",
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(_REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        asyncio.run(_wait_until_ready(base_url, timeout_s=25.0))
        report = asyncio.run(
            _run_benchmark(
                base_url=base_url,
                reader_key=reader_key,
                probe_token=probe_token,
                metrics_token=metrics_token,
                concurrency=args.concurrency,
                rate_burst=args.rate_burst,
                auth_fail_rpm=args.auth_fail_rpm,
            )
        )
        report["workers"] = args.workers
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)

    rendered_json = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output_json:
        out_json = Path(args.output_json)
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(rendered_json + "\n", encoding="utf-8")
    if args.output_md:
        out_md = Path(args.output_md)
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(_render_markdown(report), encoding="utf-8")
    print(rendered_json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
