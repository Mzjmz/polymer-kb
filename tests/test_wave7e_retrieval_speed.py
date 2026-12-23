"""Offline unit tests for Wave 7E.1 retrieval slimming and Mode C parallelism."""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from typing import Any

import pytest

from polymer_kb.api.schemas import (
    AnswerRequest,
    AnswerResponse,
    RouteDecisionPayload,
    RoutedQueryRequest,
    RoutedQueryResponse,
)
from polymer_kb.query.models import (
    CellCitation,
    ConditionBucketGroup,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)
from polymer_kb.query.retriever import (
    HybridRetriever,
    RetrievalConfig,
)
from polymer_kb.query.router import StructuredParseError
from polymer_kb.sync.filter_builder import RetrievalFilter
from polymer_kb.sync.milvus_store import SearchHit


def _hit(**overrides: Any) -> SearchHit:
    data: dict[str, Any] = {
        "chunk_id": "blk-lit-1",
        "score": 0.85,
        "chunk_kind": "parsed_chunk",
        "block_type": "text",
        "doc_id": "doc-lit-1",
        "block_id": "blk-lit-1",
        "doc_type": "PAPER",
        "polymer_family": "PA66",
        "canonical_grade": "",
        "page_no": 4,
        "bbox_json": "[]",
        "trust_level": "model_extracted",
        "is_searchable": True,
        "scope_tag": "public",
        "header_context": "Glass fiber reinforcement",
        "body_text": "Glass fiber carries applied load across the PA66 matrix interface.",
        "footnote_text": "",
        "searchable_text": "Glass fiber carries applied load across the PA66 matrix interface.",
        "exact_tokens": "",
        "channels": ("dense", "bm25"),
    }
    data.update(overrides)
    return SearchHit(**data)


def _gated_result(*, abstained: bool = False) -> GatedQueryResult:
    if abstained:
        return GatedQueryResult(
            abstained=True,
            abstention_reason="empty_intersection",
            allow_cross_doc_join=False,
            cross_document_synthesis_warning=False,
            multi_source_values=False,
            multi_condition_bucket_warning=False,
            rows=[],
            allowed_block_ids=[],
            buckets=[],
        )
    conditions = ConditionEcho(condition_state="dry")
    fact = GatedPropertyFact(
        prop_id="prop-1",
        doc_id="doc-tds-1",
        doc_revision="v1",
        block_id="blk-tds-1",
        grade_id="grade-1",
        canonical_grade="Zytel 70G33L",
        polymer_family="PA66",
        property_category="mechanical",
        property_name_std="tensile_strength",
        value_role="typical",
        raw_value_str="185",
        raw_unit="MPa",
        value_relation="eq",
        si_lower=185.0,
        si_lower_inclusive=True,
        si_upper=185.0,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit="MPa",
        trust_level="expert_verified",
        review_status="approved",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=conditions,
        citation=CellCitation(doc_id="doc-tds-1", block_id="blk-tds-1", evidence_page=1),
    )
    return GatedQueryResult(
        abstained=False,
        abstention_reason=None,
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[fact],
        allowed_block_ids=[fact.block_id],
        buckets=[
            ConditionBucketGroup(
                grade_id=fact.grade_id,
                canonical_grade=fact.canonical_grade,
                property_name_std=fact.property_name_std,
                value_role_bucket="typical",
                conditions=conditions,
                facts=[fact],
                multi_source_values=False,
            )
        ],
    )


def _pa66_structured_query() -> MultiPropertyFilterQuery:
    return MultiPropertyFilterQuery(
        polymer_family="PA66",
        predicates=[
            PropertyPredicate(
                property_name_std="tensile_strength",
                comparator="gte",
                value_si=150.0,
            )
        ],
    )


