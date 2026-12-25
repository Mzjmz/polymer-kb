"""In-process ASGI concurrency, saturation, circuit-breaker, and PDFium load harness.

Exercises the real FastAPI gateway stack without external network calls or paid APIs:
1. Bounded LLM concurrency queue & HTTP 429 backpressure saturation (``POST /api/v1/answer``).
2. Write-endpoint queue isolation & independent token-bucket rate limiting
   (``POST /api/v1/feedback`` vs saturated ``POST /api/v1/answer``).
3. Upstream ``DashScopeClient`` circuit-breaker tripping, fast-fail latency, and
   Prometheus ``/metrics`` export verification.
4. Concurrent single-page PDFium rendering protected by ``_PDFIUM_LOCK``
   (``GET /api/v1/evidence/{block_id}/page-image``).

All measurements are taken in-process over ``httpx.ASGITransport`` with mocked upstream
transports/services; they validate gateway governance correctness and local overhead,
not multi-node distributed production throughput.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import platform
import re
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import httpx
import pypdfium2
from psycopg.pq import TransactionStatus

from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy
from polymer_kb.api.metrics import GatewayMetricsRegistry
from polymer_kb.api.middleware import GatewayGovernanceMiddleware
from polymer_kb.api.schemas import (
    AnswerCitationPayload,
    AnswerResponse,
    HealthResponse,
    RouteDecisionPayload,
    RoutedQueryResponse,
)
from polymer_kb.clients import dashscope as dashscope_mod
from polymer_kb.clients.dashscope import (
    DashScopeCircuitOpenError,
    DashScopeClient,
    DashScopeHTTPError,
)


def _cleanup_bench_circuit_breaker(name: str) -> None:
    """Reset and remove only the benchmark's named shared circuit breaker."""

    with dashscope_mod._BREAKERS_LOCK:
        breaker = dashscope_mod._SHARED_BREAKERS.pop(name, None)
    if breaker is not None:
        breaker.record_success()

_BENCH_CB_NAME = "bench-dashscope-upstream"
_BENCH_PDF_SHA256 = "c" * 64
_BENCH_PDF_FP = "mineru__bench_v1"
_BENCH_BLOCK_ID = "blk-bench-pdf-1"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_METRIC_LINE_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)$")


