"""Wave 11.5 Slice 3 tests: ops, real usage metrics, security, deploy & cache keys."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tomllib
import types
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import httpx
import pypdfium2
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import ProgrammingError
from psycopg.pq import TransactionStatus
from pydantic import ValidationError

import polymer_kb.api.portal_extras as portal_extras_mod
import polymer_kb.api.service as service_mod
import polymer_kb.api.workflows as workflows_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal
from polymer_kb.api.metrics import (
    GatewayMetricsRegistry,
    attach_dashscope_usage_observer,
)
from polymer_kb.api.middleware import (
    _MAX_BODY_INSPECT_BYTES,
    AUDIT_LOGGER_NAME,
    GatewayGovernanceMiddleware,
    _is_post_scope_bearing_path,
    is_heavy_llm_path,
)
from polymer_kb.api.schemas import (
    AnswerRequest,
    AnswerResponse,
    RouteDecisionPayload,
    RoutedQueryResponse,
)
from polymer_kb.api.service import (
    _CORPUS_GEN_SQL,
    PolymerKBService,
    _answer_cache_key,
    build_default_retriever,
)
from polymer_kb.config import Settings
from polymer_kb.query.retriever import RetrievalConfig

ROOT = Path(__file__).resolve().parents[1]
_SHA_A = "a" * 64


# ---------------------------------------------------------------------------
# 1. Config: gateway_max_queue_depth & rewrite_model aliases
# ---------------------------------------------------------------------------


def test_config_max_queue_depth_and_rewrite_model_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s_default = Settings(_env_file=None)
    assert s_default.gateway_max_queue_depth == 64

    monkeypatch.setenv("GATEWAY_MAX_QUEUE_DEPTH", "128")
    monkeypatch.setenv("DASHSCOPE_REWRITE_MODEL", "qwen-turbo-latest")
    s_ds = Settings(_env_file=None)
    assert s_ds.gateway_max_queue_depth == 128
    assert s_ds.rewrite_model == "qwen-turbo-latest"

    monkeypatch.delenv("DASHSCOPE_REWRITE_MODEL")
    monkeypatch.setenv("REWRITE_MODEL", "deepseek-v4.1-alt")
    s_rw = Settings(_env_file=None)
    assert s_rw.rewrite_model == "deepseek-v4.1-alt"

    with pytest.raises(ValidationError):
        Settings(_env_file=None, gateway_max_queue_depth=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, gateway_max_queue_depth=5000)


# ---------------------------------------------------------------------------
# 2. Metrics: idempotent DashScope usage observer & circuit breaker state
# ---------------------------------------------------------------------------


@dataclass
class _FakeUsageRecord:
    model: str
    operation: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached: bool = False


def test_metrics_usage_observer_idempotent_skips_cached_and_renders_circuit_breaker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observers: list[Any] = []

    fake_ds = types.ModuleType("polymer_kb.clients.dashscope")

    def _register(cb: Any) -> Any:
        observers.append(cb)
        return lambda: observers.remove(cb) if cb in observers else None

    fake_ds.register_usage_observer = _register  # type: ignore[attr-defined]
    fake_ds.get_circuit_breaker_snapshots = lambda: [  # type: ignore[attr-defined]
        {"name": "https://dashscope.aliyuncs.com/v1", "state": "open", "consecutive_failures": 5},
        {"name": "bad label\nwith spaces", "state": "closed", "consecutive_failures": 0},
        {"name": "unknown-state", "state": "mystery", "consecutive_failures": 1},
    ]
    monkeypatch.setitem(sys.modules, "polymer_kb.clients.dashscope", fake_ds)

    reg = GatewayMetricsRegistry()
    assert attach_dashscope_usage_observer(reg) is True
    assert attach_dashscope_usage_observer(reg) is True  # idempotent
    assert len(observers) == 1

    cb = observers[0]
    cb(_FakeUsageRecord("qwen-plus", "chat", 120, 40, 160, cached=False))
    cb(_FakeUsageRecord("qwen-plus", "chat", 999, 999, 1998, cached=True))
    cb(_FakeUsageRecord("qwen-plus", "chat", True, False, 1, cached=False))  # type: ignore[arg-type]

    prom = reg.render_prometheus()
    assert 'polymer_kb_tokens_total{endpoint="dashscope:chat",token_type="prompt"} 120' in prom
    assert 'polymer_kb_tokens_total{endpoint="dashscope:chat",token_type="completion"} 40' in prom
    assert "# TYPE polymer_kb_circuit_breaker_state gauge" in prom
    assert (
        'polymer_kb_circuit_breaker_state{endpoint="https://dashscope.aliyuncs.com/v1",state="open"} 1'
        in prom
    )
    assert (
        'polymer_kb_circuit_breaker_state{endpoint="https://dashscope.aliyuncs.com/v1",state="closed"} 0'
        in prom
    )
    assert (
        'polymer_kb_circuit_breaker_state{endpoint="https://dashscope.aliyuncs.com/v1",state="half_open"} 0'
        in prom
    )
    assert 'endpoint="bad_label_with_spaces",state="closed"} 1' in prom
    assert "unknown-state" not in prom


def test_openai_compat_uses_captured_real_usage_without_double_counting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observers: list[Any] = []
    active_acc: list[Any] = []

    class _FakeAcc:
        def __init__(self) -> None:
            self.prompt_tokens = 0
            self.completion_tokens = 0

        @property
        def total_tokens(self) -> int:
            return self.prompt_tokens + self.completion_tokens

        def as_dict(self) -> dict[str, int]:
            return {
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "total_tokens": self.total_tokens,
            }

    @contextmanager
    def _capture_usage() -> Iterator[_FakeAcc]:
        acc = _FakeAcc()
        active_acc.append(acc)
        try:
            yield acc
        finally:
            active_acc.pop()

    fake_ds = types.ModuleType("polymer_kb.clients.dashscope")
    fake_ds.register_usage_observer = lambda cb: (observers.append(cb) or (lambda: None))  # type: ignore[attr-defined]
    fake_ds.capture_usage = _capture_usage  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "polymer_kb.clients.dashscope", fake_ds)

    class _RealUsageService:
        default_verify_answer = True

        def health(self) -> Any:
            return {"status": "ok", "service": "polymer-kb"}

        def answer_query(self, req: Any, on_stage: Any = None, on_token: Any = None, **_kw: Any) -> AnswerResponse:
            for acc in active_acc:
                acc.prompt_tokens += 321
                acc.completion_tokens += 89
            for obs in observers:
                obs(_FakeUsageRecord("qwen-plus", "answer", 321, 89, 410, cached=False))
            if on_stage is not None:
                on_stage("route", {"mode": "B"})
            if on_token is not None:
                on_token("hello")
            route = RouteDecisionPayload(
                mode="B",
                triggered_mode_a=False,
                trigger_reasons=[],
                has_mechanism_intent=True,
                routing_enabled=True,
            )
            return AnswerResponse(
                query=req.query,
                route=route,
                abstained=False,
                answer_text="hello",
                mechanism_answer_text="hello",
                citations=[],
                warnings=[],
                query_response=RoutedQueryResponse(query=req.query, route=route, abstained=False),
            )

    reg = GatewayMetricsRegistry()
    app = create_app(
        _RealUsageService(),  # type: ignore[arg-type]
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        enable_openai_compat=True,
        metrics_registry=reg,
        audit_log_enabled=False,
    )
    with TestClient(app) as client:
        r_sync = client.post(
            "/v1/chat/completions",
            json={"model": "polymer-kb", "messages": [{"role": "user", "content": "q1"}]},
        )
        assert r_sync.status_code == 200
        assert r_sync.json()["usage"] == {
            "prompt_tokens": 321,
            "completion_tokens": 89,
            "total_tokens": 410,
        }

        r_stream = client.post(
            "/v1/chat/completions",
            json={
                "model": "polymer-kb",
                "stream": True,
                "stream_options": {"include_usage": True},
                "messages": [{"role": "user", "content": "q2"}],
            },
        )
        assert r_stream.status_code == 200
        chunks = [
            json.loads(line[6:])
            for line in r_stream.text.splitlines()
            if line.startswith("data: ") and line != "data: [DONE]"
        ]
        usage_chunk = next(c for c in chunks if "usage" in c)
        assert usage_chunk["usage"] == {
            "prompt_tokens": 321,
            "completion_tokens": 89,
            "total_tokens": 410,
        }

    prom = reg.render_prometheus()
    # Recorded ONCE per request via observer (2 * 321 = 642, 2 * 89 = 178), NOT double-counted!
    assert 'polymer_kb_tokens_total{endpoint="dashscope:answer",token_type="prompt"} 642' in prom
    assert 'polymer_kb_tokens_total{endpoint="dashscope:answer",token_type="completion"} 178' in prom
    assert 'polymer_kb_tokens_total{endpoint="/v1/chat/completions"' not in prom


# ---------------------------------------------------------------------------
# 3. service.py: _CORPUS_GEN_SQL, _answer_cache_key, V2 default models
# ---------------------------------------------------------------------------


def test_corpus_gen_sql_tracks_parsed_blocks_and_cache_key_covers_retrieval_knobs() -> None:
    assert "parsed_blocks" in _CORPUS_GEN_SQL
    assert "pb.created_at" in _CORPUS_GEN_SQL
    assert "pb.updated_at" not in _CORPUS_GEN_SQL

    # Token changes when pb_cnt or pb_ts changes, while 6-field mock still works.
    class _MockConn:
        def __init__(self, row: dict[str, Any]) -> None:
            self._row = row

        def cursor(self, **_kw: Any) -> Any:
            row = self._row

            class _Cur:
                def __enter__(self) -> Self:
                    return self

                def __exit__(self, *_exc: object) -> None:
                    return None

                def execute(self, *_a: Any, **_k: Any) -> Self:
                    return self

                def fetchone(self) -> dict[str, Any]:
                    return row

                def fetchall(self) -> list[dict[str, Any]]:
                    return [row]

            return _Cur()

    base_row = {
        "rd_cnt": 1,
        "rd_ts": "100",
        "mp_cnt": 2,
        "mp_ts": "200",
        "ea_cnt": 3,
        "mg_cnt": 4,
    }
    svc_legacy = PolymerKBService(conn=_MockConn(base_row))
    assert svc_legacy._corpus_generation_token("public") == "1:100:2:200:3:4"

    svc_pb1 = PolymerKBService(conn=_MockConn({**base_row, "pb_cnt": 10, "pb_ts": "300"}))
    svc_pb2 = PolymerKBService(conn=_MockConn({**base_row, "pb_cnt": 11, "pb_ts": "300"}))
    svc_pb3 = PolymerKBService(conn=_MockConn({**base_row, "pb_cnt": 10, "pb_ts": "301"}))
    tok1 = svc_pb1._corpus_generation_token("public")
    assert tok1 != svc_pb2._corpus_generation_token("public")
    assert tok1 != svc_pb3._corpus_generation_token("public")

    req = AnswerRequest(query="PA66 tensile strength")
    base_cfg = RetrievalConfig()
    base_key = _answer_cache_key(
        req,
        effective_query=req.query,
        corpus_gen_id="public=1",
        effective_verify=True,
        retrieval_config=base_cfg,
    )
    for alt_cfg in (
        RetrievalConfig(use_dense=False),
        RetrievalConfig(recall_k=30),
        RetrievalConfig(rrf_k=40),
        RetrievalConfig(filter_literature_noise=False),
        RetrievalConfig(max_chunks_per_doc=4),
        RetrievalConfig(enable_bilingual_retrieval=False),
        RetrievalConfig(pre_rerank_limit=80),
        RetrievalConfig(per_item_min_score_floor=0.33),
        RetrievalConfig(mmr_jaccard_threshold=0.65),
        RetrievalConfig(soft_family_boost=0.2),
        RetrievalConfig(cross_lingual_secondary_weight=0.3),
    ):
        assert (
            _answer_cache_key(
                req,
                effective_query=req.query,
                corpus_gen_id="public=1",
                effective_verify=True,
                retrieval_config=alt_cfg,
            )
            != base_key
        ), f"cache key ignored {alt_cfg}"


def test_build_default_retriever_aligns_v2_default_models(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
    monkeypatch.delenv("RERANK_MODEL", raising=False)
    captured: dict[str, Any] = {}

    legacy_settings = SimpleNamespace(
        database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_stress100",
        milvus_collection_name="polymer_stress100_active",
        embedding_model="text-embedding-v3",
        rerank_model="gte-rerank-v2",
        rewrite_model="deepseek-v4.1-flash",
        dashscope_api_key="sk-test",
        dashscope_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        dashscope_rerank_url="https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank",
        rerank_api_format="dashscope",
        allow_local_no_api_key=False,
        llm_cache_tenant_prefix="",
        gateway_circuit_breaker_threshold=5,
        gateway_circuit_breaker_reset_s=30.0,
        llm_cache_dir=tmp_path,
    )

    def _fake_store(_s: Any, **kw: Any) -> Any:
        captured["expected_embedding_model"] = kw.get("expected_embedding_model")
        return SimpleNamespace(collection_name="polymer_stress100_active")

    with (
        patch.object(service_mod, "get_settings", return_value=legacy_settings),
        patch.object(service_mod, "create_index_store", side_effect=_fake_store),
        patch.object(
            service_mod,
            "dashscope_embedder",
            side_effect=lambda _c, model_id=None: (captured.setdefault("embed_model", model_id) and (lambda _t: [])),
        ),
        patch.object(
            service_mod,
            "dashscope_reranker",
            side_effect=lambda _c, model_id=None: (captured.setdefault("rerank_model", model_id) and (lambda *_a: [])),
        ),
        patch.object(service_mod, "dashscope_bilingual_query_rewriter", return_value=lambda _q: None),
        patch.object(service_mod, "dashscope_query_planner", return_value=lambda _q: None),
        patch.object(service_mod, "DashScopeClient", return_value=SimpleNamespace(extract_structured=lambda *_a: None, close=lambda: None)),
    ):
        retriever = build_default_retriever()

    assert captured["expected_embedding_model"] == "qwen3.7-text-embedding"
    assert captured["embed_model"] == "qwen3.7-text-embedding"
    assert captured["rerank_model"] == "qwen3.7-text-rerank"
    assert retriever._runtime_embedding_model == "qwen3.7-text-embedding"
    assert retriever._runtime_rerank_model == "qwen3.7-text-rerank"


# ---------------------------------------------------------------------------
# 4. Middleware: feedback queue separation, advise/stream scope, body size in none mode
# ---------------------------------------------------------------------------


def test_middleware_feedback_not_in_llm_queue_and_none_mode_body_limit() -> None:
    assert is_heavy_llm_path("/api/v1/feedback", "POST") is False
    # /advise/stream performs dual project + optional public literature auth inside wave6d.py,
    # so middleware must NOT force default "public" scope on project-only API keys.
    assert _is_post_scope_bearing_path("/api/v1/projects/alpha/advise/stream") is False

    app = FastAPI()
    gate = asyncio.Event()

    @app.post("/api/v1/answer")
    async def answer() -> dict[str, str]:
        await gate.wait()
        return {"ok": "answer"}

    @app.post("/api/v1/feedback")
    async def feedback() -> dict[str, str]:
        return {"ok": "feedback"}

    app.add_middleware(
        GatewayGovernanceMiddleware,
        auth_policy=AuthPolicy(mode="none"),
        max_concurrent_llm=1,
        max_queue_depth=0,
        audit_log_enabled=False,
    )

    async def _run() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            held = asyncio.create_task(client.post("/api/v1/answer", json={"query": "hold"}))
            await asyncio.sleep(0.03)
            # Feedback must NOT be blocked by full LLM concurrency slot!
            fb = await client.post("/api/v1/feedback", json={"query": "q", "rating": "up"})
            assert fb.status_code == 200
            gate.set()
            assert (await held).status_code == 200

            # auth_mode="none" still enforces _MAX_BODY_INSPECT_BYTES on JSON POST routes!
            huge = b'{"x":"' + (b"a" * (_MAX_BODY_INSPECT_BYTES + 128)) + b'"}'
            r_big = await client.post(
                "/api/v1/answer",
                content=huge,
                headers={"Content-Type": "application/json"},
            )
            assert r_big.status_code == 413
            assert r_big.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"

    asyncio.run(_run())


def test_middleware_reads_max_queue_depth_from_settings() -> None:
    mw = GatewayGovernanceMiddleware(
        FastAPI(),
        auth_policy=AuthPolicy(mode="none"),
        audit_log_enabled=False,
    )
    fake_settings = SimpleNamespace(gateway_max_queue_depth=96)
    with patch("polymer_kb.api.middleware.get_settings", return_value=fake_settings):
        assert mw._get_max_queue_depth(4) == 96


def test_middleware_advise_stream_allows_project_only_key_and_audits_action(
    caplog: pytest.LogCaptureFixture,
) -> None:
    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "prj-only": AuthPrincipal(
                caller_id="prj_user",
                role="reader",
                allowed_scopes=frozenset({"project:pa66_fr_demo"}),
                authenticated=True,
            )
        },
    )
    app = FastAPI()

    @app.post("/api/v1/projects/{project_code}/advise/stream")
    def advise_stream(project_code: str) -> dict[str, str]:
        return {"project_code": project_code, "status": "ok"}

    app.add_middleware(
        GatewayGovernanceMiddleware,
        auth_policy=policy,
        audit_log_enabled=True,
    )
    fake_settings = SimpleNamespace(
        gateway_audit_log_enabled=True,
        gateway_audit_log_file=None,
        gateway_max_concurrent_llm=4,
        gateway_llm_queue_timeout_s=15.0,
        gateway_max_queue_depth=64,
        gateway_llm_rate_limit_per_min=0,
        gateway_llm_rate_limit_burst=0,
        gateway_trusted_proxies="",
        gateway_redis_url="",
        cors_origins_list=(),
    )
    with (
        patch("polymer_kb.api.middleware.get_settings", return_value=fake_settings),
        caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            json={"include_literature": True},
            headers={"X-API-Key": "prj-only"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"project_code": "pa66_fr_demo", "status": "ok"}

    records = [
        json.loads(r.getMessage())
        for r in caplog.records
        if r.name == AUDIT_LOGGER_NAME and r.getMessage().startswith("{")
    ]
    assert len(records) == 1
    assert records[0]["action"] == "advise_stream"
    assert records[0]["project_code"] == "pa66_fr_demo"
    assert records[0]["caller_id"] == "prj_user"


# ---------------------------------------------------------------------------
# 5. portal_extras: page window 403, lazy DDL on feedback, citations validation & caller_id audit
# ---------------------------------------------------------------------------


def _write_pdf(path: Path, num_pages: int = 6) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = pypdfium2.PdfDocument.new()
    try:
        for _ in range(num_pages):
            page = pdf.new_page(200.0, 300.0)
            page.close()
        pdf.save(str(path))
    finally:
        pdf.close()


class _FeedbackConn:
    def __init__(self, *, table_exists: bool = True) -> None:
        self.table_exists = table_exists
        self.executed: list[str] = []
        self.autocommit = False
        self.info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)

    def rollback(self) -> None:
        self.info.transaction_status = TransactionStatus.IDLE

    def transaction(self) -> Any:
        conn = self

        class _Tx:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, exc_type: object, *_exc: object) -> None:
                if exc_type is not None:
                    conn.info.transaction_status = TransactionStatus.IDLE

        return _Tx()

    def cursor(self, **_kw: Any) -> Any:
        conn = self

        class _Cur:
            def __init__(self) -> None:
                self._rows: list[dict[str, Any]] = []

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

            def execute(self, sql: str, _params: Any = None) -> Self:
                conn.executed.append(sql)
                lower = sql.lower()
                if "current_database" in lower:
                    self._rows = [{"db_name": "polymer_kb_stress100"}]
                elif "from parsed_blocks" in lower:
                    self._rows = [
                        {
                            "block_id": "blk3",
                            "doc_id": "doc1",
                            "page_no": 3,
                            "page_span": [3],
                            "bbox": [],
                            "sha256": _SHA_A,
                            "parser_fingerprint": "vlm:1",
                            "file_name": "sample.pdf",
                            "scope_tag": "public",
                        }
                    ]
                elif "create table if not exists answer_feedback" in lower:
                    conn.table_exists = True
                    self._rows = []
                elif "create index if not exists idx_answer_feedback_scope_created" in lower:
                    self._rows = []
                elif "insert into answer_feedback" in lower:
                    if not conn.table_exists:
                        conn.info.transaction_status = TransactionStatus.INERROR
                        err = ProgrammingError('relation "answer_feedback" does not exist')
                        raise err
                    self._rows = [{"feedback_id": 1, "created_at": datetime.now(UTC)}]
                else:
                    self._rows = []
                return self

            def fetchone(self) -> dict[str, Any] | None:
                return self._rows[0] if self._rows else None

        return _Cur()


class _FakePortalSvc(PolymerKBService):
    def __init__(self, conn: _FeedbackConn) -> None:
        super().__init__(conn=conn, database_url="postgresql://polymer@127.0.0.1:5432/polymer_kb_stress100")
        self._c = conn

    @contextmanager
    def _connection(self) -> Iterator[_FeedbackConn]:
        yield self._c


def test_page_image_window_guard_and_feedback_lazy_ddl_and_citations_validation(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cache_dir = tmp_path / "parsed_cache"
    _write_pdf(cache_dir / _SHA_A / "vlm__1" / "sample_origin.pdf", num_pages=6)
    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "k1": AuthPrincipal(
                caller_id="alice_ops",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            )
        },
    )
    conn = _FeedbackConn(table_exists=True)
    app = create_app(
        _FakePortalSvc(conn),
        auth_policy=policy,
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    fake_settings = SimpleNamespace(
        parsed_cache_dir=cache_dir,
        pg_database="polymer_kb",
        database_url="postgresql://polymer@127.0.0.1:5432/polymer_kb",
    )

    with (
        patch.object(portal_extras_mod, "get_settings", return_value=fake_settings),
        patch.object(workflows_mod, "get_settings", return_value=fake_settings),
        caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME),
        TestClient(app) as client,
    ):
        # Authorized callers within effective_scope may page across the full document [1, page_count].
        for ok_page in (1, 2, 3, 4, 5, 6):
            r = client.get(
                f"/api/v1/evidence/blk3/page-image?page_no={ok_page}",
                headers={"X-API-Key": "k1"},
            )
            assert r.status_code == 200
        for bad_page in (7, 8):
            r = client.get(
                f"/api/v1/evidence/blk3/page-image?page_no={bad_page}",
                headers={"X-API-Key": "k1"},
            )
            assert r.status_code == 400
            assert r.json() == {"detail": "page_out_of_range", "page_count": 6}

        # Table exists -> ZERO DDL on hot path, caller_id audited
        r_fb = client.post(
            "/api/v1/feedback",
            headers={"X-API-Key": "k1"},
            json={
                "query": "test",
                "rating": "up",
                "citations": [{"doc_id": "d1", "block_id": "b1", "page_no": 3}],
            },
        )
        assert r_fb.status_code == 201
        assert not any("create table" in sql.lower() for sql in conn.executed)
        assert not any("create index" in sql.lower() for sql in conn.executed)
        assert any('"caller_id": "alice_ops"' in rec.getMessage() for rec in caplog.records)

        # Nested citation bomb -> 422
        r_nested = client.post(
            "/api/v1/feedback",
            headers={"X-API-Key": "k1"},
            json={"query": "test", "rating": "down", "citations": [{"nested": {"a": 1}}]},
        )
        assert r_nested.status_code == 422

        # Oversized citations JSON (> 32 KiB) -> 422
        big_citations = [{"k": "x" * 1000} for _ in range(30)]
        r_list_too_big = client.post(
            "/api/v1/feedback",
            headers={"X-API-Key": "k1"},
            json={"query": "test", "rating": "down", "citations": [{"a": "x" * 900, "b": "y" * 900} for _ in range(20)]},
        )
        assert r_list_too_big.status_code == 422
        assert len(json.dumps(big_citations)) < 32768

    # Table missing -> creates table once lazily and retries INSERT successfully
    conn_missing = _FeedbackConn(table_exists=False)
    app_missing = create_app(
        _FakePortalSvc(conn_missing),
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    with (
        patch.object(portal_extras_mod, "get_settings", return_value=fake_settings),
        patch.object(workflows_mod, "get_settings", return_value=fake_settings),
        TestClient(app_missing) as client,
    ):
        r_lazy = client.post(
            "/api/v1/feedback",
            json={"query": "first write", "rating": "flag"},
        )
        assert r_lazy.status_code == 201
        assert conn_missing.table_exists is True
        assert sum("create table" in sql.lower() for sql in conn_missing.executed) == 1
        assert sum("insert into answer_feedback" in sql.lower() for sql in conn_missing.executed) == 2


# ---------------------------------------------------------------------------
# 6. Deploy & packaging hygiene
# ---------------------------------------------------------------------------


def test_w115_deploy_and_packaging_hardening() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = pyproject["project"]["dependencies"]
    assert any(d.lower().startswith("python-multipart>=") for d in deps)
    assert "redis" in pyproject["project"]["optional-dependencies"]

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY pyproject.toml README.md requirements.lock ./" in dockerfile
    assert "pip install --no-cache-dir -r requirements.lock" in dockerfile
    assert "pip install --no-cache-dir --no-deps ." in dockerfile

    compose = yaml.safe_load((ROOT / "docker-compose.gateway.yml").read_text(encoding="utf-8"))
    env = compose["services"]["gateway"]["environment"]
    for key in (
        "GATEWAY_MAX_QUEUE_DEPTH",
        "PG_POOL_IDLE_TIMEOUT_S",
        "PG_POOL_ACQUIRE_TIMEOUT_S",
        "DASHSCOPE_RERANK_URL",
        "RERANK_API_FORMAT",
        "ENABLE_HEADERLESS_TABLE_MERGE",
    ):
        assert key in env, f"Missing {key} in docker-compose.gateway.yml"

    caddy = (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    assert "private_ranges" in caddy
    assert "respond @metrics_blocked 403" in caddy

    nginx = (ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
    assert "location ~ ^/metrics/?$" in nginx
    assert "allow ::1;" in nginx
    assert "allow fc00::/7;" in nginx
    assert "deny all;" in nginx
    assert "allow 127.0.0.1;" in nginx
    assert "path /metrics /metrics/" in caddy


def test_w115_review_fixes_cb_severity_gc_mixed_usage_nan_and_explicit_v3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gc

    # [M1] Circuit breaker severity merge (open > half_open > closed) & invalid filtered before seen
    observers: list[Any] = []
    fake_ds = types.ModuleType("polymer_kb.clients.dashscope")

    def _register(cb: Any) -> Any:
        observers.append(cb)
        return lambda: observers.remove(cb) if cb in observers else None

    fake_ds.register_usage_observer = _register  # type: ignore[attr-defined]
    fake_ds.get_circuit_breaker_snapshots = lambda: [  # type: ignore[attr-defined]
        {"name": "https://dashscope.aliyuncs.com/v1", "state": "invalid_state"},
        {"name": "https://dashscope.aliyuncs.com/v1", "state": "closed"},
        {"name": "https://dashscope.aliyuncs.com/v1", "state": "open"},
        {"name": "https://dashscope.aliyuncs.com/v1", "state": "half_open"},
    ]
    monkeypatch.setitem(sys.modules, "polymer_kb.clients.dashscope", fake_ds)

    # [M7] weakref.finalize unregisters observer when registry is GC'd
    temp_reg: GatewayMetricsRegistry | None = GatewayMetricsRegistry()
    assert attach_dashscope_usage_observer(temp_reg) is True
    assert len(observers) == 1
    prom_cb = temp_reg.render_prometheus()
    assert (
        'polymer_kb_circuit_breaker_state{endpoint="https://dashscope.aliyuncs.com/v1",state="open"} 1'
        in prom_cb
    )
    assert (
        'polymer_kb_circuit_breaker_state{endpoint="https://dashscope.aliyuncs.com/v1",state="closed"} 0'
        in prom_cb
    )
    assert (
        'polymer_kb_circuit_breaker_state{endpoint="https://dashscope.aliyuncs.com/v1",state="half_open"} 0'
        in prom_cb
    )
    temp_reg = None
    gc.collect()
    assert len(observers) == 0

    # [M3] Mixed retrieval-only prompt usage + cached generation -> backfill completion without double-counting prompt
    from polymer_kb.api.openai_compat import OpenAIChatMessage, _compute_token_usage

    reg_mixed = GatewayMetricsRegistry()
    captured_embed_only = {
        "prompt_tokens": 55,
        "completion_tokens": 0,
        "total_tokens": 55,
        "records": [
            _FakeUsageRecord("qwen3.7-text-embedding", "embed_texts", 55, 0, 55, cached=False)
        ],
    }
    usage_mixed = _compute_token_usage(
        [OpenAIChatMessage(role="user", content="PA66 tensile")],
        None,
        "PA66 tensile strength is 190 MPa.",
        captured_usage=captured_embed_only,
        metrics_registry=reg_mixed,
    )
    assert usage_mixed["prompt_tokens"] == 55
    assert usage_mixed["completion_tokens"] > 0
    assert usage_mixed["total_tokens"] == 55 + usage_mixed["completion_tokens"]
    prom_mixed = reg_mixed.render_prometheus()
    # Prompt MUST NOT be re-recorded by _compute_token_usage
    assert 'polymer_kb_tokens_total{endpoint="/v1/chat/completions",token_type="prompt"}' not in prom_mixed
    assert (
        f'polymer_kb_tokens_total{{endpoint="/v1/chat/completions",token_type="completion"}} {usage_mixed["completion_tokens"]}'
        in prom_mixed
    )

    # [M6] Reject NaN / Infinity in feedback citations JSON (422)
    from polymer_kb.api.portal_extras import AnswerFeedbackRequest

    for bad_val in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValidationError):
            AnswerFeedbackRequest(
                query="q",
                rating="up",
                citations=[{"score": bad_val}],
            )

    # [m3] Explicit Settings(embedding_model="text-embedding-v3") on V2 collection is NOT overridden
    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
    monkeypatch.delenv("DASHSCOPE_EMBEDDING_MODEL", raising=False)
    explicit_settings = Settings(_env_file=None, embedding_model="text-embedding-v3")
    emb, _rr, _rw = service_mod._resolve_default_models_for_collection(
        explicit_settings,
        "polymer_stress100_active",
    )
    assert emb == "text-embedding-v3"

    # [m2] Concurrent DDL UniqueViolation race rolls back INERROR and retries INSERT cleanly
    from psycopg.errors import UniqueViolation

    class _RaceConn(_FeedbackConn):
        def __init__(self) -> None:
            super().__init__(table_exists=False)
            self.ddl_failed_once = False

        def cursor(self, **_kw: Any) -> Any:
            conn = self

            class _RaceCur:
                def __init__(self) -> None:
                    self._rows: list[dict[str, Any]] = []

                def __enter__(self) -> Self:
                    return self

                def __exit__(self, *_exc: object) -> None:
                    return None

                def execute(self, sql: str, _params: Any = None) -> Self:
                    conn.executed.append(sql)
                    lower = sql.lower()
                    if "current_database" in lower:
                        self._rows = [{"db_name": "polymer_kb_stress100"}]
                    elif "create table if not exists answer_feedback" in lower:
                        if not conn.ddl_failed_once:
                            conn.ddl_failed_once = True
                            conn.table_exists = True
                            conn.info.transaction_status = TransactionStatus.INERROR
                            raise UniqueViolation("duplicate key value violates unique constraint \"pg_type_typname_nsp_index\"")
                        self._rows = []
                    elif "insert into answer_feedback" in lower:
                        if not conn.table_exists:
                            conn.info.transaction_status = TransactionStatus.INERROR
                            raise ProgrammingError('relation "answer_feedback" does not exist')
                        self._rows = [{"feedback_id": 9, "created_at": datetime.now(UTC)}]
                    else:
                        self._rows = []
                    return self

                def fetchone(self) -> dict[str, Any] | None:
                    return self._rows[0] if self._rows else None

            return _RaceCur()

    race_conn = _RaceConn()
    race_app = create_app(
        _FakePortalSvc(race_conn),
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    race_settings = SimpleNamespace(
        parsed_cache_dir=Path("."),
        pg_database="polymer_kb",
        database_url="postgresql://polymer@127.0.0.1:5432/polymer_kb",
    )
    with (
        patch.object(portal_extras_mod, "get_settings", return_value=race_settings),
        patch.object(workflows_mod, "get_settings", return_value=race_settings),
        TestClient(race_app) as client,
    ):
        r_race = client.post("/api/v1/feedback", json={"query": "race", "rating": "up"})
        assert r_race.status_code == 201
        assert r_race.json()["feedback_id"] == 9
        # [M6] Raw JSON NaN/Infinity rejected with 422 via HTTP
        for raw_json in (
            '{"query":"q","rating":"up","citations":[{"score":NaN}]}',
            '{"query":"q","rating":"up","citations":[{"score":Infinity}]}',
        ):
            r_nan = client.post(
                "/api/v1/feedback",
                content=raw_json,
                headers={"Content-Type": "application/json"},
            )
            assert r_nan.status_code == 422

    # [M1] service.py passes share_circuit_breaker=True to DashScopeClient
    captured_client_kwargs: list[dict[str, Any]] = []

    class _SpyDSClient:
        def __init__(self, _cache_dir: Any, **kw: Any) -> None:
            captured_client_kwargs.append(dict(kw))

        def close(self) -> None:
            return None

    fake_svc_settings = SimpleNamespace(
        dashscope_api_key="sk-test",
        dashscope_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        dashscope_rerank_url="https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank",
        rerank_api_format="dashscope",
        allow_local_no_api_key=False,
        llm_cache_tenant_prefix="",
        gateway_circuit_breaker_threshold=5,
        gateway_circuit_breaker_reset_s=30.0,
        llm_cache_dir=Path("."),
    )
    svc_share = PolymerKBService()
    with (
        patch.object(service_mod, "get_settings", return_value=fake_svc_settings),
        patch.object(service_mod, "DashScopeClient", _SpyDSClient),
        patch.object(service_mod, "_accepts_kwarg", return_value=True),
    ):
        svc_share._get_answer_client()
    assert captured_client_kwargs and captured_client_kwargs[0].get("share_circuit_breaker") is True