class _SpyIndex:
    def __init__(
        self,
        hits: Sequence[SearchHit],
        *,
        on_search: Any = None,
        conn: Any = None,
    ) -> None:
        self.hits = list(hits)
        self.calls: list[dict[str, Any]] = []
        self._on_search = on_search
        if conn is not None:
            self._conn = conn

    def hybrid_search(self, query_text: str, **kwargs: Any) -> list[SearchHit]:
        self.calls.append({"query_text": query_text, **kwargs})
        if self._on_search is not None:
            self._on_search(query_text, kwargs)
        filt = kwargs.get("retrieval_filter")
        chosen = list(self.hits)
        if isinstance(filt, RetrievalFilter) and filt.chunk_kinds is not None:
            allowed_kinds = set(filt.chunk_kinds)
            chosen = [hit for hit in chosen if hit.chunk_kind in allowed_kinds]
        top_k = int(kwargs.get("top_k") or len(chosen) or 1)
        return chosen[:top_k]


def test_schema_supplementary_context_defaults_and_override() -> None:
    routed = RoutedQueryRequest(query="PA66 tensile strength")
    assert routed.fetch_mode_a_supplementary_context is True

    answer_default = AnswerRequest(query="PA66 tensile strength")
    assert answer_default.fetch_mode_a_supplementary_context is False

    answer_explicit = AnswerRequest(
        query="PA66 tensile strength",
        fetch_mode_a_supplementary_context=True,
    )
    assert answer_explicit.fetch_mode_a_supplementary_context is True


def test_answer_response_verification_fields() -> None:
    route = RouteDecisionPayload(
        mode="A",
        triggered_mode_a=True,
        trigger_reasons=["property_filter"],
        has_mechanism_intent=False,
        routing_enabled=True,
    )
    qr = RoutedQueryResponse(query="q", route=route, abstained=False)
    default_resp = AnswerResponse(
        query="q",
        route=route,
        abstained=False,
        answer_text="ok",
        query_response=qr,
    )
    assert default_resp.verification_status is None
    assert default_resp.verification_patch_count == 0

    for status in ("verified_pass", "verified_patched", "skipped", "fallback"):
        resp = AnswerResponse(
            query="q",
            route=route,
            abstained=False,
            answer_text="ok",
            query_response=qr,
            verification_status=status,
            verification_patch_count=2 if status == "verified_patched" else 0,
        )
        assert resp.verification_status == status


def test_mode_a_with_answer_request_default_skips_cloud_calls_and_emits_structured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "polymer_kb.query.retriever.execute_pg_gate",
        lambda *_a, **_kw: _gated_result(),
    )
    embed_calls: list[list[str]] = []
    rerank_calls: list[str] = []

    def embed(texts: Sequence[str]) -> list[list[float]]:
        embed_calls.append(list(texts))
        return [[0.1, 0.2] for _ in texts]

    def rerank(query: str, docs: Sequence[str], _top_n: int | None) -> list[tuple[int, float]]:
        rerank_calls.append(query)
        return [(i, 0.9) for i in range(len(docs))]

    req = AnswerRequest(query="筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号")
    store = _SpyIndex([_hit()])
    retriever = HybridRetriever(
        store,
        embed,
        rerank_fn=rerank,
        config=RetrievalConfig(
            fetch_mode_a_supplementary_context=req.fetch_mode_a_supplementary_context,
        ),
    )
    structured_events: list[tuple[str, int]] = []
    response = retriever.query(
        req.query,
        structured_query=_pa66_structured_query(),
        on_structured=lambda dec, gated: structured_events.append((dec.mode, len(gated.rows))),
    )
    assert response.route.mode == "A"
    assert not response.abstained
    assert embed_calls == []
    assert store.calls == []
    assert rerank_calls == []
    assert response.supplementary_context == []
    assert structured_events == [("A", 1)]


