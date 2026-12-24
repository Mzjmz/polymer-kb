"""Main-path wiring and guard tests for Stage 10.5-A Worker 1 (W105-01).

Verifies:
1. Mode C ``gated_bridge`` forwarding on all 3 lazy wrappers in
   ``PolymerKBService`` built via ``build_runtime()``.
2. ``build_runtime()`` sets ``mode_c_preserve_literature_on_empty_gate=True``
   and ``stress100_v2`` profile wiring (keeping ``stress100`` compatible).
3. ``Settings`` ``.env`` alias compatibility (``DASHSCOPE_*`` vs canonical).
4. ``_answer_cache_key`` sensitivity to model/collection fields while keeping
   ``_ANSWER_CACHE_PROMPT_VERSIONS`` unchanged.
5. ``MilvusIndexStore`` ``embedding_model`` metadata persistence and fail-fast
   mismatch guard (leaving untagged legacy V1 intact).
6. ``MilvusIndexStore.delete_chunks_by_parent_ids`` and
   ``delete_chunks_by_doc_id`` helpers (V1 & V2).
7. ``PolymerKBService.resolve_material_entity`` ``pg_trgm`` fallback with
   SAVEPOINT protection, exact grade-code guard, and strict tenant isolation.
8. ``bilingual.py`` ``enable_thinking=False`` on ``deepseek-v4.1-flash`` and
   ``TimeoutError`` fallback to ``qwen-flash``.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import psycopg
import pytest

from polymer_kb.api.schemas import AnswerRequest
from polymer_kb.api.service import (
    _ANSWER_CACHE_PROMPT_VERSIONS,
    PolymerKBService,
    _answer_cache_key,
)
from polymer_kb.config import Settings
from polymer_kb.domain.bilingual import (
    dashscope_bilingual_query_rewriter,
    dashscope_query_planner,
)
from polymer_kb.query.models import (
    CellCitation,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
)
from polymer_kb.query.retriever import EvidenceItem, HybridRetriever, QueryResponse
from polymer_kb.query.router import RouteDecision
from polymer_kb.runtime import (
    PROFILES,
    STRESS_COLLECTION,
    STRESS_DB,
    STRESS_V2_ALIAS,
    STRESS_V2_DEFAULT_EMBEDDING_MODEL,
    STRESS_V2_DEFAULT_RERANK_MODEL,
    build_runtime,
    resolve_profile_target,
)
from polymer_kb.sync import create_index_store
from polymer_kb.sync.milvus_store import MilvusIndexStore

# ---------------------------------------------------------------------------
# 1. Mode C gated_bridge forwarding through build_runtime() + lazy wrappers
# ---------------------------------------------------------------------------


def test_mode_c_gated_bridge_forwarded_by_all_three_service_lazy_wrappers(
    tmp_path: Path,
) -> None:
    captured_synth: list[dict[str, Any]] = []
    captured_stream: list[dict[str, Any]] = []
    captured_verify: list[dict[str, Any]] = []

    class _FakeClient:
        def __init__(self, _cache_dir: Any, **_kwargs: Any) -> None:
            pass

        def extract_structured(self, *_args: Any, **_kwargs: Any) -> Any:
            return SimpleNamespace(content="{}", parsed_json={})

        def embed(self, texts: list[str], **_kwargs: Any) -> list[list[float]]:
            return [[0.0] * 1024 for _ in texts]

        def rerank(self, _query: str, docs: list[str], **_kwargs: Any) -> list[dict[str, Any]]:
            return [{"index": i, "relevance_score": 0.9} for i in range(len(docs))]

        def close(self) -> None:
            pass

    class _FakeStore:
        def __init__(
            self,
            uri: str,
            *,
            collection_name: str,
            expected_embedding_model: str | None = None,
        ) -> None:
            self.uri = uri
            self.collection_name = collection_name
            self.expected_embedding_model = expected_embedding_model
            self.collection_embedding_model = "qwen3.7-text-embedding"

        def close(self) -> None:
            pass

    settings = Settings(
        _env_file=None,
        project_root=tmp_path,
        dashscope_api_key="sk-test",
    )
    target = resolve_profile_target(profile="stress100_v2", settings=settings)

    with build_runtime(
        target,
        enable_verification=True,
        settings=settings,
        dashscope_client_cls=_FakeClient,
        index_store_cls=_FakeStore,
    ) as handle:
        svc: PolymerKBService = handle.service
        assert isinstance(svc, PolymerKBService)
        assert isinstance(svc._retriever, HybridRetriever)
        assert svc._retriever.config.mode_c_preserve_literature_on_empty_gate is True
        assert handle.index_store.expected_embedding_model == STRESS_V2_DEFAULT_EMBEDDING_MODEL

        # All 3 production lazy wrappers must expose gated_bridge in inspect.signature
        synth_lazy = svc._answer_synthesize_fn()
        stream_lazy = svc._answer_stream_synthesize_fn()
        verify_lazy = svc._resolve_answer_verifier()
        assert verify_lazy is not None

        for fn in (synth_lazy, stream_lazy, verify_lazy):
            params = inspect.signature(fn).parameters
            assert "gated_bridge" in params, f"{fn!r} missing gated_bridge kwarg"

        def _fake_synth(
            query: str,
            passages: Any,
            *,
            gated_bridge: str = "",
        ) -> str:
            captured_synth.append({"query": query, "passages": passages, "gated_bridge": gated_bridge})
            return "Zytel 70G33L 的玻纤增强机制由玻纤承载载荷并提升拉伸强度 [doc-lit|blk-lit-1|p.2]。"

        def _fake_stream(
            query: str,
            passages: Any,
            *,
            on_token: Any = None,
            cancel_event: Any = None,
            gated_bridge: str = "",
        ) -> str:
            captured_stream.append(
                {
                    "query": query,
                    "passages": passages,
                    "gated_bridge": gated_bridge,
                    "on_token": on_token,
                    "cancel_event": cancel_event,
                }
            )
            if callable(on_token):
                on_token("streamed")
            return "streamed"

        def _fake_verify(
            query: str,
            passages: Any,
            draft: str,
            *,
            gated_bridge: str = "",
        ) -> str:
            captured_verify.append(
                {
                    "query": query,
                    "passages": passages,
                    "draft": draft,
                    "gated_bridge": gated_bridge,
                }
            )
            return draft

        # Prepare a real Mode C QueryResponse with gated_structured_facts + mechanism_context
        fact = GatedPropertyFact(
            prop_id="prop-1",
            doc_id="doc-tds",
            doc_revision="rev1",
            block_id="blk-tds-1",
            grade_id="g-70g33l",
            canonical_grade="Zytel 70G33L",
            polymer_family="PA66",
            manufacturer="DuPont",
            property_category="mechanical",
            property_name_std="tensile_strength",
            property_name_raw="Tensile Strength",
            value_role="typical",
            raw_value_str="200",
            raw_unit="MPa",
            value_relation="eq",
            si_lower=200.0,
            si_lower_inclusive=True,
            si_upper=200.0,
            si_upper_inclusive=True,
            is_approximate=False,
            si_unit="MPa",
            trust_level="model_extracted",
            review_status="auto_accepted",
            scope_tag="public",
            match_certainty="strict_guaranteed",
            predicate_idx=0,
            conditions=ConditionEcho(),
            citation=CellCitation(
                doc_id="doc-tds",
                block_id="blk-tds-1",
                evidence_page=1,
            ),
        )
        gated = GatedQueryResult(
            abstained=False,
            abstention_reason=None,
            allow_cross_doc_join=False,
            cross_document_synthesis_warning=False,
            multi_source_values=False,
            multi_condition_bucket_warning=False,
            rows=[fact],
            allowed_block_ids=["blk-tds-1"],
            buckets=[],
        )
        mech_item = EvidenceItem(
            chunk_id="chk-lit-1",
            chunk_kind="parsed_chunk",
            block_type="text",
            evidence_role="literature_text",
            can_promote_numbers_as_verified_fact=False,
            doc_id="doc-lit",
            block_id="blk-lit-1",
            doc_type="PAPER",
            polymer_family="PA66",
            canonical_grade="Zytel 70G33L",
            page_no=2,
            bbox_json="[]",
            trust_level="model_extracted",
            scope_tag="public",
            header_context="Glass fiber reinforcement",
            body_text="Glass fiber reinforcement carries axial load and raises tensile strength.",
            footnote_text="",
            searchable_text="Glass fiber reinforcement carries axial load and raises tensile strength.",
            retrieval_score=0.9,
            rerank_score=0.91,
            channels=("dense",),
        )
        mode_c_response = QueryResponse(
            query="Zytel 70G33L 拉伸强度是多少以及其玻纤增强机理",
            route=RouteDecision(
                mode="C",
                triggered_mode_a=True,
                trigger_reasons=("structured_property",),
                has_mechanism_intent=True,
                routing_enabled=True,
            ),
            abstained=False,
            abstention_reason=None,
            gated_structured_facts=gated,
            supplementary_context=[],
            mechanism_context=[mech_item],
        )

        # Avoid opening real PG for filename lookup / cache token
        svc._enable_answer_cache = False
        with (
            patch.object(svc._retriever, "query", return_value=mode_c_response),
            patch.object(svc, "_lookup_doc_file_names", return_value={}),
            patch(
                "polymer_kb.api.service.dashscope_answer_synthesizer",
                return_value=_fake_synth,
            ),
            patch(
                "polymer_kb.api.service.dashscope_answer_stream_synthesizer",
                return_value=_fake_stream,
            ),
            patch(
                "polymer_kb.api.service.dashscope_answer_verifier",
                return_value=_fake_verify,
            ),
            patch.object(svc, "_get_answer_client", return_value=_FakeClient(tmp_path)),
            patch.object(svc, "_get_verifier_client", return_value=_FakeClient(tmp_path)),
        ):
            # 1) Full answer_query path proves both synthesizer and verifier receive gated_bridge
            svc.answer_query(
                AnswerRequest(query=mode_c_response.query, verify_answer=True)
            )
            assert len(captured_synth) == 1
            assert '<verified_gated_facts readonly="true">' in captured_synth[0]["gated_bridge"]
            assert "Zytel 70G33L" in captured_synth[0]["gated_bridge"]
            assert len(captured_verify) == 1
            assert '<verified_gated_facts readonly="true">' in captured_verify[0]["gated_bridge"]

            # 2) Direct stream lazy wrapper call forwards gated_bridge
            tokens: list[str] = []
            out = stream_lazy(
                mode_c_response.query,
                [],
                on_token=tokens.append,
                gated_bridge='<verified_gated_facts readonly="true">fact</verified_gated_facts>',
            )
            assert out == "streamed"
            assert tokens == ["streamed"]
            assert len(captured_stream) == 1
            assert (
                captured_stream[0]["gated_bridge"]
                == '<verified_gated_facts readonly="true">fact</verified_gated_facts>'
            )


# ---------------------------------------------------------------------------
# 2. Settings .env alias compatibility & runtime profile resolution
# ---------------------------------------------------------------------------


def test_settings_dashscope_env_aliases_and_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in (
        "EMBEDDING_MODEL",
        "DASHSCOPE_EMBEDDING_MODEL",
        "RERANK_MODEL",
        "DASHSCOPE_RERANK_MODEL",
        "ANSWER_MODEL",
        "DASHSCOPE_LLM_MODEL",
    ):
        monkeypatch.delenv(key, raising=False)

    # Defaults stay v1-compatible when neither env var is set
    base = Settings(_env_file=None)
    assert base.embedding_model == "text-embedding-v3"
    assert base.rerank_model == "qwen3.7-text-rerank"
    assert base.answer_model == "qwen-plus"

    # DASHSCOPE_* aliases are honored
    monkeypatch.setenv("DASHSCOPE_EMBEDDING_MODEL", "qwen3.7-text-embedding")
    monkeypatch.setenv("DASHSCOPE_RERANK_MODEL", "gte-rerank-v2")
    monkeypatch.setenv("DASHSCOPE_LLM_MODEL", "qwen-max")
    aliased = Settings(_env_file=None)
    assert aliased.embedding_model == "qwen3.7-text-embedding"
    assert aliased.rerank_model == "gte-rerank-v2"
    assert aliased.answer_model == "qwen-max"

    # Canonical names take precedence when both are set
    monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-v4")
    monkeypatch.setenv("RERANK_MODEL", "qwen3.7-text-rerank")
    monkeypatch.setenv("ANSWER_MODEL", "qwen-turbo")
    canonical = Settings(_env_file=None)
    assert canonical.embedding_model == "text-embedding-v4"
    assert canonical.rerank_model == "qwen3.7-text-rerank"
    assert canonical.answer_model == "qwen-turbo"

    # Keyword construction still works
    kw = Settings(
        _env_file=None,
        embedding_model="custom-emb",
        rerank_model="custom-rerank",
        answer_model="custom-llm",
    )
    assert kw.embedding_model == "custom-emb"
    assert kw.rerank_model == "custom-rerank"
    assert kw.answer_model == "custom-llm"


def test_runtime_profile_backward_compat_and_stress100_v2() -> None:
    assert PROFILES == ("v1", "stress100")
    dummy = SimpleNamespace(
        pg_host="127.0.0.1",
        pg_port=5432,
        pg_database="polymer_kb",
        pg_user="polymer",
        pg_password="pw",
    )
    s1 = resolve_profile_target(profile="stress100", settings=dummy)
    assert s1.db_name == STRESS_DB
    assert s1.collection_name == STRESS_COLLECTION

    s2 = resolve_profile_target(profile="stress100_v2", settings=dummy)
    assert s2.db_name == STRESS_DB
    assert s2.collection_name == STRESS_V2_ALIAS
    assert s2.embedding_model == STRESS_V2_DEFAULT_EMBEDDING_MODEL
    assert s2.rerank_model == STRESS_V2_DEFAULT_RERANK_MODEL


def test_build_runtime_v2_embedding_priority_with_legacy_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeClient:
        def __init__(self, _cache_dir: Any, **_kwargs: Any) -> None:
            pass

        def close(self) -> None:
            pass

    class _FakeStore:
        def __init__(
            self,
            _uri: str,
            *,
            collection_name: str,
            expected_embedding_model: str | None = None,
        ) -> None:
            self.collection_name = collection_name
            self.expected_embedding_model = expected_embedding_model
            self.collection_embedding_model = "qwen3.7-text-embedding"

        def close(self) -> None:
            pass

    # Simulate legacy `.env` having DASHSCOPE_EMBEDDING_MODEL=text-embedding-v3
    # and DASHSCOPE_RERANK_MODEL=gte-rerank-v2
    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
    monkeypatch.delenv("RERANK_MODEL", raising=False)
    monkeypatch.setenv("DASHSCOPE_EMBEDDING_MODEL", "text-embedding-v3")
    monkeypatch.setenv("DASHSCOPE_RERANK_MODEL", "gte-rerank-v2")
    legacy_env_settings = Settings(_env_file=None, project_root=tmp_path, dashscope_api_key="k")
    assert legacy_env_settings.embedding_model == "text-embedding-v3"
    assert legacy_env_settings.rerank_model == "gte-rerank-v2"
    target_v2 = resolve_profile_target(profile="stress100_v2", settings=legacy_env_settings)

    # 1) Default V2 profile wins over legacy DASHSCOPE_EMBEDDING_MODEL & DASHSCOPE_RERANK_MODEL
    with build_runtime(
        target_v2,
        settings=legacy_env_settings,
        dashscope_client_cls=_FakeClient,
        index_store_cls=_FakeStore,
    ) as h1:
        assert h1.index_store.expected_embedding_model == STRESS_V2_DEFAULT_EMBEDDING_MODEL
        assert h1.service._retriever.rerank_fn._rerank_model_id == STRESS_V2_DEFAULT_RERANK_MODEL

    # 2) Explicit kwargs STILL override both defaults
    with build_runtime(
        target_v2,
        settings=legacy_env_settings,
        embedding_model="text-embedding-v3",
        rerank_model="gte-rerank-v2",
        dashscope_client_cls=_FakeClient,
        index_store_cls=_FakeStore,
    ) as h2:
        assert h2.index_store.expected_embedding_model == "text-embedding-v3"
        assert h2.service._retriever.rerank_fn._rerank_model_id == "gte-rerank-v2"

    # 3) Explicit canonical EMBEDDING_MODEL & RERANK_MODEL env vars override V2 defaults
    monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-v3")
    monkeypatch.setenv("RERANK_MODEL", "gte-rerank-v2")
    with build_runtime(
        target_v2,
        settings=legacy_env_settings,
        dashscope_client_cls=_FakeClient,
        index_store_cls=_FakeStore,
    ) as h3:
        assert h3.index_store.expected_embedding_model == "text-embedding-v3"
        assert h3.service._retriever.rerank_fn._rerank_model_id == "gte-rerank-v2"


# ---------------------------------------------------------------------------
# 3. _answer_cache_key completeness
# ---------------------------------------------------------------------------


def test_answer_cache_key_varies_on_models_and_collection_name() -> None:
    assert _ANSWER_CACHE_PROMPT_VERSIONS == "answer-v7|answer-verify-v7|bilingual-v2"
    req = AnswerRequest(query="PA66 tensile strength")
    base_kwargs: dict[str, Any] = {
        "effective_query": req.query,
        "corpus_gen_id": "public=1:0",
        "effective_verify": True,
        "rerank_model": "qwen3.7-text-rerank",
        "rewrite_model": "deepseek-v4.1-flash",
        "answer_model": "qwen-plus",
        "verifier_model": "qwen-plus",
        "embedding_model": "qwen3.7-text-embedding",
        "collection_name": "polymer_stress100_active",
    }
    base = _answer_cache_key(req, **base_kwargs)

    for field, alt in (
        ("answer_model", "qwen-max"),
        ("verifier_model", "deepseek-v4.1-flash"),
        ("embedding_model", "text-embedding-v3"),
        ("collection_name", "polymer_knowledge_chunks"),
    ):
        alt_kwargs = dict(base_kwargs)
        alt_kwargs[field] = alt
        assert _answer_cache_key(req, **alt_kwargs) != base, f"cache key ignored {field}"


# ---------------------------------------------------------------------------
# 4. MilvusIndexStore embedding_model fail-fast & cascade delete helpers
# ---------------------------------------------------------------------------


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
        pass


class _FakeMilvusClient:
    def __init__(
        self,
        *,
        exists: bool = True,
        desc: dict[str, Any] | None = None,
        rows: list[dict[str, Any]] | None = None,
    ) -> None:
        self.exists = exists
        self.desc = desc or {}
        self.rows = rows or []
        self.created_kwargs: dict[str, Any] | None = None
        self.loaded = False
        self.deleted_ids: list[str] = []
        self.filters_seen: list[str] = []

    def has_collection(self, _name: str) -> bool:
        return self.exists

    def describe_collection(self, _name: str) -> dict[str, Any]:
        return dict(self.desc)

    def create_collection(self, **kwargs: Any) -> None:
        self.created_kwargs = kwargs
        self.exists = True

    def load_collection(self, _name: str, **_kwargs: Any) -> None:
        self.loaded = True

    def query_iterator(self, *, filter: str, **_kwargs: Any) -> _FakeIterator:
        self.filters_seen.append(filter)
        return _FakeIterator(self.rows)

    def delete(self, _name: str, *, ids: list[str], **_kwargs: Any) -> None:
        self.deleted_ids.extend(ids)


def _make_store_with_fake(
    client: _FakeMilvusClient,
    *,
    collection_name: str = "test_col_v2",
    schema_version: str = "v2",
    expected_embedding_model: str | None = None,
) -> MilvusIndexStore:
    store = MilvusIndexStore.__new__(MilvusIndexStore)
    store.collection_name = collection_name
    store.dense_dim = 1024
    store.schema_version = schema_version  # type: ignore[assignment]
    store._is_v2_schema = schema_version == "v2"
    store.expected_embedding_model = expected_embedding_model
    store.collection_embedding_model = None
    store._timeout = 10
    store._search_consistency_level = "Bounded"
    store._ready = False
    import threading

    store._ready_lock = threading.RLock()
    store._scope_tag_max_length = 64
    store._client = client  # type: ignore[assignment]
    return store


def test_milvus_embedding_model_fail_fast_and_metadata_persistence() -> None:
    v2_fields = [
        {"name": "scope_tag", "params": {"max_length": 64}},
        {"name": "sparse_bm25_zh"},
        {"name": "sparse_bm25_en"},
        {"name": "is_noise"},
    ]

    # 1) Mismatch raises ValueError fail-fast
    mismatch_client = _FakeMilvusClient(
        exists=True,
        desc={
            "fields": v2_fields,
            "properties": {"embedding_model": "qwen3.7-text-embedding"},
        },
    )
    mismatch_store = _make_store_with_fake(
        mismatch_client,
        expected_embedding_model="text-embedding-v3",
    )
    with pytest.raises(ValueError, match="vector-space mismatch"):
        mismatch_store.ensure_ready()

    # 2) Match (case-insensitive) via description regex succeeds
    match_client = _FakeMilvusClient(
        exists=True,
        desc={
            "fields": v2_fields,
            "description": "polymer_kb v2 dual-bm25; embedding_model=qwen3.7-text-embedding",
        },
    )
    match_store = _make_store_with_fake(
        match_client,
        expected_embedding_model="Qwen3.7-Text-Embedding",
    )
    match_store.ensure_ready()
    assert match_store.collection_embedding_model == "qwen3.7-text-embedding"
    assert match_client.loaded is True

    # 3) Legacy untagged V1 collection is allowed without error
    legacy_client = _FakeMilvusClient(
        exists=True,
        desc={"fields": [{"name": "scope_tag", "params": {"max_length": 64}}]},
    )
    legacy_store = _make_store_with_fake(
        legacy_client,
        collection_name="polymer_knowledge_chunks",
        schema_version="v1",
        expected_embedding_model="text-embedding-v3",
    )
    legacy_store.ensure_ready()
    assert legacy_store.collection_embedding_model is None
    assert legacy_client.loaded is True

    # 4) Creating new V2 collection persists embedding_model in properties & description
    create_client = _FakeMilvusClient(exists=False)
    create_store = _make_store_with_fake(
        create_client,
        expected_embedding_model="qwen3.7-text-embedding",
    )
    with (
        patch("polymer_kb.sync.milvus_store._collection_schema_v2", return_value="SCHEMA") as schema_mock,
        patch("polymer_kb.sync.milvus_store._index_params_v2", return_value="INDEX"),
    ):
        create_store.ensure_ready()
    assert create_client.created_kwargs is not None
    assert create_client.created_kwargs["properties"] == {
        "embedding_model": "qwen3.7-text-embedding"
    }
    assert "embedding_model=qwen3.7-text-embedding" in schema_mock.call_args.kwargs["description"]

    # 5) create_index_store forwards expected_embedding_model
    with patch("polymer_kb.sync.MilvusIndexStore") as cls_mock:
        create_index_store(
            Settings(_env_file=None, retrieval_backend="milvus"),
            collection_name="test_v2",
            expected_embedding_model="qwen3.7-text-embedding",
        )
    assert cls_mock.call_args.kwargs["expected_embedding_model"] == "qwen3.7-text-embedding"


def test_milvus_delete_helpers_v2_and_v1() -> None:
    v2_desc = {
        "fields": [
            {"name": "scope_tag", "params": {"max_length": 64}},
            {"name": "sparse_bm25_zh"},
            {"name": "sparse_bm25_en"},
            {"name": "is_noise"},
        ]
    }
    client_v2 = _FakeMilvusClient(
        exists=True,
        desc=v2_desc,
        rows=[
            {"chunk_id": "card_grade_1#cat_mech", "parent_block_id": ""},
            {"chunk_id": "card_grade_1#cat_therm", "parent_block_id": ""},
            {"chunk_id": "cardXgrade_1#cat_mech", "parent_block_id": ""},
            {"chunk_id": "card_grade_1#cat_mech", "parent_block_id": ""},
        ],
    )
    store_v2 = _make_store_with_fake(client_v2, schema_version="v2")
    deleted_parents = store_v2.delete_chunks_by_parent_ids(["card_grade_1"])
    assert deleted_parents == 2
    assert 'parent_block_id in ["card_grade_1"]' in client_v2.filters_seen[0]
    assert 'chunk_id in ["card_grade_1"]' in client_v2.filters_seen[0]
    assert 'chunk_id like "card_grade_1#%"' in client_v2.filters_seen[0]
    assert client_v2.deleted_ids == ["card_grade_1#cat_mech", "card_grade_1#cat_therm"]

    client_doc = _FakeMilvusClient(
        exists=True,
        desc=v2_desc,
        rows=[{"chunk_id": "c1"}, {"chunk_id": "c2"}],
    )
    store_doc = _make_store_with_fake(client_doc, schema_version="v2")
    deleted_doc = store_doc.delete_chunks_by_doc_id("doc-42")
    assert deleted_doc == 2
    assert 'doc_id == "doc-42"' == client_doc.filters_seen[0]
    assert client_doc.deleted_ids == ["c1", "c2"]

    # V1 falls back to chunk_id in [...]
    client_v1 = _FakeMilvusClient(
        exists=True,
        desc={"fields": [{"name": "scope_tag", "params": {"max_length": 64}}]},
        rows=[{"chunk_id": "c-v1"}],
    )
    store_v1 = _make_store_with_fake(client_v1, schema_version="v1")
    assert store_v1.delete_chunks_by_parent_ids(["c-v1"]) == 1
    assert client_v1.filters_seen[0] == 'chunk_id in ["c-v1"]'


# ---------------------------------------------------------------------------
# 5. resolve_material_entity trgm fallback + SAVEPOINT + tenant isolation
# ---------------------------------------------------------------------------


class _FakeTrgmCursor:
    def __init__(self, grades: list[dict[str, Any]]) -> None:
        self._grades = grades
        self._rows: list[dict[str, Any]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        pass

    def execute(self, sql: str, _params: Any = None) -> None:
        if "to_regclass('experiment_runs')" in sql:
            self._rows = [{"tbl": None}]
        elif "FROM material_grades mg" in sql:
            self._rows = list(self._grades)
        else:
            self._rows = []

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _FakeTrgmConn:
    def __init__(self, grades: list[dict[str, Any]], *, fail_trgm: bool = False) -> None:
        self._grades = grades
        self._fail_trgm = fail_trgm
        self.sql_log: list[str] = []

    def cursor(self, **_kwargs: Any) -> _FakeTrgmCursor:
        return _FakeTrgmCursor(self._grades)

    def execute(self, sql: str, params: Any = None) -> Any:
        self.sql_log.append(sql)
        if sql.startswith(("SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")):
            return None
        if self._fail_trgm and "pg_extension" in sql:
            raise psycopg.errors.UndefinedFunction("function similarity(text, text) does not exist")
        if "to_regclass" in sql:
            return SimpleNamespace(fetchone=lambda: (False,))
        if "pg_extension" in sql:
            return SimpleNamespace(fetchone=lambda: (False,))
        # Python fallback query inside fuzzy_search_grades_trgm
        scope = (params or {}).get("scope_tag")
        rows = [
            (
                g["grade_id"],
                g["canonical_grade"],
                g["polymer_family"],
                g["manufacturer"],
                None,
            )
            for g in self._grades
            if g.get("scope_tag", "public") == scope
        ]
        return SimpleNamespace(fetchall=lambda: rows)


def test_resolve_material_entity_trgm_fallback_scope_and_code_guard() -> None:
    grades = [
        {
            "grade_id": "g-pub",
            "canonical_grade": "Zytel 70G33L",
            "polymer_family": "PA66",
            "manufacturer": "DuPont",
            "base_grade_code": "70G33L",
            "color_variant_code": None,
            "scope_tag": "public",
        },
        {
            "grade_id": "g-priv",
            "canonical_grade": "Secret 90G50H",
            "polymer_family": "PA66",
            "manufacturer": "Lab",
            "base_grade_code": "90G50H",
            "color_variant_code": None,
            "scope_tag": "project:secret",
        },
        {
            "grade_id": "g-mk-2805",
            "canonical_grade": "Makrolon 2805",
            "polymer_family": "PC",
            "manufacturer": "Covestro",
            "base_grade_code": "2805",
            "color_variant_code": None,
            "scope_tag": "public",
        },
        {
            "grade_id": "g-mk-2405",
            "canonical_grade": "Makrolon 2405",
            "polymer_family": "PC",
            "manufacturer": "Covestro",
            "base_grade_code": "2405",
            "color_variant_code": None,
            "scope_tag": "public",
        },
        {
            "grade_id": "g-zy-102",
            "canonical_grade": "Zytel 102",
            "polymer_family": "PA66",
            "manufacturer": "DuPont",
            "base_grade_code": "102",
            "color_variant_code": None,
            "scope_tag": "public",
        },
    ]
    conn = _FakeTrgmConn(grades)
    svc = PolymerKBService(conn=conn)

    # Exact canonical match MUST NOT invoke trgm fallback or append sibling grades
    exact = svc.resolve_material_entity("Makrolon 2805", caller_scope_filter="public")
    assert [m.grade_id for m in exact.matches] == ["g-mk-2805"]
    assert not any("SAVEPOINT" in s for s in conn.sql_log)

    # Pure-numeric grade code typo: Makroln 2805 resolves 2805 ONLY, never 2405
    mk_typo = svc.resolve_material_entity("Makroln 2805", caller_scope_filter="public")
    assert [m.grade_id for m in mk_typo.matches] == ["g-mk-2805"]

    # Pure-numeric distinct grade code: Zytel 101 MUST NOT fuzzy-match Zytel 102
    zy_miss = svc.resolve_material_entity("Zytel 101", caller_scope_filter="public")
    assert zy_miss.matches == []

    # Typo with split space resolves via trgm fallback
    typo = svc.resolve_material_entity("Zytel 70G33 L", caller_scope_filter="public")
    assert [m.grade_id for m in typo.matches] == ["g-pub"]
    assert any("SAVEPOINT" in s for s in conn.sql_log)
    assert any("RELEASE SAVEPOINT" in s for s in conn.sql_log)

    # Distinct grade code 70G33 MUST NOT fuzzy-match 70G33L
    distinct = svc.resolve_material_entity("Zytel 70G33", caller_scope_filter="public")
    assert distinct.matches == []

    # Tenant isolation: public caller can NEVER resolve project:secret grade via trgm
    leaked = svc.resolve_material_entity("Secret 90G50 H", caller_scope_filter="public")
    assert leaked.matches == []

    # Authorized project caller CAN resolve its own grade
    allowed = svc.resolve_material_entity("Secret 90G50 H", caller_scope_filter="project:secret")
    assert [m.grade_id for m in allowed.matches] == ["g-priv"]

    # UndefinedFunction rolls back SAVEPOINT cleanly and degrades to empty matches
    broken_conn = _FakeTrgmConn(grades, fail_trgm=True)
    broken_svc = PolymerKBService(conn=broken_conn)
    degraded = broken_svc.resolve_material_entity("Zytel 70G33 L", caller_scope_filter="public")
    assert degraded.matches == []
    assert any("ROLLBACK TO SAVEPOINT" in s for s in broken_conn.sql_log)


# ---------------------------------------------------------------------------
# 6. bilingual.py enable_thinking=False & TimeoutError fallback to qwen-flash
# ---------------------------------------------------------------------------


def test_bilingual_rewriter_and_planner_disable_thinking_and_timeout_fallback() -> None:
    rewrite_calls: list[dict[str, Any]] = []

    class _RewriteClient:
        def extract_structured(
            self,
            _content_hash: str,
            _messages: Any,
            model_id: str,
            _prompt_version: str,
            _schema_version: str,
            *,
            enable_thinking: bool | None = None,
            **_kwargs: Any,
        ) -> Any:
            rewrite_calls.append({"model_id": model_id, "enable_thinking": enable_thinking})
            return SimpleNamespace(
                content=json.dumps({"en_query": "PA66 flame retardant mechanism"}),
                parsed_json={"en_query": "PA66 flame retardant mechanism"},
            )

    rewriter = dashscope_bilingual_query_rewriter(
        _RewriteClient(),  # type: ignore[arg-type]
        model_id="deepseek-v4.1-flash",
    )
    en_out = rewriter("PA66 的阻燃机理是什么")
    assert en_out == "PA66 flame retardant mechanism"
    assert rewrite_calls == [{"model_id": "deepseek-v4.1-flash", "enable_thinking": False}]

    planner_calls: list[dict[str, Any]] = []

    class _TimeoutPrimaryClient:
        def extract_structured(
            self,
            _content_hash: str,
            _messages: Any,
            model_id: str,
            _prompt_version: str,
            _schema_version: str,
            *,
            enable_thinking: bool | None = None,
            timeout: float | None = None,
            **_kwargs: Any,
        ) -> Any:
            planner_calls.append(
                {
                    "model_id": model_id,
                    "enable_thinking": enable_thinking,
                    "timeout": timeout,
                }
            )
            if model_id == "deepseek-v4.1-flash":
                raise TimeoutError("upstream read timeout")
            payload = {
                "query_lang": "zh",
                "intent": "mechanism",
                "zh_query": "PA66 阻燃机理",
                "en_query": "PA66 flame retardant mechanism",
            }
            return SimpleNamespace(content=json.dumps(payload), parsed_json=payload)

    planner = dashscope_query_planner(
        _TimeoutPrimaryClient(),  # type: ignore[arg-type]
        model_id="deepseek-v4.1-flash",
        fallback_model_id="qwen-flash",
        timeout_s=3.0,
    )
    plan = planner("PA66 阻燃机理")
    assert plan.used_fallback is False
    assert plan.model_id == "qwen-flash"
    assert [c["model_id"] for c in planner_calls] == ["deepseek-v4.1-flash", "qwen-flash"]
    assert planner_calls[0]["enable_thinking"] is False
    assert planner_calls[0]["timeout"] is not None and planner_calls[0]["timeout"] <= 3.0
