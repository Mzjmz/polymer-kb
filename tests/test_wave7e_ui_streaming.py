"""Regression tests for retired fallback console & 15-path OpenAPI contract (Wave 7E -> Stage 11.2)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from polymer_kb.api.app import create_app
from polymer_kb.api.ui import render_web_ui_html

_EXPECTED_OPENAPI_PATHS = {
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


def test_wave7e_ui_retired_fallback_and_security_redlines() -> None:
    page = render_web_ui_html(
        title='<script>alert("xss")</script>',
        active_profile="v1",
        db_name="polymer_kb",
        collection_name="polymer_knowledge_chunks",
    )
    assert len(page.encode("utf-8")) < 8192
    assert "<script" not in page.lower()
    assert '&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;' in page

    for marker in (
        "Profile v1",
        "DB polymer_kb",
        "Collection polymer_knowledge_chunks",
        "web/dist",
        "npm run build",
        'href="/docs"',
        'href="/healthz"',
        'href="/readyz"',
    ):
        assert marker in page, f"Missing fallback marker in ui.py: {marker}"

    for forbidden in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "http://",
        "https://",
        "localStorage",
        "sessionStorage",
        "fonts.googleapis",
        "unpkg.com",
        "jsdelivr",
    ):
        assert forbidden not in page, f"Forbidden token in ui.py: {forbidden}"

    ui_source = Path(__file__).resolve().parents[1] / "src" / "polymer_kb" / "api" / "ui.py"
    source_text = ui_source.read_text(encoding="utf-8")
    assert len(source_text.encode("utf-8")) < 8192
    assert "import awr" not in source_text
    assert "from awr" not in source_text


def test_wave7e_ui_legacy_console_route_and_openapi_15_paths() -> None:
    app = create_app(web_dist_dir=None)
    client = TestClient(app)

    root = client.get("/")
    assert root.status_code == 200
    assert "text/html" in root.headers.get("content-type", "")
    assert "Polymer-KB 知识库控制台" in root.text
    assert "web/dist" in root.text
    assert "<script" not in root.text.lower()

    schema = client.get("/openapi.json")
    assert schema.status_code == 200
    paths = set(schema.json()["paths"])
    assert len(paths) == 15
    assert paths == _EXPECTED_OPENAPI_PATHS
