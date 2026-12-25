"""Wave 11.5 Slice 1 tests: Sync/Milvus/Cache hardening & usage metering."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from polymer_kb import cli as cli_mod
from polymer_kb.clients.dashscope import (
    CacheMigrateReport,
    DashScopeCircuitOpenError,
    DashScopeClient,
    DashScopeHTTPError,
    TokenUsageRecord,
    UpstreamCircuitBreaker,
    UsageAccumulator,
    capture_usage,
    compute_extraction_cache_key,
    get_circuit_breaker_snapshots,
    get_shared_circuit_breaker,
    migrate_llm_cache_to_sharded,
    register_usage_observer,
    reset_shared_circuit_breakers,
)
from polymer_kb.sync import milvus_store as milvus_mod
from polymer_kb.sync import reconcile as reconcile_mod
from polymer_kb.sync import worker as worker_mod
from polymer_kb.sync.property_card import _child_chunk_id

_BASE_URL = "https://dashscope.test/compatible-mode/v1"
_RERANK_URL = "https://dashscope.test/api/v1/services/rerank/text-rerank/text-rerank"
_SECRET = "sk-test-secret-w115"
_MESSAGES = [{"role": "user", "content": "PA66-GF30 tensile strength?"}]

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "enrich_figure_summaries.py"
_SPEC = importlib.util.spec_from_file_location("enrich_figure_summaries_w115", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_ENRICH = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _ENRICH
_SPEC.loader.exec_module(_ENRICH)


def _chat_response(
    content: str = '{"ok": true}',
    *,
    prompt_tokens: int = 11,
    completion_tokens: int = 7,
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        },
    )


def _client(cache_dir: Path, handler: Any, **kwargs: Any) -> DashScopeClient:
    return DashScopeClient(
        cache_dir,
        api_key=kwargs.pop("api_key", _SECRET),
        base_url=kwargs.pop("base_url", _BASE_URL),
        rerank_url=kwargs.pop("rerank_url", _RERANK_URL),
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 1. Worker embedding-model & strict-embedding-model hardening
# ---------------------------------------------------------------------------


def test_worker_parser_and_cli_embedding_model_forwarding() -> None:
    parser = worker_mod._parser()
    args = parser.parse_args(
        ["--once", "--embedding-model", "qwen3.7-text-embedding", "--strict-embedding-model"]
    )
    assert args.embedding_model == "qwen3.7-text-embedding"
    assert args.strict_embedding_model is True

    captured: dict[str, Any] = {}

    class _FakeStore:
        is_v2_schema = True
        collection_name = "polymer_knowledge_chunks_v2"
        collection_embedding_model = "qwen3.7-text-embedding"
        strict_embedding_model = False

        def ensure_ready(self) -> None:
            captured["ensured"] = True

        def close(self) -> None:
            captured["store_closed"] = True

    class _FakeClient:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            return None

        def close(self) -> None:
            captured["client_closed"] = True

    class _FakeWorker:
        def __init__(self, _db: str, _store: Any, embed_fn: Any, **_kw: Any) -> None:
            captured["embed_fn"] = embed_fn

        def run_once(self, **_kw: Any) -> worker_mod.SyncBatchSummary:
            return worker_mod.SyncBatchSummary()

    def _fake_create_store(_settings: Any, **kwargs: Any) -> _FakeStore:
        captured["store_kwargs"] = kwargs
        return _FakeStore()

    class _CapturingClient:
        def __init__(self, *_a: Any, **kw: Any) -> None:
            captured["client_kwargs"] = kw

        def close(self) -> None:
            captured["client_closed"] = True

    def _fake_embedder(_client: Any, **kwargs: Any) -> Any:
        captured["embedder_kwargs"] = kwargs
        return lambda texts: [[0.0] * 1024 for _ in texts]

    fake_settings = SimpleNamespace(
        embedding_model="text-embedding-v3",
        model_fields_set=frozenset(),
        llm_cache_dir=Path("data/llm_cache"),
        dashscope_api_key=_SECRET,
        dashscope_base_url=_BASE_URL,
        llm_cache_tenant_prefix="",
        gateway_circuit_breaker_threshold=5,
        gateway_circuit_breaker_reset_s=30.0,
        database_url="postgresql://u:p@localhost/test_db",
    )
    with (
        patch("polymer_kb.sync.worker.get_settings", return_value=fake_settings),
        patch("polymer_kb.sync.create_index_store", side_effect=_fake_create_store),
        patch("polymer_kb.sync.worker.DashScopeClient", _CapturingClient),
        patch("polymer_kb.sync.worker.dashscope_embedder", side_effect=_fake_embedder),
        patch("polymer_kb.sync.worker.MilvusSyncWorker", _FakeWorker),
    ):
        worker_mod._run_cli(args)

    assert captured["store_kwargs"]["expected_embedding_model"] == "qwen3.7-text-embedding"
    assert captured["embedder_kwargs"]["model_id"] == "qwen3.7-text-embedding"
    assert captured["client_kwargs"]["share_circuit_breaker"] is True
    assert captured["store_closed"] is True
    assert captured["client_closed"] is True


def test_worker_cli_v2_never_falls_back_to_v3_without_explicit_model(
    caplog: pytest.LogCaptureFixture,
) -> None:
    parser = worker_mod._parser()
    args = parser.parse_args(["--once", "--collection-name", "polymer_stress100_active"])

    # Case A: V2 collection records qwen3.7-text-embedding -> worker aligns to it.
    captured_a: dict[str, Any] = {}

    class _FakeStoreRecorded:
        is_v2_schema = True
        collection_name = "polymer_stress100_active"
        collection_embedding_model = "qwen3.7-text-embedding"

        def ensure_ready(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeClient:
        def __init__(self, *_a: Any, **kw: Any) -> None:
            captured_a["client_kwargs"] = kw

        def close(self) -> None:
            return None

    class _FakeWorker:
        def __init__(self, _db: str, _store: Any, _embed_fn: Any, **_kw: Any) -> None:
            return None

        def run_once(self, **_kw: Any) -> worker_mod.SyncBatchSummary:
            return worker_mod.SyncBatchSummary()

    default_settings = SimpleNamespace(
        embedding_model="text-embedding-v3",
        model_fields_set=frozenset(),
        llm_cache_dir=Path("data/llm_cache"),
        dashscope_api_key=_SECRET,
        dashscope_base_url=_BASE_URL,
        llm_cache_tenant_prefix="",
        gateway_circuit_breaker_threshold=5,
        gateway_circuit_breaker_reset_s=30.0,
        database_url="postgresql://u:p@localhost/test_db",
    )
    with (
        patch("polymer_kb.sync.worker.get_settings", return_value=default_settings),
        patch("polymer_kb.sync.create_index_store", return_value=_FakeStoreRecorded()),
        patch("polymer_kb.sync.worker.DashScopeClient", _FakeClient),
        patch(
            "polymer_kb.sync.worker.dashscope_embedder",
            side_effect=lambda _c, **kw: captured_a.setdefault("model_id", kw["model_id"]) and (lambda t: [[0.0] * 1024 for _ in t]),
        ),
        patch("polymer_kb.sync.worker.MilvusSyncWorker", _FakeWorker),
    ):
        worker_mod._run_cli(args)
    assert captured_a["model_id"] == "qwen3.7-text-embedding"
    assert captured_a["client_kwargs"]["share_circuit_breaker"] is True

    # Case B: V2 collection missing metadata & no explicit CLI/env -> warns & defaults to qwen3.7-text-embedding (NOT v3).
    captured_b: dict[str, Any] = {}

    class _FakeStoreMissingMeta:
        is_v2_schema = True
        collection_name = "polymer_stress100_active"
        collection_embedding_model = None

        def ensure_ready(self) -> None:
            return None

        def close(self) -> None:
            return None

    with (
        patch("polymer_kb.sync.worker.get_settings", return_value=default_settings),
        patch("polymer_kb.sync.create_index_store", return_value=_FakeStoreMissingMeta()),
        patch("polymer_kb.sync.worker.DashScopeClient", _FakeClient),
        patch(
            "polymer_kb.sync.worker.dashscope_embedder",
            side_effect=lambda _c, **kw: captured_b.setdefault("model_id", kw["model_id"]) and (lambda t: [[0.0] * 1024 for _ in t]),
        ),
        patch("polymer_kb.sync.worker.MilvusSyncWorker", _FakeWorker),
        caplog.at_level("WARNING"),
    ):
        worker_mod._run_cli(args)
    assert captured_b["model_id"] == "qwen3.7-text-embedding"
    assert any("refusing silent fallback to text-embedding-v3" in r.message for r in caplog.records)


def test_worker_cli_rejects_missing_metadata_in_strict_mode() -> None:
    parser = worker_mod._parser()
    args = parser.parse_args(["--once", "--strict-embedding-model"])

    class _FakeStore:
        is_v2_schema = True
        collection_name = "polymer_knowledge_chunks_v2"
        collection_embedding_model = None
        strict_embedding_model = False
        closed = False

        def ensure_ready(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

    store = _FakeStore()
    fake_settings = SimpleNamespace(
        embedding_model="qwen3.7-text-embedding",
        llm_cache_dir=Path("data/llm_cache"),
        dashscope_api_key=_SECRET,
        dashscope_base_url=_BASE_URL,
        database_url="postgresql://u:p@localhost/test_db",
    )
    with (
        patch("polymer_kb.sync.worker.get_settings", return_value=fake_settings),
        patch("polymer_kb.sync.create_index_store", return_value=store),
        pytest.raises(ValueError, match="missing embedding_model metadata"),
    ):
        worker_mod._run_cli(args)
    assert store.closed is True


def test_worker_cli_rejects_silent_mismatch_when_embedding_model_omitted() -> None:
    parser = worker_mod._parser()
    args = parser.parse_args(["--once"])

    class _FakeStore:
        is_v2_schema = True
        collection_name = "polymer_knowledge_chunks_v2"
        collection_embedding_model = "qwen3.7-text-embedding"
        closed = False

        def ensure_ready(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

    store = _FakeStore()
    fake_settings = SimpleNamespace(
        embedding_model="text-embedding-v3",
        model_fields_set=frozenset({"embedding_model"}),
        llm_cache_dir=Path("data/llm_cache"),
        dashscope_api_key=_SECRET,
        dashscope_base_url=_BASE_URL,
        database_url="postgresql://u:p@localhost/test_db",
    )
    with (
        patch("polymer_kb.sync.worker.get_settings", return_value=fake_settings),
        patch("polymer_kb.sync.create_index_store", return_value=store),
        pytest.raises(ValueError, match="qwen3.7-text-embedding"),
    ):
        worker_mod._run_cli(args)
    assert store.closed is True


# ---------------------------------------------------------------------------
# 2. MilvusIndexStore strict_embedding_model & 97..110 char card cascade delete
# ---------------------------------------------------------------------------


def test_milvus_ensure_ready_warns_or_raises_on_missing_v2_model_metadata(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _FakeMilvusClient:
        def has_collection(self, _name: str) -> bool:
            return True

        def describe_collection(self, _name: str) -> dict[str, Any]:
            return {
                "description": "polymer_kb v2 without model metadata",
                "properties": {},
                "fields": [
                    {"name": "sparse_bm25_zh"},
                    {"name": "sparse_bm25_en"},
                    {"name": "is_noise"},
                    {"name": "scope_tag", "params": {"max_length": 64}},
                ],
            }

        def load_collection(self, _name: str, timeout: float = 30) -> None:
            del timeout

    with patch.object(milvus_mod, "MilvusClient", return_value=_FakeMilvusClient()):
        warn_store = milvus_mod.MilvusIndexStore(
            "http://127.0.0.1:19530",
            "col_v2",
            schema_version="v2",
            expected_embedding_model="qwen3.7-text-embedding",
            strict_embedding_model=False,
        )
        with caplog.at_level("WARNING"):
            warn_store.ensure_ready()
        assert any("missing embedding_model metadata" in rec.message for rec in caplog.records)

        strict_store = milvus_mod.MilvusIndexStore(
            "http://127.0.0.1:19530",
            "col_v2",
            schema_version="v2",
            expected_embedding_model="qwen3.7-text-embedding",
            strict_embedding_model=True,
        )
        with pytest.raises(ValueError, match="missing embedding_model metadata"):
            strict_store.ensure_ready()


def test_milvus_delete_chunks_by_parent_ids_handles_long_card_ids() -> None:
    long_card_a = "card_" + ("g" * 50) + "_" + ("d" * 44)  # 100 chars
    long_card_b = long_card_a[:-1] + "z"  # 100 chars, shares [:96] with card_a
    cat_mech_a = _child_chunk_id(long_card_a, "cat_", "mechanical")
    cat_flame_a = _child_chunk_id(long_card_a, "cat_", "flame")
    cat_elec_a = _child_chunk_id(long_card_a, "cat_electrical_", 0)
    # Different parsed block sharing the same [:96] prefix MUST NOT be deleted.
    parsed_b_child = f"{long_card_b[:96]}#c0"
    # Non-cat_ truncated suffix with empty parent_block_id MUST NOT match truncated card rule.
    non_cat_child = f"{long_card_a[:96]}#c1"

    assert len(long_card_a) == 100
    assert len(cat_mech_a) == 110
    assert len(cat_flame_a) == 106
    assert len(cat_elec_a) == 110

    stored_rows = [
        {"chunk_id": cat_mech_a, "parent_block_id": ""},
        {"chunk_id": cat_flame_a, "parent_block_id": ""},
        {"chunk_id": cat_elec_a, "parent_block_id": ""},
        {"chunk_id": parsed_b_child, "parent_block_id": long_card_b},
        {"chunk_id": non_cat_child, "parent_block_id": ""},
    ]
    seen_filters: list[str] = []
    deleted_ids: list[str] = []

    class _FakeIterator:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = list(rows)
            self._done = False

        def next(self) -> list[dict[str, Any]]:
            if self._done:
                return []
            self._done = True
            return self._rows

        def close(self) -> None:
            return None

    class _FakeMilvusClient:
        def query_iterator(self, **kwargs: Any) -> _FakeIterator:
            seen_filters.append(kwargs["filter"])
            assert "dense_vector" not in kwargs["output_fields"]
            return _FakeIterator(stored_rows)

        def delete(self, _col: str, *, ids: list[str], timeout: float = 30) -> None:
            del timeout
            deleted_ids.extend(ids)

    with patch.object(milvus_mod, "MilvusClient", return_value=_FakeMilvusClient()):
        store = milvus_mod.MilvusIndexStore(
            "http://127.0.0.1:19530",
            "col_v2",
            schema_version="v2",
        )
        store._ready = True
        count = store.delete_chunks_by_parent_ids([long_card_a])

    assert count == 3
    assert set(deleted_ids) == {cat_mech_a, cat_flame_a, cat_elec_a}
    assert parsed_b_child not in deleted_ids
    assert non_cat_child not in deleted_ids
    assert any(long_card_a[:80] in expr for expr in seen_filters)


# ---------------------------------------------------------------------------
# 3. Reconcile lightweight metadata scan (no dense_vector) & V2 warning
# ---------------------------------------------------------------------------


def test_reconcile_actual_ids_uses_lightweight_metadata_not_get_chunks() -> None:
    calls: dict[str, Any] = {}

    class _MetaStore:
        is_v2_schema = True

        def list_chunk_ids(self, **_kw: Any) -> list[str]:
            raise AssertionError("should use list_chunk_metadata for doc-scoped scan")

        def get_chunks(self, _ids: list[str]) -> list[Any]:
            raise AssertionError("must not fetch dense_vector via get_chunks")

        def list_chunk_metadata(
            self,
            *,
            chunk_kind: str | None = None,
            doc_ids: Any = None,
            doc_id_prefix: str | None = None,
        ) -> list[dict[str, str]]:
            calls["chunk_kind"] = chunk_kind
            calls["doc_ids"] = doc_ids
            calls["doc_id_prefix"] = doc_id_prefix
            return [
                {"chunk_id": "c1", "doc_id": "doc_1"},
                {"chunk_id": "c2", "doc_id": "doc_2"},
            ]

    found = reconcile_mod._actual_ids(
        _MetaStore(),  # type: ignore[arg-type]
        chunk_kind="parsed_chunk",
        doc_ids=("doc_1",),
        doc_id_prefix=None,
    )
    assert found == {"c1"}
    assert calls["chunk_kind"] == "parsed_chunk"
    assert calls["doc_ids"] == ("doc_1",)


def test_reconcile_repair_warns_when_v2_missing_embedding_model(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _FakeStore:
        is_v2_schema = True
        collection_name = "col_v2"
        collection_embedding_model = None

        def ensure_ready(self) -> None:
            return None

    captured_rec: dict[str, Any] = {}

    class _FakeClient:
        def __init__(self, *_a: Any, **kw: Any) -> None:
            captured_rec["client_kwargs"] = kw

        def close(self) -> None:
            return None

    default_settings = SimpleNamespace(
        embedding_model="text-embedding-v3",
        model_fields_set=frozenset(),
        llm_cache_dir=Path("data/llm_cache"),
        dashscope_api_key=_SECRET,
        dashscope_base_url=_BASE_URL,
        llm_cache_tenant_prefix="",
        gateway_circuit_breaker_threshold=5,
        gateway_circuit_breaker_reset_s=30.0,
    )
    args = argparse.Namespace(doc_id=None, strict_embedding_model=False, collection_name="col_v2")
    with (
        patch("polymer_kb.sync.reconcile.get_settings", return_value=default_settings),
        patch("polymer_kb.sync.reconcile.DashScopeClient", _FakeClient),
        patch(
            "polymer_kb.sync.reconcile.dashscope_embedder",
            side_effect=lambda _c, **kw: captured_rec.setdefault("model_id", kw["model_id"]) and (lambda t: [[0.0] * 1024 for _ in t]),
        ),
        patch("polymer_kb.sync.reconcile.repair_reconcile", return_value=None),
        caplog.at_level("WARNING"),
    ):
        reconcile_mod._repair_with_dashscope(
            None,  # type: ignore[arg-type]
            _FakeStore(),  # type: ignore[arg-type]
            args,
            embedding_model=None,
        )
    assert captured_rec["model_id"] == "qwen3.7-text-embedding"
    assert captured_rec["client_kwargs"]["share_circuit_breaker"] is True
    assert any("missing embedding_model metadata" in rec.message for rec in caplog.records)

    strict_args = argparse.Namespace(doc_id=None, strict_embedding_model=True, collection_name="col_v2")
    with (
        patch("polymer_kb.sync.reconcile.get_settings", return_value=default_settings),
        pytest.raises(ValueError, match="missing embedding_model metadata"),
    ):
        reconcile_mod._repair_with_dashscope(
            None,  # type: ignore[arg-type]
            _FakeStore(),  # type: ignore[arg-type]
            strict_args,
            embedding_model=None,
        )


# ---------------------------------------------------------------------------
# 4. scripts/enrich_figure_summaries.py fixes
# ---------------------------------------------------------------------------


def test_enrich_trim_figure_caption_dedup_and_panel_crosstalk() -> None:
    cap_dup = (
        "Figure 8 Figure 8. SEM images of fractured surfaces of PA66/GF30 composites. "
        "(d) Figure 14. TGA curves of unrelated samples."
    )
    summary = {"summary": "Figure 8 presents SEM images of fractured PA66/GF30 surfaces."}
    trimmed = _ENRICH.trim_figure_caption(cap_dup, summary, max_chars=320)
    assert trimmed.startswith("Figure 8. SEM images")
    assert "Figure 8 Figure 8" not in trimmed
    assert "Figure 14" not in trimmed
    assert not trimmed.endswith("(d)")

    cap_leading = "(III) Figure 9. DSC thermograms of PVDF blends under nitrogen atmosphere."
    trimmed_lead = _ENRICH.trim_figure_caption(cap_leading, {"summary": "Figure 9 DSC"}, max_chars=320)
    assert trimmed_lead.startswith("Figure 9. DSC thermograms")
    assert "(III)" not in trimmed_lead

    cap_e = "(e) Figure 10. FTIR spectra showing transmittance peaks near 1180 cm-1."
    trimmed_e = _ENRICH.trim_figure_caption(cap_e, {"summary": "Figure 10 FTIR"}, max_chars=320)
    assert trimmed_e.startswith("Figure 10. FTIR spectra")
    assert "(e)" not in trimmed_e


def test_enrich_upsert_v2_forwards_embedding_model_and_pg_db() -> None:
    captured: dict[str, Any] = {}

    class _FakeStore:
        def __init__(self, **kwargs: Any) -> None:
            captured["store_kwargs"] = kwargs

        def ensure_ready(self) -> None:
            captured["ensured"] = True

        def upsert_chunks(self, chunks: list[Any]) -> None:
            captured["upserted"] = len(chunks)

        def close(self) -> None:
            captured["closed"] = True

    with (
        patch("polymer_kb.sync.milvus_store.MilvusIndexStore", _FakeStore),
        patch.object(_ENRICH, "_embed_chunks", return_value=["chunk1"]),
        pytest.raises(ValueError, match="polymer_kb"),
    ):
        _ENRICH._upsert_v2_chunks(
            milvus_uri="http://127.0.0.1:19530",
            collection_name="col_v2",
            chunks=[],
            embedding_model="qwen3.7-text-embedding",
            pg_database="polymer_kb",
        )

    with (
        patch("polymer_kb.sync.milvus_store.MilvusIndexStore", _FakeStore),
        patch.object(_ENRICH, "_embed_chunks", return_value=["chunk1"]),
    ):
        res = _ENRICH._upsert_v2_chunks(
            milvus_uri="http://127.0.0.1:19530",
            collection_name="col_v2",
            chunks=[],
            embedding_model="qwen3.7-text-embedding",
            pg_database="polymer_kb_isolated",
        )
    assert res == {"collection": "col_v2", "upserted": 1}
    assert captured["store_kwargs"]["expected_embedding_model"] == "qwen3.7-text-embedding"
    assert captured["closed"] is True


def test_enrich_embed_chunks_closes_client_and_passes_tenant_breaker() -> None:
    captured: dict[str, Any] = {}

    class _FakeDS:
        def __init__(self, _cache_dir: Any, **kwargs: Any) -> None:
            captured["ds_kwargs"] = kwargs

        def close(self) -> None:
            captured["closed"] = True

    fake_settings = SimpleNamespace(
        llm_cache_dir=Path("data/llm_cache"),
        dashscope_api_key=_SECRET,
        dashscope_base_url=_BASE_URL,
        llm_cache_tenant_prefix="tenant_x",
        gateway_circuit_breaker_threshold=7,
        gateway_circuit_breaker_reset_s=45.0,
    )
    with (
        patch.object(_ENRICH, "get_settings", return_value=fake_settings),
        patch("polymer_kb.clients.dashscope.DashScopeClient", _FakeDS),
        patch("polymer_kb.sync.worker.dashscope_embedder", return_value=lambda _t: []),
    ):
        out = _ENRICH._embed_chunks([], embedding_model="qwen3.7-text-embedding")
    assert out == []
    assert captured["closed"] is True
    assert captured["ds_kwargs"]["tenant_prefix"] == "tenant_x"
    assert captured["ds_kwargs"]["circuit_breaker_threshold"] == 7
    assert captured["ds_kwargs"]["circuit_breaker_reset_s"] == 45.0
    assert captured["ds_kwargs"]["share_circuit_breaker"] is True


# ---------------------------------------------------------------------------
# 5. DashScope usage tracking, stream_options fallback, 429 breaker, shared registry
# ---------------------------------------------------------------------------


def test_dashscope_usage_capture_observer_nesting_and_concurrency(tmp_path: Path) -> None:
    observed: list[TokenUsageRecord] = []
    unreg_bad = register_usage_observer(lambda _r: (_ for _ in ()).throw(RuntimeError("boom")))
    unreg_ok = register_usage_observer(observed.append)
    try:
        def handler(req: httpx.Request) -> httpx.Response:
            path = req.url.path
            if path.endswith("/embeddings"):
                return httpx.Response(
                    200,
                    json={
                        "data": [{"index": 0, "embedding": [0.1, 0.2]}],
                        "usage": {"prompt_tokens": 4, "total_tokens": 4},
                    },
                )
            if "rerank" in path:
                return httpx.Response(
                    200,
                    json={
                        "output": {"results": [{"index": 0, "relevance_score": 0.9}]},
                        "usage": {"total_tokens": 9},
                    },
                )
            return _chat_response('{"ok": true}', prompt_tokens=10, completion_tokens=5)

        with _client(tmp_path, handler) as client:
            with capture_usage() as outer:
                r1 = client.extract_structured("h-u1", _MESSAGES, "qwen-plus", "p1", "s1")
                assert r1.from_cache is False
                # Cache hit must NOT double-count upstream usage.
                r1_hit = client.extract_structured("h-u1", _MESSAGES, "qwen-plus", "p1", "s1")
                assert r1_hit.from_cache is True
                with capture_usage() as inner:
                    client.embed_texts(["hi"], model_id="text-embedding-v3", dimensions=2)
                    client.rerank("q", ["d1"], model_id="gte-rerank-v2", top_n=1)

            assert inner.calls == 2
            assert inner.total_tokens == 13
            assert outer.calls == 3
            assert outer.prompt_tokens == 14
            assert outer.completion_tokens == 5
            assert outer.total_tokens == 28
            assert outer.as_dict()["calls"] == 3
            assert "qwen-plus" in outer.by_model
            assert "text-embedding-v3" in outer.by_model
            assert "gte-rerank-v2" in outer.by_model

        # Thread isolation via ContextVar
        def _worker(tag: str) -> UsageAccumulator:
            with (
                _client(tmp_path, lambda _r: _chat_response(prompt_tokens=2, completion_tokens=3)) as c,
                capture_usage() as acc,
            ):
                c.extract_structured(f"h-thr-{tag}", _MESSAGES, "qwen-plus", "p1", "s1")
                return acc

        with ThreadPoolExecutor(max_workers=2) as pool:
            a1, a2 = list(pool.map(_worker, ["a", "b"]))
        assert a1.total_tokens == 5 and a1.calls == 1
        assert a2.total_tokens == 5 and a2.calls == 1
    finally:
        unreg_bad()
        unreg_ok()

    count_after = len(observed)
    with _client(tmp_path, lambda _r: _chat_response()) as client:
        client.extract_structured("h-after-unreg", _MESSAGES, "qwen-plus", "p1", "s1")
    assert len(observed) == count_after


def test_dashscope_stream_chat_sends_stream_options_and_falls_back_on_400(
    tmp_path: Path,
) -> None:
    seen_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_bodies.append(body)
        if "stream_options" in body:
            return httpx.Response(400, json={"error": {"message": "unsupported stream_options"}})
        sse = (
            'data: {"choices":[{"delta":{"content":"hello "}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"world"},"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":6,"completion_tokens":4,"total_tokens":10}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse.encode("utf-8"),
        )

    with _client(tmp_path, handler) as client, capture_usage() as acc:
        res = client.stream_chat("h-stream-fb", _MESSAGES, "qwen-plus", "p1", "s1")
    assert res.content == "hello world"
    assert len(seen_bodies) == 2
    assert seen_bodies[0]["stream_options"] == {"include_usage": True}
    assert "stream_options" not in seen_bodies[1]
    assert acc.total_tokens == 10
    assert acc.calls == 1

    # Also verify cancellable path only falls back ONCE even if server keeps returning 400
    cancel_seen: list[dict[str, Any]] = []

    def always_reject(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        cancel_seen.append(body)
        return httpx.Response(400, json={"error": {"message": "bad stream_options"}})

    ev = threading.Event()
    with (
        _client(tmp_path, always_reject) as client,
        pytest.raises(DashScopeHTTPError) as exc,
    ):
        client.stream_chat("h-stream-loop", _MESSAGES, "qwen-plus", "p1", "s1", cancel_event=ev)
    assert exc.value.status_code == 400
    assert len(cancel_seen) == 2


def test_dashscope_429_exhaustion_trips_circuit_breaker(tmp_path: Path) -> None:
    cb = UpstreamCircuitBreaker(failure_threshold=2, reset_timeout_s=30.0, name="cb-429-test")
    calls = {"n": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429, text="rate limited")

    with _client(tmp_path, handler, max_retries=1, retry_backoff_s=0.0, circuit_breaker=cb) as client:
        for i in range(2):
            with pytest.raises(DashScopeHTTPError) as exc:
                client.extract_structured(f"h429-{i}", _MESSAGES, "qwen-plus", "p1", "s1")
            assert exc.value.status_code == 429
        assert cb.state == "open"
        assert calls["n"] == 4
        with pytest.raises(DashScopeCircuitOpenError):
            client.extract_structured("h429-blocked", _MESSAGES, "qwen-plus", "p1", "s1")
        assert calls["n"] == 4


def test_shared_circuit_breaker_registry_and_default_isolation(tmp_path: Path) -> None:
    reset_shared_circuit_breakers()
    try:
        with (
            _client(tmp_path, lambda _r: _chat_response()) as c1,
            _client(tmp_path, lambda _r: _chat_response()) as c2,
        ):
            assert c1.circuit_breaker is not c2.circuit_breaker

        with (
            _client(tmp_path, lambda _r: _chat_response(), share_circuit_breaker=True, circuit_breaker_name="pool-a") as s1,
            _client(tmp_path, lambda _r: _chat_response(), share_circuit_breaker=True, circuit_breaker_name="pool-a") as s2,
        ):
            assert s1.circuit_breaker is s2.circuit_breaker
            assert s1.circuit_breaker is get_shared_circuit_breaker("pool-a")
            snaps = get_circuit_breaker_snapshots()
            assert any(
                item["name"] == "pool-a"
                and item["state"] == "closed"
                and item["consecutive_failures"] == 0
                for item in snaps
            )
    finally:
        reset_shared_circuit_breakers()


# ---------------------------------------------------------------------------
# 6. Cache migration & CLI cache-migrate / max_queue_depth
# ---------------------------------------------------------------------------


def test_migrate_llm_cache_to_sharded_and_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cache_dir = tmp_path / "llm_cache"
    k_move = compute_extraction_cache_key("move", "qwen-plus", "p1", "s1")
    k_dup = compute_extraction_cache_key("dup", "qwen-plus", "p1", "s1")

    ext_dir = cache_dir / "extraction"
    ext_dir.mkdir(parents=True, exist_ok=True)
    flat_move = ext_dir / f"{k_move}.json"
    flat_move.write_text('{"id": "move"}', encoding="utf-8")

    flat_dup = ext_dir / f"{k_dup}.json"
    flat_dup.write_text('{"id": "flat-dup"}', encoding="utf-8")
    sharded_dup = ext_dir / k_dup[:2] / k_dup[2:4] / f"{k_dup}.json"
    sharded_dup.parent.mkdir(parents=True, exist_ok=True)
    sharded_dup.write_text('{"id": "sharded-dup"}', encoding="utf-8")

    temp_file = ext_dir / ".temp.tmp"
    temp_file.write_text("partial", encoding="utf-8")

    dry = migrate_llm_cache_to_sharded(cache_dir, dry_run=True)
    assert isinstance(dry, CacheMigrateReport)
    assert dry.dry_run is True
    assert dry.scanned_files == 2
    assert dry.migrated_files == 1
    assert dry.deduplicated_files == 1
    assert dry.skipped_files == 1
    assert flat_move.exists() and flat_dup.exists()

    rc = cli_mod.main(["cache-migrate", "--cache-dir", str(cache_dir), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["migrated_files"] == 1
    assert payload["deduplicated_files"] == 1
    assert payload["errors"] == []
    assert not flat_move.exists()
    assert not flat_dup.exists()
    assert (ext_dir / k_move[:2] / k_move[2:4] / f"{k_move}.json").read_text(encoding="utf-8") == '{"id": "move"}'
    assert sharded_dup.read_text(encoding="utf-8") == '{"id": "sharded-dup"}'
    assert temp_file.exists()


def test_cli_serve_forwards_max_queue_depth(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _FakeSettings:
        gateway_auth_mode = "none"
        gateway_allow_insecure_public_bind = False
        gateway_enable_mcp_http = False
        gateway_mcp_stateless_http = True
        gateway_enable_openai_compat = False
        cors_origins_list: tuple[str, ...] = ()
        gateway_max_concurrent_llm = 12
        gateway_max_queue_depth = 32
        gateway_llm_rate_limit_per_min = 0
        gateway_llm_rate_limit_burst = 0
        gateway_audit_log_enabled = True
        gateway_web_dist_dir = Path("web/dist")

    class _FakeTarget:
        profile = "v1"
        db_name = "polymer_kb"
        collection_name = "polymer_knowledge_chunks"
        database_url = "postgresql://u:p@127.0.0.1:5432/polymer_kb"

    monkeypatch.setattr("polymer_kb.cli.resolve_profile_target", lambda **_k: _FakeTarget())
    monkeypatch.setattr("polymer_kb.cli.get_settings", lambda: _FakeSettings())
    monkeypatch.setattr("polymer_kb.cli.build_cli_service", lambda *_a, **_k: (object(), lambda: None))
    monkeypatch.setattr("polymer_kb.cli.create_app", lambda _svc, **kw: captured.update(kw) or {"ok": True})
    monkeypatch.setattr("polymer_kb.cli.uvicorn.run", lambda *_a, **_k: None)

    args = cli_mod._build_parser().parse_args(["serve"])
    assert cli_mod._cmd_serve(args) == 0
    assert captured["max_queue_depth"] == 32


def test_reconcile_run_cli_passthrough_regression() -> None:
    args = argparse.Namespace(
        check=True,
        repair=False,
        collection_name="col_v2",
        database_url="postgresql://u:p@localhost/test_db",
        embedding_model="qwen3.7-text-embedding",
        strict_embedding_model=False,
        doc_id=["doc_1"],
    )
    fake_store = SimpleNamespace(close=lambda: None)
    with (
        patch("polymer_kb.sync.create_index_store", return_value=fake_store),
        patch("polymer_kb.sync.reconcile.connect", return_value=nullcontext(None)),
        patch("polymer_kb.sync.reconcile.check_reconcile", return_value=None) as chk,
    ):
        reconcile_mod._run_cli(args)
    chk.assert_called_once()