def test_mode_c_parallel_batches_tier1_tier2_overlaps_and_fires_structured_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    barrier = threading.Barrier(2, timeout=2.0)
    lit_release = threading.Event()
    timeline: list[str] = []
    embed_calls: list[list[str]] = []
    embed_lock = threading.Lock()

    def fake_gate(*_a: Any, **_kw: Any) -> GatedQueryResult:
        barrier.wait()
        time.sleep(0.12)
        timeline.append("gate_done")
        return _gated_result()

    def on_search(_q: str, _kw: dict[str, Any]) -> None:
        barrier.wait()
        # Sleep longer than gate? No, wait on lit_release so timing is deterministic
        # even under slow CI, and check overlap via a separate sleep test below.
        lit_release.wait(timeout=1.5)
        timeline.append("lit_done")

    def embed(texts: Sequence[str]) -> list[list[float]]:
        with embed_lock:
            embed_calls.append(list(texts))
        return [[float(i + 1) * 0.1, 0.2] for i in range(len(texts))]

    monkeypatch.setattr("polymer_kb.query.retriever.execute_pg_gate", fake_gate)
    store = _SpyIndex([_hit(chunk_id="blk-lit-p", block_id="blk-lit-p")], on_search=on_search)
    retriever = HybridRetriever(
        store,
        embed,
        rerank_fn=lambda _q, docs, _k: [(i, 0.9 - i * 0.1) for i in range(len(docs))],
        config=RetrievalConfig(
            include_property_cards=True,
            fetch_mode_a_supplementary_context=False,
        ),
    )
    stages: list[str] = []
    structured_before_lit = False

    def on_structured(dec: Any, gated: GatedQueryResult) -> None:
        nonlocal structured_before_lit
        assert dec.mode == "C"
        assert len(gated.rows) == 1
        structured_before_lit = "lit_done" not in timeline
        timeline.append("on_structured")
        lit_release.set()

    response = retriever.query(
        "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？",
        structured_query=_pa66_structured_query(),
        on_stage=lambda s, _d: stages.append(s),
        on_structured=on_structured,
    )

    assert response.route.mode == "C"
    assert not response.abstained
    assert len(response.mechanism_context) == 1
    assert len(embed_calls) == 1
    assert len(embed_calls[0]) == 2
    assert embed_calls[0] == [
        "PA66 为什么玻纤增强能提高拉伸强度？",
        "为什么玻纤增强能提高拉伸强度？",
    ]
    assert structured_before_lit is True
    assert timeline.index("on_structured") < timeline.index("lit_done")
    assert stages.count("reranking") == 1
    assert stages == ["routing", "retrieving", "reranking"]


def test_mode_c_parallel_wall_clock_overlap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_gate(*_a: Any, **_kw: Any) -> GatedQueryResult:
        time.sleep(0.12)
        return _gated_result()

    def on_search(_q: str, _kw: dict[str, Any]) -> None:
        time.sleep(0.12)

    monkeypatch.setattr("polymer_kb.query.retriever.execute_pg_gate", fake_gate)
    store = _SpyIndex([_hit(chunk_id="blk-lit-w", block_id="blk-lit-w")], on_search=on_search)
    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=lambda _q, docs, _k: [(i, 0.9) for i in range(len(docs))],
        config=RetrievalConfig(fetch_mode_a_supplementary_context=False),
    )

    start = time.monotonic()
    response = retriever.query(
        "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？",
        structured_query=_pa66_structured_query(),
    )
    elapsed = time.monotonic() - start
    assert not response.abstained
    assert elapsed < 0.20


def test_mode_c_parallel_gate_abstain_suppresses_structured_and_reranking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_gate(*_a: Any, **_kw: Any) -> GatedQueryResult:
        return _gated_result(abstained=True)

    def on_search(_q: str, _kw: dict[str, Any]) -> None:
        # Ensure background error is swallowed cleanly when gate abstains.
        raise RuntimeError("background search failed after gate abstention")

    monkeypatch.setattr("polymer_kb.query.retriever.execute_pg_gate", fake_gate)
    store = _SpyIndex([_hit()], on_search=on_search)
    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=lambda _q, docs, _k: [(i, 0.9) for i in range(len(docs))],
        config=RetrievalConfig(fetch_mode_a_supplementary_context=False),
    )
    stages: list[str] = []
    structured_called = False

    def on_structured(_dec: Any, _gated: GatedQueryResult) -> None:
        nonlocal structured_called
        structured_called = True

    response = retriever.query(
        "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？",
        structured_query=_pa66_structured_query(),
        on_stage=lambda s, _d: stages.append(s),
        on_structured=on_structured,
    )
    assert response.abstained is True
    assert response.abstention_reason == "empty_intersection"
    assert response.mechanism_context == []
    assert structured_called is False
    assert "reranking" not in stages


