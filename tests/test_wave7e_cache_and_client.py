"""Wave 7E.1 tests: DashScope keep-alive/LRU and service strict exact answer cache."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Self

import httpx
import pytest

from polymer_kb.api.schemas import AnswerRequest
from polymer_kb.api.service import PolymerKBService
from polymer_kb.clients import dashscope as dashscope_mod
from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.query.models import (
    CellCitation,
    ConditionBucketGroup,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)
from polymer_kb.query.retriever import EvidenceItem, QueryResponse
from polymer_kb.query.router import RouteDecision


class _FakeCursor:
    def __init__(self, rows: list[dict[str, Any]], *, exc: Exception | None = None) -> None:
        self._rows = rows
        self._exc = exc

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, _sql: str, _params: Mapping[str, Any]) -> None:
        if self._exc is not None:
            raise self._exc

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _FakeCorpusConn:
    """Fake psycopg-like connection serving configurable corpus generation rows."""

    def __init__(
        self,
        gen_rows: dict[str, dict[str, Any]] | None = None,
        *,
        fail: Exception | None = None,
    ) -> None:
        self.gen_rows: dict[str, dict[str, Any]] = dict(
            gen_rows
            or {
                "public": {
                    "rd_cnt": 2,
                    "rd_ts": "1700000001.0",
                    "mp_cnt": 5,
                    "mp_ts": "1700000002.0",
                    "ea_cnt": 4,
                    "mg_cnt": 10,
                },
                "project:pa66_fr_demo": {
                    "rd_cnt": 1,
                    "rd_ts": "1700000003.0",
                    "mp_cnt": 3,
                    "mp_ts": "1700000004.0",
                    "ea_cnt": 4,
                    "mg_cnt": 10,
                },
            }
        )
        self.fail = fail
        self.queries: list[tuple[str, dict[str, Any]]] = []

    def cursor(self, row_factory: Any = None) -> _FakeCursor:
        _ = row_factory
        conn = self

        class _DispatchCursor(_FakeCursor):
            def execute(self, sql: str, params: Mapping[str, Any]) -> None:
                conn.queries.append((sql, dict(params)))
                if conn.fail is not None:
                    raise conn.fail
                if "AS rd_cnt" in sql:
                    scope = str(params.get("scope", "public"))
                    row = conn.gen_rows.get(scope)
                    self._rows = [row] if row is not None else []
                    return
                # Filename enrichment queries return empty list cleanly.
                self._rows = []

        return _DispatchCursor([])


def _sample_evidence(
    doc_id: str = "doc-1",
    block_id: str = "blk-1",
    scope_tag: str = "public",
) -> EvidenceItem:
    body = "增大转速并减小加料量可以提高 SME。"
    return EvidenceItem(
        chunk_id=block_id,
        chunk_kind="parsed_chunk",
        block_type="text",
        evidence_role="literature_text",
        can_promote_numbers_as_verified_fact=False,
        doc_id=doc_id,
        block_id=block_id,
        doc_type="PAPER",
        polymer_family="PA66",
        canonical_grade="Zytel 70G33L",
        page_no=2,
        bbox_json=[],
        trust_level="model_extracted",
        scope_tag=scope_tag,
        header_context="机理",
        body_text=body,
        footnote_text="",
        searchable_text=body,
        retrieval_score=0.95,
        rerank_score=0.92,
        channels=("dense", "bm25"),
    )


def _sample_gated_result() -> GatedQueryResult:
    cond = ConditionEcho(condition_state="dry")
    fact = GatedPropertyFact(
        prop_id="prop-1",
        doc_id="doc-1",
        doc_revision="rev1",
        block_id="blk-1",
        grade_id="grade-1",
        canonical_grade="Zytel 70G33L",
        polymer_family="PA66",
        property_category="mechanical",
        property_name_std="tensile_strength",
        raw_value_str="200",
        raw_unit="MPa",
        value_relation="eq",
        si_lower=200.0,
        si_upper=200.0,
        si_lower_inclusive=True,
        si_upper_inclusive=True,
        si_unit="MPa",
        value_role="typical",
        is_approximate=False,
        trust_level="expert_verified",
        review_status="approved",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=cond,
        citation=CellCitation(doc_id="doc-1", block_id="blk-1", evidence_page=1),
    )
    bucket = ConditionBucketGroup(
        grade_id="grade-1",
        canonical_grade="Zytel 70G33L",
        property_name_std="tensile_strength",
        value_role_bucket="typical",
        conditions=cond,
        facts=[fact],
        multi_source_values=False,
    )
    return GatedQueryResult(
        abstained=False,
        abstention_reason=None,
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[fact],
        allowed_block_ids=["blk-1"],
        buckets=[bucket],
    )


class _SpyRetriever:
    def __init__(
        self,
        *,
        mode: str = "B",
        abstained: bool = False,
        with_gated: bool = False,
        accept_on_structured: bool = True,
    ) -> None:
        self.mode = mode
        self.abstained = abstained
        self.with_gated = with_gated
        self.calls: list[dict[str, Any]] = []
        self.structured_callbacks: list[Any] = []
        if not accept_on_structured:
            # Replace query method signature dynamically via instance attribute
            self.query = self._query_without_on_structured  # type: ignore[method-assign]

    def _build_response(self, query_text: str, caller_scope_filter: str) -> QueryResponse:
        route = RouteDecision(
            mode=self.mode,  # type: ignore[arg-type]
            triggered_mode_a=self.mode in ("A", "C"),
            trigger_reasons=("explicit_grade",) if self.mode in ("A", "C") else (),
            has_mechanism_intent=self.mode in ("B", "C"),
            routing_enabled=True,
        )
        gated = _sample_gated_result() if self.with_gated else None
        ev = _sample_evidence(scope_tag=caller_scope_filter)
        return QueryResponse(
            query=query_text,
            route=route,
            abstained=self.abstained,
            abstention_reason="no_hits" if self.abstained else None,
            experiment_id="E5",
            gated_structured_facts=gated,
            supplementary_context=[],
            mechanism_context=[] if self.abstained else [ev],
        )

    def _query_without_on_structured(
        self,
        query: str,
        *,
        structured_query: Any = None,
        caller_scope_filter: str = "public",
        allow_cross_doc_join: bool = False,
        min_trust_level: Any = None,
        config: Any = None,
    ) -> QueryResponse:
        self.calls.append(
            {
                "query": query,
                "scope": caller_scope_filter,
                "structured_query": structured_query,
                "allow_cross_doc_join": allow_cross_doc_join,
                "min_trust_level": min_trust_level,
                "config": config,
            }
        )
        return self._build_response(query, caller_scope_filter)

    def query(
        self,
        query: str,
        *,
        structured_query: Any = None,
        caller_scope_filter: str = "public",
        allow_cross_doc_join: bool = False,
        min_trust_level: Any = None,
        config: Any = None,
        on_stage: Any = None,
        on_structured: Any = None,
    ) -> QueryResponse:
        self.calls.append(
            {
                "query": query,
                "scope": caller_scope_filter,
                "structured_query": structured_query,
                "allow_cross_doc_join": allow_cross_doc_join,
                "min_trust_level": min_trust_level,
                "config": config,
                "on_stage": on_stage,
                "on_structured": on_structured,
            }
        )
        resp = self._build_response(query, caller_scope_filter)
        if on_structured is not None and resp.gated_structured_facts is not None:
            on_structured(resp.route, resp.gated_structured_facts)
        return resp


# ---------------------------------------------------------------------------
# DashScopeClient keep-alive pool limits & bounded in-RAM embedding LRU
# ---------------------------------------------------------------------------


def _embedding_transport(
    vectors_by_text: Mapping[str, list[float]],
    counter: dict[str, int],
) -> httpx.MockTransport:
    import json

    def handler(request: httpx.Request) -> httpx.Response:
        counter["http"] += 1
        body = json.loads(request.content.decode("utf-8"))
        inputs = body["input"]
        data = [
            {"index": idx, "embedding": vectors_by_text[text]}
            for idx, text in enumerate(inputs)
        ]
        return httpx.Response(200, json={"data": data, "usage": {"total_tokens": len(inputs)}})

    return httpx.MockTransport(handler)


def test_dashscope_owned_client_configures_keepalive_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    real_client = httpx.Client

    def spy_client(*args: Any, **kwargs: Any) -> httpx.Client:
        captured.update(kwargs)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(dashscope_mod.httpx, "Client", spy_client)

    with DashScopeClient(
        tmp_path,
        api_key="test-key",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={})),
    ):
        pass

    limits = captured.get("limits")
    assert isinstance(limits, httpx.Limits)
    assert limits.max_keepalive_connections == 16
    assert limits.max_connections == 32
    assert limits.keepalive_expiry == 60.0


def test_dashscope_embed_lru_max_size_validation(tmp_path: Path) -> None:
    for bad in (-1, True, False, 1.5, "2"):
        with pytest.raises(ValueError, match="embed_lru_max_size"):
            DashScopeClient(tmp_path, api_key="k", embed_lru_max_size=bad)  # type: ignore[arg-type]


def test_dashscope_embed_lru_avoids_disk_and_http_and_isolates_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counter = {"http": 0, "disk_read": 0}
    vectors = {"alpha": [1.0, 2.0, 3.0, 4.0], "beta": [5.0, 6.0, 7.0, 8.0]}
    transport = _embedding_transport(vectors, counter)

    with DashScopeClient(tmp_path, api_key="test-key", transport=transport) as client:
        orig_read = client._read_embedding

        def spy_read(text: str, model_id: str, dimensions: int) -> list[float] | None:
            counter["disk_read"] += 1
            return orig_read(text, model_id, dimensions)

        monkeypatch.setattr(client, "_read_embedding", spy_read)

        # First call: disk miss + HTTP fetch, populates disk & RAM LRU.
        r1 = client.embed_texts(["alpha", "alpha"], dimensions=4)
        assert r1.cache_hits == 0
        assert r1.cache_misses == 2
        assert counter["http"] == 1
        assert counter["disk_read"] == 2  # both slots missed before fetch

        # Mutate returned lists (including duplicate slot) to verify isolation.
        r1.vectors[0][0] = 999.0
        assert r1.vectors[1][0] == 1.0

        # Second call: served purely from RAM LRU — zero HTTP, zero disk reads!
        r2 = client.embed_texts(["alpha"], dimensions=4)
        assert r2.cache_hits == 1
        assert r2.cache_misses == 0
        assert r2.vectors == [[1.0, 2.0, 3.0, 4.0]]
        assert counter["http"] == 1
        assert counter["disk_read"] == 2

        # Clearing RAM LRU forces a single disk read (still zero HTTP!), then re-warms RAM.
        client.clear_embed_lru()
        r3 = client.embed_texts(["alpha"], dimensions=4)
        assert r3.cache_hits == 1
        assert r3.vectors == [[1.0, 2.0, 3.0, 4.0]]
        assert counter["http"] == 1
        assert counter["disk_read"] == 3

        r4 = client.embed_texts(["alpha"], dimensions=4)
        assert r4.cache_hits == 1
        assert counter["http"] == 1
        assert counter["disk_read"] == 3


def test_dashscope_embed_lru_evicts_oldest_and_zero_disables(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counter = {"http": 0, "disk_read": 0}
    vectors = {
        "a": [1.0, 0.0],
        "b": [0.0, 1.0],
        "c": [1.0, 1.0],
    }
    transport = _embedding_transport(vectors, counter)

    with DashScopeClient(
        tmp_path,
        api_key="test-key",
        transport=transport,
        embed_lru_max_size=2,
    ) as client:
        orig_read = client._read_embedding

        def spy_read(text: str, model_id: str, dimensions: int) -> list[float] | None:
            counter["disk_read"] += 1
            return orig_read(text, model_id, dimensions)

        monkeypatch.setattr(client, "_read_embedding", spy_read)

        # Warm a, b on HTTP -> LRU = [a, b]
        client.embed_texts(["a", "b"], dimensions=2)
        assert counter["disk_read"] == 2

        # Touch a in RAM -> LRU = [b, a] (no disk read)
        client.embed_texts(["a"], dimensions=2)
        assert counter["disk_read"] == 2

        # Fetch c -> evicts b; LRU = [a, c]
        client.embed_texts(["c"], dimensions=2)
        assert counter["disk_read"] == 3

        # a is still in RAM (no disk read)
        client.embed_texts(["a"], dimensions=2)
        assert counter["disk_read"] == 3

        # b was evicted -> hits disk (counter increments by 1)
        client.embed_texts(["b"], dimensions=2)
        assert counter["disk_read"] == 4

    # Disabled LRU (max_size=0): every call reads disk.
    disabled_reads = 0
    with DashScopeClient(
        tmp_path,
        api_key="test-key",
        transport=transport,
        embed_lru_max_size=0,
    ) as disabled_client:
        orig_disabled_read = disabled_client._read_embedding

        def spy_disabled_read(text: str, model_id: str, dimensions: int) -> list[float] | None:
            nonlocal disabled_reads
            disabled_reads += 1
            return orig_disabled_read(text, model_id, dimensions)

        monkeypatch.setattr(disabled_client, "_read_embedding", spy_disabled_read)

        disabled_client.embed_texts(["a"], dimensions=2)
        disabled_client.embed_texts(["a"], dimensions=2)
        assert disabled_reads == 2
        assert len(disabled_client._embed_lru) == 0


# ---------------------------------------------------------------------------
# PolymerKBService strict exact-normalized scoped answer cache + on_structured
# ---------------------------------------------------------------------------


def test_service_answer_cache_max_size_validation() -> None:
    for bad in (-1, True, False, 2.5, "10"):
        with pytest.raises(ValueError, match="answer_cache_max_size"):
            PolymerKBService(answer_cache_max_size=bad)  # type: ignore[arg-type]


def test_service_answer_cache_defaults_off_with_injected_conn_and_synth() -> None:
    conn = _FakeCorpusConn()
    retriever = _SpyRetriever()
    synth_calls = 0

    def synth(query: str, _passages: Sequence[Mapping[str, Any]]) -> str:
        nonlocal synth_calls
        synth_calls += 1
        return f"回答({query}) [doc-1|blk-1|p.2]"

    service = PolymerKBService(conn=conn, retriever=retriever, synthesize_fn=synth)
    req = AnswerRequest(query="Zytel 70G33L 增强机理")
    service.answer_query(req)
    service.answer_query(req)

    assert len(retriever.calls) == 2
    assert synth_calls == 2


def test_service_exact_normalized_answer_cache_hits_and_isolates_mutation() -> None:
    conn = _FakeCorpusConn()
    retriever = _SpyRetriever()
    synth_calls = 0

    def synth(query: str, _passages: Sequence[Mapping[str, Any]]) -> str:
        nonlocal synth_calls
        synth_calls += 1
        return f"答案 {synth_calls}: {query} [doc-1|blk-1|p.2]"

    service = PolymerKBService(
        conn=conn,
        retriever=retriever,
        synthesize_fn=synth,
        enable_answer_cache=True,
    )

    r1 = service.answer_query(AnswerRequest(query="Zytel 70G33L"))
    r1.warnings.append("caller_mutated")
    r2 = service.answer_query(AnswerRequest(query="  Ｚｙｔｅｌ   70G33L  "))

    assert len(retriever.calls) == 1
    assert synth_calls == 1
    assert r2.query == "Ｚｙｔｅｌ   70G33L"
    assert r2.answer_text == r1.answer_text
    assert "caller_mutated" not in r2.warnings

    # clear_answer_cache forces recomputation.
    service.clear_answer_cache()
    r3 = service.answer_query(AnswerRequest(query="Zytel 70G33L"))
    assert len(retriever.calls) == 2
    assert synth_calls == 2
    assert "答案 2:" in r3.answer_text


def test_service_answer_cache_preserves_case_sensitivity() -> None:
    """Case-sensitive router/chemistry tokens MUST never collide in cache."""

    conn = _FakeCorpusConn()
    retriever = _SpyRetriever()
    synth_calls = 0

    def synth(query: str, _passages: Sequence[Mapping[str, Any]]) -> str:
        nonlocal synth_calls
        synth_calls += 1
        return f"#{synth_calls}:{query} [doc-1|blk-1|p.2]"

    service = PolymerKBService(
        conn=conn,
        retriever=retriever,
        synthesize_fn=synth,
        enable_answer_cache=True,
    )

    r_hb_upper = service.answer_query(AnswerRequest(query="PA66 HB 阻燃"))
    r_hb_lower = service.answer_query(AnswerRequest(query="PA66 hb 阻燃"))
    assert len(retriever.calls) == 2
    assert r_hb_upper.answer_text != r_hb_lower.answer_text

    r_kelvin = service.answer_query(AnswerRequest(query="300 K"))
    r_lower_k = service.answer_query(AnswerRequest(query="300 k"))
    assert len(retriever.calls) == 4
    assert r_kelvin.answer_text != r_lower_k.answer_text

    r_grade_upper = service.answer_query(AnswerRequest(query="Zytel 70G33L"))
    r_grade_lower = service.answer_query(AnswerRequest(query="Zytel 70g33l"))
    assert len(retriever.calls) == 6
    assert r_grade_upper.answer_text != r_grade_lower.answer_text


def test_service_cache_strictly_misses_on_polarity_scope_verify_topk_and_corpus_bump() -> None:
    conn = _FakeCorpusConn()
    retriever = _SpyRetriever()
    synth_calls = 0

    def synth(_query: str, _passages: Sequence[Mapping[str, Any]]) -> str:
        nonlocal synth_calls
        synth_calls += 1
        return f"回复 #{synth_calls} [doc-1|blk-1|p.2]"

    # P2-6 alignment: when synthesize_fn is stubbed with no verifier,
    # verify_answer=None and verify_answer=False both skip verification and share a key.
    stub_service = PolymerKBService(
        conn=conn,
        retriever=retriever,
        synthesize_fn=synth,
        enable_answer_cache=True,
    )
    stub_service.answer_query(AnswerRequest(query="Zytel 70G33L", verify_answer=None))
    stub_service.answer_query(AnswerRequest(query="Zytel 70G33L", verify_answer=False))
    assert len(retriever.calls) == 1

    # With an active verifier injected, verify_answer=True vs False strictly miss cache.
    conn = _FakeCorpusConn()
    retriever = _SpyRetriever()
    synth_calls = 0
    service = PolymerKBService(
        conn=conn,
        retriever=retriever,
        synthesize_fn=synth,
        answer_verifier=lambda _q, _p, draft: draft,
        enable_answer_cache=True,
    )

    # 1. Opposite-sign polarity queries MUST strictly miss cache!
    q_neg = "增大转速、减小加料量如何提高 SME？"
    q_pos = "增大转速、增大加料量如何提高 SME？"
    r_neg = service.answer_query(AnswerRequest(query=q_neg))
    r_pos = service.answer_query(AnswerRequest(query=q_pos))
    assert len(retriever.calls) == 2
    assert r_neg.answer_text != r_pos.answer_text

    # 2. Different caller_scope_filter MUST strictly miss cache!
    r_pub = service.answer_query(AnswerRequest(query=q_neg, caller_scope_filter="public"))
    r_proj = service.answer_query(
        AnswerRequest(query=q_neg, caller_scope_filter="project:pa66_fr_demo")
    )
    assert len(retriever.calls) == 3  # r_pub hit, r_proj missed
    assert r_pub.answer_text == r_neg.answer_text
    assert r_proj.answer_text != r_pub.answer_text

    # 3. Different verify_answer MUST strictly miss cache!
    r_fast = service.answer_query(AnswerRequest(query=q_neg, verify_answer=False))
    assert len(retriever.calls) == 4
    assert r_fast.answer_text != r_pub.answer_text

    # 4. Different top_k MUST strictly miss cache!
    service.answer_query(AnswerRequest(query=q_neg, top_k=8))
    assert len(retriever.calls) == 5

    # 5. Different structured_query (including distinct value_si) MUST strictly miss cache!
    sq_100 = MultiPropertyFilterQuery(
        predicates=[
            PropertyPredicate(
                property_name_std="tensile_strength",
                comparator="gte",
                value_si=100.0,
            )
        ]
    )
    sq_200 = MultiPropertyFilterQuery(
        predicates=[
            PropertyPredicate(
                property_name_std="tensile_strength",
                comparator="gte",
                value_si=200.0,
            )
        ]
    )
    service.answer_query(AnswerRequest(query=q_neg, structured_query=sq_100))
    assert len(retriever.calls) == 6
    service.answer_query(AnswerRequest(query=q_neg, structured_query=sq_200))
    assert len(retriever.calls) == 7

    # 6. Bumping corpus_gen_id (rd_ts, mp_cnt, ea_cnt, mg_cnt) invalidates immediately (O(1))!
    conn.gen_rows["public"]["rd_ts"] = "1700009999.0"
    r_after_rd_bump = service.answer_query(AnswerRequest(query=q_neg))
    assert len(retriever.calls) == 8
    assert r_after_rd_bump.answer_text != r_pub.answer_text

    conn.gen_rows["public"]["mp_cnt"] = 6
    service.answer_query(AnswerRequest(query=q_neg))
    assert len(retriever.calls) == 9

    conn.gen_rows["public"]["ea_cnt"] = 5
    service.answer_query(AnswerRequest(query=q_neg))
    assert len(retriever.calls) == 10

    conn.gen_rows["public"]["mg_cnt"] = 11
    service.answer_query(AnswerRequest(query=q_neg))
    assert len(retriever.calls) == 11


def test_service_never_caches_abstained_or_verifier_fallback_answers() -> None:
    conn = _FakeCorpusConn()

    # Abstained responses are never cached.
    abstain_retriever = _SpyRetriever(abstained=True)
    abstain_service = PolymerKBService(
        conn=conn,
        retriever=abstain_retriever,
        synthesize_fn=lambda _q, _p: "unused",
        enable_answer_cache=True,
    )
    abstain_service.answer_query(AnswerRequest(query="未知问题"))
    abstain_service.answer_query(AnswerRequest(query="未知问题"))
    assert len(abstain_retriever.calls) == 2

    # Verifier fallback warning responses are never cached.
    fb_retriever = _SpyRetriever()

    def _failing_verifier(_q: str, _p: Sequence[Mapping[str, Any]], _draft: str) -> str:
        raise RuntimeError("verifier unavailable")

    fb_service = PolymerKBService(
        conn=conn,
        retriever=fb_retriever,
        synthesize_fn=lambda _q, _p: "草稿 [doc-1|blk-1|p.2]",
        answer_verifier=_failing_verifier,
        enable_answer_cache=True,
    )
    res1 = fb_service.answer_query(AnswerRequest(query="回退测试"))
    assert "answer_verification_fallback" in res1.warnings
    fb_service.answer_query(AnswerRequest(query="回退测试"))
    assert len(fb_retriever.calls) == 2


def test_service_cache_eviction_and_token_lookup_failure_fallback() -> None:
    conn = _FakeCorpusConn()
    retriever = _SpyRetriever()
    service = PolymerKBService(
        conn=conn,
        retriever=retriever,
        synthesize_fn=lambda q, _p: f"ok:{q} [doc-1|blk-1|p.2]",
        enable_answer_cache=True,
        answer_cache_max_size=2,
    )
    service.answer_query(AnswerRequest(query="q1"))
    service.answer_query(AnswerRequest(query="q2"))
    service.answer_query(AnswerRequest(query="q3"))  # evicts q1
    assert len(retriever.calls) == 3

    service.answer_query(AnswerRequest(query="q2"))  # hit
    assert len(retriever.calls) == 3
    service.answer_query(AnswerRequest(query="q1"))  # miss (evicted)
    assert len(retriever.calls) == 4

    # DB failure during corpus token lookup gracefully bypasses cache.
    failing_conn = _FakeCorpusConn(fail=RuntimeError("db hiccup"))
    failing_retriever = _SpyRetriever()
    resilient_service = PolymerKBService(
        conn=failing_conn,
        retriever=failing_retriever,
        synthesize_fn=lambda q, _p: f"ok:{q} [doc-1|blk-1|p.2]",
        enable_answer_cache=True,
    )
    resilient_service.answer_query(AnswerRequest(query="q1"))
    resilient_service.answer_query(AnswerRequest(query="q1"))
    assert len(failing_retriever.calls) == 2


def test_service_forwards_on_structured_and_replays_on_cache_hit() -> None:
    conn = _FakeCorpusConn()
    retriever = _SpyRetriever(mode="C", with_gated=True, accept_on_structured=True)
    events: list[tuple[RouteDecision, GatedQueryResult]] = []

    def on_structured(route: RouteDecision, gated: GatedQueryResult) -> None:
        events.append((route, gated))

    service = PolymerKBService(
        conn=conn,
        retriever=retriever,
        synthesize_fn=lambda _q, _p: "机理 [doc-1|blk-1|p.2]",
        enable_answer_cache=True,
    )

    service.answer_query(AnswerRequest(query="Zytel 70G33L 增强机理"), on_structured=on_structured)
    assert retriever.calls[0]["on_structured"] is on_structured
    assert len(events) == 1
    assert events[0][0].mode == "C"
    assert len(events[0][1].rows) == 1

    # Cache hit replays on_structured cleanly without calling retriever again (NFKC + whitespace only).
    service.answer_query(AnswerRequest(query="Ｚｙｔｅｌ  70G33L   增强机理"), on_structured=on_structured)
    assert len(retriever.calls) == 1
    assert len(events) == 2
    assert isinstance(events[1][0], RouteDecision)
    assert events[1][0].mode == "C"
    assert isinstance(events[1][1], GatedQueryResult)

    # Raising inside on_structured on cache hit must never break returning the answer.
    def boom(_route: RouteDecision, _gated: GatedQueryResult) -> None:
        raise RuntimeError("callback boom")

    cached_resp = service.answer_query(AnswerRequest(query="Zytel 70G33L 增强机理"), on_structured=boom)
    assert cached_resp.route.mode == "C"
    assert len(retriever.calls) == 1

    # Retriever that does not accept on_structured still works cleanly.
    legacy_retriever = _SpyRetriever(mode="B", accept_on_structured=False)
    legacy_service = PolymerKBService(
        conn=conn,
        retriever=legacy_retriever,
        synthesize_fn=lambda _q, _p: "普通 [doc-1|blk-1|p.2]",
    )
    legacy_resp = legacy_service.answer_query(
        AnswerRequest(query="增强机理"),
        on_structured=on_structured,
    )
    assert legacy_resp.route.mode == "B"
    assert len(legacy_retriever.calls) == 1
