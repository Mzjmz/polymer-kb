"""OPT-2: transient retry, index readiness, alias cache, and grounded answers."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Self

import httpx
import pytest
from fastapi.testclient import TestClient

from polymer_kb.api.app import create_app
from polymer_kb.api.schemas import AnswerRequest
from polymer_kb.api.service import PolymerKBService
from polymer_kb.clients.dashscope import (
    CacheMissInOfflineModeError,
    DashScopeClient,
    DashScopeError,
    DashScopeHTTPError,
)
from polymer_kb.config import get_settings
from polymer_kb.mcp.server import create_mcp_server
from polymer_kb.query.answerer import (
    ABSTAIN_TEXT,
    MECHANISM_HEADER,
    NO_MECHANISM_NOTE,
    STRUCTURED_HEADER,
    _passage,
    _user_prompt,
    dashscope_answer_synthesizer,
    synthesize_grounded_answer,
)
from polymer_kb.query.models import (
    CellCitation,
    ConditionBucketGroup,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
)
from polymer_kb.query.retriever import (
    EvidenceItem,
    HybridRetriever,
    QueryResponse,
    RetrievalConfig,
    SearchHit,
)
from polymer_kb.query.router import RouteDecision
from polymer_kb.sync.milvus_store import MilvusIndexStore

SECRET = "sk-opt2-secret-key"
_EXTRACT: dict[str, Any] = {
    "content_hash": "opt2-hash",
    "messages": [{"role": "user", "content": "OPT2_MSG"}],
    "model_id": "qwen-plus",
    "prompt_version": "answer-v1",
    "schema_version": "answer-v1",
}


def _chat(content: str = '{"ok":true}') -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"role": "assistant", "content": content}}]},
    )


def _client(tmp_path: Any, handler: Any, **kwargs: Any) -> DashScopeClient:
    return DashScopeClient(
        tmp_path,
        api_key=kwargs.pop("api_key", SECRET),
        base_url="https://dashscope.test/compatible-mode/v1",
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


def _route(mode: str, *, mechanism: bool = False) -> RouteDecision:
    return RouteDecision(
        mode=mode,  # type: ignore[arg-type]
        triggered_mode_a=mode != "B",
        trigger_reasons=() if mode == "B" else ("grade",),
        has_mechanism_intent=mechanism or mode == "C",
        routing_enabled=True,
    )


def _conditions(**overrides: Any) -> ConditionEcho:
    data: dict[str, Any] = {
        "test_standard_raw": "ISO 527",
        "specimen_code": "1A",
        "condition_state": "dry",
        "condition_temp_c": 23.0,
        "condition_humidity_pct": 50.0,
        "condition_load_mpa": 1.8,
        "condition_thickness_mm": 4.0,
        "condition_frequency_hz": None,
    }
    data.update(overrides)
    return ConditionEcho(**data)


def _fact(
    *,
    grade: str = "70G33L",
    prop: str = "tensile_strength",
    doc_id: str = "doc-a",
    block_id: str = "block-a",
    page: int | None = 4,
    raw: str = "185",
    conditions: ConditionEcho | None = None,
) -> GatedPropertyFact:
    return GatedPropertyFact(
        prop_id=f"prop-{grade}-{prop}",
        doc_id=doc_id,
        doc_revision="v3",
        block_id=block_id,
        grade_id=f"grade-{grade}",
        canonical_grade=grade,
        polymer_family="PA66",
        property_category="mechanical",
        property_name_std=prop,
        value_role="single",
        raw_value_str=raw,
        raw_unit="MPa",
        value_relation="eq",
        si_lower=185.0,
        si_lower_inclusive=True,
        si_upper=190.0,
        si_upper_inclusive=False,
        is_approximate=False,
        si_unit="MPa",
        trust_level="expert_verified",
        review_status="approved",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=conditions or _conditions(),
        citation=CellCitation(doc_id=doc_id, block_id=block_id, evidence_page=page),
    )


def _gated(facts: list[GatedPropertyFact], **flags: bool) -> GatedQueryResult:
    buckets: list[ConditionBucketGroup] = []
    for fact in facts:
        buckets.append(
            ConditionBucketGroup(
                grade_id=fact.grade_id,
                canonical_grade=fact.canonical_grade,
                property_name_std=fact.property_name_std,
                value_role_bucket="single",
                conditions=fact.conditions,
                facts=[fact],
                multi_source_values=bool(flags.get("multi_source_values")),
            )
        )
    return GatedQueryResult(
        abstained=False,
        abstention_reason=None,
        allow_cross_doc_join=bool(flags.get("cross_document_synthesis_warning")),
        cross_document_synthesis_warning=bool(flags.get("cross_document_synthesis_warning")),
        multi_source_values=bool(flags.get("multi_source_values")),
        multi_condition_bucket_warning=bool(flags.get("multi_condition_bucket_warning")),
        rows=facts,
        allowed_block_ids=sorted({fact.block_id for fact in facts}),
        buckets=buckets,
    )


def _response(
    mode: str,
    *,
    abstained: bool = False,
    reason: str | None = None,
    gated: GatedQueryResult | None = None,
    mechanism: list[EvidenceItem] | None = None,
    query: str = "70G33L 的拉伸强度是多少？",
) -> QueryResponse:
    return QueryResponse(
        query=query,
        route=_route(mode, mechanism=bool(mechanism)),
        abstained=abstained,
        abstention_reason=reason,
        gated_structured_facts=gated,
        supplementary_context=[],
        mechanism_context=list(mechanism or []),
    )


def _evidence(**overrides: Any) -> EvidenceItem:
    data: dict[str, Any] = {
        "chunk_id": "block-b",
        "chunk_kind": "parsed_chunk",
        "block_type": "text",
        "evidence_role": "literature_text",
        "can_promote_numbers_as_verified_fact": False,
        "doc_id": "doc-b",
        "block_id": "block-b",
        "doc_type": "PAPER",
        "polymer_family": "PA66",
        "canonical_grade": "70G33L",
        "page_no": 3,
        "bbox_json": "[]",
        "trust_level": "model_extracted",
        "scope_tag": "public",
        "header_context": "mechanism",
        "body_text": "char residue forms a barrier",
        "footnote_text": "",
        "searchable_text": "char residue forms a barrier",
        "retrieval_score": 0.8,
        "rerank_score": 0.9,
        "channels": ("bm25",),
    }
    data.update(overrides)
    return EvidenceItem(**data)


def _hit(index: int) -> SearchHit:
    return SearchHit(
        chunk_id=f"noise-{index}",
        score=0.2,
        chunk_kind="parsed_chunk",
        block_type="text",
        doc_id="doc-n",
        block_id=f"noise-{index}",
        doc_type="PAPER",
        polymer_family="PA66",
        canonical_grade="",
        page_no=1,
        bbox_json="[]",
        trust_level="model_extracted",
        is_searchable=True,
        scope_tag="public",
        header_context="References",
        body_text="References",
        footnote_text="",
        searchable_text="References",
        exact_tokens="",
        channels=("dense",),
    )


def _boom_synthesize(query: str, passages: Sequence[Mapping[str, Any]]) -> str:
    raise AssertionError(f"synthesize_fn was called for {query!r} with {len(passages)} passages")


class _ReadyStore:
    def __init__(self, *, fail: BaseException | None = None) -> None:
        self.calls = 0
        self.fail = fail
        self.closed = False

    def ensure_ready(self) -> None:
        self.calls += 1
        if self.fail is not None:
            raise self.fail

    def close(self) -> None:
        self.closed = True


class _FakeRetriever:
    def __init__(self, response: QueryResponse, store: _ReadyStore | None = None) -> None:
        self.response = response
        self.index_store = store or _ReadyStore()
        self.queries = 0

    def query(self, query_text: str, **_kwargs: Any) -> QueryResponse:
        self.queries += 1
        return self.response


class _Cursor:
    def __init__(self, conn: _Conn) -> None:
        self.conn = conn
        self.sql = ""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, _params: dict[str, Any]) -> None:
        self.sql = sql
        self.conn.statements.append(sql)

    def fetchall(self) -> list[dict[str, Any]]:
        self.conn.fetches += 1
        if self.conn.row is not None and "documents_ready" in self.conn.row:
            return [dict(self.conn.row)]
        if "entity_relations" in self.sql:
            return []
        if "entity_aliases" in self.sql:
            return []
        if "FROM material_grades" in self.sql:
            return [
                {
                    "grade_id": "g1",
                    "canonical_grade": "ABC",
                    "polymer_family": "PA66",
                    "manufacturer": None,
                    "base_grade_code": None,
                    "color_variant_code": None,
                }
            ]
        return []


class _Conn:
    def __init__(
        self,
        row: dict[str, Any] | None = None,
        error: BaseException | None = None,
    ) -> None:
        self.row = row
        self.error = error
        self.statements: list[str] = []
        self.fetches = 0
        self.cursors = 0
        self.closed = False

    def cursor(self, row_factory: Any = None) -> _Cursor:
        self.cursors += 1
        if self.error is not None:
            raise self.error
        return _Cursor(self)

    def close(self) -> None:
        self.closed = True


class _CountingService(PolymerKBService):
    def __init__(self, conn: _Conn) -> None:
        super().__init__(conn=conn)
        self.entries = 0

    @contextmanager
    def _connection(self) -> Iterator[Any]:
        self.entries += 1
        with super()._connection() as conn:
            yield conn


def test_dashscope_retries_transient_status_and_timeout(tmp_path: Any) -> None:
    sleeps: list[float] = []

    def script(codes: list[Any], headers: dict[str, str] | None = None) -> Any:
        state = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["Authorization"] == f"Bearer {SECRET}"
            index = state["n"]
            state["n"] += 1
            code = codes[index]
            if isinstance(code, BaseException):
                raise code
            if code == 200:
                return _chat()
            return httpx.Response(
                code,
                text=f"denied {SECRET} Bearer {SECRET}",
                headers=headers or {},
            )

        return handler, state

    handler, state = script([429, 200], {"Retry-After": "2.5"})
    with _client(tmp_path, handler, sleep_fn=sleeps.append) as client:
        parsed = client.extract_structured(**_EXTRACT)
    assert parsed.parsed_json == {"ok": True}
    assert state["n"] == 2
    assert sleeps == [2.5]

    sleeps.clear()
    handler, state = script([503, 503, 200])
    with _client(tmp_path / "b", handler, sleep_fn=sleeps.append) as client:
        client.extract_structured(**_EXTRACT)
    assert state["n"] == 3
    assert sleeps == [0.5, 1.0]

    sleeps.clear()
    handler, state = script([httpx.ReadTimeout("timed out"), 200])
    with _client(tmp_path / "c", handler, sleep_fn=sleeps.append) as client:
        client.extract_structured(**_EXTRACT)
    assert state["n"] == 2
    assert sleeps == [0.5]

    sleeps.clear()
    handler, state = script([500, 200], {"Retry-After": "9"})
    with _client(tmp_path / "d", handler, sleep_fn=sleeps.append) as client:
        client.extract_structured(**_EXTRACT)
    assert state["n"] == 2
    assert sleeps == [0.5]

    sleeps.clear()
    handler, state = script([429, 200], {"Retry-After": "99"})
    with _client(tmp_path / "e", handler, sleep_fn=sleeps.append) as client:
        client.extract_structured(**_EXTRACT)
    assert sleeps == [10.0]
    assert state["n"] == 2


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 422])
def test_dashscope_does_not_retry_client_or_parse_errors(
    tmp_path: Any,
    status_code: int,
) -> None:
    sleeps: list[float] = []
    state = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["n"] += 1
        return httpx.Response(status_code, text=f"bad {SECRET} Bearer {SECRET}")

    with (
        _client(tmp_path, handler, sleep_fn=sleeps.append) as client,
        pytest.raises(DashScopeHTTPError) as caught,
    ):
        client.extract_structured(**_EXTRACT)
    assert state["n"] == 1
    assert sleeps == []
    assert caught.value.status_code == status_code
    assert SECRET not in str(caught.value)
    assert f"Bearer {SECRET}" not in str(caught.value)

    state["n"] = 0

    def bad_json(_request: httpx.Request) -> httpx.Response:
        state["n"] += 1
        return httpx.Response(200, text=f"not-json {SECRET}")

    with (
        _client(tmp_path / "json", bad_json, sleep_fn=sleeps.append) as client,
        pytest.raises(DashScopeError) as parsed,
    ):
        client.extract_structured(**_EXTRACT)
    assert state["n"] == 1
    assert sleeps == []
    assert SECRET not in str(parsed.value)
    assert not isinstance(parsed.value, DashScopeHTTPError)


def test_dashscope_retry_exhaustion_is_redacted_and_offline_is_silent(tmp_path: Any) -> None:
    sleeps: list[float] = []
    state = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        state["n"] += 1
        return httpx.Response(502, text=f"down {SECRET} Bearer {SECRET}")

    with (
        _client(tmp_path, handler, max_retries=1, sleep_fn=sleeps.append) as client,
        pytest.raises(DashScopeHTTPError) as caught,
    ):
        client.extract_structured(**_EXTRACT)
    assert state["n"] == 2
    assert sleeps == [0.5]
    message = str(caught.value)
    assert SECRET not in message
    assert f"Bearer {SECRET}" not in message
    assert caught.value.__cause__ is None

    state["n"] = 0
    sleeps.clear()

    def explode(_request: httpx.Request) -> httpx.Response:
        state["n"] += 1
        raise AssertionError("offline replay must not call HTTP")

    with (
        _client(
            tmp_path / "off",
            explode,
            offline_replay_only=True,
            sleep_fn=sleeps.append,
        ) as client,
        pytest.raises(CacheMissInOfflineModeError),
    ):
        client.extract_structured(**_EXTRACT)
    assert state["n"] == 0
    assert sleeps == []

    with pytest.raises(ValueError):
        DashScopeClient(tmp_path, max_retries=-1)
    with pytest.raises(ValueError):
        DashScopeClient(tmp_path, retry_backoff_s=-1)


def test_milvus_ready_cache_reloads_once_and_resets_on_close(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeMilvus:
        def __init__(self, uri: str, timeout: float = 30) -> None:
            self.uri = uri
            self.timeout = timeout
            self.has_calls = 0
            self.load_calls = 0
            self.search_calls = 0
            self.query_calls = 0
            self.delete_calls = 0
            self.fail_search = False
            self.fail_delete = False
            self.closed = False

        def has_collection(self, name: str) -> bool:
            self.has_calls += 1
            return True

        def load_collection(self, name: str, timeout: float | None = None) -> None:
            self.load_calls += 1

        def search(self, **_kwargs: Any) -> list[Any]:
            self.search_calls += 1
            if self.fail_search:
                self.fail_search = False
                raise RuntimeError("collection not loaded")
            return []

        def query(self, **_kwargs: Any) -> list[Any]:
            self.query_calls += 1
            return []

        def delete(self, *_args: Any, **_kwargs: Any) -> None:
            if self.fail_delete:
                self.fail_delete = False
                raise RuntimeError("can't find collection")
            self.delete_calls += 1

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr("polymer_kb.sync.milvus_store.MilvusClient", FakeMilvus)
    store = MilvusIndexStore(uri="http://milvus.test", collection_name="opt2_chunks")
    client = store.client
    assert isinstance(client, FakeMilvus)
    store.delete_chunks([])
    store.get_chunks([])
    assert client.has_calls == 0
    assert client.load_calls == 0

    def search() -> None:
        store.hybrid_search(
            "resin",
            top_k=1,
            use_dense=False,
            use_bm25=True,
            use_exact=False,
        )

    search()
    store.get_chunks(["chunk-1"])
    search()
    assert client.has_calls == 1
    assert client.load_calls == 1
    assert client.search_calls == 2
    assert client.query_calls == 1
    assert store._ready is True

    client.fail_search = True
    search()
    assert client.has_calls == 2
    assert client.load_calls == 2
    assert client.search_calls == 4
    assert store._ready is True

    client.fail_delete = True
    store.delete_chunks(["chunk-1"])
    assert client.delete_calls == 1
    assert client.has_calls == 3
    assert client.load_calls == 3

    with pytest.raises(RuntimeError, match="unrelated"):
        client.fail_search = False

        def broken_search(**_kwargs: Any) -> list[Any]:
            raise RuntimeError("unrelated failure")

        client.search = broken_search  # type: ignore[method-assign]
        search()
    assert client.has_calls == 3

    store.close()
    assert store._ready is False
    assert client.closed is True


def test_query_vector_is_reused_when_literature_overfetches() -> None:
    class Store:
        def __init__(self) -> None:
            self.vectors: list[Any] = []
            self.widths: list[int] = []

        def hybrid_search(self, _query_text: str, **kwargs: Any) -> list[SearchHit]:
            self.vectors.append(kwargs.get("query_vector"))
            top_k = int(kwargs["top_k"])
            self.widths.append(top_k)
            return [_hit(index) for index in range(top_k)]

    embed_calls: list[list[str]] = []

    def embed(texts: Sequence[str]) -> list[list[float]]:
        embed_calls.append(list(texts))
        return [[0.25, 0.5, 0.75]]

    store = Store()
    retriever = HybridRetriever(store, embed, rerank_fn=None, database_url=None, conn=None)
    config = RetrievalConfig(
        use_dense=True,
        use_bm25=True,
        use_exact=False,
        use_rerank=False,
        filter_literature_noise=True,
        recall_k=20,
        top_k=5,
    )
    result = retriever.search_literature("why does the char form", config=config)
    assert embed_calls == [["why does the char form"]]
    assert store.widths == [20, 40]
    assert store.vectors[0] == [0.25, 0.5, 0.75]
    assert store.vectors[0] is store.vectors[1]
    assert result.abstained is False
    assert len(result.items) == 5

    dense_off = {"n": 0}

    def count_embed(texts: Sequence[str]) -> list[list[float]]:
        dense_off["n"] += 1
        return [[1.0]]

    quiet = Store()
    retriever = HybridRetriever(quiet, count_embed, rerank_fn=None)
    retriever.search_literature(
        "why does the char form",
        config=RetrievalConfig(use_dense=False, use_rerank=False, recall_k=20),
    )
    assert dense_off["n"] == 0


def test_alias_registry_ttl_cache_and_fresh_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    loads = {"n": 0}
    connects = {"n": 0}

    class DummyConn:
        def __enter__(self) -> Self:
            connects["n"] += 1
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_load(_conn: Any) -> dict[str, list[str]]:
        loads["n"] += 1
        return {"alias": [f"grade-{loads['n']}"]}

    monkeypatch.setattr("polymer_kb.query.retriever.connect", lambda _url: DummyConn())
    monkeypatch.setattr("polymer_kb.query.retriever.load_approved_alias_registry", fake_load)
    retriever = HybridRetriever(
        object(),
        lambda _texts: [[0.0]],
        database_url="postgresql://example.invalid/polymer",
        alias_cache_ttl_s=30.0,
    )
    first = retriever._resolve_aliases(None)
    second = retriever._resolve_aliases(None)
    assert first == second == {"alias": ["grade-1"]}
    assert loads["n"] == 1
    assert connects["n"] == 1

    retriever.clear_alias_cache()
    third = retriever._resolve_aliases(None)
    assert third == {"alias": ["grade-2"]}
    assert loads["n"] == 2

    assert retriever._alias_cache is not None
    retriever._alias_cache = (0.0, {"alias": ["stale"]})
    refreshed = retriever._resolve_aliases(None)
    assert refreshed == {"alias": ["grade-3"]}
    assert loads["n"] == 3
    assert connects["n"] == 3

    explicit = {"kept": ["Z"]}
    assert retriever._resolve_aliases(explicit) is explicit
    assert loads["n"] == 3

    retriever.conn = object()
    retriever._resolve_aliases(None)
    retriever._resolve_aliases(None)
    assert loads["n"] == 5
    assert connects["n"] == 3

    retriever.conn = None
    retriever.alias_cache_ttl_s = 0
    retriever._resolve_aliases(None)
    retriever._resolve_aliases(None)
    assert loads["n"] == 7
    assert connects["n"] == 5


def test_mode_a_renders_facts_without_calling_the_model() -> None:
    primary = _fact()
    other = _fact(
        grade="70G30HSL",
        prop="hdt",
        doc_id="doc-c",
        block_id="block-c",
        page=None,
        raw="250",
        conditions=_conditions(
            test_standard_raw=None,
            specimen_code=None,
            condition_state="conditioned",
            condition_temp_c=180.0,
            condition_humidity_pct=None,
            condition_load_mpa=1.8,
            condition_thickness_mm=None,
            condition_frequency_hz=50.0,
        ),
    )
    gated = _gated(
        [primary, other],
        cross_document_synthesis_warning=True,
        multi_condition_bucket_warning=True,
        multi_source_values=True,
    )
    answer = synthesize_grounded_answer(
        _response("A", gated=gated),
        synthesize_fn=_boom_synthesize,
    )
    assert answer.abstained is False
    text = answer.answer_text
    assert text == answer.structured_answer_text
    assert answer.mechanism_answer_text is None
    assert "comparison_grades=70G33L | 70G30HSL" in text
    assert "grade=70G33L property_name_std=tensile_strength" in text
    assert "grade=70G30HSL property_name_std=hdt" in text
    assert "raw_value_str=185" in text
    assert "raw_unit=MPa" in text
    assert "si_lower=185" in text
    assert "si_upper=190" in text
    assert "si_lower_inclusive=true" in text
    assert "si_upper_inclusive=false" in text
    assert "si_unit=MPa" in text
    assert "value_role=single" in text
    assert "trust_level=expert_verified" in text
    assert "doc_revision=v3" in text
    assert "condition_state=dry" in text
    assert "test_standard_raw=ISO 527" in text
    assert "specimen_code=1A" in text
    assert "condition_temp_c=23" in text
    assert "condition_humidity_pct=50" in text
    assert "condition_load_mpa=1.8" in text
    assert "condition_thickness_mm=4" in text
    assert "condition_frequency_hz=null" in text
    assert "[doc-a|block-a|p.4]" in text
    assert "[doc-c|block-c|p.0]" in text
    assert "condition_state=conditioned" in text
    assert "condition_frequency_hz=50" in text
    assert answer.warnings == [
        "cross_document_synthesis_warning",
        "multi_condition_bucket_warning",
        "multi_source_values",
    ]
    for warning in answer.warnings:
        assert f"NOTE: {warning}" in text
    assert len(answer.citations) == 2
    assert all(item.evidence_role == "gated_structured_fact" and item.verified for item in answer.citations)


@pytest.mark.parametrize(
    ("reason", "gated_abstained"),
    [("structured_parse_failed", False), ("empty_intersection", True)],
)
def test_mode_a_abstains_without_a_model_call(reason: str, gated_abstained: bool) -> None:
    gated = None
    if gated_abstained:
        gated = GatedQueryResult(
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
    answer = synthesize_grounded_answer(
        _response("A", abstained=True, reason=reason, gated=gated),
        synthesize_fn=_boom_synthesize,
    )
    assert answer.abstained is True
    assert answer.answer_text == ABSTAIN_TEXT
    assert answer.abstention_reason == reason
    assert answer.citations == []
    assert answer.structured_answer_text is None


def test_mode_b_verifies_citations_and_fails_closed() -> None:
    prose = _evidence()
    card = _evidence(
        chunk_id="card-9",
        chunk_kind="property_card",
        block_type="card",
        block_id="block-real",
        evidence_role="verified_property_card",
        can_promote_numbers_as_verified_fact=True,
        page_no=2,
    )
    seen: list[tuple[str, list[dict[str, Any]]]] = []

    def good(query: str, passages: Sequence[Mapping[str, Any]]) -> str:
        seen.append((query, [dict(item) for item in passages]))
        return "残炭成炭 [doc-b|block-b|p.3]. 卡片 [doc-b|card-9|p.2]."

    response = _response("B", mechanism=[prose, card], query="阻燃机理是什么？")
    answer = synthesize_grounded_answer(response, synthesize_fn=good)
    assert answer.abstained is False
    assert answer.mechanism_answer_text == answer.answer_text
    assert seen[0][0] == "阻燃机理是什么？"
    assert seen[0][1][0]["evidence_role"] == "literature_text"
    assert seen[0][1][1]["chunk_id"] == "card-9"
    assert [item.verified for item in answer.citations] == [True, True]
    assert answer.citations[1].evidence_role == "verified_property_card"
    assert answer.citations[1].block_id == "card-9"

    def mixed(query: str, passages: Sequence[Mapping[str, Any]]) -> str:
        return "见 [doc-b|block-b|p.3] 和 [missing|nope|p.9]."

    mixed_answer = synthesize_grounded_answer(response, synthesize_fn=mixed)
    assert mixed_answer.abstained is False
    assert [item.verified for item in mixed_answer.citations] == [True, False]

    def fabricated(query: str, passages: Sequence[Mapping[str, Any]]) -> str:
        return "编造 [missing|nope|p.9] 和 [other|gone|p.1]."

    closed = synthesize_grounded_answer(response, synthesize_fn=fabricated)
    assert closed.abstained is True
    assert closed.abstention_reason == "unverified_citations"
    assert closed.answer_text == ABSTAIN_TEXT
    assert closed.citations
    assert all(item.verified is False for item in closed.citations)

    def abstain(query: str, passages: Sequence[Mapping[str, Any]]) -> str:
        return ABSTAIN_TEXT

    empty = synthesize_grounded_answer(response, synthesize_fn=abstain)
    assert empty.abstained is True
    assert empty.abstention_reason == "insufficient_evidence"
    assert empty.answer_text == ABSTAIN_TEXT

    with pytest.raises(RuntimeError, match="synthesize_fn is required for Mode B/C"):
        synthesize_grounded_answer(response, synthesize_fn=None)

    no_hits = synthesize_grounded_answer(
        _response("B", abstained=True, reason="no_evidence"),
        synthesize_fn=_boom_synthesize,
    )
    assert no_hits.answer_text == ABSTAIN_TEXT
    assert no_hits.abstention_reason == "no_evidence"


def test_mode_c_keeps_structured_facts_apart_from_mechanism_text() -> None:
    gated = _gated([_fact()])
    mechanism = [_evidence()]
    response = _response("C", gated=gated, mechanism=mechanism)

    def good(query: str, passages: Sequence[Mapping[str, Any]]) -> str:
        return "Mechanism holds [doc-b|block-b|p.3]."

    answer = synthesize_grounded_answer(response, synthesize_fn=good)
    assert answer.abstained is False
    assert answer.answer_text.startswith(f"{STRUCTURED_HEADER}\n")
    split_at = answer.answer_text.index(f"\n\n{MECHANISM_HEADER}\n")
    structured, literature = answer.answer_text[:split_at], answer.answer_text[split_at:]
    assert "raw_value_str=185" in structured
    assert "[doc-a|block-a|p.4]" in structured
    assert "Mechanism holds" not in structured
    assert "Mechanism holds [doc-b|block-b|p.3]." in literature
    assert "raw_value_str=185" not in literature
    assert answer.structured_answer_text is not None
    assert "Mechanism holds" not in answer.structured_answer_text
    assert answer.mechanism_answer_text == "Mechanism holds [doc-b|block-b|p.3]."
    assert any(item.evidence_role == "gated_structured_fact" for item in answer.citations)
    assert any(item.evidence_role == "literature_text" and item.verified for item in answer.citations)

    def fail(query: str, passages: Sequence[Mapping[str, Any]]) -> str:
        return "Invented [missing|nope|p.8]."

    kept = synthesize_grounded_answer(response, synthesize_fn=fail)
    assert kept.abstained is False
    assert kept.mechanism_answer_text is None
    assert "raw_value_str=185" in (kept.structured_answer_text or "")
    assert NO_MECHANISM_NOTE in kept.answer_text
    assert "no_grounded_literature_mechanism" in kept.warnings
    assert all(item.evidence_role == "gated_structured_fact" for item in kept.citations)

    skipped = synthesize_grounded_answer(response, synthesize_fn=None)
    assert skipped.abstained is False
    assert skipped.mechanism_answer_text is None
    assert NO_MECHANISM_NOTE in skipped.answer_text

    refused = synthesize_grounded_answer(
        _response("C", abstained=True, reason="empty_intersection", gated=None, mechanism=mechanism),
        synthesize_fn=_boom_synthesize,
    )
    assert refused.abstained is True
    assert refused.answer_text == ABSTAIN_TEXT


def test_user_prompt_prints_three_part_citation_tags() -> None:
    prose = _passage(
        _evidence(
            doc_id="doc-lit",
            block_id="block-lit",
            chunk_id="chunk-lit",
            chunk_kind="parsed_chunk",
            page_no=5,
            evidence_role="literature_text",
            can_promote_numbers_as_verified_fact=False,
            header_context="阻燃机理",
            body_text="氮磷协同促进成炭",
            footnote_text="表注",
        )
    )
    card = _passage(
        _evidence(
            doc_id="doc-card",
            block_id="",
            chunk_id="card-9",
            chunk_kind="property_card",
            page_no=2,
            evidence_role="verified_property_card",
            can_promote_numbers_as_verified_fact=True,
            header_context="牌号卡",
            body_text="185 MPa",
            footnote_text="",
        )
    )
    prompt = _user_prompt("机理是什么？", [prose, card])
    assert prose["citation_tag"] == "[doc-lit|block-lit|p.5]"
    assert card["citation_tag"] == "[doc-card|card-9|p.2]"
    assert prompt.index("[doc-lit|block-lit|p.5]") < prompt.index("[doc-card|card-9|p.2]")
    assert "[doc-lit|block-lit|p.5] role=literature_text can_promote_numbers=false" in prompt
    assert (
        "[doc-card|card-9|p.2] role=verified_property_card can_promote_numbers=true" in prompt
    )
    assert "header: 阻燃机理" in prompt
    assert "body: 氮磷协同促进成炭" in prompt
    assert "footnote: 表注" in prompt
    assert "header: 牌号卡" in prompt
    assert "body: 185 MPa" in prompt

    minimal = [{"doc_id": "doc-b", "block_id": "block-b", "page_no": 3, "body_text": "char"}]
    fallback = _user_prompt("机理?", minimal)
    assert "[doc-b|block-b|p.3] role= can_promote_numbers=" in fallback
    assert "body: char" in fallback
    incomplete = _user_prompt("机理?", [{"body_text": "only text"}])
    assert '"body_text":"only text"' in incomplete


def test_dashscope_answer_synthesizer_is_cached_at_temperature_zero(tmp_path: Any) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        body = request.read().decode("utf-8")
        assert '"temperature":0' in body or '"temperature": 0' in body
        assert ABSTAIN_TEXT in body
        assert "raw_table_context" in body
        assert "[doc_id|block_id|p.N]" in body
        return _chat("grounded [doc-b|block-b|p.3]")

    with _client(tmp_path, handler) as client:
        synthesize = dashscope_answer_synthesizer(client)
        passages = [{"doc_id": "doc-b", "block_id": "block-b", "page_no": 3, "body_text": "char"}]
        first = synthesize("机理?", passages)
        second = synthesize("机理?", passages)
    assert first == second == "grounded [doc-b|block-b|p.3]"
    assert calls["n"] == 1


def test_resolve_material_entity_uses_one_connection() -> None:
    service = _CountingService(_Conn())
    missed = service.resolve_material_entity("   ")
    assert missed.matches == []
    assert service.entries == 0
    found = service.resolve_material_entity("ABC")
    assert service.entries == 1
    assert [item.canonical_grade for item in found.matches] == ["ABC"]
    assert any("entity_relations" in sql for sql in service._conn.statements)


def test_service_close_releases_owned_resources_only(tmp_path: Any) -> None:
    store = _ReadyStore()
    client = DashScopeClient(
        tmp_path,
        api_key="k",
        transport=httpx.MockTransport(lambda _request: _chat()),
    )
    retriever = HybridRetriever(store, lambda _texts: [[0.0]])
    retriever._owned_dashscope_client = client
    service = PolymerKBService(retriever_factory=lambda: retriever)
    assert service._require_retriever() is retriever
    service.close()
    service.close()
    assert store.closed is True
    assert client._closed is True

    injected_store = _ReadyStore()
    injected = HybridRetriever(injected_store, lambda _texts: [[0.0]])
    conn = _Conn()
    untouched = PolymerKBService(conn=conn, retriever=injected)
    assert untouched._require_retriever() is injected
    untouched.close()
    assert injected_store.closed is False
    assert conn.closed is False


def test_answer_api_readyz_healthz_and_mcp_tool_count(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    def synthesize(query: str, passages: Sequence[Mapping[str, Any]]) -> str:
        calls["n"] += 1
        return "should not run"

    gated = _gated(
        [_fact(), _fact(grade="70G30HSL", prop="hdt", doc_id="doc-c", block_id="block-c", page=2)],
        cross_document_synthesis_warning=True,
        multi_condition_bucket_warning=True,
    )
    mode_a = _FakeRetriever(_response("A", gated=gated))
    service = PolymerKBService(retriever=mode_a, synthesize_fn=synthesize)  # type: ignore[arg-type]
    with TestClient(create_app(service)) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"status": "ok", "service": "polymer-kb"}
        answered = client.post("/api/v1/answer", json={"query": "比较两支牌号的强度"})
        assert answered.status_code == 200
        body = answered.json()
        assert body["abstained"] is False
        assert body["route"]["mode"] == "A"
        assert "[doc-a|block-a|p.4]" in body["answer_text"]
        assert "70G30HSL" in body["answer_text"]
        assert "cross_document_synthesis_warning" in body["warnings"]
        assert "multi_condition_bucket_warning" in body["warnings"]
        assert body["query_response"]["gated_structured_facts"]["rows"]
        assert calls["n"] == 0
        assert mode_a.queries == 1
        invalid = client.post("/api/v1/answer", json={})
        assert invalid.status_code == 422

    mode_b = _FakeRetriever(
        _response("B", mechanism=[_evidence()], query="阻燃机理是什么？")
    )

    def fabricate(query: str, passages: Sequence[Mapping[str, Any]]) -> str:
        calls["n"] += 1
        return "Invented [missing|nope|p.9]."

    b_service = PolymerKBService(retriever=mode_b, synthesize_fn=fabricate)  # type: ignore[arg-type]
    with TestClient(create_app(b_service)) as client:
        closed = client.post("/api/v1/answer", json={"query": "阻燃机理是什么？"})
    assert closed.status_code == 200
    payload = closed.json()
    assert payload["abstained"] is True
    assert payload["abstention_reason"] == "unverified_citations"
    assert payload["answer_text"] == ABSTAIN_TEXT
    assert payload["query_response"]["abstained"] is False
    assert calls["n"] == 1

    mode_c = _FakeRetriever(_response("C", gated=_gated([_fact()]), mechanism=[_evidence()]))

    def mechanism(query: str, passages: Sequence[Mapping[str, Any]]) -> str:
        return "Mechanism holds [doc-b|block-b|p.3]."

    c_service = PolymerKBService(retriever=mode_c, synthesize_fn=mechanism)  # type: ignore[arg-type]
    with TestClient(create_app(c_service)) as client:
        separated = client.post("/api/v1/answer", json={"query": "强度和机理"})
    text = separated.json()["answer_text"]
    assert text.index(STRUCTURED_HEADER) < text.index(MECHANISM_HEADER)
    assert "raw_value_str=185" in text.split(MECHANISM_HEADER, 1)[0]
    assert "Mechanism holds" in text.split(MECHANISM_HEADER, 1)[1]

    ready_conn = _Conn(
        row={
            "documents_ready": 4,
            "active_blocks": 9,
            "searchable_properties": 6,
            "outbox_pending": 1,
        }
    )
    ready_service = PolymerKBService(
        conn=ready_conn,
        retriever=_FakeRetriever(_response("B")),  # type: ignore[arg-type]
    )
    with TestClient(create_app(ready_service)) as client:
        ready = client.get("/readyz")
    assert ready.status_code == 200
    ready_body = ready.json()
    assert ready_body["status"] == "ready"
    assert ready_body["postgres_ok"] is True
    assert ready_body["index_ok"] is True
    assert ready_body["documents_ready"] == 4
    assert ready_body["active_blocks"] == 9
    assert ready_body["searchable_properties"] == 6
    assert ready_body["outbox_pending"] == 1
    assert ready_body["retrieval_backend"] == get_settings().retrieval_backend

    settings = get_settings()
    token = "sk-opt2-ready-secret"
    bad = _Conn(
        error=RuntimeError(f"connect failed Bearer {token} password={settings.pg_password}")
    )
    degraded = PolymerKBService(
        conn=bad,
        retriever=_FakeRetriever(_response("B")),  # type: ignore[arg-type]
    )
    with TestClient(create_app(degraded)) as client:
        liveness = client.get("/healthz")
        assert liveness.status_code == 200
        assert bad.cursors == 0
        not_ready = client.get("/readyz")
    assert not_ready.status_code == 503
    detail = not_ready.json()
    assert detail["status"] == "degraded"
    assert detail["postgres_ok"] is False
    assert detail["index_ok"] is True
    assert token not in not_ready.text
    if settings.pg_password:
        assert settings.pg_password not in not_ready.text
    assert "Bearer [REDACTED]" in (detail["detail"] or "")
    assert bad.cursors == 1

    built = {"n": 0}

    def forbid_client(*_args: Any, **_kwargs: Any) -> Any:
        built["n"] += 1
        raise AssertionError("Mode A must not construct DashScopeClient")

    monkeypatch.setattr("polymer_kb.api.service.DashScopeClient", forbid_client)
    lazy = PolymerKBService(
        retriever=_FakeRetriever(_response("A", gated=_gated([_fact()])))  # type: ignore[arg-type]
    )
    lazy_answer = lazy.answer_query(AnswerRequest(query="强度"))
    assert lazy_answer.abstained is False
    assert built["n"] == 0

    closed_flags: list[str] = []

    class SpyService(PolymerKBService):
        def close(self) -> None:
            closed_flags.append("closed")
            super().close()

    monkeypatch.setattr(sys.modules["polymer_kb.api.app"], "PolymerKBService", SpyService)
    with TestClient(create_app()) as client:
        assert client.get("/healthz").status_code == 200
    assert closed_flags == ["closed"]

    injected = PolymerKBService()
    injected_calls = {"n": 0}

    def mark_closed() -> None:
        injected_calls["n"] += 1

    injected.close = mark_closed  # type: ignore[method-assign]
    with TestClient(create_app(injected)) as client:
        assert client.get("/healthz").status_code == 200
    assert injected_calls["n"] == 0

    tools = asyncio.run(create_mcp_server().list_tools())
    names = sorted(tool.name for tool in tools)
    assert names == [
        "get_evidence_source",
        "query_structured_properties",
        "resolve_material_entity",
        "search_literature_evidence",
    ]
    assert len(tools) == 4