def test_mode_c_with_injected_conn_runs_sequentially_with_batch_embed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    embed_calls: list[list[str]] = []
    lit_thread_ids: list[int] = []
    main_thread_id = threading.get_ident()

    def fake_gate(*_a: Any, **_kw: Any) -> GatedQueryResult:
        events.append("gate")
        return _gated_result()

    def on_search(_q: str, _kw: dict[str, Any]) -> None:
        lit_thread_ids.append(threading.get_ident())
        events.append("search")

    def embed(texts: Sequence[str]) -> list[list[float]]:
        embed_calls.append(list(texts))
        return [[0.1, 0.2] for _ in texts]

    monkeypatch.setattr("polymer_kb.query.retriever.execute_pg_gate", fake_gate)
    monkeypatch.setattr(
        "polymer_kb.query.retriever.load_approved_alias_registry",
        lambda _conn: {},
    )
    store = _SpyIndex([_hit()], on_search=on_search)
    retriever = HybridRetriever(
        store,
        embed,
        rerank_fn=lambda _q, docs, _k: [(i, 0.9) for i in range(len(docs))],
        conn=object(),
        config=RetrievalConfig(fetch_mode_a_supplementary_context=False),
    )
    response = retriever.query(
        "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？",
        structured_query=_pa66_structured_query(),
        on_structured=lambda _d, _g: events.append("on_structured"),
    )
    assert response.route.mode == "C"
    assert not response.abstained
    assert events == ["gate", "on_structured", "search"]
    assert lit_thread_ids == [main_thread_id]
    assert len(embed_calls) == 1
    assert len(embed_calls[0]) == 2


def test_embed_batch_fallback_on_unexpected_length() -> None:
    store = _SpyIndex([_hit()])
    calls: list[list[str]] = []

    def weird_embed(texts: Sequence[str]) -> list[list[float]]:
        calls.append(list(texts))
        # Return wrong length for batch calls (>1), valid length for single-item fallback.
        if len(texts) > 1:
            return [[0.9, 0.9]]
        return [[0.1, 0.2]]

    retriever = HybridRetriever(store, weird_embed, config=RetrievalConfig(use_rerank=False))
    mapping = retriever._embed_batch(["a", "b", "a", ""])
    assert mapping == {"a": [0.1, 0.2], "b": [0.1, 0.2]}
    assert calls == [["a", "b"], ["a"], ["b"]]


def test_on_structured_exception_does_not_fail_retrieval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "polymer_kb.query.retriever.execute_pg_gate",
        lambda *_a, **_kw: _gated_result(),
    )
    retriever = HybridRetriever(
        _SpyIndex([]),
        lambda texts: [[0.1, 0.2] for _ in texts],
        config=RetrievalConfig(fetch_mode_a_supplementary_context=False),
    )

    def boom(_dec: Any, _gated: GatedQueryResult) -> None:
        raise RuntimeError("callback boom")

    response = retriever.query(
        "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号",
        structured_query=_pa66_structured_query(),
        on_structured=boom,
    )
    assert not response.abstained
    assert len(response.gated_structured_facts.rows) == 1


@pytest.mark.parametrize(
    ("error_msg", "expected_reason"),
    [
        ("cannot parse predicates", "structured_parse_failed"),
        ("unsupported_polymer_family", "unsupported_polymer_family"),
    ],
)
def test_mode_c_parse_failure_never_calls_index_embed_or_rerank(
    monkeypatch: pytest.MonkeyPatch,
    error_msg: str,
    expected_reason: str,
) -> None:
    def fail_parse(*_a: Any, **_kw: Any) -> MultiPropertyFilterQuery:
        raise StructuredParseError(error_msg)

    monkeypatch.setattr("polymer_kb.query.retriever.parse_structured_query", fail_parse)
    embed_calls: list[list[str]] = []
    rerank_calls: list[str] = []

    def embed(texts: Sequence[str]) -> list[list[float]]:
        embed_calls.append(list(texts))
        return [[0.1, 0.2] for _ in texts]

    def rerank(query: str, docs: Sequence[str], _top_n: int | None) -> list[tuple[int, float]]:
        rerank_calls.append(query)
        return [(i, 0.9) for i in range(len(docs))]

    store = _SpyIndex([_hit()])
    retriever = HybridRetriever(
        store,
        embed,
        rerank_fn=rerank,
        config=RetrievalConfig(fetch_mode_a_supplementary_context=False),
    )
    stages: list[str] = []
    structured_called = False

    def on_structured(_dec: Any, _gated: GatedQueryResult) -> None:
        nonlocal structured_called
        structured_called = True

    response = retriever.query(
        "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？",
        on_stage=lambda s, _d: stages.append(s),
        on_structured=on_structured,
    )
    assert response.route.mode == "C"
    assert response.abstained is True
    assert response.abstention_reason == expected_reason
    assert embed_calls == []
    assert store.calls == []
    assert rerank_calls == []
    assert structured_called is False
    assert "reranking" not in stages


