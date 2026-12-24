"""Comprehensive offline tests for W9-01 runtime, client, security, and audit fixes."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from fastmcp.exceptions import ToolError
from pydantic import ValidationError

from polymer_kb.api import service as service_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import CURRENT_PRINCIPAL, AuthPolicy, AuthPrincipal
from polymer_kb.api.middleware import (
    _AUDIT_HANDLER_TAG,
    AUDIT_LOGGER_NAME,
    configure_audit_logger,
)
from polymer_kb.api.schemas import ResolveEntityResponse
from polymer_kb.api.service import (
    PolymerKBService,
    _grade_scope_clause,
    build_default_retriever,
)
from polymer_kb.clients.dashscope import (
    DEFAULT_RERANK_URL,
    DashScopeClient,
    DashScopeConfigError,
    NonZeroTemperatureError,
    compute_extraction_cache_key,
    compute_rerank_cache_key,
)
from polymer_kb.config import Settings
from polymer_kb.mcp.server import create_mcp_server
from polymer_kb.runtime import (
    build_runtime,
    collect_configured_secrets,
    redact_secrets,
    resolve_profile_target,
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


def _cleanup_audit_handlers() -> None:
    logger = logging.getLogger(AUDIT_LOGGER_NAME)
    for handler in list(logger.handlers):
        if getattr(handler, _AUDIT_HANDLER_TAG, False):
            logger.removeHandler(handler)
            handler.close()


@pytest.fixture(autouse=True)
def _reset_audit_handlers() -> Any:
    yield
    _cleanup_audit_handlers()


# ---------------------------------------------------------------------------
# 1. Settings & Secret Redaction
# ---------------------------------------------------------------------------


def test_config_w9_01_defaults_resolution_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GATEWAY_AUDIT_LOG_FILE", raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.dashscope_rerank_url == DEFAULT_RERANK_URL
    assert defaults.rerank_api_format == "dashscope"
    assert defaults.embedding_model == "text-embedding-v3"
    assert defaults.rerank_model == "qwen3.7-text-rerank"
    assert defaults.rewrite_model == "deepseek-v4.1-flash"
    assert defaults.answer_model == "qwen-plus"
    assert defaults.verifier_base_url == ""
    assert defaults.verifier_api_key == ""
    assert defaults.verifier_model == ""
    assert defaults.allow_local_no_api_key is False
    assert defaults.gateway_audit_log_file == defaults.project_root / "data" / "logs" / "audit.jsonl"
    assert defaults.gateway_audit_log_max_bytes == 10 * 1024 * 1024
    assert defaults.gateway_audit_log_backup_count == 5

    custom = Settings(
        _env_file=None,
        project_root=tmp_path,
        rerank_api_format="openai_compat",
        verifier_api_key="sk-verifier-super-secret",
        gateway_audit_log_file=Path("custom/logs/gw.jsonl"),
        gateway_audit_log_max_bytes=2048,
        gateway_audit_log_backup_count=2,
        allow_local_no_api_key=True,
    )
    assert custom.gateway_audit_log_file == tmp_path / "custom" / "logs" / "gw.jsonl"
    assert "sk-verifier-super-secret" not in repr(custom)

    collected = collect_configured_secrets(custom)
    assert "sk-verifier-super-secret" in collected
    assert "sk-verifier-super-secret" not in redact_secrets(
        "err key=sk-verifier-super-secret",
        settings=custom,
    )

    with pytest.raises(ValidationError):
        Settings(_env_file=None, rerank_api_format="cohere")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, gateway_audit_log_max_bytes=512)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, gateway_audit_log_backup_count=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, gateway_audit_log_backup_count=51)


# ---------------------------------------------------------------------------
# 2. DashScopeClient: private endpoints, formats, empty key, thinking/instruct
# ---------------------------------------------------------------------------


def test_dashscope_client_init_validation_and_empty_api_key(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="rerank_api_format"):
        DashScopeClient(tmp_path, rerank_api_format="invalid_format")

    seen_auth_headers: list[str | None] = []
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        seen_auth_headers.append(request.headers.get("Authorization"))
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            if body.get("stream"):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    text='data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
                )
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": '{"ok": true}'}}]},
            )
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(
                200,
                json={"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}]},
            )
        return httpx.Response(
            200,
            json={"results": [{"index": 0, "relevance_score": 0.9}]},
        )

    transport = httpx.MockTransport(handler)

    # Without allow_empty_api_key, live calls still fail closed.
    strict_client = DashScopeClient(
        tmp_path / "strict",
        api_key="",
        base_url="http://127.0.0.1:8000/v1",
        rerank_url="http://127.0.0.1:8001/rerank",
        transport=transport,
    )
    with pytest.raises(DashScopeConfigError):
        strict_client.extract_structured("h1", [{"role": "user", "content": "hi"}], "m", "p", "s")
    strict_client.close()

    # With allow_empty_api_key=True, live calls succeed without Authorization header.
    local_client = DashScopeClient(
        tmp_path / "local",
        api_key="   ",
        base_url="http://127.0.0.1:8000/v1",
        rerank_url="http://127.0.0.1:8001/v1/rerank",
        rerank_api_format="openai_compat",
        allow_empty_api_key=True,
        transport=transport,
    )
    assert local_client.rerank_url == "http://127.0.0.1:8001/v1/rerank"
    assert local_client.rerank_api_format == "openai_compat"

    ext = local_client.extract_structured("h1", [{"role": "user", "content": "hi"}], "m", "p", "s")
    assert ext.parsed_json == {"ok": True}
    emb = local_client.embed_texts(["alpha"], model_id="bge-m3", dimensions=4)
    assert emb.vectors == [[0.1, 0.2, 0.3, 0.4]]
    rr = local_client.rerank("q", ["doc1"], model_id="bge-reranker")
    assert rr.results[0].relevance_score == 0.9
    stream = local_client.stream_chat("h2", [{"role": "user", "content": "hi"}], "m", "p", "s")
    assert stream.content == "ok"
    local_client.close()

    assert all(hdr is None for hdr in seen_auth_headers)
    assert "http://127.0.0.1:8001/v1/rerank" in seen_urls
    assert all(DEFAULT_RERANK_URL not in u for u in seen_urls)


def test_dashscope_extract_thinking_extra_body_and_cache_key_compat(tmp_path: Path) -> None:
    base_key = compute_extraction_cache_key("abc", "qwen-plus", "p1", "s1")
    # Default None args keep exact PRD 4.2 4-tuple key.
    assert (
        compute_extraction_cache_key("abc", "qwen-plus", "p1", "s1", enable_thinking=None)
        == base_key
    )
    key_think_false = compute_extraction_cache_key(
        "abc", "qwen-plus", "p1", "s1", enable_thinking=False
    )
    key_think_true = compute_extraction_cache_key(
        "abc", "qwen-plus", "p1", "s1", enable_thinking=True
    )
    assert key_think_false != base_key
    assert key_think_true != key_think_false

    captured_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_bodies.append(body)
        if body.get("stream"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text='data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"done": true}'}}]},
        )

    with DashScopeClient(
        tmp_path,
        api_key="sk-test",
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(NonZeroTemperatureError):
            client.extract_structured(
                "abc",
                [{"role": "user", "content": "x"}],
                "m",
                "p1",
                "s1",
                extra_body={"temperature": 0.7},
            )

        with pytest.raises(ValueError, match="conflicting enable_thinking"):
            client.extract_structured(
                "abc",
                [{"role": "user", "content": "x"}],
                "m",
                "p1",
                "s1",
                enable_thinking=False,
                extra_body={"enable_thinking": True},
            )

        # extra_body alone preserves the exact PRD 4.2 4-tuple cache key.
        res_extra = client.extract_structured(
            "abc-prd",
            [{"role": "user", "content": "x"}],
            "qwen-plus",
            "p1",
            "s1",
            extra_body={"enable_thinking": False},
        )
        assert res_extra.cache_key == compute_extraction_cache_key(
            "abc-prd", "qwen-plus", "p1", "s1"
        )
        res_extra_hit = client.extract_structured(
            "abc-prd",
            [{"role": "user", "content": "different"}],
            "qwen-plus",
            "p1",
            "s1",
        )
        assert res_extra_hit.from_cache is True

        # Explicit enable_thinking extends cache key and merges non-reserved extra_body keys.
        res = client.extract_structured(
            "abc",
            [{"role": "user", "content": "x"}],
            "qwen3",
            "p1",
            "s1",
            enable_thinking=False,
            extra_body={
                "top_k": 20,
                "model": "EVIL_OVERRIDE",
                "messages": [{"role": "system", "content": "hacked"}],
                "response_format": {"type": "text"},
                "api_key": "leaked",
            },
        )
        assert res.from_cache is False
        assert res.cache_key != compute_extraction_cache_key("abc", "qwen3", "p1", "s1")

        sent = captured_bodies[-1]
        assert sent["enable_thinking"] is False
        assert sent["top_k"] == 20
        assert sent["model"] == "qwen3"
        assert sent["messages"] == [{"role": "user", "content": "x"}]
        assert "response_format" not in sent
        assert "api_key" not in sent
        assert sent["temperature"] == 0

        # Same explicit enable_thinking hits cache.
        cached_res = client.extract_structured(
            "abc",
            [{"role": "user", "content": "x"}],
            "qwen3",
            "p1",
            "s1",
            enable_thinking=False,
        )
        assert cached_res.from_cache is True

        # stream_chat supports enable_thinking parity and sends it in request body.
        streamed = client.stream_chat(
            "abc-stream",
            [{"role": "user", "content": "x"}],
            "qwen3",
            "p1",
            "s1",
            enable_thinking=False,
        )
        assert streamed.content == "ok"
        assert streamed.cache_key == compute_extraction_cache_key(
            "abc-stream", "qwen3", "p1", "s1", enable_thinking=False
        )
        assert captured_bodies[-1]["enable_thinking"] is False


def test_dashscope_rerank_instruct_and_openai_compat_formats(tmp_path: Path) -> None:
    from polymer_kb.clients.dashscope import DashScopeError

    base_key = compute_rerank_cache_key("q", ["a", "b"], "m", 2)
    assert compute_rerank_cache_key("q", ["a", "b"], "m", 2, instruct=None) == base_key
    inst_key = compute_rerank_cache_key("q", ["a", "b"], "m", 2, instruct="polymer ranking")
    assert inst_key != base_key
    oa_key = compute_rerank_cache_key("q", ["a", "b"], "m", 2, rerank_api_format="openai_compat")
    assert oa_key != base_key

    ds_requests: list[tuple[str, dict[str, Any]]] = []

    def ds_handler(request: httpx.Request) -> httpx.Response:
        ds_requests.append((str(request.url), json.loads(request.content.decode("utf-8"))))
        return httpx.Response(
            200,
            json={"output": {"results": [{"index": 1, "relevance_score": 0.95}, {"index": 0, "relevance_score": 0.2}]}},
        )

    with DashScopeClient(
        tmp_path / "ds",
        api_key="sk-test",
        rerank_url="https://private.rerank.local/ds",
        rerank_api_format="dashscope",
        transport=httpx.MockTransport(ds_handler),
    ) as ds_client:
        out = ds_client.rerank("q", ["a", "b"], model_id="gte-rerank-v2", top_n=2, instruct="rank polymers")
        assert [r.index for r in out.results] == [1, 0]
        assert ds_requests[0][0] == "https://private.rerank.local/ds"
        assert ds_requests[0][1]["parameters"]["instruct"] == "rank polymers"
        assert ds_requests[0][1]["parameters"]["top_n"] == 2

    oa_requests: list[tuple[str, dict[str, Any]]] = []
    oa_call = 0

    def oa_handler(request: httpx.Request) -> httpx.Response:
        nonlocal oa_call
        oa_call += 1
        oa_requests.append((str(request.url), json.loads(request.content.decode("utf-8"))))
        if oa_call == 1:
            return httpx.Response(
                200,
                json={"data": [{"index": 0, "score": 0.3}, {"index": 1, "score": 0.88}]},
            )
        return httpx.Response(
            200,
            json={"results": [{"index": 0, "relevance_score": 0.77}]},
        )

    with DashScopeClient(
        tmp_path / "oa",
        api_key="sk-test",
        rerank_url="https://private.rerank.local/v1/rerank",
        rerank_api_format="openai_compat",
        transport=httpx.MockTransport(oa_handler),
    ) as oa_client:
        res1 = oa_client.rerank("q", ["a", "b"], model_id="bge-reranker-v2-m3", top_n=2, instruct="polymer")
        assert [r.index for r in res1.results] == [1, 0]
        assert res1.results[0].relevance_score == 0.88
        assert res1.results[0].document == "b"
        assert oa_requests[0][1] == {
            "model": "bge-reranker-v2-m3",
            "query": "q",
            "documents": ["a", "b"],
            "top_n": 2,
            "instruct": "polymer",
        }
        res2 = oa_client.rerank("q2", ["x"], model_id="bge-reranker-v2-m3")
        assert res2.results[0].relevance_score == 0.77
        assert oa_requests[1][1] == {
            "model": "bge-reranker-v2-m3",
            "query": "q2",
            "documents": ["x"],
        }

    # Out-of-range rerank index is rejected.
    with DashScopeClient(
        tmp_path / "bad_idx",
        api_key="sk-test",
        rerank_url="https://private.rerank.local/v1/rerank",
        rerank_api_format="openai_compat",
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"results": [{"index": 5, "score": 0.9}]})
        ),
    ) as bad_client, pytest.raises(DashScopeError, match="out of range"):
        bad_client.rerank("q", ["only_one"], model_id="m")


# ---------------------------------------------------------------------------
# 3. Runtime & Service wiring
# ---------------------------------------------------------------------------


def test_build_runtime_wires_bilingual_rewriter_and_models(tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class ModernFakeClient:
        def __init__(
            self,
            cache_dir: Path,
            *,
            api_key: str,
            base_url: str,
            trust_env: bool = True,
            rerank_url: str = "",
            rerank_api_format: str = "dashscope",
            allow_empty_api_key: bool = False,
        ) -> None:
            captured["cache_dir"] = cache_dir
            captured["api_key"] = api_key
            captured["base_url"] = base_url
            captured["trust_env"] = trust_env
            captured["rerank_url"] = rerank_url
            captured["rerank_api_format"] = rerank_api_format
            captured["allow_empty_api_key"] = allow_empty_api_key

        def embed_texts(self, texts: Any, model_id: str = "", dimensions: int = 1024) -> Any:
            captured["embedding_model"] = model_id
            return SimpleNamespace(vectors=[[0.0] * dimensions for _ in texts])

        def rerank(self, query: str, docs: Any, model_id: str = "", top_n: int | None = None) -> Any:
            captured["rerank_model"] = model_id
            return SimpleNamespace(results=[])

        def extract_structured(self, content_hash: str, messages: Any, model_id: str, *args: Any, **kwargs: Any) -> Any:
            captured["rewrite_model"] = model_id
            return SimpleNamespace(parsed_json={"en_query": "PA66 flame retardant mechanism"}, content="")

        def close(self) -> None:
            pass

    class LegacyFakeClient:
        def __init__(self, cache_dir: Path, *, api_key: str, base_url: str, trust_env: bool = True) -> None:
            captured["legacy_init"] = (cache_dir, api_key, base_url, trust_env)

        def close(self) -> None:
            pass

    class FakeStore:
        def __init__(self, uri: str, collection_name: str = "") -> None:
            self.uri = uri
            self.collection_name = collection_name

        def close(self) -> None:
            pass

    settings = Settings(
        _env_file=None,
        project_root=tmp_path,
        dashscope_api_key="sk-local",
        dashscope_rerank_url="http://127.0.0.1:9001/rerank",
        rerank_api_format="openai_compat",
        embedding_model="bge-m3-custom",
        rerank_model="bge-reranker-custom",
        rewrite_model="qwen-rewrite-custom",
        allow_local_no_api_key=True,
    )
    target = resolve_profile_target(profile="stress100", settings=settings)

    with build_runtime(
        target,
        settings=settings,
        dashscope_client_cls=ModernFakeClient,
        index_store_cls=FakeStore,
    ) as handle:
        retriever = handle.service._retriever
        assert retriever.bilingual_rewriter is not None
        assert captured["rerank_url"] == "http://127.0.0.1:9001/rerank"
        assert captured["rerank_api_format"] == "openai_compat"
        assert captured["allow_empty_api_key"] is True
        retriever.embed_fn(["hello"])
        retriever.rerank_fn("q", ["doc"], 1)
        rewritten = retriever.bilingual_rewriter("PA66阻燃机理是什么")
        assert rewritten == "PA66 flame retardant mechanism"
        assert captured["embedding_model"] == "bge-m3-custom"
        assert captured["rerank_model"] == "bge-reranker-custom"
        assert captured["rewrite_model"] == "qwen-rewrite-custom"

    # Legacy fake client stub without new optional kwargs must still work.
    with build_runtime(
        target,
        settings=settings,
        dashscope_client_cls=LegacyFakeClient,
        index_store_cls=FakeStore,
    ) as legacy_handle:
        assert legacy_handle.service._retriever.bilingual_rewriter is not None
        assert captured["legacy_init"][0] == settings.llm_cache_dir


def test_service_default_retriever_and_separate_verifier_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_clients: list[dict[str, Any]] = []
    model_calls: list[tuple[str, str]] = []

    class SpyClient:
        def __init__(self, cache_dir: Path, **kwargs: Any) -> None:
            self.cache_dir = cache_dir
            self.kwargs = kwargs
            self.closed = False
            created_clients.append({"instance": self, "kwargs": kwargs})

        def close(self) -> None:
            self.closed = True

    settings = Settings(
        _env_file=None,
        project_root=tmp_path,
        retrieval_backend="pg_local_fallback",
        dashscope_api_key="sk-main",
        dashscope_base_url="http://main.local/v1",
        dashscope_rerank_url="http://rerank.local/v1/rerank",
        rerank_api_format="openai_compat",
        embedding_model="emb-custom",
        rerank_model="rr-custom",
        rewrite_model="rw-custom",
        answer_model="ans-custom",
        verifier_base_url="http://verifier.local/v1",
        verifier_api_key="sk-ver",
        verifier_model="ver-custom",
        allow_local_no_api_key=True,
    )
    monkeypatch.setattr(service_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(service_mod, "DashScopeClient", SpyClient)
    monkeypatch.setattr(
        service_mod,
        "create_index_store",
        lambda *_a, **_kw: SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(
        service_mod,
        "dashscope_embedder",
        lambda _c, model_id="": (model_calls.append(("embed", model_id)), lambda _t: [])[1],
    )
    monkeypatch.setattr(
        service_mod,
        "dashscope_reranker",
        lambda _c, model_id="": (model_calls.append(("rerank", model_id)), lambda *_a: [])[1],
    )
    monkeypatch.setattr(
        service_mod,
        "dashscope_bilingual_query_rewriter",
        lambda _c, model_id="": (model_calls.append(("rewrite", model_id)), lambda _q: None)[1],
    )
    monkeypatch.setattr(
        service_mod,
        "dashscope_answer_synthesizer",
        lambda c, model_id="": (model_calls.append(("answer", model_id)), lambda _q, _p: c.kwargs["base_url"])[1],
    )
    monkeypatch.setattr(
        service_mod,
        "dashscope_answer_verifier",
        lambda c, model_id="": (model_calls.append(("verifier", model_id)), lambda _q, _p, _d: c.kwargs["base_url"])[1],
    )

    retriever = build_default_retriever("postgresql://u:p@localhost:5432/isolated")
    assert retriever.bilingual_rewriter is not None
    assert created_clients[0]["kwargs"]["rerank_url"] == "http://rerank.local/v1/rerank"
    assert created_clients[0]["kwargs"]["rerank_api_format"] == "openai_compat"
    assert created_clients[0]["kwargs"]["allow_empty_api_key"] is True

    created_clients.clear()
    svc = PolymerKBService()
    synth = svc._answer_synthesize_fn()
    verifier = svc._resolve_answer_verifier()
    assert verifier is not None
    assert synth("q", ()) == "http://main.local/v1"
    assert verifier("q", (), "d") == "http://verifier.local/v1"
    assert len(created_clients) == 2
    assert created_clients[1]["kwargs"]["api_key"] == "sk-ver"
    assert ("embed", "emb-custom") in model_calls
    assert ("rerank", "rr-custom") in model_calls
    assert ("rewrite", "rw-custom") in model_calls
    assert ("answer", "ans-custom") in model_calls
    assert ("verifier", "ver-custom") in model_calls

    svc.close()
    assert all(entry["instance"].closed for entry in created_clients)


def test_verifier_client_does_not_exfiltrate_dashscope_key_to_other_origin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []

    class SpyClient:
        def __init__(self, _cache_dir: Path, **kwargs: Any) -> None:
            captured.append(kwargs)

        def close(self) -> None:
            pass

    diff_origin_settings = Settings(
        _env_file=None,
        project_root=tmp_path,
        dashscope_api_key="sk-primary-secret",
        dashscope_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        verifier_base_url="http://127.0.0.1:9009/v1",
        verifier_api_key="",
        allow_local_no_api_key=True,
    )
    monkeypatch.setattr(service_mod, "get_settings", lambda: diff_origin_settings)
    monkeypatch.setattr(service_mod, "DashScopeClient", SpyClient)
    svc = PolymerKBService()
    svc._get_verifier_client()
    assert len(captured) == 1
    assert captured[0]["base_url"] == "http://127.0.0.1:9009/v1"
    assert captured[0]["api_key"] == ""
    assert captured[0]["allow_empty_api_key"] is True
    svc.close()

    # Same origin may fall back to dashscope_api_key.
    captured.clear()
    same_origin_settings = diff_origin_settings.model_copy(
        update={"verifier_base_url": "https://dashscope.aliyuncs.com/v1"}
    )
    monkeypatch.setattr(service_mod, "get_settings", lambda: same_origin_settings)
    svc2 = PolymerKBService()
    svc2._get_verifier_client()
    assert captured[0]["api_key"] == "sk-primary-secret"
    svc2.close()


def test_has_experiment_runs_table_fails_closed_on_pg_error() -> None:
    import psycopg

    from polymer_kb.api.service import _has_experiment_runs_table

    class _ErrCursor:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_exc: object) -> None:
            pass

        def execute(self, _sql: str, _params: Any = None) -> None:
            raise psycopg.OperationalError("connection lost")

    class _ErrConn:
        def cursor(self, **_kwargs: Any) -> _ErrCursor:
            return _ErrCursor()

    with pytest.raises(psycopg.OperationalError):
        _has_experiment_runs_table(_ErrConn())


# ---------------------------------------------------------------------------
# 4. P0-11: resolve_material_entity scope isolation (service, REST, MCP)
# ---------------------------------------------------------------------------


def test_resolve_material_entity_scope_sql_isolation() -> None:
    public_clause = _grade_scope_clause("mg", scope="public", include_experiment_runs=True)
    assert "rd_s.scope_tag = %(scope)s" in public_clause
    assert "rd_f.scope_tag <> %(scope)s" in public_clause
    assert "rd_rf.scope_tag <> %(scope)s" in public_clause
    assert "rd_ef.scope_tag <> %(scope)s" in public_clause

    project_clause = _grade_scope_clause("mg", scope="project:alpha", include_experiment_runs=True)
    assert "NOT EXISTS" not in project_clause
    assert "rd_s.scope_tag = %(scope)s" in project_clause

    recorded_queries: list[tuple[str, dict[str, Any]]] = []

    class _FakeCursor:
        def __init__(self) -> None:
            self._rows: list[dict[str, Any]] = []

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_exc: object) -> None:
            pass

        def execute(self, sql: str, params: dict[str, Any]) -> None:
            recorded_queries.append((sql, dict(params)))
            if "to_regclass('experiment_runs')" in sql:
                self._rows = [{"tbl": "experiment_runs"}]
            elif "FROM material_grades mg" in sql:
                assert params["scope"] == "project:alpha"
                self._rows = [
                    {
                        "grade_id": "g_alpha",
                        "canonical_grade": "Alpha-100",
                        "polymer_family": "PA66",
                        "manufacturer": "Lab",
                        "base_grade_code": "Alpha-100",
                        "color_variant_code": None,
                    }
                ]
            elif "FROM entity_aliases ea" in sql:
                assert params["scope"] == "project:alpha"
                self._rows = []
            elif "FROM entity_relations er" in sql:
                assert params["scope"] == "project:alpha"
                assert "er.doc_id IS NOT NULL" in sql
                assert "rd_er.scope_tag = %(scope)s" in sql
                self._rows = []
            else:
                self._rows = []

        def fetchall(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class _FakeConn:
        def cursor(self, **_kwargs: Any) -> _FakeCursor:
            return _FakeCursor()

    svc = PolymerKBService(conn=_FakeConn())
    resp = svc.resolve_material_entity("Alpha-100", caller_scope_filter="project:alpha")
    assert [m.grade_id for m in resp.matches] == ["g_alpha"]
    assert any("FROM entity_relations er" in sql for sql, _ in recorded_queries)


def test_rest_and_mcp_resolve_entity_scope_and_contracts() -> None:
    calls: list[dict[str, Any]] = []

    class _SpyService:
        default_verify_answer = True

        def health(self) -> Any:
            return PolymerKBService().health()

        def resolve_material_entity(
            self,
            query: str,
            *,
            polymer_family: str | None = None,
            manufacturer: str | None = None,
            limit: int = 10,
            caller_scope_filter: str | None = None,
        ) -> ResolveEntityResponse:
            calls.append(
                {
                    "query": query,
                    "polymer_family": polymer_family,
                    "manufacturer": manufacturer,
                    "limit": limit,
                    "caller_scope_filter": caller_scope_filter,
                }
            )
            return ResolveEntityResponse(query=query)

    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-public": AuthPrincipal(
                caller_id="pub",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
            "pk-alpha": AuthPrincipal(
                caller_id="alpha",
                role="reader",
                allowed_scopes=frozenset({"public", "project:alpha"}),
                authenticated=True,
            ),
        },
    )
    service = _SpyService()
    app = create_app(
        service,  # type: ignore[arg-type]
        auth_policy=policy,
        enable_mcp_http=False,
        audit_log_enabled=False,
    )

    with TestClient(app) as client:
        # Exact 15-path public OpenAPI contract preserved (authenticated under api_key mode).
        schema = client.get("/openapi.json", headers={"X-API-Key": "pk-public"})
        assert schema.status_code == 200
        assert set(schema.json()["paths"]) == _EXPECTED_OPENAPI_PATHS

        # Public key defaults to public scope and cannot query project:alpha.
        r_pub = client.get(
            "/api/v1/entities/resolve",
            params={"query": "PA66"},
            headers={"X-API-Key": "pk-public"},
        )
        assert r_pub.status_code == 200
        assert calls[-1]["caller_scope_filter"] == "public"

        r_denied = client.get(
            "/api/v1/entities/resolve",
            params={"query": "PA66", "caller_scope_filter": "project:alpha"},
            headers={"X-API-Key": "pk-public"},
        )
        assert r_denied.status_code == 403

        # Alpha key can query project:alpha.
        r_alpha = client.get(
            "/api/v1/entities/resolve",
            params={"query": "Alpha-1", "caller_scope_filter": "project:alpha"},
            headers={"X-API-Key": "pk-alpha"},
        )
        assert r_alpha.status_code == 200
        assert calls[-1]["caller_scope_filter"] == "project:alpha"

    # FastMCP strictly 4 tools and enforces caller_scope_filter.
    server = create_mcp_server(service, auth_policy=policy)  # type: ignore[arg-type]

    async def _check_mcp() -> None:
        tools = await server.list_tools()
        assert sorted(t.name for t in tools) == [
            "get_evidence_source",
            "query_structured_properties",
            "resolve_material_entity",
            "search_literature_evidence",
        ]
        token = CURRENT_PRINCIPAL.set(policy.principals_by_key["pk-public"])
        try:
            with pytest.raises(ToolError):
                await server.call_tool(
                    "resolve_material_entity",
                    {"query": "Alpha-1", "caller_scope_filter": "project:alpha"},
                )
            ok = await server.call_tool("resolve_material_entity", {"query": "PA66"})
            assert ok.structured_content is not None
        finally:
            CURRENT_PRINCIPAL.reset(token)

    asyncio.run(_check_mcp())
    assert calls[-1]["caller_scope_filter"] == "public"


# ---------------------------------------------------------------------------
# 5. P0-11: Audit log persistence, idempotency, caplog compatibility, /healthz zero-IO
# ---------------------------------------------------------------------------


def test_audit_logger_persists_jsonl_dedupes_and_preserves_caplog(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_file = tmp_path / "logs" / "audit.jsonl"
    settings = Settings(
        _env_file=None,
        project_root=tmp_path,
        gateway_audit_log_enabled=True,
        gateway_audit_log_file=log_file,
        gateway_audit_log_max_bytes=2048,
        gateway_audit_log_backup_count=3,
    )

    h1 = configure_audit_logger(settings)
    h2 = configure_audit_logger(settings)
    assert h1 is not None
    assert h1 is h2
    logger = logging.getLogger(AUDIT_LOGGER_NAME)
    assert logger.propagate is True
    tagged = [h for h in logger.handlers if getattr(h, _AUDIT_HANDLER_TAG, False)]
    assert len(tagged) == 1

    # Changing path replaces handler instead of leaking duplicates.
    log_file_2 = tmp_path / "logs2" / "audit.jsonl"
    settings_2 = settings.model_copy(update={"gateway_audit_log_file": log_file_2})
    h3 = configure_audit_logger(settings_2)
    assert h3 is not None and h3 is not h1
    tagged_after = [h for h in logger.handlers if getattr(h, _AUDIT_HANDLER_TAG, False)]
    assert len(tagged_after) == 1

    _cleanup_audit_handlers()

    # /healthz must be zero-IO (does not create audit log file or dir).
    lazy_log_file = tmp_path / "lazy_logs" / "audit.jsonl"
    lazy_settings = Settings(
        _env_file=None,
        project_root=tmp_path,
        gateway_audit_log_enabled=True,
        gateway_audit_log_file=lazy_log_file,
        gateway_auth_mode="none",
    )

    class _HealthOnlyService:
        default_verify_answer = True

        def health(self) -> Any:
            return PolymerKBService().health()

        def resolve_material_entity(self, query: str, **_kw: Any) -> ResolveEntityResponse:
            return ResolveEntityResponse(query=query)

    app = create_app(
        _HealthOnlyService(),  # type: ignore[arg-type]
        enable_mcp_http=False,
        audit_log_enabled=True,
    )
    with (
        patch("polymer_kb.api.middleware.get_settings", return_value=lazy_settings),
        caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME),
        TestClient(app) as client,
    ):
        assert client.get("/healthz").status_code == 200
        assert not lazy_log_file.exists()

        # Non-exempt API request triggers handler setup & writes JSONL + caplog.
        assert client.get("/api/v1/entities/resolve", params={"query": "PA66"}).status_code == 200

    assert lazy_log_file.is_file()
    lines = [line for line in lazy_log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["path"] == "/api/v1/entities/resolve"
    assert entry["status_code"] == 200
    assert any(rec.name == AUDIT_LOGGER_NAME and "/api/v1/entities/resolve" in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------------------
# 6. Frozen v1 write guard on review_decision
# ---------------------------------------------------------------------------


def test_review_decision_blocks_frozen_v1_write_and_requires_admin_override() -> None:
    service = SimpleNamespace(
        _conn=None,
        _database_url="postgresql://user:pass@localhost:5432/polymer_kb",
        default_verify_answer=True,
        health=lambda: PolymerKBService().health(),
    )
    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-rev": AuthPrincipal(
                caller_id="rev",
                role="reviewer",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
            "pk-admin": AuthPrincipal(
                caller_id="admin",
                role="admin",
                allowed_scopes=frozenset({"*"}),
                authenticated=True,
            ),
        },
    )
    frozen_settings = SimpleNamespace(pg_database="polymer_kb", database_url="postgresql://user:pass@localhost:5432/polymer_kb")
    app = create_app(
        service,  # type: ignore[arg-type]
        auth_policy=policy,
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    with (
        patch("polymer_kb.api.workflows.get_settings", return_value=frozen_settings),
        TestClient(app) as client,
    ):
        # Reviewer blocked from writing to frozen v1 DB.
        r_blocked = client.post(
            "/api/v1/review/1/decision",
            headers={"X-API-Key": "pk-rev"},
            json={"action": "approve", "caller_scope_filter": "public"},
        )
        assert r_blocked.status_code == 409
        assert r_blocked.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"

        # Reviewer cannot pass allow_v1_write=true.
        r_rev_override = client.post(
            "/api/v1/review/1/decision?allow_v1_write=true",
            headers={"X-API-Key": "pk-rev"},
            json={"action": "approve", "caller_scope_filter": "public"},
        )
        assert r_rev_override.status_code == 403
        assert r_rev_override.json()["error"]["code"] == "FORBIDDEN_ROLE"

        # Admin also blocked by default without explicit allow_v1_write=true.
        r_admin_blocked = client.post(
            "/api/v1/review/1/decision",
            headers={"X-API-Key": "pk-admin"},
            json={"action": "approve", "caller_scope_filter": "public"},
        )
        assert r_admin_blocked.status_code == 409
        assert r_admin_blocked.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"

    # Even when service._conn is injected directly, SELECT current_database() blocks polymer_kb!
    class _V1Cursor:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_exc: object) -> None:
            pass

        def execute(self, sql: str, _params: Any = None) -> None:
            assert "current_database" in sql

        def fetchone(self) -> dict[str, str]:
            return {"db_name": "polymer_kb"}

    class _V1Conn:
        def cursor(self, **_kwargs: Any) -> _V1Cursor:
            return _V1Cursor()

    injected_service = SimpleNamespace(
        _conn=_V1Conn(),
        _database_url="postgresql://user:pass@localhost:5432/alias_name",
        default_verify_answer=True,
        health=lambda: PolymerKBService().health(),
    )
    isolated_settings = SimpleNamespace(
        pg_database="other_db",
        database_url="postgresql://user:pass@localhost:5432/other_db",
    )
    app_injected = create_app(
        injected_service,  # type: ignore[arg-type]
        auth_policy=policy,
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    with (
        patch("polymer_kb.api.workflows.get_settings", return_value=isolated_settings),
        TestClient(app_injected) as client,
    ):
        r_injected_blocked = client.post(
            "/api/v1/review/1/decision",
            headers={"X-API-Key": "pk-rev"},
            json={"action": "approve", "caller_scope_filter": "public"},
        )
        assert r_injected_blocked.status_code == 409
        assert r_injected_blocked.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"


def test_resolve_entity_fails_closed_for_non_public_without_scope_kwarg() -> None:
    class _LegacyService:
        default_verify_answer = True

        def health(self) -> Any:
            return PolymerKBService().health()

        def resolve_material_entity(self, query: str, **_unused: Any) -> ResolveEntityResponse:
            return ResolveEntityResponse(query=query)

    # Strict stub missing caller_scope_filter parameter (no **kwargs)
    class _StrictLegacyService:
        default_verify_answer = True

        def health(self) -> Any:
            return PolymerKBService().health()

        def resolve_material_entity(
            self,
            query: str,
            *,
            polymer_family: str | None = None,
            manufacturer: str | None = None,
            limit: int = 10,
        ) -> ResolveEntityResponse:
            return ResolveEntityResponse(query=query)

    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-alpha": AuthPrincipal(
                caller_id="alpha",
                role="reader",
                allowed_scopes=frozenset({"public", "project:alpha"}),
                authenticated=True,
            ),
        },
    )
    strict_svc = _StrictLegacyService()
    app = create_app(
        strict_svc,  # type: ignore[arg-type]
        auth_policy=policy,
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        r_fail = client.get(
            "/api/v1/entities/resolve",
            params={"query": "PA66", "caller_scope_filter": "project:alpha"},
            headers={"X-API-Key": "pk-alpha"},
        )
        assert r_fail.status_code == 500

    server = create_mcp_server(strict_svc, auth_policy=policy)  # type: ignore[arg-type]

    async def _check_mcp() -> None:
        token = CURRENT_PRINCIPAL.set(policy.principals_by_key["pk-alpha"])
        try:
            with pytest.raises(ToolError):
                await server.call_tool(
                    "resolve_material_entity",
                    {"query": "PA66", "caller_scope_filter": "project:alpha"},
                )
        finally:
            CURRENT_PRINCIPAL.reset(token)

    asyncio.run(_check_mcp())
