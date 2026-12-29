"""Polymer-KB v1.0 Stage A Slice A2 tests: retriever pool lanes, 7 hard timeouts,
DashScope non-blocking dual-lane semaphores, contextvars propagation, connect timeout,
and cancellation-safe circuit-breaker settlement.
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from polymer_kb.clients import dashscope as dashscope_mod
from polymer_kb.clients.dashscope import (
    DEFAULT_CONNECT_TIMEOUT_S,
    STREAM_CONCURRENCY_LIMIT,
    UNARY_CONCURRENCY_LIMIT,
    CacheMissInOfflineModeError,
    CancelableSettlement,
    DashScopeClient,
    DashScopeError,
    DashScopeOverloadError,
    NonZeroTemperatureError,
    UpstreamCircuitBreaker,
    _bounded_cancel_timeout,
    get_active_cache_scope,
    scoped_llm_cache,
)
from polymer_kb.domain.bilingual import QueryPlan
from polymer_kb.query import retriever as retriever_mod
from polymer_kb.query.models import GatedQueryResult, MultiPropertyFilterQuery
from polymer_kb.query.retriever import (
    HybridRetriever,
    LiteratureSearchResult,
    RetrievalConfig,
)
from polymer_kb.sync.milvus_store import SearchHit


def _make_hit(
    chunk_id: str,
    doc_id: str,
    text: str,
    *,
    score: float = 0.85,
) -> SearchHit:
    return SearchHit(
        chunk_id=chunk_id,
        score=score,
        chunk_kind="parsed_chunk",
        block_type="text",
        doc_id=doc_id,
        block_id=f"blk_{chunk_id}",
        doc_type="journal",
        polymer_family="PA",
        canonical_grade="",
        page_no=1,
        bbox_json="{}",
        trust_level="model_extracted",
        is_searchable=True,
        scope_tag="public",
        header_context="",
        body_text=text,
        footnote_text="",
        searchable_text=text,
        exact_tokens="",
        channels=("bm25",),
    )


class _DummyIndexStore:
    """Minimal in-memory store with ``_conn = None`` to exercise threaded paths."""

    _conn = None

    def hybrid_search(self, *_args: Any, **_kwargs: Any) -> list[SearchHit]:
        return []


def _base_cfg(**overrides: Any) -> RetrievalConfig:
    defaults: dict[str, Any] = {
        "use_dense": False,
        "use_bm25": True,
        "use_exact": False,
        "use_rerank": False,
        "include_property_cards": False,
        "enable_mode_a_routing": True,
        "enable_bilingual_retrieval": True,
        "filter_literature_noise": False,
        "fetch_mode_a_supplementary_context": False,
        "min_relevance_score": 0.1,
    }
    defaults.update(overrides)
    return RetrievalConfig(**defaults)


def _dummy_gated(abstained: bool = False, reason: str | None = None) -> GatedQueryResult:
    return GatedQueryResult(
        abstained=abstained,
        abstention_reason=reason,
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[],
        allowed_block_ids=[],
        buckets=[],
    )


# ---------------------------------------------------------------------------
# 1. Retriever pool topology & lane isolation
# ---------------------------------------------------------------------------


def test_retriever_pools_are_split_widened_and_aliased() -> None:
    assert isinstance(retriever_mod._MODE_C_SPECULATIVE_POOL, ThreadPoolExecutor)
    assert isinstance(retriever_mod._BILINGUAL_RECALL_POOL, ThreadPoolExecutor)
    assert isinstance(retriever_mod._BILINGUAL_RERANK_POOL, ThreadPoolExecutor)

    assert retriever_mod._MODE_C_SPECULATIVE_POOL._max_workers == 8
    assert retriever_mod._BILINGUAL_RECALL_POOL._max_workers == 8
    assert retriever_mod._BILINGUAL_RERANK_POOL._max_workers == 8
    assert retriever_mod._BILINGUAL_RECALL_POOL is not retriever_mod._BILINGUAL_RERANK_POOL
    assert retriever_mod._BILINGUAL_POOL is retriever_mod._BILINGUAL_RECALL_POOL


def test_retriever_recall_pool_saturation_does_not_block_rerank_pool() -> None:
    gate = threading.Event()
    started = threading.Event()
    count_lock = threading.Lock()
    started_count = 0

    def _hold() -> None:
        nonlocal started_count
        with count_lock:
            started_count += 1
            if started_count >= 8:
                started.set()
        gate.wait(timeout=2.0)

    futs = [retriever_mod._BILINGUAL_RECALL_POOL.submit(_hold) for _ in range(8)]
    try:
        assert started.wait(timeout=2.0)
        rerank_fut = retriever_mod._BILINGUAL_RERANK_POOL.submit(lambda: "ok")
        assert rerank_fut.result(timeout=0.5) == "ok"
    finally:
        gate.set()
        for fut in futs:
            fut.result(timeout=2.0)


# ---------------------------------------------------------------------------
# 2. Retriever Mode C speculative timeouts (L2669 & L2701)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("empty_gate_preserve", [False, True])
def test_mode_c_speculative_timeout_sets_cancel_event_and_degrades(
    monkeypatch: pytest.MonkeyPatch,
    empty_gate_preserve: bool,
) -> None:
    monkeypatch.setattr(retriever_mod, "MODE_C_SPECULATIVE_TIMEOUT_S", 0.05)

    seen_cancel: list[threading.Event] = []
    stage_events: list[str] = []

    retriever = HybridRetriever(
        index_store=_DummyIndexStore(),  # type: ignore[arg-type]
        embed_fn=lambda texts: [[0.1] for _ in texts],
        config=_base_cfg(mode_c_preserve_literature_on_empty_gate=empty_gate_preserve),
    )

    def _fake_parse(*_args: Any, **_kwargs: Any) -> tuple[MultiPropertyFilterQuery, None]:
        return MultiPropertyFilterQuery(grade="PA66"), None

    def _fake_gate(*_args: Any, **_kwargs: Any) -> Any:
        if empty_gate_preserve:
            return retriever_mod.QueryResponse(
                query="q",
                route=retriever_mod.RouteDecision(
                    mode="C",
                    triggered_mode_a=True,
                    trigger_reasons=("filter",),
                    has_mechanism_intent=True,
                    routing_enabled=True,
                ),
                abstained=True,
                abstention_reason="empty_intersection",
                gated_structured_facts=_dummy_gated(abstained=True, reason="empty_intersection"),
                supplementary_context=[],
                mechanism_context=[],
            )
        return retriever_mod.QueryResponse(
            query="q",
            route=retriever_mod.RouteDecision(
                mode="C",
                triggered_mode_a=True,
                trigger_reasons=("filter",),
                has_mechanism_intent=True,
                routing_enabled=True,
            ),
            abstained=False,
            abstention_reason=None,
            gated_structured_facts=_dummy_gated(abstained=False),
            supplementary_context=[],
            mechanism_context=[],
        )

    def _slow_lit(
        _candidate: str,
        *,
        on_stage: Any = None,
        cancel_event: threading.Event | None = None,
        **_kwargs: Any,
    ) -> LiteratureSearchResult:
        assert cancel_event is not None
        seen_cancel.append(cancel_event)
        cancel_event.wait(timeout=1.5)
        if on_stage is not None:
            on_stage("late_stage", {})
        return LiteratureSearchResult(items=[], abstained=True, abstention_reason="cancelled")

    monkeypatch.setattr(retriever, "_parse_gate_query", _fake_parse)
    monkeypatch.setattr(retriever, "_execute_parsed_gate", _fake_gate)
    monkeypatch.setattr(retriever, "_search_literature_impl", _slow_lit)

    t0 = time.monotonic()
    resp = retriever.query(
        "筛选 PA66 拉伸强度 >= 80 MPa 的牌号，并解释增韧机理",
        on_stage=lambda st, _det: stage_events.append(st),
    )
    elapsed = time.monotonic() - t0

    assert elapsed < 0.8
    assert seen_cancel and seen_cancel[0].is_set()
    assert resp.mechanism_context == []
    assert "late_stage" not in stage_events
    if empty_gate_preserve:
        assert resp.abstained is True
        assert resp.abstention_reason == "empty_intersection"
    else:
        assert resp.abstained is False
        assert resp.gated_structured_facts is not None


@pytest.mark.parametrize(
    "exc_cls",
    [CacheMissInOfflineModeError, NonZeroTemperatureError],
)
def test_mode_c_speculative_propagates_offline_and_temperature_errors(
    monkeypatch: pytest.MonkeyPatch,
    exc_cls: type[Exception],
) -> None:
    retriever = HybridRetriever(
        index_store=_DummyIndexStore(),  # type: ignore[arg-type]
        embed_fn=lambda texts: [[0.1] for _ in texts],
        config=_base_cfg(),
    )

    monkeypatch.setattr(
        retriever,
        "_parse_gate_query",
        lambda *_a, **_kw: (MultiPropertyFilterQuery(grade="PA66"), None),
    )
    monkeypatch.setattr(
        retriever,
        "_execute_parsed_gate",
        lambda *_a, **_kw: retriever_mod.QueryResponse(
            query="q",
            route=retriever_mod.RouteDecision(
                mode="C",
                triggered_mode_a=True,
                trigger_reasons=("filter",),
                has_mechanism_intent=True,
                routing_enabled=True,
            ),
            abstained=False,
            abstention_reason=None,
            gated_structured_facts=_dummy_gated(abstained=False),
            supplementary_context=[],
            mechanism_context=[],
        ),
    )

    def _fail_lit(*_a: Any, **_kw: Any) -> LiteratureSearchResult:
        raise exc_cls("boom")

    monkeypatch.setattr(retriever, "_search_literature_impl", _fail_lit)

    with pytest.raises(exc_cls):
        retriever.query("筛选 PA66 拉伸强度 >= 80 MPa 的牌号，并解释增韧机理")


# ---------------------------------------------------------------------------
# 3. Retriever planned literature recall timeout (L3201)
# ---------------------------------------------------------------------------


def test_planned_recall_partial_timeout_degrades_and_cancels_slow_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(retriever_mod, "BILINGUAL_RECALL_TIMEOUT_S", 0.05)

    slow_events: list[threading.Event] = []
    plan = QueryPlan(
        original_query="PA66 增韧机理",
        query_lang="zh",
        intent="mechanism",
        standalone_query="PA66 增韧机理",
        zh_query="PA66 增韧机理",
        en_query="PA66 toughening mechanism",
        sub_queries=("PA66 impact modifier",),
    )
    retriever = HybridRetriever(
        index_store=_DummyIndexStore(),  # type: ignore[arg-type]
        embed_fn=lambda texts: [[0.1] for _ in texts],
        config=_base_cfg(),
    )

    def _fake_search(
        q_text: str,
        *_args: Any,
        cancel_event: threading.Event | None = None,
        **_kwargs: Any,
    ) -> list[SearchHit]:
        if q_text == plan.en_query:
            assert cancel_event is not None
            slow_events.append(cancel_event)
            cancel_event.wait(timeout=1.5)
            return []
        return [_make_hit(f"c_{hash(q_text) & 0xFFFF}", "d1", f"hit for {q_text}")]

    monkeypatch.setattr(retriever, "_search", _fake_search)

    t0 = time.monotonic()
    res = retriever._search_planned_literature(
        "PA66 增韧机理",
        plan,
        retrieval_filter=retriever_mod.RetrievalFilter(
            is_searchable=True,
            caller_scope_filter="public",
            chunk_kinds=("parsed_chunk",),
        ),
        cfg=_base_cfg(),
        aliases=None,
        canonical_grade=None,
        on_stage=None,
    )
    assert time.monotonic() - t0 < 0.8
    assert slow_events and slow_events[0].is_set()
    assert res.abstained is False
    assert res.items


def test_planned_recall_all_timeout_returns_graceful_abstention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(retriever_mod, "BILINGUAL_RECALL_TIMEOUT_S", 0.05)

    events: list[threading.Event] = []
    plan = QueryPlan(
        original_query="PA66 增韧机理",
        query_lang="zh",
        intent="mechanism",
        standalone_query="PA66 增韧机理",
        zh_query="PA66 增韧机理",
        en_query="PA66 toughening mechanism",
        sub_queries=(),
    )
    retriever = HybridRetriever(
        index_store=_DummyIndexStore(),  # type: ignore[arg-type]
        embed_fn=lambda texts: [[0.1] for _ in texts],
        config=_base_cfg(),
    )

    def _hang_search(
        _q_text: str,
        *_args: Any,
        cancel_event: threading.Event | None = None,
        **_kwargs: Any,
    ) -> list[SearchHit]:
        assert cancel_event is not None
        events.append(cancel_event)
        cancel_event.wait(timeout=1.5)
        return []

    monkeypatch.setattr(retriever, "_search", _hang_search)

    t0 = time.monotonic()
    res = retriever._search_planned_literature(
        "PA66 增韧机理",
        plan,
        retrieval_filter=retriever_mod.RetrievalFilter(
            is_searchable=True,
            caller_scope_filter="public",
            chunk_kinds=("parsed_chunk",),
        ),
        cfg=_base_cfg(),
        aliases=None,
        canonical_grade=None,
        on_stage=None,
    )
    assert time.monotonic() - t0 < 0.8
    assert len(events) == 2
    assert all(ev.is_set() for ev in events)
    assert res.abstained is True
    assert res.abstention_reason == "timeout"


def test_planned_recall_offline_error_propagates_and_cancels_siblings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sibling_events: list[threading.Event] = []
    plan = QueryPlan(
        original_query="PA66 增韧机理",
        query_lang="zh",
        intent="mechanism",
        standalone_query="PA66 增韧机理",
        zh_query="PA66 增韧机理",
        en_query="PA66 toughening mechanism",
        sub_queries=(),
    )
    retriever = HybridRetriever(
        index_store=_DummyIndexStore(),  # type: ignore[arg-type]
        embed_fn=lambda texts: [[0.1] for _ in texts],
        config=_base_cfg(),
    )

    def _fake_search(
        q_text: str,
        *_args: Any,
        cancel_event: threading.Event | None = None,
        **_kwargs: Any,
    ) -> list[SearchHit]:
        if q_text == plan.zh_query:
            raise CacheMissInOfflineModeError("offline miss")
        assert cancel_event is not None
        sibling_events.append(cancel_event)
        cancel_event.wait(timeout=1.5)
        return []

    monkeypatch.setattr(retriever, "_search", _fake_search)

    with pytest.raises(CacheMissInOfflineModeError):
        retriever._search_planned_literature(
            "PA66 增韧机理",
            plan,
            retrieval_filter=retriever_mod.RetrievalFilter(
                is_searchable=True,
                caller_scope_filter="public",
                chunk_kinds=("parsed_chunk",),
            ),
            cfg=_base_cfg(),
            aliases=None,
            canonical_grade=None,
            on_stage=None,
        )
    assert sibling_events and sibling_events[0].is_set()


# ---------------------------------------------------------------------------
# 4. Retriever bilingual ZH/EN recall & rerank timeouts (L3441/L3448/L3621/L3628)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("hang_side", ["zh", "en", "both"])
def test_bilingual_recall_timeouts_cancel_and_degrade(
    monkeypatch: pytest.MonkeyPatch,
    hang_side: str,
) -> None:
    monkeypatch.setattr(retriever_mod, "BILINGUAL_RECALL_TIMEOUT_S", 0.05)

    cancel_map: dict[str, threading.Event] = {}
    retriever = HybridRetriever(
        index_store=_DummyIndexStore(),  # type: ignore[arg-type]
        embed_fn=lambda texts: [[0.1] for _ in texts],
        config=_base_cfg(),
    )
    monkeypatch.setattr(retriever, "_supports_unified_rerank", lambda: False)

    def _fake_search(
        q_text: str,
        *_args: Any,
        cancel_event: threading.Event | None = None,
        **_kwargs: Any,
    ) -> list[SearchHit]:
        side = "zh" if q_text == "增韧机理" else "en"
        assert cancel_event is not None
        cancel_map[side] = cancel_event
        if hang_side in (side, "both"):
            cancel_event.wait(timeout=1.5)
            return []
        return [_make_hit(f"h_{side}", f"d_{side}", f"result {side}")]

    monkeypatch.setattr(retriever, "_search", _fake_search)

    t0 = time.monotonic()
    res = retriever._search_bilingual_literature(
        "增韧机理",
        "toughening mechanism",
        retrieval_filter=retriever_mod.RetrievalFilter(
            is_searchable=True,
            caller_scope_filter="public",
            chunk_kinds=("parsed_chunk",),
        ),
        cfg=_base_cfg(),
        aliases=None,
        canonical_grade=None,
        on_stage=None,
        precomputed_vector=None,
        precomputed_en_vector=None,
    )
    assert time.monotonic() - t0 < 0.8

    if hang_side == "both":
        assert cancel_map["zh"].is_set()
        assert cancel_map["en"].is_set()
        assert res.abstained is True
        assert res.abstention_reason == "timeout"
    else:
        assert cancel_map[hang_side].is_set()
        assert res.abstained is False
        assert res.items


@pytest.mark.parametrize("hang_side", ["zh", "en", "both"])
def test_bilingual_rerank_timeouts_cancel_and_degrade(
    monkeypatch: pytest.MonkeyPatch,
    hang_side: str,
) -> None:
    monkeypatch.setattr(retriever_mod, "BILINGUAL_RERANK_TIMEOUT_S", 0.05)

    cancel_map: dict[str, threading.Event] = {}

    def _rerank_fn(
        q_text: str,
        docs: list[str],
        _top_k: int,
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[tuple[int, float]]:
        side = "zh" if q_text == "增韧机理" else "en"
        assert cancel_event is not None
        cancel_map[side] = cancel_event
        if hang_side in (side, "both"):
            cancel_event.wait(timeout=1.5)
            return []
        return [(i, 0.9 - i * 0.05) for i in range(len(docs))]

    retriever = HybridRetriever(
        index_store=_DummyIndexStore(),  # type: ignore[arg-type]
        embed_fn=lambda texts: [[0.1] for _ in texts],
        rerank_fn=_rerank_fn,  # type: ignore[arg-type]
        config=_base_cfg(use_rerank=True),
    )
    monkeypatch.setattr(retriever, "_supports_unified_rerank", lambda: False)

    def _fake_search(q_text: str, *_args: Any, **_kwargs: Any) -> list[SearchHit]:
        if q_text == "增韧机理":
            return [_make_hit("c_zh", "d_zh", "这是一段关于聚酰胺增韧机理与冲击强度的中文实验分析")]
        return [
            _make_hit(
                "c_en",
                "d_en",
                "This paragraph discusses polyamide toughening mechanism and impact strength.",
            )
        ]

    monkeypatch.setattr(retriever, "_search", _fake_search)

    t0 = time.monotonic()
    res = retriever._search_bilingual_literature(
        "增韧机理",
        "toughening mechanism",
        retrieval_filter=retriever_mod.RetrievalFilter(
            is_searchable=True,
            caller_scope_filter="public",
            chunk_kinds=("parsed_chunk",),
        ),
        cfg=_base_cfg(use_rerank=True),
        aliases=None,
        canonical_grade=None,
        on_stage=None,
        precomputed_vector=None,
        precomputed_en_vector=None,
    )
    assert time.monotonic() - t0 < 0.8

    if hang_side == "both":
        assert cancel_map["zh"].is_set()
        assert cancel_map["en"].is_set()
        assert res.abstained is True
        assert res.abstention_reason == "timeout"
    else:
        assert cancel_map[hang_side].is_set()
        assert res.abstained is False
        assert res.items


def test_bilingual_rerank_propagates_nonzero_temp_and_cancels_sibling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sibling_events: list[threading.Event] = []

    def _rerank_fn(
        q_text: str,
        docs: list[str],
        _top_k: int,
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[tuple[int, float]]:
        if q_text == "增韧机理":
            raise NonZeroTemperatureError("bad temp")
        assert cancel_event is not None
        sibling_events.append(cancel_event)
        cancel_event.wait(timeout=1.5)
        return []

    retriever = HybridRetriever(
        index_store=_DummyIndexStore(),  # type: ignore[arg-type]
        embed_fn=lambda texts: [[0.1] for _ in texts],
        rerank_fn=_rerank_fn,  # type: ignore[arg-type]
        config=_base_cfg(use_rerank=True),
    )
    monkeypatch.setattr(retriever, "_supports_unified_rerank", lambda: False)
    monkeypatch.setattr(
        retriever,
        "_search",
        lambda q_text, *_a, **_kw: [
            _make_hit("c_zh", "d_zh", "这是一段关于聚酰胺增韧机理的中文分析")
            if q_text == "增韧机理"
            else _make_hit("c_en", "d_en", "Polyamide toughening mechanism in English prose.")
        ],
    )

    with pytest.raises(NonZeroTemperatureError):
        retriever._search_bilingual_literature(
            "增韧机理",
            "toughening mechanism",
            retrieval_filter=retriever_mod.RetrievalFilter(
                is_searchable=True,
                caller_scope_filter="public",
                chunk_kinds=("parsed_chunk",),
            ),
            cfg=_base_cfg(use_rerank=True),
            aliases=None,
            canonical_grade=None,
            on_stage=None,
            precomputed_vector=None,
            precomputed_en_vector=None,
        )
    assert sibling_events and sibling_events[0].is_set()


# ---------------------------------------------------------------------------
# 5. DashScope dual-lane non-blocking semaphores & lane isolation
# ---------------------------------------------------------------------------


def _drain_semaphore(sem: threading.BoundedSemaphore, limit: int) -> int:
    acquired = 0
    for _ in range(limit):
        if sem.acquire(blocking=False):
            acquired += 1
        else:
            break
    return acquired


def test_dashscope_stream_saturation_fails_fast_without_blocking_unary_probe(
    tmp_path: Path,
) -> None:
    assert STREAM_CONCURRENCY_LIMIT == 32
    assert UNARY_CONCURRENCY_LIMIT == 64
    assert issubclass(DashScopeOverloadError, DashScopeError)

    clock_val = [0.0]
    breaker = UpstreamCircuitBreaker(
        failure_threshold=1,
        reset_timeout_s=5.0,
        clock=lambda: clock_val[0],
    )
    breaker.record_failure()
    clock_val[0] = 5.0  # Ready for half-open probe.

    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [0.5] * 4}]},
        )

    client = DashScopeClient(
        api_key="test-key",
        cache_dir=tmp_path / "cache",
        http_client=httpx.Client(transport=httpx.MockTransport(_handler)),
        circuit_breaker=breaker,
        max_retries=0,
    )
    acquired = _drain_semaphore(
        dashscope_mod._STREAM_CONCURRENCY_SEMAPHORE, STREAM_CONCURRENCY_LIMIT
    )
    assert acquired == STREAM_CONCURRENCY_LIMIT
    try:
        t0 = time.monotonic()
        with pytest.raises(DashScopeOverloadError):
            client.stream_chat(
                "h_overload",
                [{"role": "user", "content": "hi"}],
                "qwen-plus",
                "v1",
                "s1",
                cancel_event=threading.Event(),
            )
        assert time.monotonic() - t0 < 0.3
        # Overload must NOT leave half-open probe leaked or re-open the breaker.
        assert breaker.state == "half_open"

        # Unary lane MUST succeed immediately (including winning the half-open probe).
        emb = client.embed_texts(
            ["hello"],
            dimensions=4,
            cancel_event=threading.Event(),
        )
        assert emb.vectors == [[0.5, 0.5, 0.5, 0.5]]
        assert breaker.state == "closed"
    finally:
        for _ in range(acquired):
            dashscope_mod._STREAM_CONCURRENCY_SEMAPHORE.release()
        client.close()


def test_dashscope_unary_saturation_fails_fast_without_blocking_stream(
    tmp_path: Path,
) -> None:
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/chat/completions"):
            sse = (
                'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":null}]}\n\n'
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse.encode("utf-8"),
            )
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0] * 4}]})

    client = DashScopeClient(
        api_key="test-key",
        cache_dir=tmp_path / "cache",
        http_client=httpx.Client(transport=httpx.MockTransport(_handler)),
        max_retries=0,
    )
    acquired = _drain_semaphore(
        dashscope_mod._UNARY_CONCURRENCY_SEMAPHORE, UNARY_CONCURRENCY_LIMIT
    )
    assert acquired == UNARY_CONCURRENCY_LIMIT
    try:
        t0 = time.monotonic()
        with pytest.raises(DashScopeOverloadError):
            client.embed_texts(
                ["blocked"],
                dimensions=4,
                cancel_event=threading.Event(),
            )
        assert time.monotonic() - t0 < 0.3

        resp = client.stream_chat(
            "h_stream_ok",
            [{"role": "user", "content": "hi"}],
            "qwen-plus",
            "v1",
            "s1",
            cancel_event=threading.Event(),
        )
        assert resp.content == "ok"
    finally:
        for _ in range(acquired):
            dashscope_mod._UNARY_CONCURRENCY_SEMAPHORE.release()
        client.close()


def test_dashscope_semaphores_release_exactly_once_without_leaks(
    tmp_path: Path,
) -> None:
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/chat/completions"):
            sse = (
                'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse.encode("utf-8"),
            )
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.2] * 4}]})

    client = DashScopeClient(
        api_key="test-key",
        cache_dir=tmp_path / "cache",
        http_client=httpx.Client(transport=httpx.MockTransport(_handler)),
        max_retries=0,
    )
    try:
        for i in range(5):
            client.stream_chat(
                f"s_{i}",
                [{"role": "user", "content": str(i)}],
                "qwen-plus",
                "v1",
                "s1",
                cancel_event=threading.Event(),
            )
            client.embed_texts([f"t_{i}"], dimensions=4, cancel_event=threading.Event())

        assert (
            _drain_semaphore(
                dashscope_mod._STREAM_CONCURRENCY_SEMAPHORE, STREAM_CONCURRENCY_LIMIT + 1
            )
            == STREAM_CONCURRENCY_LIMIT
        )
        for _ in range(STREAM_CONCURRENCY_LIMIT):
            dashscope_mod._STREAM_CONCURRENCY_SEMAPHORE.release()

        assert (
            _drain_semaphore(
                dashscope_mod._UNARY_CONCURRENCY_SEMAPHORE, UNARY_CONCURRENCY_LIMIT + 1
            )
            == UNARY_CONCURRENCY_LIMIT
        )
        for _ in range(UNARY_CONCURRENCY_LIMIT):
            dashscope_mod._UNARY_CONCURRENCY_SEMAPHORE.release()
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 6. DashScope contextvars propagation across daemon worker threads
# ---------------------------------------------------------------------------


def test_dashscope_cancellable_threads_propagate_contextvars(tmp_path: Path) -> None:
    seen_scopes: dict[str, str | None] = {}

    class _ScopeCapturingTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            scope = get_active_cache_scope()
            if request.url.path.endswith("/chat/completions"):
                seen_scopes["stream"] = scope
                sse = (
                    'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
                    "data: [DONE]\n\n"
                )
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=sse.encode("utf-8"),
                )
            seen_scopes["unary"] = scope
            return httpx.Response(
                200,
                json={"data": [{"index": 0, "embedding": [0.3] * 4}]},
            )

    client = DashScopeClient(
        api_key="test-key",
        cache_dir=tmp_path / "cache",
        http_client=httpx.Client(transport=_ScopeCapturingTransport()),
        max_retries=0,
    )
    try:
        with scoped_llm_cache("project:beta"):
            client.stream_chat(
                "h_ctx",
                [{"role": "user", "content": "hi"}],
                "qwen-plus",
                "v1",
                "s1",
                cancel_event=threading.Event(),
            )
            client.embed_texts(["ctx_test"], dimensions=4, cancel_event=threading.Event())
        assert seen_scopes == {"stream": "project:beta", "unary": "project:beta"}
        assert get_active_cache_scope() is None
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 7. Default connect timeout <= 5.0s and explicit override preservation
# ---------------------------------------------------------------------------


def test_dashscope_default_connect_timeout_tightened_to_5s(tmp_path: Path) -> None:
    assert DEFAULT_CONNECT_TIMEOUT_S == 5.0
    assert _bounded_cancel_timeout(None).connect == 5.0
    assert _bounded_cancel_timeout(180.0).connect == 5.0
    assert _bounded_cancel_timeout(180.0).read == 60.0
    assert _bounded_cancel_timeout(2.0).connect == 2.0
    assert (
        _bounded_cancel_timeout(
            httpx.Timeout(connect=12.0, read=45.0, write=10.0, pool=5.0)
        ).connect
        == 12.0
    )

    client = DashScopeClient(api_key="test-key", cache_dir=tmp_path / "cache")
    try:
        assert client._client.timeout.connect <= 5.0
        assert client._client.timeout.read == 180.0
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 8. Cancellation-safe settlement & orphan thread isolation (W19 contract)
# ---------------------------------------------------------------------------


def test_stream_attempt_cancelled_orphan_does_not_call_breaker_callbacks(
    tmp_path: Path,
) -> None:
    entered = threading.Event()
    proceed = threading.Event()

    def _handler(_req: httpx.Request) -> httpx.Response:
        entered.set()
        proceed.wait(timeout=1.0)
        return httpx.Response(500, json={"error": {"message": "late 500"}})

    client = DashScopeClient(
        api_key="test-key",
        cache_dir=tmp_path / "cache",
        http_client=httpx.Client(transport=httpx.MockTransport(_handler)),
        max_retries=0,
    )
    fail_calls = 0
    release_calls = 0
    cancel_ev = threading.Event()

    def _on_fail() -> None:
        nonlocal fail_calls
        fail_calls += 1

    def _on_release() -> None:
        nonlocal release_calls
        release_calls += 1

    def _cancel_once_entered() -> None:
        assert entered.wait(timeout=1.0)
        cancel_ev.set()
        proceed.set()

    canceller = threading.Thread(target=_cancel_once_entered, daemon=True)
    canceller.start()
    try:
        res = client._run_stream_attempt_cancellable(
            url="https://example.invalid/chat/completions",
            payload_bytes=json.dumps({"model": "qwen-plus", "stream": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            attempt=0,
            chunks=[],
            emitted_any_token=False,
            finish_reason=None,
            usage=None,
            on_token=None,
            cancel_event=cancel_ev,
            on_record_failure=_on_fail,
            on_release_probe=_on_release,
        )
        canceller.join(timeout=1.0)
        assert res[3] is True  # cancelled
        assert fail_calls == 0
        assert release_calls == 0
    finally:
        proceed.set()
        client.close()


def test_cancelable_settlement_release_probe_is_noop_after_settle_timeout() -> None:
    class _SpyBreaker(UpstreamCircuitBreaker):
        def __init__(self) -> None:
            super().__init__(failure_threshold=1, reset_timeout_s=5.0, clock=lambda: self._now)
            self._now = 0.0
            self.release_calls = 0

        def release_probe(self, probe_token: int | None = None) -> None:
            self.release_calls += 1
            super().release_probe(probe_token)

    breaker = _SpyBreaker()
    breaker.record_failure()
    breaker._now = 5.0
    allowed, tok = breaker.allow_request_with_token()
    assert allowed is True and tok is not None

    settlement = CancelableSettlement(require_bound_token=True)
    settlement.bind_probe_token(tok)
    assert settlement.settle_timeout(breaker) is True
    # Already settled: late release_probe must NOT touch the breaker again.
    settlement.release_probe(breaker)
    assert breaker.release_calls == 0
    assert breaker.state == "open"


# ---------------------------------------------------------------------------
# 9. Optional read-only scope_tag hook reserved for Batch 2
# ---------------------------------------------------------------------------


def test_dashscope_scope_tag_readonly_hook_is_backward_compatible(
    tmp_path: Path,
) -> None:
    seen_hooks: list[tuple[str | None, str]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1] * 4}]})
        if req.url.path.endswith("/text-rerank"):
            return httpx.Response(
                200,
                json={"output": {"results": [{"index": 0, "relevance_score": 0.9}]}},
            )
        sse = (
            'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse.encode("utf-8"),
        )

    client = DashScopeClient(
        api_key="test-key",
        cache_dir=tmp_path / "cache",
        http_client=httpx.Client(transport=httpx.MockTransport(_handler)),
        scope_tag="project:gamma",
        max_retries=0,
    )
    assert client.scope_tag == "project:gamma"
    with pytest.raises(AttributeError):
        client.scope_tag = "mutated"  # type: ignore[misc]

    orig_hook = client._check_egress_scope

    def _spy_hook(scope_tag: str | None, *, operation: str) -> None:
        seen_hooks.append((scope_tag, operation))
        orig_hook(scope_tag, operation=operation)

    client._check_egress_scope = _spy_hook  # type: ignore[method-assign]
    try:
        client.embed_texts(["a"], dimensions=4)
        client.rerank("q", ["doc"], scope_tag="project:delta")
        client.stream_chat(
            "h_scope",
            [{"role": "user", "content": "hi"}],
            "qwen-plus",
            "v1",
            "s1",
        )
    finally:
        client.close()

    assert ("project:gamma", "embed_texts") in seen_hooks
    assert ("project:delta", "rerank") in seen_hooks
    assert ("project:gamma", "stream_chat") in seen_hooks
