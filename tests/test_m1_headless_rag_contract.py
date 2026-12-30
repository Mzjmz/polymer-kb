"""M1 Headless Pure-RAG contract guard tests.

Ensures frontend assets, inline UI fallback, SPA/browser-OIDC routes, and related
settings/CI jobs stay completely removed while preserving all core RAG, PDF
page-image, upload, review, OpenAPI v2.0 (12 paths), and FastMCP (4 tools) contracts.
"""

from __future__ import annotations

import ast
import asyncio
import re
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal
from polymer_kb.api.service import PolymerKBService

ROOT = Path(__file__).resolve().parents[1]

_REMOVED_ROUTES = (
    "/",
    "/explorer",
    "/workbench",
    "/catalog",
    "/integrations",
    "/assets/index.js",
    "/api/v1/auth/oidc-config",
)

_EXPECTED_PUBLIC_OPENAPI_PATHS = frozenset(
    {
        "/healthz",
        "/readyz",
        "/api/v1/entities/resolve",
        "/api/v1/query/properties",
        "/api/v1/query",
        "/api/v1/answer",
        "/api/v1/search/literature",
        "/api/v1/evidence/{block_id}",
        "/api/v1/documents/{doc_id}/revisions",
        "/api/v1/catalog/overview",
        "/api/v1/catalog/documents",
        "/api/v1/catalog/grades",
    }
)

_REQUIRED_CORE_ROUTES = (
    "/api/v1/evidence/{block_id}/page-image",
    "/api/v1/documents/upload",
    "/api/v1/review/queue",
)

_FORBIDDEN_SRC_TOKENS = (
    "polymer_kb.api.ui",
    "gateway_web_dist_dir",
    "gateway_oidc_browser_",
)


def test_frontend_directories_and_inline_ui_absent() -> None:
    assert not (ROOT / "web").exists(), "web/ directory must remain removed"
    assert not (ROOT / "src" / "polymer_kb" / "api" / "ui.py").exists(), (
        "src/polymer_kb/api/ui.py must remain removed"
    )
    assert not (ROOT / "node_modules").exists(), "root node_modules/ must remain removed"


_FORBIDDEN_HEAVY_ROOT_IMPORTS = frozenset({"awr", "scipy", "sklearn", "cryptography"})


def _collect_imported_modules(tree: ast.AST) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def test_src_has_zero_frontend_or_oidc_browser_references() -> None:
    src_root = ROOT / "src"
    py_files = sorted(src_root.rglob("*.py"))
    assert py_files

    offenders: list[str] = []
    for path in py_files:
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        for mod in _collect_imported_modules(tree):
            if mod == "polymer_kb.api.ui" or mod.startswith("polymer_kb.api.ui."):
                offenders.append(f"{path.relative_to(ROOT)} imports {mod!r}")
        for token in _FORBIDDEN_SRC_TOKENS:
            if token in text:
                offenders.append(f"{path.relative_to(ROOT)} contains {token!r}")

    assert offenders == [], f"Unexpected frontend references in src/: {offenders}"


def test_removed_spa_and_oidc_browser_routes_return_404() -> None:
    app = create_app(PolymerKBService(), auth_policy=AuthPolicy(mode="none"))
    with TestClient(app) as client:
        for route in _REMOVED_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 404, f"{route} returned {resp.status_code}, expected 404"


def test_removed_routes_require_auth_in_api_key_mode_while_healthz_exempt() -> None:
    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-reader": AuthPrincipal(
                caller_id="reader",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            )
        },
    )
    app = create_app(PolymerKBService(), auth_policy=policy)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/").status_code == 401
        assert client.get("/api/v1/auth/oidc-config").status_code == 401


def test_core_headless_endpoints_openapi_12_and_required_routes() -> None:
    class _ZeroIoProbe:
        def __init__(self) -> None:
            self.calls = 0

        def cursor(self) -> None:
            self.calls += 1
            raise AssertionError("/healthz must stay zero-IO")

        def close(self) -> None:
            self.calls += 1

    probe = _ZeroIoProbe()
    app = create_app(
        PolymerKBService(conn=probe),
        auth_policy=AuthPolicy(mode="none"),
        enable_openai_compat=True,
    )
    registered_paths = {getattr(route, "path", None) for route in app.routes}
    for removed in (
        "/",
        "/explorer",
        "/workbench",
        "/catalog",
        "/integrations",
        "/assets/{asset_path:path}",
        "/api/v1/auth/oidc-config",
    ):
        assert removed not in registered_paths, f"Removed route still registered: {removed!r}"

    with TestClient(app) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"status": "ok", "service": "polymer-kb"}
        assert probe.calls == 0

        me = client.get("/api/v1/auth/me")
        assert me.status_code == 200

        openapi = client.get("/openapi.json")
        assert openapi.status_code == 200
        spec = openapi.json()
        assert spec["info"]["version"] == "2.0.0"
        pub_paths = set(spec["paths"])
        assert len(pub_paths) == 12
        assert pub_paths == _EXPECTED_PUBLIC_OPENAPI_PATHS

        full_openapi = client.get("/openapi-full.json")
        assert full_openapi.status_code == 200
        full_spec_paths = full_openapi.json()["paths"]
        full_paths = set(full_spec_paths)
        assert len(full_paths) == 25
        op_count = sum(
            1
            for methods in full_spec_paths.values()
            for method in methods
            if method.lower() in {"get", "post", "put", "patch", "delete", "options", "head", "trace"}
        )
        assert op_count == 25
        for required in _REQUIRED_CORE_ROUTES:
            assert required in full_paths, f"Missing required route {required!r}"
        assert "/api/v1/auth/oidc-config" not in full_paths
        assert "/api/v1/projects" not in full_paths
        assert "/api/v1/feedback" not in full_paths


def test_fastmcp_keeps_exact_four_tools() -> None:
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


def test_dockerfile_and_ci_enforce_headless_redlines() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert not re.search(r"^\s*FROM\s+node:", dockerfile, re.MULTILINE | re.IGNORECASE)
    assert "node:" not in dockerfile.lower()
    assert "web-builder" not in dockerfile
    assert "GATEWAY_WEB_DIST_DIR" not in dockerfile

    ci_raw = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    ci_doc = yaml.safe_load(ci_raw)
    assert isinstance(ci_doc, dict)
    assert "web-typecheck-test-build" not in ci_doc.get("jobs", {})
    assert 'not Path("web").exists()' in ci_raw
    assert 'not Path("src/polymer_kb/api/ui.py").exists()' in ci_raw


def test_core_api_modules_avoid_forbidden_heavy_imports() -> None:
    for rel in (
        "src/polymer_kb/config.py",
        "src/polymer_kb/api/auth.py",
        "src/polymer_kb/api/schemas.py",
        "src/polymer_kb/api/app.py",
    ):
        src_path = ROOT / rel
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=rel)
        for mod in _collect_imported_modules(tree):
            root_mod = mod.split(".", 1)[0]
            assert root_mod not in _FORBIDDEN_HEAVY_ROOT_IMPORTS, (
                f"Forbidden import {mod!r} in {rel}"
            )
            assert mod != "polymer_kb.api.ui" and not mod.startswith("polymer_kb.api.ui."), (
                f"Forbidden UI import {mod!r} in {rel}"
            )
