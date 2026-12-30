"""Offline unit & integration tests for Stage 11.2-A evidence page-image & retirement (M2-B).

Covers:
1. GET /api/v1/evidence/{block_id}/page-image (real PDF -> PNG render, headers, dimension cap,
   scope isolation, api_key auth, symlink/path-traversal guard, validation, missing PDF, 503).
2. Hard redlines: exact 12-path OpenAPI (v2.0.0), zero-IO /healthz, FastMCP 4 tools, sql/012.
3. Pdfium concurrency lock, scale clamping, /workbench retirement, metrics normalization, CORS X-PDF-*.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import pypdfium2
from fastapi.testclient import TestClient
from PIL import Image

import polymer_kb.api.evidence_api as evidence_api_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal, is_auth_exempt_path
from polymer_kb.api.metrics import _normalize_path_group
from polymer_kb.api.middleware import _CORS_EXPOSE_HEADERS
from polymer_kb.api.service import PolymerKBService

ROOT = Path(__file__).resolve().parents[1]

_EXPECTED_OPENAPI_PATHS = frozenset(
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

_SHA_VALID = "a" * 64
_SHA_OTHER = "b" * 64


def _write_minimal_pdf(
    path: Path,
    *,
    num_pages: int = 2,
    width: float = 200.0,
    height: float = 300.0,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = pypdfium2.PdfDocument.new()
    try:
        for _ in range(num_pages):
            page = pdf.new_page(width, height)
            page.close()
        pdf.save(str(path))
    finally:
        pdf.close()


def _make_auth_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-pub-reader": AuthPrincipal(
                caller_id="pub_reader",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
            "key-prj-reader": AuthPrincipal(
                caller_id="prj_reader",
                role="reader",
                allowed_scopes=frozenset({"public", "project:alpha"}),
                authenticated=True,
            ),
            "key-reviewer": AuthPrincipal(
                caller_id="rev_user",
                role="reviewer",
                allowed_scopes=frozenset({"public", "project:alpha"}),
                authenticated=True,
            ),
            "key-admin": AuthPrincipal(
                caller_id="admin_user",
                role="admin",
                allowed_scopes=frozenset({"*"}),
                authenticated=True,
            ),
        },
    )


class _InMemoryPortalConn:
    """Simulated psycopg 3 connection supporting evidence lookup."""

    def __init__(self, *, blocks: dict[tuple[str, str], dict[str, Any]] | None = None) -> None:
        self.blocks = blocks or {}
        self.executed: list[str] = []

    def cursor(self, **_kwargs: Any) -> Any:
        conn = self

        class _Cur:
            def __init__(self) -> None:
                self._rows: list[dict[str, Any]] = []

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

            def execute(self, sql: str, params: Any = None) -> Self:
                conn.executed.append(sql)
                if "from parsed_blocks" in sql.lower():
                    block_id, scope_tag = params
                    found = conn.blocks.get((str(block_id), str(scope_tag)))
                    self._rows = [dict(found)] if found is not None else []
                    return self
                self._rows = []
                return self

            def fetchone(self) -> dict[str, Any] | None:
                return self._rows[0] if self._rows else None

            def fetchall(self) -> list[dict[str, Any]]:
                return list(self._rows)

        return _Cur()


class _PortalFakeService(PolymerKBService):
    def __init__(
        self,
        conn: _InMemoryPortalConn,
        *,
        database_url: str | None = "postgresql://polymer@127.0.0.1:5432/",
        expose_conn: bool = True,
    ) -> None:
        super().__init__(
            conn=conn if expose_conn else None,
            database_url=database_url,
        )
        self._pool_conn = conn

    @contextmanager
    def _connection(self) -> Iterator[_InMemoryPortalConn]:
        yield self._pool_conn


def test_evidence_page_image_renders_png_headers_scope_auth_and_dimension_cap(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "parsed_cache"
    pdf_path = cache_dir / _SHA_VALID / "vlm__93f122c2" / "zytel_origin.pdf"
    _write_minimal_pdf(pdf_path, num_pages=3, width=200.0, height=300.0)

    big_pdf = cache_dir / _SHA_OTHER / "vlm__11111111" / "giant_origin.pdf"
    _write_minimal_pdf(big_pdf, num_pages=1, width=2000.0, height=2000.0)

    conn = _InMemoryPortalConn(
        blocks={
            ("blk_pub", "public"): {
                "block_id": "blk_pub",
                "doc_id": "doc_pub",
                "page_no": 2,
                "page_span": [2],
                "bbox": [100, 100, 500, 400],
                "sha256": _SHA_VALID,
                "parser_fingerprint": "vlm:93f122c2",
                "file_name": "zytel.pdf",
                "scope_tag": "public",
            },
            ("blk_big", "public"): {
                "block_id": "blk_big",
                "doc_id": "doc_big",
                "page_no": 1,
                "page_span": [1],
                "bbox": [],
                "sha256": _SHA_OTHER,
                "parser_fingerprint": "vlm:11111111",
                "file_name": "giant.pdf",
                "scope_tag": "public",
            },
            ("blk_priv", "project:alpha"): {
                "block_id": "blk_priv",
                "doc_id": "doc_priv",
                "page_no": 1,
                "page_span": [1],
                "bbox": [],
                "sha256": _SHA_VALID,
                "parser_fingerprint": "vlm:93f122c2",
                "file_name": "alpha.pdf",
                "scope_tag": "project:alpha",
            },
        }
    )
    service = _PortalFakeService(conn)
    app = create_app(
        service,
        auth_policy=_make_auth_policy(),
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    fake_settings = SimpleNamespace(parsed_cache_dir=cache_dir)

    with (
        patch.object(evidence_api_mod, "get_settings", return_value=fake_settings),
        TestClient(app) as client,
    ):
        assert client.get("/api/v1/evidence/blk_pub/page-image").status_code == 401

        r_ok = client.get(
            "/api/v1/evidence/blk_pub/page-image",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert r_ok.status_code == 200
        assert r_ok.headers["content-type"] == "image/png"
        assert r_ok.headers["cache-control"] == "private, no-store"
        assert r_ok.headers["vary"] == "Authorization, X-API-Key"
        assert r_ok.headers["x-pdf-page-no"] == "2"
        assert r_ok.headers["x-pdf-page-count"] == "3"
        assert int(r_ok.headers["x-pdf-page-width"]) == 300
        assert int(r_ok.headers["x-pdf-page-height"]) == 450
        assert r_ok.headers["x-pdf-bbox-space"] == "normalized_1000"
        assert r_ok.content.startswith(b"\x89PNG\r\n\x1a\n")

        r_p3 = client.get(
            "/api/v1/evidence/blk_pub/page-image?page_no=3&scale=2.0",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert r_p3.status_code == 200
        assert r_p3.headers["x-pdf-page-no"] == "3"
        assert int(r_p3.headers["x-pdf-page-width"]) == 400

        r_big = client.get(
            "/api/v1/evidence/blk_big/page-image?scale=2.5",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert r_big.status_code == 200
        assert int(r_big.headers["x-pdf-page-width"]) <= 2400
        assert int(r_big.headers["x-pdf-page-height"]) <= 3200

        r_cross_404 = client.get(
            "/api/v1/evidence/blk_priv/page-image?caller_scope_filter=public",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert r_cross_404.status_code == 404
        assert r_cross_404.json() == {"detail": "not_found_or_out_of_scope"}

        r_cross_403 = client.get(
            "/api/v1/evidence/blk_priv/page-image?caller_scope_filter=project:alpha",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert r_cross_403.status_code == 403

        r_oow = client.get(
            "/api/v1/evidence/blk_pub/page-image?page_no=99",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert r_oow.status_code == 400
        assert r_oow.json() == {"detail": "page_out_of_range", "page_count": 3}

        conn.blocks[("blk_last", "public")] = {
            "block_id": "blk_last",
            "doc_id": "doc_pub",
            "page_no": 3,
            "page_span": [3],
            "bbox": [],
            "sha256": _SHA_VALID,
            "parser_fingerprint": "vlm:93f122c2",
            "file_name": "zytel.pdf",
            "scope_tag": "public",
        }
        r_p1_from_3 = client.get(
            "/api/v1/evidence/blk_last/page-image?page_no=1",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert r_p1_from_3.status_code == 200
        assert r_p1_from_3.headers["x-pdf-page-no"] == "1"
        assert r_p1_from_3.headers["x-pdf-block-page"] == "3"

        r_oor = client.get(
            "/api/v1/evidence/blk_last/page-image?page_no=4",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert r_oor.status_code == 400
        assert r_oor.json() == {"detail": "page_out_of_range", "page_count": 3}

        assert (
            client.get(
                "/api/v1/evidence/blk_pub/page-image?scale=0.5",
                headers={"X-API-Key": "key-pub-reader"},
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/api/v1/evidence/blk_pub/page-image?scale=3.0",
                headers={"X-API-Key": "key-pub-reader"},
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/api/v1/evidence/blk%00pub/page-image",
                headers={"X-API-Key": "key-pub-reader"},
            ).status_code
            == 422
        )


def test_evidence_page_image_blocks_traversal_symlinks_missing_pdf_and_missing_renderer(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "parsed_cache"
    cache_dir.mkdir(parents=True)
    outside_pdf = tmp_path / "outside_secret.pdf"
    _write_minimal_pdf(outside_pdf, num_pages=1)

    symlink_dir = cache_dir / _SHA_VALID / "vlm__sym"
    symlink_dir.mkdir(parents=True)
    symlink_pdf = symlink_dir / "leak_origin.pdf"
    symlink_created = False
    try:
        os.symlink(outside_pdf, symlink_pdf)
        symlink_created = True
    except (OSError, NotImplementedError):
        symlink_created = False

    conn = _InMemoryPortalConn(
        blocks={
            ("blk_trav", "public"): {
                "block_id": "blk_trav",
                "doc_id": "doc_trav",
                "page_no": 1,
                "page_span": [1],
                "bbox": [],
                "sha256": "../../outside",
                "parser_fingerprint": "vlm:1234",
                "file_name": "evil.pdf",
                "scope_tag": "public",
            },
            ("blk_sym", "public"): {
                "block_id": "blk_sym",
                "doc_id": "doc_sym",
                "page_no": 1,
                "page_span": [1],
                "bbox": [],
                "sha256": _SHA_VALID,
                "parser_fingerprint": "vlm:sym",
                "file_name": "sym.pdf",
                "scope_tag": "public",
            },
            ("blk_absent", "public"): {
                "block_id": "blk_absent",
                "doc_id": "doc_absent",
                "page_no": 1,
                "page_span": [1],
                "bbox": [],
                "sha256": "c" * 64,
                "parser_fingerprint": "vlm:missing",
                "file_name": "missing.pdf",
                "scope_tag": "public",
            },
        }
    )
    app = create_app(
        _PortalFakeService(conn),
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    fake_settings = SimpleNamespace(parsed_cache_dir=cache_dir)

    with (
        patch.object(evidence_api_mod, "get_settings", return_value=fake_settings),
        TestClient(app) as client,
    ):
        r_trav = client.get("/api/v1/evidence/blk_trav/page-image")
        assert r_trav.status_code == 404
        assert r_trav.json() == {"detail": "pdf_source_unavailable"}

        r_abs = client.get("/api/v1/evidence/blk_absent/page-image")
        assert r_abs.status_code == 404
        assert r_abs.json() == {"detail": "pdf_source_unavailable"}

        if symlink_created:
            r_sym = client.get("/api/v1/evidence/blk_sym/page-image")
            assert r_sym.status_code == 404
            assert r_sym.json() == {"detail": "pdf_source_unavailable"}

    real_pdf = cache_dir / ("d" * 64) / "vlm__ok" / "real_origin.pdf"
    _write_minimal_pdf(real_pdf, num_pages=1)
    conn.blocks[("blk_503", "public")] = {
        "block_id": "blk_503",
        "doc_id": "doc_503",
        "page_no": 1,
        "page_span": [1],
        "bbox": [],
        "sha256": "d" * 64,
        "parser_fingerprint": "vlm:ok",
        "file_name": "real.pdf",
        "scope_tag": "public",
    }
    with (
        patch.object(evidence_api_mod, "get_settings", return_value=fake_settings),
        patch.object(
            evidence_api_mod,
            "_render_pdf_page_png",
            side_effect=evidence_api_mod._PdfRendererUnavailableError("missing"),
        ),
        TestClient(app) as client,
    ):
        r_503 = client.get("/api/v1/evidence/blk_503/page-image")
        assert r_503.status_code == 503
        assert r_503.json() == {"detail": "pdf_renderer_unavailable"}


def test_hard_redlines_12_path_openapi_zero_io_healthz_4_tool_mcp() -> None:
    class _ZeroIoProbe:
        def __init__(self) -> None:
            self.calls = 0

        def cursor(self) -> None:
            self.calls += 1
            raise AssertionError("/healthz must be 100% zero-IO")

        def close(self) -> None:
            self.calls += 1

    probe = _ZeroIoProbe()
    app = create_app(PolymerKBService(conn=probe), enable_mcp_http=False, audit_log_enabled=False)
    with TestClient(app) as client:
        hz = client.get("/healthz")
        assert hz.status_code == 200
        assert hz.json() == {"status": "ok", "service": "polymer-kb"}
        assert probe.calls == 0

        schema = client.get("/openapi.json")
        assert schema.status_code == 200
        assert schema.json()["info"]["version"] == "2.0.0"
        paths = set(schema.json()["paths"])
        assert len(paths) == 12
        assert paths == _EXPECTED_OPENAPI_PATHS
        assert "/api/v1/evidence/{block_id}/page-image" not in paths
        assert "/api/v1/feedback" not in paths
        assert "/api/v1/projects" not in paths
        assert "/workbench" not in paths

    from polymer_kb.mcp.server import create_mcp_server

    tools = asyncio.run(create_mcp_server().list_tools())
    assert len(tools) == 4
    assert sorted(t.name for t in tools) == [
        "get_evidence_source",
        "query_structured_properties",
        "resolve_material_entity",
        "search_literature_evidence",
    ]

    for proxy_file in (ROOT / "deploy" / "Caddyfile", ROOT / "deploy" / "nginx.conf"):
        text = proxy_file.read_text(encoding="utf-8")
        assert "img-src 'self' data: blob:;" in text
        assert "object-src 'none'" in text


def test_render_pdf_page_png_serializes_concurrent_calls_via_pdfium_lock(tmp_path: Path) -> None:
    pdf_path = tmp_path / "concurrent.pdf"
    _write_minimal_pdf(pdf_path, num_pages=2, width=200.0, height=300.0)

    real_pdf_document = pypdfium2.PdfDocument
    probe_lock = threading.Lock()
    active_inside = 0
    max_active_inside = 0
    entered_count = 0

    class _SerializedProbePdf:
        def __init__(self, path: str) -> None:
            nonlocal active_inside, max_active_inside, entered_count
            with probe_lock:
                active_inside += 1
                entered_count += 1
                max_active_inside = max(max_active_inside, active_inside)
            self._inner = real_pdf_document(path)
            time.sleep(0.015)

        def __len__(self) -> int:
            return len(self._inner)

        def __getitem__(self, idx: int) -> Any:
            return self._inner[idx]

        def close(self) -> None:
            nonlocal active_inside
            try:
                self._inner.close()
            finally:
                with probe_lock:
                    active_inside -= 1

    with (
        patch.object(pypdfium2, "PdfDocument", _SerializedProbePdf),
        ThreadPoolExecutor(max_workers=6) as pool,
    ):
        futures = [
            pool.submit(
                evidence_api_mod._render_pdf_page_png,
                pdf_path,
                target_page=(idx % 2) + 1,
                scale=1.0,
            )
            for idx in range(6)
        ]
        results = [fut.result() for fut in futures]

    assert entered_count == 6
    assert max_active_inside == 1
    assert active_inside == 0
    for png_bytes, n_pages, img_w, img_h in results:
        assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        assert n_pages == 2
        assert img_w == 200
        assert img_h == 300


def test_render_pdf_page_png_clamps_scale_floor_and_thumbnails_extreme_dimensions(
    tmp_path: Path,
) -> None:
    dummy_pdf = tmp_path / "extreme.pdf"
    dummy_pdf.write_bytes(b"%PDF-1.4\n")
    observed_scales: list[float] = []

    class _FakeBitmap:
        def to_pil(self) -> Image.Image:
            return Image.new("RGB", (3000, 4000), color=(255, 255, 255))

        def close(self) -> None:
            return None

    class _FakePage:
        def get_size(self) -> tuple[float, float]:
            return (300_000.0, 400_000.0)

        def render(self, *, scale: float) -> _FakeBitmap:
            observed_scales.append(scale)
            return _FakeBitmap()

        def close(self) -> None:
            return None

    class _FakePdfDoc:
        def __init__(self, _path: str) -> None:
            return None

        def __len__(self) -> int:
            return 1

        def __getitem__(self, _idx: int) -> _FakePage:
            return _FakePage()

        def close(self) -> None:
            return None

    with patch.object(pypdfium2, "PdfDocument", _FakePdfDoc):
        png_bytes, n_pages, img_w, img_h = evidence_api_mod._render_pdf_page_png(
            dummy_pdf,
            target_page=1,
            scale=1.5,
        )

    assert observed_scales == [0.01]
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert n_pages == 1
    assert img_w <= 2400
    assert img_h <= 3200
    assert (img_w, img_h) == (2400, 3200)


def test_workbench_auth_exempt_metrics_normalization_and_cors_pdf_headers(
    tmp_path: Path,
) -> None:
    assert is_auth_exempt_path("/workbench", "GET") is False
    assert is_auth_exempt_path("/workbench", "HEAD") is False
    assert is_auth_exempt_path("/workbench", "POST") is False

    assert _normalize_path_group("/api/v1/feedback") == "/other"
    assert _normalize_path_group("/api/v1/evidence/blk1/page-image") == (
        "/api/v1/evidence/{id}/page-image"
    )
    assert _normalize_path_group("/api/v1/evidence/blk1/page-image?page_no=2&scale=1.5") == (
        "/api/v1/evidence/{id}/page-image"
    )
    assert _normalize_path_group("/api/v1/evidence/blk1") == "/api/v1/evidence/{id}"

    expected_pdf_headers = (
        "X-PDF-Page-No",
        "X-PDF-Page-Count",
        "X-PDF-Page-Width",
        "X-PDF-Page-Height",
        "X-PDF-BBox-Space",
    )
    for header_name in expected_pdf_headers:
        assert header_name in _CORS_EXPOSE_HEADERS

    cache_dir = tmp_path / "parsed_cache"
    pdf_path = cache_dir / _SHA_VALID / "vlm__93f122c2" / "zytel_origin.pdf"
    _write_minimal_pdf(pdf_path, num_pages=2, width=200.0, height=300.0)
    conn = _InMemoryPortalConn(
        blocks={
            ("blk_cors", "public"): {
                "block_id": "blk_cors",
                "doc_id": "doc_cors",
                "page_no": 1,
                "page_span": [1],
                "bbox": [],
                "sha256": _SHA_VALID,
                "parser_fingerprint": "vlm:93f122c2",
                "file_name": "zytel.pdf",
                "scope_tag": "public",
            }
        }
    )
    app = create_app(
        _PortalFakeService(conn),
        auth_policy=_make_auth_policy(),
        cors_origins=["https://portal.example.com"],
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    fake_settings = SimpleNamespace(parsed_cache_dir=cache_dir)

    with (
        patch.object(evidence_api_mod, "get_settings", return_value=fake_settings),
        TestClient(app) as client,
    ):
        pre = client.options(
            "/api/v1/evidence/blk_cors/page-image",
            headers={
                "Origin": "https://portal.example.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert pre.status_code == 204
        pre_exposed = {h.strip() for h in pre.headers["Access-Control-Expose-Headers"].split(",")}
        for header_name in expected_pdf_headers:
            assert header_name in pre_exposed

        resp = client.get(
            "/api/v1/evidence/blk_cors/page-image",
            headers={
                "Origin": "https://portal.example.com",
                "X-API-Key": "key-pub-reader",
            },
        )
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "private, no-store"
        vary_tokens = {v.strip().lower() for v in resp.headers["vary"].split(",")}
        assert {"authorization", "x-api-key", "origin"} <= vary_tokens
        exposed = {h.strip() for h in resp.headers["Access-Control-Expose-Headers"].split(",")}
        for header_name in ("X-Request-ID", "Mcp-Session-Id", *expected_pdf_headers):
            assert header_name in exposed
