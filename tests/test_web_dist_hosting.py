"""Offline tests for FastAPI SPA hosting and static asset security (GW-04)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import polymer_kb.cli as cli_mod
from polymer_kb.api.app import _DEFAULT_WEB_DIST_DIR, create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal
from polymer_kb.api.service import PolymerKBService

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

_SPA_ROUTES = ("/", "/explorer", "/workbench", "/catalog", "/integrations")
_SPA_HTML = "<!doctype html><html><body><div id=\"root\">Polymer Portal SPA</div></body></html>"
_JS_BODY = "console.log('polymer-spa-ok');\n"
_CSS_BODY = "body { color: #111; }\n"


def _build_fake_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text(_SPA_HTML, encoding="utf-8", newline="\n")
    (assets / "app-abc123.js").write_text(_JS_BODY, encoding="utf-8", newline="\n")
    (assets / "style-def456.css").write_text(_CSS_BODY, encoding="utf-8", newline="\n")
    (dist / "secret.txt").write_text("TOP_SECRET_DIST_FILE", encoding="utf-8", newline="\n")
    (tmp_path / "outside.txt").write_text("OUTSIDE_WORKSPACE_SECRET", encoding="utf-8", newline="\n")
    return dist


def _api_key_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-valid-reader": AuthPrincipal(
                caller_id="reader_1",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            )
        },
    )


def _assert_security_headers(resp: Any) -> None:
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("x-frame-options") == "DENY"
    assert resp.headers.get("referrer-policy") == "same-origin"
    assert resp.headers.get("x-request-id")


def test_spa_routes_and_immutable_assets_served_from_web_dist(tmp_path: Path) -> None:
    dist = _build_fake_dist(tmp_path)
    app = create_app(PolymerKBService(), web_dist_dir=dist)
    assert app.state.web_dist_dir == dist

    with TestClient(app) as client:
        for route in _SPA_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 200, route
            assert resp.headers["content-type"] == "text/html; charset=utf-8"
            assert resp.headers["cache-control"] == "no-cache"
            assert resp.text == _SPA_HTML
            _assert_security_headers(resp)

        js_resp = client.get("/assets/app-abc123.js")
        assert js_resp.status_code == 200
        assert js_resp.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert js_resp.text == _JS_BODY
        assert "javascript" in js_resp.headers["content-type"].lower()
        _assert_security_headers(js_resp)

        css_resp = client.get("/assets/style-def456.css")
        assert css_resp.status_code == 200
        assert css_resp.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert css_resp.text == _CSS_BODY
        assert "css" in css_resp.headers["content-type"].lower()
        _assert_security_headers(css_resp)


def test_assets_reject_path_traversal_and_missing_files(tmp_path: Path) -> None:
    dist = _build_fake_dist(tmp_path)
    app = create_app(PolymerKBService(), web_dist_dir=dist)

    traversal_paths = (
        "/assets/../secret.txt",
        "/assets/%2e%2e/secret.txt",
        "/assets/..%5csecret.txt",
        "/assets/../../outside.txt",
        "/assets/missing.js",
    )
    with TestClient(app) as client:
        for path in traversal_paths:
            resp = client.get(path)
            assert resp.status_code == 404, f"{path} returned {resp.status_code}"
            assert "TOP_SECRET_DIST_FILE" not in resp.text
            assert "OUTSIDE_WORKSPACE_SECRET" not in resp.text


def test_assets_direct_handler_rejects_null_and_backslash_segments(tmp_path: Path) -> None:
    dist = _build_fake_dist(tmp_path)
    app = create_app(PolymerKBService(), web_dist_dir=dist)
    asset_endpoint = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", None) == "/assets/{asset_path:path}"
    )

    from fastapi import HTTPException

    for bad in ("", "/app-abc123.js", "a\x00.js", "sub\\app.js", "../secret.txt", "./app.js"):
        with pytest.raises(HTTPException) as exc_info:
            asset_endpoint(bad)
        assert exc_info.value.status_code == 404


def test_assets_and_index_reject_symlink_escape(tmp_path: Path) -> None:
    dist = _build_fake_dist(tmp_path)
    outside_secret = tmp_path / "outside.txt"

    escaped_asset = dist / "assets" / "leak.js"
    try:
        os.symlink(outside_secret, escaped_asset)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable on this platform/privilege level: {exc}")

    app = create_app(PolymerKBService(), web_dist_dir=dist)
    with TestClient(app) as client:
        resp = client.get("/assets/leak.js")
        assert resp.status_code == 404
        assert "OUTSIDE_WORKSPACE_SECRET" not in resp.text

    # Also verify an escaped index.html falls back to legacy console instead of leaking.
    (dist / "index.html").unlink()
    os.symlink(outside_secret, dist / "index.html")
    with TestClient(app) as client:
        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert "OUTSIDE_WORKSPACE_SECRET" not in root_resp.text
        assert "Polymer-KB 知识库控制台" in root_resp.text
        assert "<script" not in root_resp.text.lower()


def test_spa_shell_is_auth_exempt_but_traversal_and_apis_require_key(tmp_path: Path) -> None:
    dist = _build_fake_dist(tmp_path)
    app = create_app(
        PolymerKBService(),
        web_dist_dir=dist,
        auth_policy=_api_key_policy(),
    )

    with TestClient(app) as client:
        for route in (*_SPA_ROUTES, "/assets/app-abc123.js"):
            resp = client.get(route)
            assert resp.status_code == 200, route
            head_resp = client.head(route)
            assert head_resp.status_code == 200, f"HEAD {route} returned {head_resp.status_code}"

        for protected in (
            "/assets/../api/v1/projects",
            "/assets/%2e%2e/api/v1/projects",
            "/api/v1/catalog/overview",
            "/readyz",
        ):
            resp = client.get(protected)
            assert resp.status_code == 401, f"{protected} returned {resp.status_code}"


def test_fallback_to_legacy_console_when_web_dist_none_or_missing(tmp_path: Path) -> None:
    empty_dist = tmp_path / "empty_dist"
    empty_dist.mkdir()
    missing_dist = tmp_path / "does_not_exist"

    for candidate in (None, "", "   ", empty_dist, missing_dist):
        app = create_app(
            PolymerKBService(),
            web_dist_dir=candidate,
            ui_profile="v1",
            ui_db_name="polymer_kb",
            ui_collection_name="polymer_knowledge_chunks",
        )
        with TestClient(app) as client:
            root = client.get("/")
            assert root.status_code == 200
            assert "Polymer-KB 知识库控制台" in root.text
            assert "<script" not in root.text.lower()
            assert client.get("/assets/anything.js").status_code == 404


def test_healthz_zero_io_openapi_exact_paths_and_default_dist_constant(tmp_path: Path) -> None:
    dist = _build_fake_dist(tmp_path)

    class _CursorProbe:
        def __init__(self) -> None:
            self.calls = 0

        def cursor(self) -> None:
            self.calls += 1
            raise AssertionError("healthz opened a cursor")

        def close(self) -> None:
            self.calls += 1

    probe = _CursorProbe()
    app = create_app(PolymerKBService(conn=probe), web_dist_dir=dist)
    with TestClient(app) as client:
        health = client.get("/healthz")
        schema = client.get("/openapi.json")

    assert health.status_code == 200
    assert health.json() == {"status": "ok", "service": "polymer-kb"}
    assert probe.calls == 0
    assert schema.status_code == 200
    paths = set(schema.json()["paths"])
    assert paths == _REST_PATHS
    for non_api in (*_SPA_ROUTES, "/assets/{asset_path}", "/assets/{asset_path:path}"):
        assert non_api not in paths

    assert _DEFAULT_WEB_DIST_DIR == Path(__file__).resolve().parents[1] / "web" / "dist"


def test_cli_cmd_serve_forwards_web_dist_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_dist = tmp_path / "custom_web_dist"
    seen_kwargs: dict[str, Any] = {}

    class _FakeSettings:
        gateway_auth_mode = "none"
        gateway_allow_insecure_public_bind = False
        gateway_enable_mcp_http = False
        gateway_enable_openai_compat = False
        cors_origins_list: tuple[str, ...] = ()
        gateway_max_concurrent_llm = 4
        gateway_audit_log_enabled = True
        gateway_web_dist_dir = custom_dist

    class _FakeTarget:
        profile = "v1"
        db_name = "polymer_kb"
        collection_name = "polymer_knowledge_chunks"
        database_url = "postgresql://u:p@127.0.0.1:5432/polymer_kb"

    def fake_create_app(
        service: Any = None,
        *,
        ui_profile: str | None = None,
        ui_db_name: str | None = None,
        ui_collection_name: str | None = None,
        auth_policy: Any | None = None,
        enable_mcp_http: bool = True,
        enable_openai_compat: bool = False,
        cors_origins: Any = None,
        max_concurrent_llm: int | None = None,
        audit_log_enabled: bool | None = None,
        mcp_stateless_http: bool = False,
        web_dist_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        seen_kwargs.update(
            service=service,
            ui_profile=ui_profile,
            ui_db_name=ui_db_name,
            ui_collection_name=ui_collection_name,
            web_dist_dir=web_dist_dir,
        )
        return {"app": True}

    monkeypatch.setattr("polymer_kb.cli.resolve_profile_target", lambda **_k: _FakeTarget())
    monkeypatch.setattr("polymer_kb.cli.get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(
        "polymer_kb.cli.build_cli_service",
        lambda *_a, **_k: (PolymerKBService(), lambda: None),
    )
    monkeypatch.setattr("polymer_kb.cli.create_app", fake_create_app)
    monkeypatch.setattr("polymer_kb.cli.uvicorn.run", lambda *_a, **_k: None)

    args = cli_mod._build_parser().parse_args(["serve", "--no-mcp"])
    rc = cli_mod._cmd_serve(args)
    assert rc == 0
    assert seen_kwargs["web_dist_dir"] == custom_dist