def test_mode_c_empty_intersection_detaches_without_blocking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release_lit = threading.Event()
    lit_started = threading.Event()

    def fake_gate(*_a: Any, **_kw: Any) -> GatedQueryResult:
        # Ensure the speculative literature task starts running so we prove
        # abstention returns immediately without waiting for its 500ms work.
        lit_started.wait(timeout=0.05)
        return _gated_result(abstained=True)

    def slow_search(_q: str, _kw: dict[str, Any]) -> None:
        lit_started.set()
        release_lit.wait(timeout=0.5)

    monkeypatch.setattr("polymer_kb.query.retriever.execute_pg_gate", fake_gate)
    store = _SpyIndex([_hit()], on_search=slow_search)
    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=lambda _q, docs, _k: [(i, 0.9) for i in range(len(docs))],
        config=RetrievalConfig(fetch_mode_a_supplementary_context=False),
    )
    stages: list[str] = []
    structured_called = False

    def on_structured(_dec: Any, _gated: GatedQueryResult) -> None:
        nonlocal structured_called
        structured_called = True

    start = time.monotonic()
    try:
        response = retriever.query(
            "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？",
            structured_query=_pa66_structured_query(),
            on_stage=lambda s, _d: stages.append(s),
            on_structured=on_structured,
        )
        elapsed = time.monotonic() - start
    finally:
        release_lit.set()

    assert response.route.mode == "C"
    assert response.abstained is True
    assert response.abstention_reason == "empty_intersection"
    assert response.mechanism_context == []
    assert structured_called is False
    assert "reranking" not in stages
    assert elapsed < 0.10


def test_mode_c_live_reranking_stage_emitted_after_gate_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate_done = threading.Event()
    rerank_emitted_event = threading.Event()
    rerank_returned = threading.Event()

    def fake_gate(*_a: Any, **_kw: Any) -> GatedQueryResult:
        return _gated_result()

    def on_search(_q: str, _kw: dict[str, Any]) -> None:
        gate_done.wait(timeout=1.5)

    def rerank(_q: str, docs: Sequence[str], _k: int | None) -> list[tuple[int, float]]:
        # Wait briefly so the stage callback fired right before rerank is observed live.
        rerank_emitted_event.wait(timeout=1.5)
        time.sleep(0.05)
        rerank_returned.set()
        return [(i, 0.9) for i in range(len(docs))]

    monkeypatch.setattr("polymer_kb.query.retriever.execute_pg_gate", fake_gate)
    store = _SpyIndex([_hit()], on_search=on_search)
    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=rerank,
        config=RetrievalConfig(fetch_mode_a_supplementary_context=False),
    )
    rerank_seen_before_return = False

    def on_stage(stage: str, _detail: dict[str, Any]) -> None:
        nonlocal rerank_seen_before_return
        if stage == "reranking":
            rerank_seen_before_return = not rerank_returned.is_set()
            rerank_emitted_event.set()

    response = retriever.query(
        "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？",
        structured_query=_pa66_structured_query(),
        on_stage=on_stage,
        on_structured=lambda _d, _g: gate_done.set(),
    )
    assert not response.abstained
    assert rerank_seen_before_return is True
