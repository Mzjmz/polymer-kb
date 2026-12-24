"""Offline tests for W11-01B: bounded concurrency queue, rate limiting, Redis fallback,
Prometheus /metrics, docs/schema auth, security headers, rich audit logs, and OpenAI usage.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal, is_auth_exempt_path
from polymer_kb.api.metrics import (
    PROMETHEUS_CONTENT_TYPE,
    GatewayMetricsRegistry,
    _normalize_path_group,
    estimate_cost_rmb,
    estimate_token_count,
)
from polymer_kb.api.middleware import (
    AUDIT_LOGGER_NAME,
    GatewayGovernanceMiddleware,
    RedisTokenBucketRateLimiter,
    _parse_trusted_proxies,
    _resolve_client_ip,
    is_heavy_llm_path,
)
from polymer_kb.api.schemas import (
    AnswerCitationPayload,
    AnswerResponse,
    HealthResponse,
    RouteDecisionPayload,
    RoutedQueryResponse,
)

_EXPECTED_OPENAPI_PATHS = frozenset(
    {
        "/healthz",
        "/readyz",
        "/api/v1/entities/resolve",
        "/api/v1/query/properties",
        "/api/v1/query",
        "/api/v1/answer",
        "/api/v1/search/literature",
        "/api/v1/evidence/{block_id}",
        "/api/v1/documents/{doc_id}/revisions",
        "/api/v1/projects",
        "/api/v1/projects/{project_code}/snapshot",
        "/api/v1/projects/{project_code}/advise",
        "/api/v1/catalog/overview",
        "/api/v1/catalog/documents",
        "/api/v1/catalog/grades",
    }
)


def _make_answer(query: str, text: str = "PA66 GF30 tensile strength is 190 MPa.") -> AnswerResponse:
    route = RouteDecisionPayload(
        mode="C",
        triggered_mode_a=True,
        trigger_reasons=["grade"],
        has_mechanism_intent=True,
        routing_enabled=True,
    )
    q_resp = RoutedQueryResponse(
        query=query,
        route=route,
        abstained=False,
    )
    return AnswerResponse(
        query=query,
        route=route,
        abstained=False,
        answer_text=text,
        structured_answer_text=text,
        mechanism_answer_text="Glass fiber reinforces the PA66 matrix.",
        citations=[
            AnswerCitationPayload(
                doc_id="doc-1",
                block_id="blk-1",
                page_no=2,
                evidence_role="verified_fact",
                file_name="Zytel_70G33L.pdf",
                verified=True,
                excerpt="190 MPa",
            )
        ],
        warnings=[],
        query_response=q_resp,
    )


class _FakeService:
    default_verify_answer = True

    def __init__(self, *, usage: dict[str, int] | None = None) -> None:
        self._usage = usage

    def health(self) -> HealthResponse:
        return HealthResponse(status="ok", service="polymer-kb")

    def answer_query(self, req: Any, **_kwargs: Any) -> AnswerResponse:
        ans = _make_answer(req.query)
        if self._usage is not None:
            return ans.model_copy(update={"usage": self._usage})
        return ans

    def resolve_material_entity(self, query: str, **_kwargs: Any) -> dict[str, Any]:
        return {"query": query, "matches": []}

    def close(self) -> None:
        return None


class _FakeStreamingService(_FakeService):
    def answer_query(
        self,
        req: Any,
        on_stage: Any = None,
        on_structured: Any = None,
        on_token: Any = None,
        cancel_event: Any = None,
    ) -> AnswerResponse:
        ans = super().answer_query(req)
        if on_stage is not None:
            on_stage("route", {"mode": "C"})
        if on_token is not None and (cancel_event is None or not cancel_event.is_set()):
            on_token("Glass fiber ")
            on_token("reinforces PA66.")
        return ans


# ---------------------------------------------------------------------------
# 1. Bounded Concurrency Queue (20 concurrent requests, overflow rejection)
# ---------------------------------------------------------------------------


def test_bounded_concurrency_queue_handles_20_concurrent_requests() -> None:
    metrics = GatewayMetricsRegistry()
    app = FastAPI()

    @app.post("/api/v1/answer")
    async def slow_answer() -> dict[str, str]:
        await asyncio.sleep(0.03)
        return {"status": "ok"}

    app.add_middleware(
        GatewayGovernanceMiddleware,
        auth_policy=AuthPolicy(mode="none"),
        max_concurrent_llm=4,
        llm_queue_timeout_s=5.0,
        metrics_registry=metrics,
        audit_log_enabled=False,
    )

    async def _run() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            tasks = [client.post("/api/v1/answer", json={"query": f"q{i}"}) for i in range(20)]
            return await asyncio.gather(*tasks)

    responses = asyncio.run(_run())
    assert len(responses) == 20
    assert all(r.status_code == 200 for r in responses), [r.status_code for r in responses]

    prom = metrics.render_prometheus()
    assert "polymer_kb_llm_queue_wait_seconds_count 20" in prom
    assert "polymer_kb_llm_active_slots 0" in prom
    assert "polymer_kb_llm_queue_rejected_total 0" in prom


def test_bounded_concurrency_queue_overflow_returns_429_rate_limited() -> None:
    metrics = GatewayMetricsRegistry()
    app = FastAPI()
    release_event = asyncio.Event()
    started_count = 0

    @app.post("/api/v1/answer")
    async def held_answer() -> dict[str, str]:
        nonlocal started_count
        started_count += 1
        await release_event.wait()
        return {"status": "ok"}

    app.add_middleware(
        GatewayGovernanceMiddleware,
        auth_policy=AuthPolicy(mode="none"),
        max_concurrent_llm=2,
        llm_queue_timeout_s=2.0,
        max_queue_depth=2,
        metrics_registry=metrics,
        audit_log_enabled=False,
    )

    async def _run() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            tasks = [asyncio.create_task(client.post("/api/v1/answer", json={"query": f"q{i}"})) for i in range(6)]
            await asyncio.sleep(0.08)
            release_event.set()
            return await asyncio.gather(*tasks)

    responses = asyncio.run(_run())
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200, 200, 200, 200, 429, 429]
    rejected = [r for r in responses if r.status_code == 429]
    for r in rejected:
        assert r.json()["error"]["code"] == "RATE_LIMITED"
        assert int(r.headers["Retry-After"]) >= 1

    prom = metrics.render_prometheus()
    assert "polymer_kb_llm_queue_rejected_total 2" in prom
    assert 'polymer_kb_errors_total{code="RATE_LIMITED"} 2' in prom


# ---------------------------------------------------------------------------
# 2. Expanded heavy LLM / rate-limited paths (/mcp, import, clone, etc.)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/mcp",
        "/mcp/",
        "/api/v1/projects/import",
        "/api/v1/projects/alpha/runs/clone",
        "/api/v1/projects/alpha/report-drafts/extract",
        "/api/v1/projects/alpha/report-drafts/rev-123/confirm",
        "/api/v1/review/rev-456/decision",
        "/api/v1/query/properties",
        "/api/v1/query/routed",
        "/api/v1/answer",
        "/api/v1/answer/stream",
        "/api/v1/projects/alpha/advise",
        "/api/v1/projects/alpha/advise/stream",
        "/v1/chat/completions",
    ],
)
def test_is_heavy_llm_path_covers_all_required_post_routes(path: str) -> None:
    assert is_heavy_llm_path(path, "POST") is True
    assert is_heavy_llm_path(path, "GET") is False


def test_mcp_and_project_import_are_rate_limited_and_concurrency_governed() -> None:
    metrics = GatewayMetricsRegistry()
    app = FastAPI()

    @app.post("/mcp")
    async def mcp_post() -> dict[str, str]:
        return {"ok": "mcp"}

    @app.post("/api/v1/projects/import")
    async def import_post() -> dict[str, str]:
        return {"ok": "import"}

    app.add_middleware(
        GatewayGovernanceMiddleware,
        auth_policy=AuthPolicy(mode="none"),
        max_concurrent_llm=4,
        llm_rate_limit_per_min=60,
        llm_rate_limit_burst=2,
        metrics_registry=metrics,
        audit_log_enabled=False,
    )

    with TestClient(app) as client:
        assert client.post("/mcp", json={}).status_code == 200
        assert client.post("/api/v1/projects/import", json={}).status_code == 200
        r3 = client.post("/mcp", json={})
        assert r3.status_code == 429
        assert r3.json()["error"]["code"] == "TOO_MANY_REQUESTS"
        assert int(r3.headers["Retry-After"]) >= 1

    prom = metrics.render_prometheus()
    assert 'polymer_kb_rate_limited_total{path_group="/mcp"} 1' in prom


# ---------------------------------------------------------------------------
# 3. Trusted-proxy X-Forwarded-For & anti-spoofing
# ---------------------------------------------------------------------------


def test_trusted_proxy_xff_resolution_and_anti_spoofing() -> None:
    trusted = _parse_trusted_proxies("10.0.0.0/8, 172.16.0.10")

    # Untrusted peer: X-Forwarded-For MUST be ignored!
    ip_untrusted = _resolve_client_ip(
        {"client": ("203.0.113.9", 54321)},
        {"x-forwarded-for": "1.2.3.4, 5.6.7.8"},
        trusted,
    )
    assert ip_untrusted == "203.0.113.9"

    # Trusted proxy chain: rightmost non-trusted hop wins (client spoof on left ignored!).
    ip_trusted = _resolve_client_ip(
        {"client": ("10.1.2.3", 54321)},
        {"x-forwarded-for": "9.9.9.9, 198.51.100.42, 10.2.3.4"},
        trusted,
    )
    assert ip_trusted == "198.51.100.42"

    # All hops trusted -> leftmost valid hop returned.
    ip_all_trusted = _resolve_client_ip(
        {"client": ("172.16.0.10", 54321)},
        {"x-forwarded-for": "10.0.0.5, 10.0.0.6"},
        trusted,
    )
    assert ip_all_trusted == "10.0.0.5"

    # No trusted proxies configured -> always ignore XFF.
    ip_no_config = _resolve_client_ip(
        {"client": ("10.1.2.3", 54321)},
        {"x-forwarded-for": "198.51.100.77"},
        (),
    )
    assert ip_no_config == "10.1.2.3"


# ---------------------------------------------------------------------------
# 4. RedisTokenBucketRateLimiter graceful fallback
# ---------------------------------------------------------------------------


def test_redis_rate_limiter_fallback_when_missing_or_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    # Empty URL -> in-memory fallback immediately.
    rl_empty = RedisTokenBucketRateLimiter(rate_per_min=60, burst=2, redis_url="")
    assert rl_empty.using_fallback is True
    assert rl_empty.backend == "memory"
    assert rl_empty.allow("k1", now=100.0)[0] is True
    assert rl_empty.allow("k1", now=100.0)[0] is True
    allowed, retry = rl_empty.allow("k1", now=100.0)
    assert allowed is False and retry > 0

    # Fake redis module that raises on eval -> falls back gracefully without crashing.
    class _BrokenRedisClient:
        def eval(self, *_args: Any, **_kwargs: Any) -> Any:
            raise ConnectionError("redis down")

    fake_redis_mod = types.ModuleType("redis")
    fake_redis_cls = types.SimpleNamespace(from_url=lambda *_a, **_kw: _BrokenRedisClient())
    fake_redis_mod.Redis = fake_redis_cls  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "redis", fake_redis_mod)

    rl_broken = RedisTokenBucketRateLimiter(
        rate_per_min=60,
        burst=1,
        redis_url="redis://127.0.0.1:6399/0",
    )
    assert rl_broken.backend == "redis"
    assert rl_broken.allow("caller:a", now=10.0)[0] is True
    allowed2, _ = rl_broken.allow("caller:a", now=10.0)
    assert allowed2 is False


# ---------------------------------------------------------------------------
# 5. Prometheus /metrics, path cardinality normalization & 15-path OpenAPI
# ---------------------------------------------------------------------------


def test_path_normalization_collapses_dynamic_ids() -> None:
    assert _normalize_path_group("/api/v1/projects/alpha/advise") == "/api/v1/projects/{code}/advise"
    assert _normalize_path_group("/api/v1/projects/beta/report-drafts/r99/confirm") == (
        "/api/v1/projects/{code}/report-drafts/{id}/confirm"
    )
    assert _normalize_path_group("/api/v1/projects/import") == "/api/v1/projects/import"
    assert _normalize_path_group("/api/v1/review/42/decision") == "/api/v1/review/{id}/decision"
    assert _normalize_path_group("/api/v1/evidence/blk-xyz-123") == "/api/v1/evidence/{id}"
    assert _normalize_path_group("/api/v1/documents/doc-7/revisions") == "/api/v1/documents/{id}/revisions"
    assert _normalize_path_group("/mcp/sse") == "/mcp"
    assert _normalize_path_group("/totally/unknown/id/12345") == "/other"


def test_metrics_endpoint_hidden_from_openapi_and_auth_protected() -> None:
    metrics = GatewayMetricsRegistry()
    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-admin": AuthPrincipal(
                caller_id="ops",
                role="admin",
                allowed_scopes=frozenset({"*"}),
                authenticated=True,
            )
        },
    )
    app = create_app(
        _FakeService(),  # type: ignore[arg-type]
        auth_policy=policy,
        enable_mcp_http=False,
        metrics_registry=metrics,
        audit_log_enabled=False,
    )

    with TestClient(app) as client:
        # Unauthenticated /metrics -> 401
        assert client.get("/metrics").status_code == 401

        # Authenticated /openapi.json stays EXACT 15 paths (no /metrics!)
        schema = client.get("/openapi.json", headers={"X-API-Key": "pk-admin"})
        assert schema.status_code == 200
        paths = set(schema.json()["paths"])
        assert paths == _EXPECTED_OPENAPI_PATHS
        assert "/metrics" not in paths

        # Authenticated /metrics -> valid Prometheus 0.0.4 exposition
        m_resp = client.get("/metrics", headers={"X-API-Key": "pk-admin"})
        assert m_resp.status_code == 200
        assert m_resp.headers["content-type"].startswith(PROMETHEUS_CONTENT_TYPE.split(";")[0])
        body = m_resp.text
        assert "# TYPE polymer_kb_http_requests_total counter" in body
        assert "# TYPE polymer_kb_http_request_duration_seconds histogram" in body
        assert "# TYPE polymer_kb_llm_queue_wait_seconds histogram" in body
        assert "# TYPE polymer_kb_llm_active_slots gauge" in body
        assert "# TYPE polymer_kb_llm_queue_rejected_total counter" in body
        assert "# TYPE polymer_kb_rate_limited_total counter" in body
        assert "# TYPE polymer_kb_tokens_total counter" in body
        assert "# TYPE polymer_kb_estimated_cost_rmb_total counter" in body
        assert "# TYPE polymer_kb_errors_total counter" in body
        assert 'le="0.025"' in body and 'le="30"' in body and 'le="+Inf"' in body


# ---------------------------------------------------------------------------
# 6. Docs/OpenAPI auth in api_key mode, /healthz zero-IO, security headers & rich audit
# ---------------------------------------------------------------------------


def test_docs_and_openapi_require_auth_in_api_key_mode_while_healthz_zero_io(
    tmp_path: Path,
) -> None:
    assert is_auth_exempt_path("/docs", "GET") is False
    assert is_auth_exempt_path("/redoc", "GET") is False
    assert is_auth_exempt_path("/openapi.json", "GET") is False
    assert is_auth_exempt_path("/metrics", "GET") is False
    assert is_auth_exempt_path("/healthz", "GET") is True
    assert is_auth_exempt_path("/", "GET") is True

    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-reader": AuthPrincipal(
                caller_id="alice",
                role="reader",
                allowed_scopes=frozenset({"public", "project:alpha"}),
                authenticated=True,
            )
        },
    )
    app = create_app(
        _FakeService(),  # type: ignore[arg-type]
        auth_policy=policy,
        enable_mcp_http=False,
        audit_log_enabled=True,
        trusted_proxies="127.0.0.1, testclient",
    )

    log_file = tmp_path / "no_create" / "audit.jsonl"
    fake_settings = types.SimpleNamespace(
        gateway_audit_log_enabled=True,
        gateway_audit_log_file=log_file,
        gateway_audit_log_max_bytes=1024 * 1024,
        gateway_audit_log_backup_count=2,
        gateway_trusted_proxies="127.0.0.1",
        gateway_max_concurrent_llm=4,
        gateway_llm_queue_timeout_s=15.0,
        gateway_llm_rate_limit_per_min=0,
        gateway_llm_rate_limit_burst=0,
        gateway_redis_url="",
        cors_origins_list=(),
    )

    with (
        patch(
            "polymer_kb.api.middleware.get_settings",
            side_effect=AssertionError("get_settings must NOT be called for /healthz"),
        ),
        TestClient(app) as client,
    ):
        hz = client.get("/healthz")
        assert hz.status_code == 200
        assert not log_file.exists()
        assert "default-src 'self'" in hz.headers["Content-Security-Policy"]
        assert "script-src 'self';" in hz.headers["Content-Security-Policy"]
        assert hz.headers["Permissions-Policy"] == "camera=(), microphone=(), geolocation=()"
        assert hz.headers["Cross-Origin-Opener-Policy"] == "same-origin"

    with (
        patch("polymer_kb.api.middleware.get_settings", return_value=fake_settings),
        TestClient(app) as client,
    ):
        for protected_path in ("/docs", "/redoc", "/openapi.json", "/metrics"):
            assert client.get(protected_path).status_code == 401
        assert client.get("/docs", headers={"X-API-Key": "pk-reader"}).status_code == 200
        assert client.get("/redoc", headers={"X-API-Key": "pk-reader"}).status_code == 200
        assert client.get("/openapi.json", headers={"X-API-Key": "pk-reader"}).status_code == 200

        # Docs CSP allows Swagger CDN while API CSP remains strict
        docs_resp = client.get("/docs", headers={"X-API-Key": "pk-reader"})
        assert "cdn.jsdelivr.net" in docs_resp.headers["Content-Security-Policy"]

    # auth_mode == "none": docs/openapi remain public
    open_app = create_app(
        _FakeService(),  # type: ignore[arg-type]
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    with TestClient(open_app) as client:
        assert client.get("/docs").status_code == 200
        assert client.get("/redoc").status_code == 200
        assert client.get("/openapi.json").status_code == 200


def test_rich_audit_record_includes_client_ip_ua_project_scope_and_action(
    caplog: pytest.LogCaptureFixture,
) -> None:
    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-rev": AuthPrincipal(
                caller_id="bob",
                role="reviewer",
                allowed_scopes=frozenset({"public", "project:alpha"}),
                authenticated=True,
            )
        },
    )
    app = FastAPI()

    @app.post("/api/v1/projects/{project_code}/advise")
    def advise(project_code: str) -> dict[str, str]:
        return {"project_code": project_code}

    app.add_middleware(
        GatewayGovernanceMiddleware,
        auth_policy=policy,
        trusted_proxies="testclient",
        audit_log_enabled=True,
    )
    fake_settings = types.SimpleNamespace(
        gateway_audit_log_enabled=True,
        gateway_audit_log_file=None,
        gateway_max_concurrent_llm=4,
        gateway_llm_queue_timeout_s=15.0,
        gateway_llm_rate_limit_per_min=0,
        gateway_llm_rate_limit_burst=0,
        gateway_redis_url="",
        cors_origins_list=(),
    )
    long_ua = "PolymerAgent/1.0\r\n" + ("X" * 200)
    with (
        patch("polymer_kb.api.middleware.get_settings", return_value=fake_settings),
        caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/v1/projects/alpha/advise",
            json={"caller_scope_filter": "project:alpha"},
            headers={"X-API-Key": "pk-rev", "User-Agent": long_ua},
        )
        assert resp.status_code == 200

    records = [
        json.loads(r.getMessage())
        for r in caplog.records
        if r.name == AUDIT_LOGGER_NAME and r.getMessage().startswith("{")
    ]
    assert len(records) == 1
    rec = records[0]
    assert rec["caller_id"] == "bob"
    assert rec["action"] == "advise"
    assert rec["project_code"] == "alpha"
    assert rec["scope_tag"] == "project:alpha"
    assert rec["client_ip"] is not None
    assert "\r" not in rec["user_agent"] and "\n" not in rec["user_agent"]
    assert len(rec["user_agent"]) == 160


# ---------------------------------------------------------------------------
# 7. OpenAI-compatible real token usage (sync & streaming include_usage=True)
# ---------------------------------------------------------------------------


def test_openai_compat_real_usage_sync_and_stream_include_usage() -> None:
    metrics = GatewayMetricsRegistry()
    app = create_app(
        _FakeStreamingService(),  # type: ignore[arg-type]
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        enable_openai_compat=True,
        metrics_registry=metrics,
        audit_log_enabled=False,
    )

    with TestClient(app) as client:
        sync_resp = client.post(
            "/v1/chat/completions",
            json={
                "model": "polymer-kb",
                "messages": [{"role": "user", "content": "PA66 GF30 拉伸强度是多少？"}],
            },
        )
        assert sync_resp.status_code == 200
        usage = sync_resp.json()["usage"]
        assert usage["prompt_tokens"] > 0
        assert usage["completion_tokens"] > 0
        assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]

        stream_resp = client.post(
            "/v1/chat/completions",
            json={
                "model": "polymer-kb",
                "stream": True,
                "stream_options": {"include_usage": True},
                "messages": [{"role": "user", "content": "Explain PA66 GF30 tensile strength."}],
            },
        )
        assert stream_resp.status_code == 200
        sse_lines = [
            line[6:]
            for line in stream_resp.text.splitlines()
            if line.startswith("data: ") and line != "data: [DONE]"
        ]
        chunks = [json.loads(item) for item in sse_lines]
        usage_chunks = [c for c in chunks if "usage" in c]
        assert len(usage_chunks) == 1
        assert usage_chunks[0]["choices"] == []
        s_usage = usage_chunks[0]["usage"]
        assert s_usage["prompt_tokens"] > 0
        assert s_usage["completion_tokens"] > 0
        assert s_usage["total_tokens"] == s_usage["prompt_tokens"] + s_usage["completion_tokens"]

    prom = metrics.render_prometheus()
    assert 'polymer_kb_tokens_total{endpoint="/v1/chat/completions",token_type="prompt"}' in prom
    assert 'polymer_kb_tokens_total{endpoint="/v1/chat/completions",token_type="completion"}' in prom
    assert 'polymer_kb_estimated_cost_rmb_total{endpoint="/v1/chat/completions"}' in prom

    # Helper sanity checks
    assert estimate_token_count("") == 0
    assert estimate_token_count("高分子材料") >= 5
    assert estimate_cost_rmb(1000, 1000) > 0


# ---------------------------------------------------------------------------
# 8. W11-01 Track B Adversarial Review Regression Tests
# ---------------------------------------------------------------------------


def test_redis_rate_limiter_uses_hset_cooldown_and_offloads_off_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from polymer_kb.api.middleware import _REDIS_TOKEN_BUCKET_LUA

    assert "HSET" in _REDIS_TOKEN_BUCKET_LUA
    assert "HMSET" not in _REDIS_TOKEN_BUCKET_LUA

    now_box = [1000.0]
    eval_calls: list[tuple[int, str]] = []
    should_fail = [True]

    class _TrackingRedisClient:
        def eval(self, script: str, *_args: Any, **_kwargs: Any) -> list[Any]:
            eval_calls.append((threading.get_ident(), script))
            if should_fail[0]:
                raise ConnectionError("redis unreachable")
            return [1, "0"]

    fake_redis_mod = types.ModuleType("redis")
    fake_redis_mod.Redis = types.SimpleNamespace(  # type: ignore[attr-defined]
        from_url=lambda *_a, **_kw: _TrackingRedisClient()
    )
    monkeypatch.setitem(sys.modules, "redis", fake_redis_mod)

    limiter = RedisTokenBucketRateLimiter(
        rate_per_min=60,
        burst=3,
        redis_url="redis://127.0.0.1:6399/0",
        reconnect_cooldown_s=30.0,
        clock=lambda: now_box[0],
    )
    # 1st call fails -> enters 30s cooldown, uses fallback
    assert limiter.allow("caller:1", now=10.0)[0] is True
    assert len(eval_calls) == 1
    assert limiter.in_cooldown is True
    assert limiter.using_fallback is True

    # Subsequent calls during cooldown MUST NOT hit Redis at all
    now_box[0] = 1015.0
    assert limiter.allow("caller:1", now=10.0)[0] is True
    assert limiter.allow("caller:1", now=10.0)[0] is True
    assert len(eval_calls) == 1

    # After cooldown expires, allow_async offloads eval to a worker thread (not event-loop thread)
    now_box[0] = 1031.0
    should_fail[0] = False
    assert limiter.in_cooldown is False

    async def _call_async() -> tuple[int, tuple[bool, float]]:
        loop_tid = threading.get_ident()
        res = await limiter.allow_async("caller:1", now=11.0)
        return loop_tid, res

    loop_tid, (allowed, retry_after) = asyncio.run(_call_async())
    assert allowed is True and retry_after == 0.0
    assert len(eval_calls) == 2
    assert eval_calls[-1][0] != loop_tid
    assert "HSET" in eval_calls[-1][1]
    assert "HMSET" not in eval_calls[-1][1]
    assert limiter.in_cooldown is False


def test_middleware_reads_settings_redis_url_when_explicit_rate_limit_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_urls: list[str] = []

    class _DummyRedisClient:
        def eval(self, *_a: Any, **_kw: Any) -> list[Any]:
            return [1, "0"]

    fake_redis_mod = types.ModuleType("redis")
    fake_redis_mod.Redis = types.SimpleNamespace(  # type: ignore[attr-defined]
        from_url=lambda url, **_kw: (seen_urls.append(url) or _DummyRedisClient())
    )
    monkeypatch.setitem(sys.modules, "redis", fake_redis_mod)

    fake_settings = types.SimpleNamespace(
        gateway_redis_url="redis://127.0.0.1:6379/5",
        gateway_llm_rate_limit_per_min=0,
        gateway_llm_rate_limit_burst=0,
    )
    mw = GatewayGovernanceMiddleware(
        FastAPI(),
        auth_policy=AuthPolicy(mode="none"),
        llm_rate_limit_per_min=60,
        llm_rate_limit_burst=5,
        # redis_url deliberately omitted (None) -> must read settings.gateway_redis_url
    )
    with patch("polymer_kb.api.middleware.get_settings", return_value=fake_settings):
        limiter = mw._get_rate_limiter()
    assert isinstance(limiter, RedisTokenBucketRateLimiter)
    assert seen_urls == ["redis://127.0.0.1:6379/5"]


def test_concurrency_queue_zero_timeout_no_slot_leak_and_blocks_barging() -> None:
    metrics = GatewayMetricsRegistry()
    app = FastAPI()
    gate = asyncio.Event()
    entered: list[str] = []

    @app.post("/api/v1/answer")
    async def endpoint(tag: str = "x") -> dict[str, str]:
        entered.append(tag)
        if tag == "hold":
            await gate.wait()
        return {"tag": tag}

    app.add_middleware(
        GatewayGovernanceMiddleware,
        auth_policy=AuthPolicy(mode="none"),
        max_concurrent_llm=1,
        llm_queue_timeout_s=0.0,
        max_queue_depth=4,
        metrics_registry=metrics,
        audit_log_enabled=False,
    )

    async def _run_zero_timeout() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            holder = asyncio.create_task(client.post("/api/v1/answer?tag=hold", json={}))
            await asyncio.sleep(0.03)
            # Burst 10 concurrent requests with timeout=0.0 while slot is held
            contenders = await asyncio.gather(
                *[client.post(f"/api/v1/answer?tag=c{i}", json={}) for i in range(10)]
            )
            assert all(r.status_code == 429 for r in contenders)
            gate.set()
            r_hold = await holder
            assert r_hold.status_code == 200

            # After release, ZERO slot leaks: subsequent requests MUST succeed!
            for i in range(3):
                r_after = await client.post(f"/api/v1/answer?tag=after{i}", json={})
                assert r_after.status_code == 200

    asyncio.run(_run_zero_timeout())
    prom = metrics.render_prometheus()
    assert "polymer_kb_llm_active_slots 0" in prom

    # Barging test: with limit=1, max_queue_depth=1, waiters>0 blocks arriving request
    # from bypassing max_queue_depth even right at release handoff.
    barge_metrics = GatewayMetricsRegistry()
    barge_app = FastAPI()
    gate1 = asyncio.Event()
    order: list[str] = []

    @barge_app.post("/api/v1/answer")
    async def barge_ep(tag: str = "x") -> dict[str, str]:
        order.append(tag)
        if tag == "first":
            await gate1.wait()
        return {"tag": tag}

    barge_app.add_middleware(
        GatewayGovernanceMiddleware,
        auth_policy=AuthPolicy(mode="none"),
        max_concurrent_llm=1,
        llm_queue_timeout_s=2.0,
        max_queue_depth=1,
        metrics_registry=barge_metrics,
        audit_log_enabled=False,
    )

    async def _run_barge() -> None:
        transport = httpx.ASGITransport(app=barge_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            t1 = asyncio.create_task(client.post("/api/v1/answer?tag=first", json={}))
            await asyncio.sleep(0.03)
            t2 = asyncio.create_task(client.post("/api/v1/answer?tag=second", json={}))
            await asyncio.sleep(0.03)
            # Queue has 1 waiter (== max_queue_depth); release first and immediately send third
            gate1.set()
            t3 = asyncio.create_task(client.post("/api/v1/answer?tag=third", json={}))
            r1, r2, r3 = await asyncio.gather(t1, t2, t3)
            assert r1.status_code == 200
            assert r2.status_code == 200
            # Third either got rejected by queue depth OR ran strictly after second (never barged ahead)
            if r3.status_code == 200:
                assert order.index("second") < order.index("third")
            else:
                assert r3.status_code == 429
                assert r3.json()["error"]["code"] == "RATE_LIMITED"

    asyncio.run(_run_barge())
    assert "polymer_kb_llm_active_slots 0" in barge_metrics.render_prometheus()


def test_cli_create_app_serve_and_sync_forward_w11_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    import polymer_kb.cli as cli_mod

    # 1) cli.create_app default mcp_stateless_http=True and forwards new kwargs
    forwarded_app_kwargs: dict[str, Any] = {}

    def _spy_app_factory(_svc: Any, **kwargs: Any) -> dict[str, Any]:
        forwarded_app_kwargs.update(kwargs)
        return {"app": True}

    app_module = importlib.import_module("polymer_kb.api.app")
    monkeypatch.setattr(app_module, "create_app", _spy_app_factory)
    reg = GatewayMetricsRegistry()
    cli_mod.create_app(
        _FakeService(),  # type: ignore[arg-type]
        llm_queue_timeout_s=9.5,
        max_queue_depth=16,
        trusted_proxies="10.0.0.0/8",
        redis_url="redis://127.0.0.1:6379/3",
        metrics_registry=reg,
    )
    assert forwarded_app_kwargs["mcp_stateless_http"] is True
    assert forwarded_app_kwargs["llm_queue_timeout_s"] == 9.5
    assert forwarded_app_kwargs["max_queue_depth"] == 16
    assert forwarded_app_kwargs["trusted_proxies"] == "10.0.0.0/8"
    assert forwarded_app_kwargs["redis_url"] == "redis://127.0.0.1:6379/3"
    assert forwarded_app_kwargs["metrics_registry"] is reg

    # 2) _cmd_serve forwards llm_queue_timeout_s, trusted_proxies, redis_url
    serve_captured: dict[str, Any] = {}

    class _ServeSettings:
        gateway_auth_mode = "none"
        gateway_allow_insecure_public_bind = False
        gateway_enable_mcp_http = True
        gateway_mcp_stateless_http = True
        gateway_enable_openai_compat = False
        cors_origins_list: tuple[str, ...] = ()
        gateway_max_concurrent_llm = 6
        gateway_llm_queue_timeout_s = 11.0
        gateway_llm_rate_limit_per_min = 30
        gateway_llm_rate_limit_burst = 5
        gateway_trusted_proxies = "172.16.0.0/12"
        gateway_redis_url = "redis://127.0.0.1:6379/4"
        gateway_audit_log_enabled = False
        gateway_web_dist_dir = Path("web/dist")
        llm_cache_dir = Path("data/llm_cache")
        dashscope_api_key = "sk-test"
        dashscope_base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
        llm_cache_tenant_prefix = "tenant_a"
        gateway_circuit_breaker_threshold = 7
        gateway_circuit_breaker_reset_s = 45.0

    class _Target:
        profile = "v1"
        db_name = "polymer_kb"
        collection_name = "polymer_knowledge_chunks"
        database_url = "postgresql://u:p@127.0.0.1:5432/polymer_kb"

    monkeypatch.setattr(cli_mod, "resolve_profile_target", lambda **_k: _Target())
    monkeypatch.setattr(cli_mod, "get_settings", lambda: _ServeSettings())
    monkeypatch.setattr(cli_mod, "build_cli_service", lambda *_a, **_k: (object(), lambda: None))
    monkeypatch.setattr(cli_mod, "create_app", lambda _s, **kw: (serve_captured.update(kw) or {}))
    monkeypatch.setattr(cli_mod.uvicorn, "run", lambda *_a, **_k: None)

    args = cli_mod._build_parser().parse_args(["serve"])
    assert cli_mod._cmd_serve(args) == 0
    assert serve_captured["llm_queue_timeout_s"] == 11.0
    assert serve_captured["trusted_proxies"] == "172.16.0.0/12"
    assert serve_captured["redis_url"] == "redis://127.0.0.1:6379/4"

    # 3) _sync_outbox_for_target wires tenant_prefix & circuit breaker settings into DashScopeClient
    ds_kwargs: dict[str, Any] = {}

    class _SpyDashScope:
        def __init__(self, _cache_dir: Any, **kwargs: Any) -> None:
            ds_kwargs.update(kwargs)

        def close(self) -> None:
            return None

    class _DummyStore:
        def close(self) -> None:
            return None

    class _DummyWorker:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            return None

        def drain(self, **_k: Any) -> dict[str, int]:
            return {"claimed_chunks": 0, "failed_chunks": 0}

    monkeypatch.setattr(cli_mod, "DashScopeClient", _SpyDashScope)
    monkeypatch.setattr("polymer_kb.sync.create_index_store", lambda *_a, **_k: _DummyStore())
    monkeypatch.setattr("polymer_kb.sync.worker.MilvusSyncWorker", _DummyWorker)
    monkeypatch.setattr("polymer_kb.sync.worker.dashscope_embedder", lambda _c: (lambda _t: []))

    cli_mod._sync_outbox_for_target(_Target(), direct=True)  # type: ignore[arg-type]
    assert ds_kwargs["tenant_prefix"] == "tenant_a"
    assert ds_kwargs["circuit_breaker_threshold"] == 7
    assert ds_kwargs["circuit_breaker_reset_s"] == 45.0


def test_duplicate_xff_joining_method_cardinality_and_disconnect_499(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from polymer_kb.api.middleware import _decode_headers

    # 1) Duplicate X-Forwarded-For headers joined per RFC 9110 §5.3
    decoded = _decode_headers(
        [
            (b"x-forwarded-for", b"198.51.100.10"),
            (b"X-Forwarded-For", b"10.0.0.5"),
        ]
    )
    assert decoded["x-forwarded-for"] == "198.51.100.10, 10.0.0.5"
    trusted = _parse_trusted_proxies("10.0.0.0/8")
    resolved = _resolve_client_ip({"client": ("10.0.0.1", 12345)}, decoded, trusted)
    assert resolved == "198.51.100.10"

    # 2) Prometheus HTTP method cardinality normalization (FOOBAR -> OTHER)
    reg = GatewayMetricsRegistry()
    reg.record_http_request("FOOBAR", "/api/v1/answer", 200, 0.05)
    reg.record_http_request("post", "/api/v1/answer", 200, 0.05)
    prom = reg.render_prometheus()
    assert 'method="OTHER"' in prom
    assert 'method="FOOBAR"' not in prom
    assert 'method="POST"' in prom

    # 3) OpenAI usage guard rejects boolean values (isinstance(True, int) == True!)
    app_bool = create_app(
        _FakeService(usage={"prompt_tokens": True, "completion_tokens": False}),  # type: ignore[arg-type,dict-item]
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        enable_openai_compat=True,
        metrics_registry=GatewayMetricsRegistry(),
        audit_log_enabled=False,
    )
    with TestClient(app_bool) as client:
        r = client.post(
            "/v1/chat/completions",
            json={
                "model": "polymer-kb",
                "messages": [{"role": "user", "content": "What is the tensile strength of PA66?"}],
            },
        )
        assert r.status_code == 200
        u = r.json()["usage"]
        # Must NOT return prompt_tokens == 1 from True; must fall back to estimator!
        assert u["prompt_tokens"] > 1
        assert u["completion_tokens"] > 1

    # 4) Client disconnect (asyncio.CancelledError) records 499 in metrics & audit log and re-raises
    cancel_metrics = GatewayMetricsRegistry()
    started = asyncio.Event()

    async def _slow_app(scope: Any, receive: Any, send: Any) -> None:
        started.set()
        await asyncio.sleep(10.0)

    mw = GatewayGovernanceMiddleware(
        _slow_app,
        auth_policy=AuthPolicy(mode="none"),
        max_concurrent_llm=2,
        metrics_registry=cancel_metrics,
        audit_log_enabled=True,
    )
    fake_settings = types.SimpleNamespace(
        gateway_audit_log_enabled=True,
        gateway_audit_log_file=None,
        gateway_max_concurrent_llm=2,
        gateway_llm_queue_timeout_s=15.0,
        gateway_llm_rate_limit_per_min=0,
        gateway_llm_rate_limit_burst=0,
        gateway_trusted_proxies="",
        gateway_redis_url="",
        cors_origins_list=(),
    )

    async def _run_cancel() -> None:
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/answer",
            "headers": [],
            "query_string": b"",
            "client": ("127.0.0.1", 50000),
        }

        async def _recv() -> dict[str, Any]:
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def _send(_msg: Any) -> None:
            return None

        task = asyncio.create_task(mw(scope, _recv, _send))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with (
        patch("polymer_kb.api.middleware.get_settings", return_value=fake_settings),
        caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME),
    ):
        asyncio.run(_run_cancel())

    cancel_prom = cancel_metrics.render_prometheus()
    assert 'polymer_kb_http_requests_total{method="POST",path_group="/api/v1/answer",status_class="4xx"} 1' in cancel_prom
    assert 'polymer_kb_errors_total{code="HTTP_499"} 1' in cancel_prom
    assert "polymer_kb_llm_active_slots 0" in cancel_prom

    audit_recs = [
        json.loads(rec.getMessage())
        for rec in caplog.records
        if rec.name == AUDIT_LOGGER_NAME and rec.getMessage().startswith("{")
    ]
    assert len(audit_recs) == 1
    assert audit_recs[0]["status_code"] == 499