def _percentile(samples: Sequence[float], pct: float) -> float:
    """Compute linear-interpolated percentile (0..100) using stdlib only."""

    if not samples:
        return 0.0
    ordered = sorted(samples)
    if len(ordered) == 1:
        return round(float(ordered[0]), 3)
    rank = (max(0.0, min(100.0, pct)) / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(float(ordered[lo]), 3)
    frac = rank - lo
    val = ordered[lo] * (1.0 - frac) + ordered[hi] * frac
    return round(float(val), 3)


def _latency_stats_ms(samples_ms: Sequence[float]) -> dict[str, float]:
    if not samples_ms:
        return {"min_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0, "mean_ms": 0.0}
    mean_val = sum(samples_ms) / len(samples_ms)
    return {
        "min_ms": round(min(samples_ms), 3),
        "p50_ms": _percentile(samples_ms, 50.0),
        "p95_ms": _percentile(samples_ms, 95.0),
        "max_ms": round(max(samples_ms), 3),
        "mean_ms": round(mean_val, 3),
    }


def _parse_prometheus_samples(text: str) -> dict[str, float]:
    """Parse Prometheus exposition lines into a ``metric_key -> value`` mapping."""

    parsed: dict[str, float] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _METRIC_LINE_RE.match(line)
        if not match:
            continue
        name, labels, raw_val = match.groups()
        key = f"{name}{labels}" if labels else name
        try:
            parsed[key] = float(raw_val)
        except ValueError:
            continue
    return parsed


def _find_governance_middleware(app: Any) -> GatewayGovernanceMiddleware | None:
    """Locate the installed ``GatewayGovernanceMiddleware`` instance inside ``app``."""

    cursor = getattr(app, "middleware_stack", None)
    visited: set[int] = set()
    while cursor is not None and id(cursor) not in visited:
        visited.add(id(cursor))
        if isinstance(cursor, GatewayGovernanceMiddleware):
            return cursor
        cursor = getattr(cursor, "app", None)
    return None


def _read_internal_queue_waiters(app: Any) -> int:
    """Read total queued waiter count across active event loops on the middleware."""

    mw = _find_governance_middleware(app)
    if mw is None:
        return -1
    with mw._lock:
        return sum(int(state.waiters) for state in mw._queue_states.values())


def _make_stub_answer(query: str) -> AnswerResponse:
    route = RouteDecisionPayload(
        mode="C",
        triggered_mode_a=True,
        trigger_reasons=["benchmark"],
        has_mechanism_intent=True,
        routing_enabled=True,
    )
    q_resp = RoutedQueryResponse(query=query, route=route, abstained=False)
    return AnswerResponse(
        query=query,
        route=route,
        abstained=False,
        answer_text="PA66 GF30 tensile strength is 190 MPa (benchmark stub).",
        structured_answer_text="190 MPa (ISO 527)",
        mechanism_answer_text="Glass fiber reinforces the PA66 matrix.",
        citations=[
            AnswerCitationPayload(
                doc_id="doc-bench-1",
                block_id=_BENCH_BLOCK_ID,
                page_no=1,
                evidence_role="verified_fact",
                file_name="bench_origin.pdf",
                verified=True,
                excerpt="190 MPa",
            )
        ],
        warnings=[],
        query_response=q_resp,
    )


def _write_minimal_pdf(path: Path, *, num_pages: int = 1, width: float = 200.0, height: float = 280.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = pypdfium2.PdfDocument.new()
    try:
        for _ in range(num_pages):
            page = pdf.new_page(width, height)
            page.close()
        pdf.save(str(path))
    finally:
        pdf.close()


class _ThreadSafeBenchConn:
    """Minimal thread-safe psycopg-compatible stub for feedback and evidence lookups."""

    def __init__(self, *, blocks: dict[tuple[str, str], dict[str, Any]] | None = None) -> None:
        self._lock = threading.Lock()
        self._blocks = blocks or {}
        self._next_feedback_id = 1
        self.feedback_rows: list[dict[str, Any]] = []
        self.autocommit = True
        self.info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)

    def rollback(self) -> None:
        return None

    def transaction(self) -> Any:
        class _Tx:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

        return _Tx()

    def cursor(self, **_kwargs: Any) -> Any:
        conn = self

        class _Cur:
            def __init__(self) -> None:
                self._rows: list[dict[str, Any]] = []

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

            def execute(self, sql: str, params: Any = None) -> Self:
                lower = sql.lower()
                if "current_database" in lower:
                    self._rows = [{"db_name": "polymer_kb_bench"}]
                    return self
                if "from parsed_blocks" in lower:
                    block_id, scope_tag = params
                    with conn._lock:
                        found = conn._blocks.get((str(block_id), str(scope_tag)))
                    self._rows = [dict(found)] if found is not None else []
                    return self
                if "insert into answer_feedback" in lower:
                    with conn._lock:
                        fid = conn._next_feedback_id
                        conn._next_feedback_id += 1
                        now = datetime.now(UTC)
                        conn.feedback_rows.append({"feedback_id": fid, "rating": params["rating"]})
                    self._rows = [{"feedback_id": fid, "created_at": now}]
                    return self
                self._rows = []
                return self

            def fetchone(self) -> dict[str, Any] | None:
                return self._rows[0] if self._rows else None

            def fetchall(self) -> list[dict[str, Any]]:
                return list(self._rows)

        return _Cur()


class _BenchService:
    """In-memory service stub exercised directly through real FastAPI routes."""

    default_verify_answer = True

    def __init__(
        self,
        *,
        llm_delay_s: float = 0.04,
        conn: _ThreadSafeBenchConn | None = None,
        on_answer_enter: Any = None,
        on_answer_exit: Any = None,
    ) -> None:
        self._llm_delay_s = float(llm_delay_s)
        self._conn = conn if conn is not None else _ThreadSafeBenchConn()
        self._on_answer_enter = on_answer_enter
        self._on_answer_exit = on_answer_exit

    def health(self) -> HealthResponse:
        return HealthResponse(status="ok", service="polymer-kb")

    def answer_query(self, req: Any, **_kwargs: Any) -> AnswerResponse:
        if callable(self._on_answer_enter):
            self._on_answer_enter()
        try:
            if self._llm_delay_s > 0:
                time.sleep(self._llm_delay_s)
            return _make_stub_answer(str(req.query))
        finally:
            if callable(self._on_answer_exit):
                self._on_answer_exit()

    def close(self) -> None:
        return None


def _build_bench_app(
    service: _BenchService,
    metrics: GatewayMetricsRegistry,
    *,
    max_concurrent_llm: int = 4,
    max_queue_depth: int = 8,
    llm_queue_timeout_s: float = 0.15,
    llm_rate_limit_per_min: int = 0,
    llm_rate_limit_burst: int = 0,
) -> Any:
    return create_app(
        service,  # type: ignore[arg-type]
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        enable_openai_compat=False,
        max_concurrent_llm=max_concurrent_llm,
        max_queue_depth=max_queue_depth,
        llm_queue_timeout_s=llm_queue_timeout_s,
        llm_rate_limit_per_min=llm_rate_limit_per_min,
        llm_rate_limit_burst=llm_rate_limit_burst,
        metrics_registry=metrics,
        audit_log_enabled=False,
    )


async def _timed_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    **kwargs: Any,
) -> tuple[httpx.Response, float]:
    t0 = time.perf_counter()
    resp = await client.request(method, url, **kwargs)
    return resp, (time.perf_counter() - t0) * 1000.0


async def _scenario_1_queue_saturation(*, quick: bool) -> dict[str, Any]:
    """Scenario 1: Bounded LLM queue and 429 backpressure saturation."""

    total_requests = 14 if quick else 24
    max_concurrent = 4
    max_queue_depth = 8
    queue_timeout_s = 0.15
    upstream_delay_s = 0.04

    metrics = GatewayMetricsRegistry()
    service = _BenchService(llm_delay_s=upstream_delay_s)
    app = _build_bench_app(
        service,
        metrics,
        max_concurrent_llm=max_concurrent,
        max_queue_depth=max_queue_depth,
        llm_queue_timeout_s=queue_timeout_s,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://bench") as client:
        wall_t0 = time.perf_counter()
        results = await asyncio.gather(
            *[
                _timed_request(
                    client,
                    "POST",
                    "/api/v1/answer",
                    json={"query": f"PA66 GF30 tensile strength bench-{i}"},
                )
                for i in range(total_requests)
            ]
        )
        wall_ms = (time.perf_counter() - wall_t0) * 1000.0
        metrics_resp = await client.get("/metrics")

    prom_text = metrics_resp.text
    samples = _parse_prometheus_samples(prom_text)
    status_counts: dict[str, int] = {}
    latencies_all: list[float] = []
    latencies_200: list[float] = []
    latencies_429: list[float] = []
    retry_after_429_ok = True

    for resp, elapsed_ms in results:
        key = str(resp.status_code)
        status_counts[key] = status_counts.get(key, 0) + 1
        latencies_all.append(elapsed_ms)
        if resp.status_code == 200:
            latencies_200.append(elapsed_ms)
        elif resp.status_code == 429:
            latencies_429.append(elapsed_ms)
            ra = resp.headers.get("retry-after", "")
            if not ra or not ra.isdigit() or int(ra) < 1:
                retry_after_429_ok = False

    active_slots_after = int(samples.get("polymer_kb_llm_active_slots", -1))
    queue_rejected_total = int(samples.get("polymer_kb_llm_queue_rejected_total", 0))
    queue_wait_count = int(samples.get("polymer_kb_llm_queue_wait_seconds_count", 0))
    queue_depth_after = _read_internal_queue_waiters(app)
    count_200 = status_counts.get("200", 0)
    count_429 = status_counts.get("429", 0)
    other_count = total_requests - count_200 - count_429
    throughput_rps = (total_requests / (wall_ms / 1000.0)) if wall_ms > 0 else 0.0

    checks = {
        "only_200_or_429": other_count == 0,
        "served_at_least_one_200": count_200 >= 1,
        "observed_429_backpressure": count_429 >= 1 and queue_rejected_total >= 1,
        "retry_after_present_on_429": retry_after_429_ok,
        "zero_active_slots_leaked": active_slots_after == 0,
        "zero_queue_waiters_leaked": queue_depth_after == 0,
        "metrics_200": metrics_resp.status_code == 200,
    }

    return {
        "name": "Bounded LLM Queue & 429 Backpressure Saturation",
        "passed": all(checks.values()),
        "config": {
            "total_requests": total_requests,
            "max_concurrent_llm": max_concurrent,
            "max_queue_depth": max_queue_depth,
            "llm_queue_timeout_s": queue_timeout_s,
            "upstream_delay_ms": round(upstream_delay_s * 1000.0, 1),
        },
        "status_counts": status_counts,
        "count_200": count_200,
        "count_429": count_429,
        "throughput_rps": round(throughput_rps, 2),
        "wall_time_ms": round(wall_ms, 2),
        "latency_all": _latency_stats_ms(latencies_all),
        "latency_200": _latency_stats_ms(latencies_200),
        "latency_429": _latency_stats_ms(latencies_429),
        "active_slots_after": active_slots_after,
        "queue_depth_after": queue_depth_after,
        "queue_wait_count": queue_wait_count,
        "queue_rejected_total": queue_rejected_total,
        "metrics_gap_note": (
            "metrics.py exports polymer_kb_llm_active_slots (not polymer_kb_llm_in_flight) "
            "and does not export polymer_kb_llm_queue_depth; waiter count verified via "
            "GatewayGovernanceMiddleware._queue_states."
        ),
        "checks": checks,
    }


async def _scenario_2_feedback_isolation(*, quick: bool) -> dict[str, Any]:
    """Scenario 2: /api/v1/feedback queue isolation & independent token-bucket rate limit."""

    slow_llm_delay_s = 0.12
    llm_slots = 4
    feedback_concurrency = 8
    rl_burst = 2
    rl_requests = 5

    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}
    entered_lock = threading.Lock()
    entered_count = 0
    all_llm_entered = asyncio.Event()

    def _on_enter() -> None:
        nonlocal entered_count
        with entered_lock:
            entered_count += 1
            reached = entered_count >= llm_slots
        if reached and "loop" in loop_holder:
            loop_holder["loop"].call_soon_threadsafe(all_llm_entered.set)

    fake_settings = SimpleNamespace(pg_database="polymer_kb", database_url=None)
    metrics_iso = GatewayMetricsRegistry()
    service_iso = _BenchService(llm_delay_s=slow_llm_delay_s, on_answer_enter=_on_enter)
    app_iso = _build_bench_app(
        service_iso,
        metrics_iso,
        max_concurrent_llm=llm_slots,
        max_queue_depth=4,
        llm_queue_timeout_s=0.5,
        llm_rate_limit_per_min=0,
    )

    feedback_payload = {
        "query": "PA66 GF30 Tg?",
        "rating": "up",
        "category": "accuracy",
        "note": "queue isolation check",
    }

    with patch("polymer_kb.api.portal_extras.get_settings", return_value=fake_settings):
        loop_holder["loop"] = asyncio.get_running_loop()
        transport_iso = httpx.ASGITransport(app=app_iso)
        async with httpx.AsyncClient(transport=transport_iso, base_url="http://bench") as client:
            llm_tasks = [
                asyncio.create_task(
                    _timed_request(
                        client,
                        "POST",
                        "/api/v1/answer",
                        json={"query": f"slow-llm-{i}"},
                    )
                )
                for i in range(llm_slots)
            ]
            await asyncio.wait_for(all_llm_entered.wait(), timeout=2.0)

            fb_wall_t0 = time.perf_counter()
            fb_results = await asyncio.gather(
                *[
                    _timed_request(client, "POST", "/api/v1/feedback", json=feedback_payload)
                    for _ in range(feedback_concurrency)
                ]
            )
            fb_wall_ms = (time.perf_counter() - fb_wall_t0) * 1000.0
            llm_still_running_after_fb = sum(1 for task in llm_tasks if not task.done())
            llm_results = await asyncio.gather(*llm_tasks)
            iso_metrics_resp = await client.get("/metrics")

    iso_samples = _parse_prometheus_samples(iso_metrics_resp.text)
    fb_statuses = [r.status_code for r, _ in fb_results]
    fb_latencies = [ms for _, ms in fb_results]
    llm_statuses = [r.status_code for r, _ in llm_results]
    llm_latencies = [ms for _, ms in llm_results]
    fb_stats = _latency_stats_ms(fb_latencies)
    llm_stats = _latency_stats_ms(llm_latencies)
    iso_active_slots_after = int(iso_samples.get("polymer_kb_llm_active_slots", -1))

    # Part B: independent rate limiting on /api/v1/feedback
    metrics_rl = GatewayMetricsRegistry()
    service_rl = _BenchService(llm_delay_s=0.01)
    app_rl = _build_bench_app(
        service_rl,
        metrics_rl,
        max_concurrent_llm=4,
        llm_rate_limit_per_min=60,
        llm_rate_limit_burst=rl_burst,
    )

    with patch("polymer_kb.api.portal_extras.get_settings", return_value=fake_settings):
        transport_rl = httpx.ASGITransport(app=app_rl)
        async with httpx.AsyncClient(transport=transport_rl, base_url="http://bench") as client:
            rl_results = []
            for idx in range(rl_requests):
                payload = {**feedback_payload, "note": f"rl-{idx}"}
                rl_results.append(await _timed_request(client, "POST", "/api/v1/feedback", json=payload))
            rl_metrics_resp = await client.get("/metrics")

    rl_samples = _parse_prometheus_samples(rl_metrics_resp.text)
    rl_statuses = [r.status_code for r, _ in rl_results]
    rl_201 = sum(1 for code in rl_statuses if code == 201)
    rl_429 = sum(1 for code in rl_statuses if code == 429)
    rl_retry_after_ok = all(
        r.headers.get("retry-after", "").isdigit() and int(r.headers["retry-after"]) >= 1
        for r, _ in rl_results
        if r.status_code == 429
    )
    rl_metric_key = 'polymer_kb_rate_limited_total{path_group="/api/v1/feedback"}'
    rl_metric_count = int(rl_samples.get(rl_metric_key, 0))

    max_allowed_fb_ms = slow_llm_delay_s * 1000.0 * 0.85
    checks = {
        "all_llm_200": len(llm_statuses) == llm_slots and all(c == 200 for c in llm_statuses),
        "all_feedback_201": len(fb_statuses) == feedback_concurrency and all(c == 201 for c in fb_statuses),
        "feedback_faster_than_llm_block": fb_stats["max_ms"] < max_allowed_fb_ms,
        "feedback_completed_during_llm_flight": llm_still_running_after_fb >= 1,
        "zero_active_slots_leaked": iso_active_slots_after == 0,
        "rate_limit_allowed_burst": rl_201 == rl_burst,
        "rate_limit_rejected_excess_429": rl_429 == (rl_requests - rl_burst),
        "rate_limit_retry_after_header": rl_retry_after_ok,
        "rate_limit_metric_recorded": rl_metric_count >= rl_429 >= 1,
    }

    return {
        "name": "Feedback Queue Isolation & Independent Rate Limiting",
        "passed": all(checks.values()),
        "quick": quick,
        "config": {
            "llm_slots": llm_slots,
            "slow_llm_delay_ms": round(slow_llm_delay_s * 1000.0, 1),
            "feedback_concurrency": feedback_concurrency,
            "rate_limit_per_min": 60,
            "rate_limit_burst": rl_burst,
            "rate_limit_requests": rl_requests,
        },
        "feedback_201_count": sum(1 for c in fb_statuses if c == 201),
        "feedback_all_201": all(c == 201 for c in fb_statuses),
        "feedback_wall_time_ms": round(fb_wall_ms, 2),
        "feedback_latency": fb_stats,
        "llm_latency": llm_stats,
        "llm_still_running_after_feedback": llm_still_running_after_fb,
        "iso_active_slots_after": iso_active_slots_after,
        "rate_limit_statuses": rl_statuses,
        "rate_limit_201": rl_201,
        "rate_limit_429": rl_429,
        "rate_limit_metric_count": rl_metric_count,
        "checks": checks,
    }


async def _scenario_3_circuit_breaker(*, quick: bool) -> dict[str, Any]:
    """Scenario 3: Upstream DashScope circuit breaker trip, fast-fail, and /metrics export."""

    threshold = 3
    reset_s = 30.0
    post_trip_calls = 5 if quick else 10
    status_seq = (503, 429, 503)
    mock_calls = 0

    def _failing_transport(request: httpx.Request) -> httpx.Response:
        nonlocal mock_calls
        idx = mock_calls
        mock_calls += 1
        status = status_seq[idx % len(status_seq)]
        time.sleep(0.004)
        return httpx.Response(status, json={"error": {"message": f"upstream failure {status}"}})

    metrics = GatewayMetricsRegistry()
    service = _BenchService(llm_delay_s=0.0)
    app = _build_bench_app(service, metrics)

    pre_trip_latencies_ms: list[float] = []
    post_trip_latencies_ms: list[float] = []
    pre_trip_statuses: list[int] = []
    post_trip_open_errors = 0

    _cleanup_bench_circuit_breaker(_BENCH_CB_NAME)
    try:
        with tempfile.TemporaryDirectory(prefix="polymer_kb_cb_bench_") as tmp_dir:
            client = DashScopeClient(
                Path(tmp_dir) / "llm_cache",
                api_key="sk-bench-offline-only",
                base_url="https://dashscope.bench.invalid/compatible-mode/v1",
                rerank_url="https://dashscope.bench.invalid/rerank",
                transport=httpx.MockTransport(_failing_transport),
                max_retries=0,
                retry_backoff_s=0.0,
                share_circuit_breaker=True,
                circuit_breaker_threshold=threshold,
                circuit_breaker_reset_s=reset_s,
                circuit_breaker_name=_BENCH_CB_NAME,
            )
            try:
                for i in range(threshold):
                    content_hash = hashlib.sha256(f"trip-{i}".encode()).hexdigest()
                    t0 = time.perf_counter()
                    try:
                        client.extract_structured(
                            content_hash=content_hash,
                            messages=[{"role": "user", "content": f"ping-{i}"}],
                            model_id="qwen-plus",
                            prompt_version="bench-v1",
                            schema_version="bench-v1",
                        )
                    except DashScopeHTTPError as exc:
                        pre_trip_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                        pre_trip_statuses.append(exc.status_code)

                for i in range(post_trip_calls):
                    content_hash = hashlib.sha256(f"post-{i}".encode()).hexdigest()
                    t0 = time.perf_counter()
                    try:
                        client.extract_structured(
                            content_hash=content_hash,
                            messages=[{"role": "user", "content": f"post-{i}"}],
                            model_id="qwen-plus",
                            prompt_version="bench-v1",
                            schema_version="bench-v1",
                        )
                    except DashScopeCircuitOpenError:
                        post_trip_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                        post_trip_open_errors += 1

                transport_asgi = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport_asgi, base_url="http://bench") as api_client:
                    metrics_resp = await api_client.get("/metrics")
            finally:
                client.close()
    finally:
        _cleanup_bench_circuit_breaker(_BENCH_CB_NAME)

    prom_text = metrics_resp.text
    samples = _parse_prometheus_samples(prom_text)
    open_key = f'polymer_kb_circuit_breaker_state{{endpoint="{_BENCH_CB_NAME}",state="open"}}'
    closed_key = f'polymer_kb_circuit_breaker_state{{endpoint="{_BENCH_CB_NAME}",state="closed"}}'
    half_open_key = f'polymer_kb_circuit_breaker_state{{endpoint="{_BENCH_CB_NAME}",state="half_open"}}'

    open_in_metrics = samples.get(open_key) == 1.0
    closed_is_zero = samples.get(closed_key) == 0.0
    half_open_is_zero = samples.get(half_open_key) == 0.0
    pre_stats = _latency_stats_ms(pre_trip_latencies_ms)
    post_stats = _latency_stats_ms(post_trip_latencies_ms)

    checks = {
        "tripped_after_threshold": len(pre_trip_statuses) == threshold and mock_calls == threshold,
        "all_post_trip_fast_failed": post_trip_open_errors == post_trip_calls,
        "fast_fail_p95_under_2ms": post_stats["p95_ms"] < 2.0,
        "metrics_200": metrics_resp.status_code == 200,
        "circuit_breaker_open_in_metrics": open_in_metrics and closed_is_zero and half_open_is_zero,
    }

    return {
        "name": "Upstream Circuit Breaker Trip & /metrics Export",
        "passed": all(checks.values()),
        "config": {
            "threshold": threshold,
            "reset_timeout_s": reset_s,
            "status_sequence": list(status_seq),
            "post_trip_calls": post_trip_calls,
        },
        "upstream_http_calls": mock_calls,
        "pre_trip_statuses": pre_trip_statuses,
        "pre_trip_latency": pre_stats,
        "post_trip_open_errors": post_trip_open_errors,
        "post_trip_latency": post_stats,
        "circuit_breaker_open_in_metrics": open_in_metrics,
        "observed_metric_line": f"{open_key} {int(samples[open_key])}" if open_key in samples else None,
        "checks": checks,
    }


