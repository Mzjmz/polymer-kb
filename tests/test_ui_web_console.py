"""Offline checks for the built-in browser Q&A console."""

from __future__ import annotations

import asyncio
import sys

import pytest
from fastapi.testclient import TestClient

from polymer_kb.api.app import create_app
from polymer_kb.api.service import PolymerKBService
from polymer_kb.api.ui import render_web_ui_html
from polymer_kb.config import get_settings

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
    assert '<details id="advanced">' in body
    assert "<details id=\"advanced\" open>" not in body
    for example in _EXAMPLES:
        assert example in body
    for marker in _CDN_MARKERS:
        assert marker not in body
    assert "innerHTML" not in body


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
