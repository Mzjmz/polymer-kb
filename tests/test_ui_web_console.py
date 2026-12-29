"""Offline checks for backend answer verification, citations, healthz, and MCP count."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any, Self

import pytest
from fastapi.testclient import TestClient

from polymer_kb.api.app import create_app
from polymer_kb.api.schemas import AnswerRequest
from polymer_kb.api.service import PolymerKBService
from polymer_kb.query.retriever import EvidenceItem, QueryResponse
from polymer_kb.query.router import RouteDecision

_REST_PATHS = {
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

def test_healthz_stays_zero_io_and_openapi_omits_console() -> None:
    class CursorProbe:
        def __init__(self) -> None:
            self.calls = 0

        def cursor(self) -> None:
            self.calls += 1
            raise AssertionError("healthz opened a cursor")

        def close(self) -> None:
            self.calls += 1

    probe = CursorProbe()
    with TestClient(create_app(PolymerKBService(conn=probe))) as client:
        health = client.get("/healthz")
        schema = client.get("/openapi.json")

    assert health.status_code == 200
    assert health.json() == {"status": "ok", "service": "polymer-kb"}
    assert probe.calls == 0
    assert schema.status_code == 200
    assert set(schema.json()["paths"]) == _REST_PATHS
    assert "/" not in schema.json()["paths"]


def test_fastmcp_tool_count_stays_four() -> None:
    pytest.importorskip("fastmcp")
    from polymer_kb.mcp.server import create_mcp_server

    tools = asyncio.run(create_mcp_server().list_tools())
    assert len(tools) == 4
    assert sorted(tool.name for tool in tools) == [
        "get_evidence_source",
        "query_structured_properties",
        "resolve_material_entity",
        "search_literature_evidence",
    ]


def _mode_b_response(*, doc_ids: tuple[str, ...] = ("doc-1",)) -> QueryResponse:
    items = [
        EvidenceItem(
            chunk_id=f"blk-{idx}",
            chunk_kind="parsed_chunk",
            block_type="text",
            evidence_role="literature_text",
            can_promote_numbers_as_verified_fact=False,
            doc_id=doc_id,
            block_id=f"blk-{idx}",
            doc_type="PAPER",
            polymer_family="PA66",
            canonical_grade="",
            page_no=idx + 1,
            bbox_json="[]",
            trust_level="model_extracted",
            scope_tag="public",
            header_context="机理",
            body_text=f"evidence {idx}",
            footnote_text="",
            searchable_text=f"evidence {idx}",
            retrieval_score=0.9,
            rerank_score=0.95,
            channels=("bm25",),
        )
        for idx, doc_id in enumerate(doc_ids)
    ]
    return QueryResponse(
        query="玻璃纤维如何影响力学性能？",
        route=RouteDecision(
            mode="B",
            triggered_mode_a=False,
            trigger_reasons=(),
            has_mechanism_intent=True,
            routing_enabled=True,
        ),
        abstained=False,
        abstention_reason=None,
        gated_structured_facts=None,
        supplementary_context=[],
        mechanism_context=items,
    )


class _FakeRetriever:
    def __init__(self, response: QueryResponse, *, database_url: str | None = None) -> None:
        self.response = response
        self.database_url = database_url

    def query(self, _query_text: str, **_kwargs: Any) -> QueryResponse:
        return self.response


def test_verify_answer_request_override(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbid_client(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("offline test must not construct DashScopeClient")

    monkeypatch.setattr("polymer_kb.api.service.DashScopeClient", forbid_client)
    response = _mode_b_response(doc_ids=("doc-1",))

    def draft(_query: str, _passages: Sequence[Mapping[str, Any]]) -> str:
        return "初稿结论 [doc-1|blk-0|p.1]。"

    calls: list[str] = []

    def verifier(_query: str, _passages: Sequence[Mapping[str, Any]], text: str) -> str:
        calls.append(text)
        return "核验后结论 [doc-1|blk-0|p.1]。"

    service = PolymerKBService(
        retriever=_FakeRetriever(response),  # type: ignore[arg-type]
        synthesize_fn=draft,
        answer_verifier=verifier,
        enable_answer_verification=True,
    )

    fast = service.answer_query(AnswerRequest(query="q", verify_answer=False))
    assert fast.answer_text == "初稿结论 [doc-1|blk-0|p.1]。"
    assert calls == []

    default = service.answer_query(AnswerRequest(query="q", verify_answer=None))
    assert default.answer_text == "核验后结论 [doc-1|blk-0|p.1]。"
    assert len(calls) == 1

    forced = service.answer_query(AnswerRequest(query="q", verify_answer=True))
    assert forced.answer_text == "核验后结论 [doc-1|blk-0|p.1]。"
    assert len(calls) == 2

    assert service._resolve_answer_verifier(verify_override=False) is None
    assert service._resolve_answer_verifier(verify_override=True) is verifier

    stub_only = PolymerKBService(
        retriever=_FakeRetriever(response),  # type: ignore[arg-type]
        synthesize_fn=draft,
        enable_answer_verification=False,
    )
    assert stub_only._resolve_answer_verifier(verify_override=True) is None


class _BatchDocCursor:
    def __init__(self, conn: _BatchDocConn) -> None:
        self.conn = conn

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any]) -> None:
        self.conn.calls.append((sql, dict(params)))

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self.conn.rows)


class _BatchDocConn:
    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        *,
        error: BaseException | None = None,
    ) -> None:
        self.rows = rows or []
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def cursor(self, row_factory: Any = None) -> _BatchDocCursor:
        if self.error is not None:
            raise self.error
        return _BatchDocCursor(self)


def test_answer_citations_batch_enrich_file_name_and_degrade_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = _mode_b_response(doc_ids=("doc-1", "doc-2", "doc-1"))

    def draft(_query: str, _passages: Sequence[Mapping[str, Any]]) -> str:
        return "结论A [doc-1|blk-0|p.1]；结论B [doc-2|blk-1|p.2]；补充 [doc-1|blk-2|p.3]。"

    conn = _BatchDocConn(
        rows=[
            {"doc_id": "doc-1", "file_name": "PA66_Glass_Fiber_Review.pdf"},
            {"doc_id": "doc-2", "file_name": None},
        ]
    )
    service = PolymerKBService(
        conn=conn,
        retriever=_FakeRetriever(response),  # type: ignore[arg-type]
        synthesize_fn=draft,
    )
    answer = service.answer_query(
        AnswerRequest(query="q", caller_scope_filter="internal")
    )
    assert len(conn.calls) == 1
    sql, params = conn.calls[0]
    assert "FROM raw_documents" in sql
    assert "doc_id = ANY" in sql
    assert params == {"doc_ids": ["doc-1", "doc-2"], "scope": "internal"}
    assert [(c.doc_id, c.block_id, c.file_name) for c in answer.citations] == [
        ("doc-1", "blk-0", "PA66_Glass_Fiber_Review.pdf"),
        ("doc-2", "blk-1", None),
        ("doc-1", "blk-2", "PA66_Glass_Fiber_Review.pdf"),
    ]

    broken = PolymerKBService(
        conn=_BatchDocConn(error=RuntimeError("db offline")),
        retriever=_FakeRetriever(response),  # type: ignore[arg-type]
        synthesize_fn=draft,
    )
    degraded = broken.answer_query(AnswerRequest(query="q"))
    assert all(c.file_name is None for c in degraded.citations)

    def forbid_connect(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("offline fake retriever must not open PostgreSQL")

    monkeypatch.setattr("polymer_kb.api.service.connect", forbid_connect)
    offline = PolymerKBService(
        retriever=_FakeRetriever(response),  # type: ignore[arg-type]
        synthesize_fn=draft,
    )
    offline_answer = offline.answer_query(AnswerRequest(query="q"))
    assert all(c.file_name is None for c in offline_answer.citations)