async def _scenario_4_pdfium_render(*, quick: bool) -> dict[str, Any]:
    """Scenario 4: Concurrent single-page PDFium rendering under _PDFIUM_LOCK."""

    concurrency = 4 if quick else 8
    metrics = GatewayMetricsRegistry()

    with tempfile.TemporaryDirectory(prefix="polymer_kb_pdf_bench_") as tmp_dir:
        cache_dir = Path(tmp_dir)
        pdf_path = cache_dir / _BENCH_PDF_SHA256 / _BENCH_PDF_FP / "bench_origin.pdf"
        _write_minimal_pdf(pdf_path, num_pages=1, width=200.0, height=280.0)

        conn = _ThreadSafeBenchConn(
            blocks={
                (_BENCH_BLOCK_ID, "public"): {
                    "block_id": _BENCH_BLOCK_ID,
                    "doc_id": "doc-bench-1",
                    "page_no": 1,
                    "page_span": [1],
                    "bbox": [0, 0, 1000, 1000],
                    "sha256": _BENCH_PDF_SHA256,
                    "parser_fingerprint": _BENCH_PDF_FP,
                    "file_name": "bench_origin.pdf",
                    "scope_tag": "public",
                }
            }
        )
        service = _BenchService(llm_delay_s=0.0, conn=conn)
        app = _build_bench_app(service, metrics)
        fake_settings = SimpleNamespace(
            parsed_cache_dir=str(cache_dir),
            pg_database="polymer_kb",
            database_url=None,
        )

        with patch("polymer_kb.api.portal_extras.get_settings", return_value=fake_settings):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://bench") as client:
                wall_t0 = time.perf_counter()
                results = await asyncio.gather(
                    *[
                        _timed_request(
                            client,
                            "GET",
                            f"/api/v1/evidence/{_BENCH_BLOCK_ID}/page-image",
                            params={"scale": 1.0},
                        )
                        for _ in range(concurrency)
                    ]
                )
                wall_ms = (time.perf_counter() - wall_t0) * 1000.0

    statuses = [r.status_code for r, _ in results]
    latencies = [ms for _, ms in results]
    all_200 = len(statuses) == concurrency and all(c == 200 for c in statuses)
    all_png = all(
        r.headers.get("content-type", "").startswith("image/png") and r.content.startswith(_PNG_MAGIC)
        for r, _ in results
    )
    all_no_store = all(r.headers.get("cache-control") == "private, no-store" for r, _ in results)
    all_page_headers = all(
        r.headers.get("x-pdf-page-no") == "1" and r.headers.get("x-pdf-page-count") == "1"
        for r, _ in results
    )
    png_sizes = [len(r.content) for r, _ in results if r.status_code == 200]
    throughput_rps = (concurrency / (wall_ms / 1000.0)) if wall_ms > 0 else 0.0

    checks = {
        "pdfium_all_200": all_200,
        "all_valid_png": all_png,
        "all_private_no_store": all_no_store,
        "all_pdf_headers_present": all_page_headers,
    }

    return {
        "name": "Concurrent PDFium Single-Page Render (_PDFIUM_LOCK)",
        "passed": all(checks.values()),
        "config": {
            "concurrency": concurrency,
            "scale": 1.0,
            "page_size_pt": "200x280",
        },
        "statuses": statuses,
        "pdfium_all_200": all_200,
        "all_valid_png": all_png,
        "all_private_no_store": all_no_store,
        "png_bytes": png_sizes[0] if png_sizes else 0,
        "wall_time_ms": round(wall_ms, 2),
        "throughput_rps": round(throughput_rps, 2),
        "latency": _latency_stats_ms(latencies),
        "checks": checks,
    }


