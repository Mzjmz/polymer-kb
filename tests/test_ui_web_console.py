"""Offline checks for the built-in browser Q&A console."""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from typing import Any, Self

import pytest
from fastapi.testclient import TestClient

from polymer_kb.api.app import create_app
from polymer_kb.api.schemas import AnswerRequest
from polymer_kb.api.service import PolymerKBService
from polymer_kb.api.ui import render_web_ui_html
from polymer_kb.config import get_settings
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

_EXAMPLES = (
    "Zytel 70G33L 的干态拉伸强度是多少？",
    "筛选干态拉伸强度不低于 150 MPa 且热变形温度高于 200 °C 的 PA66 牌号",
    "为什么聚乳酸在水热条件下会发生全量解聚？",
    "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释玻纤增强机理",
    "PVC tensile strength >= 50 MPa",
)

_CDN_MARKERS = (
    "https://cdn",
    "http://cdn",
    "fonts.googleapis",
    "unpkg.com",
    "jsdelivr",
    "https://",
    "http://",
)


def test_get_root_renders_self_contained_console() -> None:
    database = get_settings().pg_database
    with TestClient(create_app(PolymerKBService())) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    body = response.text
    assert "Polymer-KB 知识库问答台" in body
    assert "Profile v1" in body
    assert f"DB {database}" in body
    assert "Collection polymer_knowledge_chunks" in body
    assert "/api/v1/answer" in body
    assert "/api/v1/evidence/" in body
    assert "/readyz" in body
    assert 'href="/docs"' in body
    assert 'value="E4b" selected' in body
    assert 'id="caller-scope" type="text" value="public"' in body
    assert 'id="top-k" type="number" min="1" max="20" step="1" value="5"' in body
    assert 'id="allow-cross" type="checkbox"' in body
    assert 'id="verifyAnswer" type="checkbox" checked' in body
    assert 'id="tab-qa"' in body
    assert 'id="tab-exp"' in body
    assert 'id="expProjectCode"' in body
    assert 'id="expLoadBtn"' in body
    assert 'id="expAdviseForm"' in body
    assert 'id="expIncludeLit"' in body
    assert "/api/v1/projects/" in body
    assert "二阶段忠实度核验（关闭进入快速模式）" in body
    assert 'id="fast-mode-badge"' in body
    assert "快速模式" in body
    assert '<link rel="icon" href="data:image/svg+xml,' in body
    assert '<details id="advanced">' in body
    assert "<details id=\"advanced\" open>" not in body
    for example in _EXAMPLES:
        assert example in body
    for marker in _CDN_MARKERS:
        assert marker not in body
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert sink not in body


def test_console_does_not_embed_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    password = "pw-sentinel-ui-console-9f3a2c"
    api_key = "sk-sentinel-ui-console-9f3a2c"
    mineru_key = "mineru-sentinel-ui-console-9f3a2c"
    monkeypatch.setenv("PG_PASSWORD", password)
    monkeypatch.setenv("DASHSCOPE_API_KEY", api_key)
    monkeypatch.setenv("MINERU_API_KEY", mineru_key)
    monkeypatch.setenv("MILVUS_URI", "http://secret-milvus.example:19530")
    get_settings.cache_clear()
    try:
        with TestClient(create_app(PolymerKBService())) as client:
            body = client.get("/").text
        settings = get_settings()
        assert password not in body
        assert api_key not in body
        assert mineru_key not in body
        assert "secret-milvus.example" not in body
        assert "postgresql://" not in body
        if settings.database_url:
            assert settings.database_url not in body
        if settings.pg_password:
            assert settings.pg_password not in body
        if settings.dashscope_api_key:
            assert settings.dashscope_api_key not in body
        if settings.mineru_api_key:
            assert settings.mineru_api_key not in body
        if settings.dashscope_base_url:
            assert settings.dashscope_base_url not in body
        if settings.mineru_api_base_url:
            assert settings.mineru_api_base_url not in body
        for marker in _CDN_MARKERS:
            assert marker not in body
    finally:
        get_settings.cache_clear()


def test_render_web_ui_html_escapes_interpolated_text() -> None:
    page = render_web_ui_html(
        title="<script>alert(1)</script>",
        active_profile='v1" onload="x',
        db_name="a<b",
        collection_name="c&d",
    )

    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "v1&quot; onload=&quot;x" in page
    assert "a&lt;b" in page
    assert "c&amp;d" in page
    assert page.count("&lt;script&gt;alert(1)&lt;/script&gt;") >= 2


def test_custom_labels_do_not_open_databases(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbid_settings() -> None:
        raise AssertionError("get_settings should not run when UI labels are explicit")

    monkeypatch.setattr("polymer_kb.config.get_settings", forbid_settings)

    def forbid_connect(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("database connect")

    for module_name in ("psycopg", "psycopg2", "pymilvus"):
        module = sys.modules.get(module_name)
        connect = getattr(module, "connect", None) if module is not None else None
        if connect is not None:
            monkeypatch.setattr(module, "connect", forbid_connect)

    service = PolymerKBService()
    app = create_app(
        service,
        ui_profile="stress100",
        ui_db_name="polymer_kb_stress100",
        ui_collection_name="polymer_knowledge_chunks_stress100",
    )
    with TestClient(app) as client:
        page = client.get("/")
        health = client.get("/healthz")

    assert page.status_code == 200
    assert "Profile stress100" in page.text
    assert "DB polymer_kb_stress100" in page.text
    assert "Collection polymer_knowledge_chunks_stress100" in page.text
    assert health.status_code == 200
    assert health.json() == {"status": "ok", "service": "polymer-kb"}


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


def test_ui_markdown_citation_helpers_and_js_syntax(tmp_path: Any) -> None:
    page = render_web_ui_html()
    assert "function shortFileName(" in page
    assert "function buildFileNameMap(" in page
    assert "function appendFormattedText(" in page
    assert 'document.createElement("strong")' in page
    assert 'document.createElement("ul")' in page
    assert 'document.createElement("li")' in page
    assert "verify_answer: options.verifyAnswer" in page
    assert "replace(/\\.pdf$/i, \"\")" in page
    assert "cleaned.slice(0, 23)" in page

    match = re.search(r"<script>\s*(.*?)\s*</script>", page, re.DOTALL)
    assert match is not None
    script_text = match.group(1)
    node = shutil.which("node")
    if node is not None:
        js_path = tmp_path / "ui_console.js"
        js_path.write_text(script_text, encoding="utf-8")
        proc = subprocess.run(
            [node, "--check", str(js_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout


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