async def _run_all_async(*, quick: bool) -> dict[str, Any]:
    started_at = datetime.now(UTC).isoformat()
    t0 = time.perf_counter()

    s1 = await _scenario_1_queue_saturation(quick=quick)
    s2 = await _scenario_2_feedback_isolation(quick=quick)
    s3 = await _scenario_3_circuit_breaker(quick=quick)
    s4 = await _scenario_4_pdfium_render(quick=quick)

    total_ms = (time.perf_counter() - t0) * 1000.0
    scenarios = {
        "queue_saturation": s1,
        "feedback_isolation": s2,
        "circuit_breaker": s3,
        "pdfium_render": s4,
    }
    passed = all(bool(sc["passed"]) for sc in scenarios.values())
    leaked_slots = max(0, int(s1["active_slots_after"])) + max(0, int(s2["iso_active_slots_after"]))

    return {
        "benchmark": "polymer-kb-gateway-load",
        "mode": "quick" if quick else "full",
        "scope_note": (
            "In-process single-node ASGI benchmark via httpx.ASGITransport with mocked "
            "upstream LLM/DB stubs; NOT a multi-node distributed production load test."
        ),
        "started_at": started_at,
        "total_duration_ms": round(total_ms, 2),
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "cpu_count": os.cpu_count() or 1,
        },
        "passed": passed,
        "leaked_slots": leaked_slots,
        "circuit_breaker_open_in_metrics": bool(s3["circuit_breaker_open_in_metrics"]),
        "pdfium_all_200": bool(s4["pdfium_all_200"]),
        "scenarios": scenarios,
    }


def run_load_benchmark(*, quick: bool = False) -> dict[str, Any]:
    """Run all 4 gateway load scenarios synchronously and return structured metrics."""

    return asyncio.run(_run_all_async(quick=quick))


def render_markdown_report(result: dict[str, Any]) -> str:
    """Render a concise, factual Markdown benchmark report from structured results."""

    s1 = result["scenarios"]["queue_saturation"]
    s2 = result["scenarios"]["feedback_isolation"]
    s3 = result["scenarios"]["circuit_breaker"]
    s4 = result["scenarios"]["pdfium_render"]
    env = result["environment"]
    verdict = "PASS" if result["passed"] else "FAIL"

    repro_cmd = (
        "$env:OPENBLAS_NUM_THREADS=1; $env:OMP_NUM_THREADS=1; $env:MKL_NUM_THREADS=1; "
        ".\\.venv\\Scripts\\python.exe "
        "scripts/bench_gateway_load.py --write-markdown docs/LOAD_BENCHMARK_REPORT.md"
    )

    lines = [
        "# Gateway Concurrency & Saturation Load Benchmark Report",
        "",
        (
            f"> **Overall Verdict**: `{verdict}` | **Mode**: `{result['mode']}` | "
            f"**Run At (UTC)**: `{result['started_at']}` | **Total Duration**: `{result['total_duration_ms']} ms`"
        ),
        "",
        (
            "> **Scope Disclosure**: This report records **in-process single-node ASGI benchmark** "
            "results executed via `httpx.ASGITransport(app=app)` with mocked upstream LLM transports "
            "and in-memory DB stubs (zero external network, zero paid API calls). It validates gateway "
            "governance, concurrency caps, backpressure, circuit-breaker behavior, and PDFium lock "
            "safety — **not** multi-node distributed production throughput."
        ),
        "",
        "## Environment",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Platform | `{env['platform']}` |",
        f"| Python | `{env['python']}` |",
        f"| Logical CPUs | `{env['cpu_count']}` |",
        f"| Leaked LLM Slots | `{result['leaked_slots']}` |",
        f"| Circuit Breaker Open in `/metrics` | `{result['circuit_breaker_open_in_metrics']}` |",
        f"| PDFium All 200 | `{result['pdfium_all_200']}` |",
        "",
        "## Scenario Summary",
        "",
        "| # | Scenario | Status | Core Result | P50 / P95 / Max (ms) | Throughput |",
        "| --- | --- | --- | --- | --- | --- |",
        (
            f"| 1 | Bounded LLM Queue & 429 Saturation | `{'PASS' if s1['passed'] else 'FAIL'}` | "
            f"`200={s1['count_200']}`, `429={s1['count_429']}`, `slots_after={s1['active_slots_after']}` | "
            f"`{s1['latency_all']['p50_ms']} / {s1['latency_all']['p95_ms']} / {s1['latency_all']['max_ms']}` | "
            f"`{s1['throughput_rps']} req/s` |"
        ),
        (
            f"| 2 | Feedback Queue Isolation & Rate Limit | `{'PASS' if s2['passed'] else 'FAIL'}` | "
            f"`fb_201={s2['feedback_201_count']}` (during LLM hold), `rl={s2['rate_limit_201']}x201/{s2['rate_limit_429']}x429` | "
            f"`{s2['feedback_latency']['p50_ms']} / {s2['feedback_latency']['p95_ms']} / {s2['feedback_latency']['max_ms']}` | "
            f"`N/A` |"
        ),
        (
            f"| 3 | Circuit Breaker Trip & `/metrics` | `{'PASS' if s3['passed'] else 'FAIL'}` | "
            f"`upstream_calls={s3['upstream_http_calls']}`, `fast_fail={s3['post_trip_open_errors']}`, `open_metric={s3['circuit_breaker_open_in_metrics']}` | "
            f"`{s3['post_trip_latency']['p50_ms']} / {s3['post_trip_latency']['p95_ms']} / {s3['post_trip_latency']['max_ms']}` | "
            f"`N/A` |"
        ),
        (
            f"| 4 | Concurrent PDFium Render (`_PDFIUM_LOCK`) | `{'PASS' if s4['passed'] else 'FAIL'}` | "
            f"`all_200={s4['pdfium_all_200']}`, `png_bytes={s4['png_bytes']}`, `no_store={s4['all_private_no_store']}` | "
            f"`{s4['latency']['p50_ms']} / {s4['latency']['p95_ms']} / {s4['latency']['max_ms']}` | "
            f"`{s4['throughput_rps']} req/s` |"
        ),
        "",
        "## Detailed Results",
        "",
        "### 1. Bounded LLM Queue & 429 Backpressure Saturation",
        "",
        (
            f"- **Config**: `total={s1['config']['total_requests']}`, "
            f"`max_concurrent_llm={s1['config']['max_concurrent_llm']}`, "
            f"`max_queue_depth={s1['config']['max_queue_depth']}`, "
            f"`llm_queue_timeout_s={s1['config']['llm_queue_timeout_s']}`, "
            f"simulated upstream latency `{s1['config']['upstream_delay_ms']} ms`."
        ),
        f"- **Status Distribution**: `{json.dumps(s1['status_counts'], sort_keys=True)}`",
        (
            f"- **200 Latency (ms)**: P50 `{s1['latency_200']['p50_ms']}`, "
            f"P95 `{s1['latency_200']['p95_ms']}`, Max `{s1['latency_200']['max_ms']}`"
        ),
        (
            f"- **429 Latency (ms)**: P50 `{s1['latency_429']['p50_ms']}`, "
            f"P95 `{s1['latency_429']['p95_ms']}`, Max `{s1['latency_429']['max_ms']}`"
        ),
        (
            f"- **Wall Time / Throughput**: `{s1['wall_time_ms']} ms` / `{s1['throughput_rps']} req/s`"
        ),
        (
            f"- **Post-Run Leak Check**: `polymer_kb_llm_active_slots={s1['active_slots_after']}`, "
            f"`internal_queue_waiters={s1['queue_depth_after']}`, "
            f"`polymer_kb_llm_queue_rejected_total={s1['queue_rejected_total']}`"
        ),
        f"- **Observability Note**: {s1['metrics_gap_note']}",
        "",
        "### 2. Write-Endpoint Queue Isolation & Independent Rate Limiting",
        "",
        (
            f"- **Config**: `{s2['config']['llm_slots']}` slow (`{s2['config']['slow_llm_delay_ms']} ms`) "
            f"`POST /api/v1/answer` calls holding all LLM slots while "
            f"`{s2['config']['feedback_concurrency']}` concurrent `POST /api/v1/feedback` requests execute."
        ),
        (
            f"- **Feedback Latency (ms)**: P50 `{s2['feedback_latency']['p50_ms']}`, "
            f"P95 `{s2['feedback_latency']['p95_ms']}`, Max `{s2['feedback_latency']['max_ms']}` "
            f"(wall `{s2['feedback_wall_time_ms']} ms`; slow LLM requests still running after feedback finished: "
            f"`{s2['llm_still_running_after_feedback']}/{s2['config']['llm_slots']}`)."
        ),
        (
            f"- **Slow LLM Latency (ms)**: P50 `{s2['llm_latency']['p50_ms']}`, "
            f"P95 `{s2['llm_latency']['p95_ms']}`, Max `{s2['llm_latency']['max_ms']}`"
        ),
        (
            f"- **Independent Rate Limit**: `rate_per_min={s2['config']['rate_limit_per_min']}`, "
            f"`burst={s2['config']['rate_limit_burst']}`, statuses `{s2['rate_limit_statuses']}`, "
            f"`polymer_kb_rate_limited_total{{path_group=\"/api/v1/feedback\"}}={s2['rate_limit_metric_count']}`."
        ),
        f"- **Post-Run Leak Check**: `polymer_kb_llm_active_slots={s2['iso_active_slots_after']}`",
        "",
        "### 3. Upstream Circuit Breaker Trip & `/metrics` Observability",
        "",
        (
            f"- **Config**: `threshold={s3['config']['threshold']}`, "
            f"`reset_timeout_s={s3['config']['reset_timeout_s']}`, "
            f"failure sequence `{s3['config']['status_sequence']}`, "
            f"`post_trip_calls={s3['config']['post_trip_calls']}`."
        ),
        f"- **Upstream HTTP Calls Executed**: `{s3['upstream_http_calls']}` (zero extra calls after trip)",
        (
            f"- **Pre-Trip Failure Latency (ms)**: P50 `{s3['pre_trip_latency']['p50_ms']}`, "
            f"P95 `{s3['pre_trip_latency']['p95_ms']}`, Max `{s3['pre_trip_latency']['max_ms']}`"
        ),
        (
            f"- **Post-Trip Fast-Fail Latency (ms)**: P50 `{s3['post_trip_latency']['p50_ms']}`, "
            f"P95 `{s3['post_trip_latency']['p95_ms']}`, Max `{s3['post_trip_latency']['max_ms']}`"
        ),
        f"- **`/metrics` Sample**: `{s3['observed_metric_line']}`",
        "",
        "### 4. Concurrent PDFium Single-Page Render (`_PDFIUM_LOCK`)",
        "",
        (
            f"- **Config**: `concurrency={s4['config']['concurrency']}`, "
            f"`scale={s4['config']['scale']}`, `page_size_pt={s4['config']['page_size_pt']}`."
        ),
        (
            f"- **Integrity**: `all_200={s4['pdfium_all_200']}`, `all_valid_png={s4['all_valid_png']}`, "
            f"`all_private_no_store={s4['all_private_no_store']}`, `png_bytes={s4['png_bytes']}`."
        ),
        (
            f"- **Latency (ms)**: P50 `{s4['latency']['p50_ms']}`, "
            f"P95 `{s4['latency']['p95_ms']}`, Max `{s4['latency']['max_ms']}` "
            f"(wall `{s4['wall_time_ms']} ms`, throughput `{s4['throughput_rps']} req/s`)."
        ),
        "",
        "## Reproduction Command",
        "",
        "```powershell",
        repro_cmd,
        "```",
        "",
    ]
    return "\n".join(lines)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run in-process ASGI concurrency, saturation, circuit-breaker, and PDFium load benchmarks."
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Run reduced-concurrency smoke benchmark (< 3s).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON benchmark results to stdout.",
    )
    parser.add_argument(
        "--write-markdown",
        type=Path,
        default=None,
        help="Write rendered Markdown benchmark report to this path.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    result = run_load_benchmark(quick=bool(args.quick))

    if args.write_markdown is not None:
        out_path = Path(args.write_markdown)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(render_markdown_report(result), encoding="utf-8")

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status_label = "PASS" if result["passed"] else "FAIL"
        print(
            f"[bench_gateway_load] {status_label} mode={result['mode']} "
            f"duration_ms={result['total_duration_ms']} "
            f"leaked_slots={result['leaked_slots']} "
            f"cb_open_in_metrics={result['circuit_breaker_open_in_metrics']} "
            f"pdfium_all_200={result['pdfium_all_200']}"
        )
        for key, sc in result["scenarios"].items():
            sc_label = "PASS" if sc["passed"] else "FAIL"
            print(f"  - {key}: {sc_label}")
        if args.write_markdown is not None:
            print(f"  wrote markdown report: {args.write_markdown}")

    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
