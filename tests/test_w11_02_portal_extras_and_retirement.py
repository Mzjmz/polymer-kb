"""Offline unit & integration tests for Stage 11.2-A portal extras and legacy UI retirement.

Covers:
1. GET /api/v1/evidence/{block_id}/page-image (real PDF -> PNG render, headers, dimension cap,
   scope isolation, api_key auth, symlink/path-traversal guard, validation, missing PDF, 503).
2. POST /api/v1/feedback & GET /api/v1/feedback (scope isolation, reader role allowed, frozen
   polymer_kb 409 via both static DSN and live SELECT current_database() with IDLE rollback,
   admin-only allow_v1_write, rate limiting, missing-table graceful GET with zero DDL).
3. /workbench SPA route (serves web/dist/index.html when present, auth-exempt GET/HEAD,
   retired fallback when absent, CSP allows img-src blob:).
4. Retired src/polymer_kb/api/ui.py (< 6 KB, zero <script>, zero CDN, HTML escaping).
5. Hard redlines: exact 15-path OpenAPI, zero-IO /healthz, FastMCP 4 tools, sql/006 hygiene.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import pypdfium2
from fastapi.testclient import TestClient
from PIL import Image
from psycopg import ProgrammingError
from psycopg.pq import TransactionStatus

import polymer_kb.api.portal_extras as portal_extras_mod
import polymer_kb.api.workflows as workflows_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal, is_auth_exempt_path
from polymer_kb.api.metrics import _normalize_path_group
from polymer_kb.api.middleware import _CORS_EXPOSE_HEADERS, is_heavy_llm_path
from polymer_kb.api.service import PolymerKBService
from polymer_kb.api.ui import render_web_ui_html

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
        "/api/v1/projects",
        "/api/v1/projects/{project_code}/snapshot",
        "/api/v1/projects/{project_code}/advise",
        "/api/v1/catalog/overview",
        "/api/v1/catalog/documents",
        "/api/v1/catalog/grades",
    }
)

_SHA_VALID = "a" * 64
_SHA_OTHER = "b" * 64


def _write_minimal_pdf(path: Path, *, num_pages: int = 2, width: float = 200.0, height: float = 300.0) -> None:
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
    """Simulated psycopg 3 connection supporting evidence lookup, feedback table & IDLE rollback."""

    def __init__(
        self,
        *,
        blocks: dict[tuple[str, str], dict[str, Any]] | None = None,
        live_db_name: str = "polymer_kb_stress100",
        feedback_table_exists: bool = True,
    ) -> None:
        self.blocks = blocks or {}
        self.live_db_name = live_db_name
        self.feedback_table_exists = feedback_table_exists
        self.feedback_rows: list[dict[str, Any]] = []
        self._next_id = 1
        self.executed: list[str] = []
        self.autocommit = False
        self.info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)
        self.rollback_calls = 0
        self.tx_entry_statuses: list[Any] = []

    def rollback(self) -> None:
        self.rollback_calls += 1
        self.info.transaction_status = TransactionStatus.IDLE

    def transaction(self) -> Any:
        conn = self

        class _Tx:
            def __enter__(self) -> Self:
                conn.tx_entry_statuses.append(conn.info.transaction_status)
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

        return _Tx()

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
                if not conn.autocommit and conn.info.transaction_status == TransactionStatus.IDLE:
                    conn.info.transaction_status = TransactionStatus.INTRANS
                conn.executed.append(sql)
                lower = sql.lower()

                if "current_database" in lower:
                    self._rows = [{"db_name": conn.live_db_name}]
                    return self

                if "from parsed_blocks" in lower:
                    block_id, scope_tag = params
                    found = conn.blocks.get((str(block_id), str(scope_tag)))
                    self._rows = [dict(found)] if found is not None else []
                    return self

                if "create table if not exists answer_feedback" in lower:
                    conn.feedback_table_exists = True
                    self._rows = []
                    return self

                if "create index if not exists idx_answer_feedback_scope_created" in lower:
                    self._rows = []
                    return self

                if "insert into answer_feedback" in lower:
                    fid = conn._next_id
                    conn._next_id += 1
                    now = datetime(2026, 12, 24, 12, 0, fid, tzinfo=UTC)
                    row = {
                        "feedback_id": fid,
                        "created_at": now,
                        "scope_tag": params["scope_tag"],
                        "request_id": params["request_id"],
                        "query": params["query"],
                        "resolved_query": params["resolved_query"],
                        "route_mode": params["route_mode"],
                        "rating": params["rating"],
                        "category": params["category"],
                        "note": params["note"],
                        "answer_excerpt": params["answer_excerpt"],
                        "citations_json": json.loads(params["citations_json"]),
                        "client_role": params["client_role"],
                    }
                    conn.feedback_rows.append(row)
                    self._rows = [{"feedback_id": fid, "created_at": now}]
                    return self

                if "from answer_feedback" in lower:
                    if not conn.feedback_table_exists:
                        conn.info.transaction_status = TransactionStatus.INERROR
                        err = ProgrammingError('relation "answer_feedback" does not exist')
                        raise err
                    scope = params["scope"]
                    rating = params.get("rating")
                    matched = [
                        r
                        for r in conn.feedback_rows
                        if r["scope_tag"] == scope and (rating is None or r["rating"] == rating)
                    ]
                    matched.sort(key=lambda r: (r["created_at"], r["feedback_id"]), reverse=True)
                    if "count(*)" in lower:
                        self._rows = [{"total": len(matched)}]
                    else:
                        offset = int(params.get("offset", 0))
                        limit = int(params.get("limit", 20))
                        self._rows = [dict(r) for r in matched[offset : offset + limit]]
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


# ---------------------------------------------------------------------------
# 1. PDF single-page PNG rendering endpoint tests
# ---------------------------------------------------------------------------


def test_evidence_page_image_renders_png_headers_scope_auth_and_dimension_cap(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "parsed_cache"
    pdf_path = cache_dir / _SHA_VALID / "vlm__93f122c2" / "zytel_origin.pdf"
    _write_minimal_pdf(pdf_path, num_pages=3, width=200.0, height=300.0)

    # Oversized page to verify safe dimension capping (<= 2400 x 3200)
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
        patch.object(portal_extras_mod, "get_settings", return_value=fake_settings),
        TestClient(app) as client,
    ):
        # Unauthenticated -> 401
        assert client.get("/api/v1/evidence/blk_pub/page-image").status_code == 401

        # Authorized reader -> valid PNG with required headers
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

        # Explicit page_no override works
        r_p3 = client.get(
            "/api/v1/evidence/blk_pub/page-image?page_no=3&scale=2.0",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert r_p3.status_code == 200
        assert r_p3.headers["x-pdf-page-no"] == "3"
        assert int(r_p3.headers["x-pdf-page-width"]) == 400

        # Dimension cap protects memory on giant page
        r_big = client.get(
            "/api/v1/evidence/blk_big/page-image?scale=2.5",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert r_big.status_code == 200
        assert int(r_big.headers["x-pdf-page-width"]) <= 2400
        assert int(r_big.headers["x-pdf-page-height"]) <= 3200

        # Cross-scope block under public scope -> 404 (zero disclosure)
        r_cross_404 = client.get(
            "/api/v1/evidence/blk_priv/page-image?caller_scope_filter=public",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert r_cross_404.status_code == 404
        assert r_cross_404.json() == {"detail": "not_found_or_out_of_scope"}

        # Unauthorized caller_scope_filter -> 403
        r_cross_403 = client.get(
            "/api/v1/evidence/blk_priv/page-image?caller_scope_filter=project:alpha",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert r_cross_403.status_code == 403

        # Out-of-bounds page -> 400 with page_count (authorized callers can page full [1, page_count])
        r_oow = client.get(
            "/api/v1/evidence/blk_pub/page-image?page_no=99",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert r_oow.status_code == 400
        assert r_oow.json() == {"detail": "page_out_of_range", "page_count": 3}

        # Beyond last page (block_page=3, total=3, request page_no=4) -> 400 page_out_of_range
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
        # Full-document paging: distance > 1 from block_page=3 (page_no=1) succeeds with 200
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

        # Invalid scale -> 422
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

        # NUL byte rejected -> 422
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
        patch.object(portal_extras_mod, "get_settings", return_value=fake_settings),
        TestClient(app) as client,
    ):
        # Path traversal sha256 -> 404 pdf_source_unavailable
        r_trav = client.get("/api/v1/evidence/blk_trav/page-image")
        assert r_trav.status_code == 404
        assert r_trav.json() == {"detail": "pdf_source_unavailable"}

        # Missing PDF on disk -> 404 pdf_source_unavailable
        r_abs = client.get("/api/v1/evidence/blk_absent/page-image")
        assert r_abs.status_code == 404
        assert r_abs.json() == {"detail": "pdf_source_unavailable"}

        # Escaping symlink -> 404 pdf_source_unavailable
        if symlink_created:
            r_sym = client.get("/api/v1/evidence/blk_sym/page-image")
            assert r_sym.status_code == 404
            assert r_sym.json() == {"detail": "pdf_source_unavailable"}

    # Renderer unavailable -> 503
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
        patch.object(portal_extras_mod, "get_settings", return_value=fake_settings),
        patch.object(
            portal_extras_mod,
            "_render_pdf_page_png",
            side_effect=portal_extras_mod._PdfRendererUnavailableError("missing"),
        ),
        TestClient(app) as client,
    ):
        r_503 = client.get("/api/v1/evidence/blk_503/page-image")
        assert r_503.status_code == 503
        assert r_503.json() == {"detail": "pdf_renderer_unavailable"}


# ---------------------------------------------------------------------------
# 2. Scoped Answer Feedback Persistence & Frozen v1 / Rate Limit / Missing Table
# ---------------------------------------------------------------------------


def test_feedback_post_and_get_scope_isolation_reader_role_and_rate_limit() -> None:
    assert is_heavy_llm_path("/api/v1/feedback", "POST") is False
    assert is_heavy_llm_path("/api/v1/feedback", "GET") is False

    conn = _InMemoryPortalConn(live_db_name="polymer_kb_stress100")
    service = _PortalFakeService(
        conn,
        database_url="postgresql://polymer@127.0.0.1:5432/polymer_kb_stress100",
        expose_conn=False,
    )
    app = create_app(
        service,
        auth_policy=_make_auth_policy(),
        enable_mcp_http=False,
        llm_rate_limit_per_min=60,
        llm_rate_limit_burst=3,
        audit_log_enabled=False,
    )
    isolated_settings = SimpleNamespace(
        pg_database="polymer_kb",
        database_url="postgresql://polymer@127.0.0.1:5432/polymer_kb",
    )

    with (
        patch.object(portal_extras_mod, "get_settings", return_value=isolated_settings),
        patch.object(workflows_mod, "get_settings", return_value=isolated_settings),
        TestClient(app) as client,
    ):
        # Unauthenticated -> 401
        assert client.post("/api/v1/feedback", json={"query": "q", "rating": "up"}).status_code == 401
        assert client.get("/api/v1/feedback").status_code == 401

        # Authenticated reader can submit feedback in authorized scope (201)
        r_pub = client.post(
            "/api/v1/feedback",
            headers={"X-API-Key": "key-pub-reader"},
            json={
                "query": "Zytel 70G33L 干态拉伸强度？",
                "rating": "up",
                "caller_scope_filter": "public",
                "route_mode": "A",
                "category": "accurate",
                "note": "引用清晰",
                "answer_excerpt": "196 MPa",
                "citations": [{"doc_id": "d1", "block_id": "b1", "page_no": 2}],
            },
        )
        assert r_pub.status_code == 201
        body_pub = r_pub.json()
        assert body_pub["feedback_id"] == 1
        assert body_pub["scope_tag"] == "public"
        assert body_pub["rating"] == "up"
        assert body_pub["category"] == "accurate"
        # Live SELECT current_database() rolled back IDLE conn before conn.transaction()
        assert conn.rollback_calls == 1
        assert conn.tx_entry_statuses == [TransactionStatus.IDLE]

        # Project reader submits feedback in project:alpha
        r_prj = client.post(
            "/api/v1/feedback",
            headers={"X-API-Key": "key-prj-reader"},
            json={
                "query": "PA66 阻燃配方建议",
                "rating": "flag",
                "caller_scope_filter": "project:alpha",
                "note": "需复核阻燃剂用量",
            },
        )
        assert r_prj.status_code == 201
        assert r_prj.json()["scope_tag"] == "project:alpha"

        # Public reader sees ONLY public feedback (zero cross-scope leak)
        g_pub = client.get("/api/v1/feedback", headers={"X-API-Key": "key-pub-reader"})
        assert g_pub.status_code == 200
        pub_list = g_pub.json()
        assert pub_list["scope_tag"] == "public"
        assert pub_list["total"] == 1
        assert len(pub_list["items"]) == 1
        assert pub_list["items"][0]["client_role"] == "reader"
        assert pub_list["items"][0]["citations"] == [{"doc_id": "d1", "block_id": "b1", "page_no": 2}]

        # Public reader blocked from reading project:alpha feedback (403)
        assert (
            client.get(
                "/api/v1/feedback?caller_scope_filter=project:alpha",
                headers={"X-API-Key": "key-pub-reader"},
            ).status_code
            == 403
        )

        # Project reader filters by rating
        g_prj = client.get(
            "/api/v1/feedback?caller_scope_filter=project:alpha&rating=flag",
            headers={"X-API-Key": "key-prj-reader"},
        )
        assert g_prj.status_code == 200
        assert g_prj.json()["total"] == 1
        assert g_prj.json()["items"][0]["rating"] == "flag"

        # NUL byte rejected (422)
        assert (
            client.post(
                "/api/v1/feedback",
                headers={"X-API-Key": "key-prj-reader"},
                json={"query": "ok", "rating": "down", "note": "bad\x00note"},
            ).status_code
            == 422
        )

        # Rate limiting kicks in for pub_reader after burst=3 (1 used above + 2 more -> 4th is 429)
        assert (
            client.post(
                "/api/v1/feedback",
                headers={"X-API-Key": "key-pub-reader"},
                json={"query": "q2", "rating": "up"},
            ).status_code
            == 201
        )
        assert (
            client.post(
                "/api/v1/feedback",
                headers={"X-API-Key": "key-pub-reader"},
                json={"query": "q3", "rating": "down"},
            ).status_code
            == 201
        )
        r_rl = client.post(
            "/api/v1/feedback",
            headers={"X-API-Key": "key-pub-reader"},
            json={"query": "q4", "rating": "down"},
        )
        assert r_rl.status_code == 429
        assert r_rl.json()["error"]["code"] == "TOO_MANY_REQUESTS"


def test_feedback_blocks_frozen_v1_static_and_live_and_allows_admin_override() -> None:
    # 1) Static DSN guard (polymer_kb in DSN)
    conn_static = _InMemoryPortalConn(live_db_name="polymer_kb")
    svc_static = _PortalFakeService(
        conn_static,
        database_url="postgresql://polymer@127.0.0.1:5432/polymer_kb",
        expose_conn=False,
    )
    app_static = create_app(
        svc_static,
        auth_policy=_make_auth_policy(),
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    v1_settings = SimpleNamespace(
        pg_database="polymer_kb",
        database_url="postgresql://polymer@127.0.0.1:5432/polymer_kb",
    )
    with (
        patch.object(portal_extras_mod, "get_settings", return_value=v1_settings),
        patch.object(workflows_mod, "get_settings", return_value=v1_settings),
        TestClient(app_static) as client,
    ):
        r_blk = client.post(
            "/api/v1/feedback",
            headers={"X-API-Key": "key-pub-reader"},
            json={"query": "q", "rating": "up"},
        )
        assert r_blk.status_code == 409
        assert r_blk.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
        assert conn_static.tx_entry_statuses == []

    # 2) Live SELECT current_database() guard (hidden DSN) + IDLE rollback safety
    conn_live = _InMemoryPortalConn(live_db_name="polymer_kb")
    svc_live = _PortalFakeService(
        conn_live,
        database_url="postgresql://polymer@127.0.0.1:5432/",
        expose_conn=False,
    )
    app_live = create_app(
        svc_live,
        auth_policy=_make_auth_policy(),
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    hidden_settings = SimpleNamespace(
        pg_database="",
        database_url="postgresql://polymer@127.0.0.1:5432/",
    )
    with (
        patch.object(portal_extras_mod, "get_settings", return_value=hidden_settings),
        patch.object(workflows_mod, "get_settings", return_value=hidden_settings),
        TestClient(app_live) as client,
    ):
        r_live_blk = client.post(
            "/api/v1/feedback",
            headers={"X-API-Key": "key-pub-reader"},
            json={"query": "q", "rating": "up"},
        )
        assert r_live_blk.status_code == 409
        assert r_live_blk.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
        assert conn_live.rollback_calls == 1
        assert conn_live.info.transaction_status == TransactionStatus.IDLE
        assert conn_live.tx_entry_statuses == []

        # Non-admin allow_v1_write=True -> 403 FORBIDDEN_ROLE
        for key in ("key-pub-reader", "key-reviewer"):
            r_non_admin = client.post(
                "/api/v1/feedback",
                headers={"X-API-Key": key},
                json={"query": "q", "rating": "up", "allow_v1_write": True},
            )
            assert r_non_admin.status_code == 403
            assert r_non_admin.json()["error"]["code"] == "FORBIDDEN_ROLE"

        # Admin allow_v1_write=True -> 201
        r_admin = client.post(
            "/api/v1/feedback",
            headers={"X-API-Key": "key-admin"},
            json={"query": "q", "rating": "up", "allow_v1_write": True},
        )
        assert r_admin.status_code == 201
        assert r_admin.json()["feedback_id"] == 1


def test_feedback_get_handles_missing_table_gracefully_with_zero_ddl() -> None:
    conn = _InMemoryPortalConn(
        live_db_name="polymer_kb",
        feedback_table_exists=False,
    )
    app = create_app(
        _PortalFakeService(conn),
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    with TestClient(app) as client:
        resp = client.get("/api/v1/feedback?caller_scope_filter=public")
    assert resp.status_code == 200
    assert resp.json() == {
        "scope_tag": "public",
        "total": 0,
        "limit": 20,
        "offset": 0,
        "items": [],
    }
    assert conn.feedback_table_exists is False
    assert conn.rollback_calls == 1
    assert conn.info.transaction_status == TransactionStatus.IDLE
    assert not any("create table" in sql.lower() for sql in conn.executed)


# ---------------------------------------------------------------------------
# 3. /workbench SPA route, CSP blob:, retired ui.py, and hard redlines
# ---------------------------------------------------------------------------


def test_workbench_spa_route_dist_and_retired_fallback_and_csp_blob(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    spa_html = "<!doctype html><html><body><div id='root'>V3 Workbench</div></body></html>"
    (dist / "index.html").write_text(spa_html, encoding="utf-8")

    app_dist = create_app(
        PolymerKBService(),
        auth_policy=_make_auth_policy(),
        enable_mcp_http=False,
        web_dist_dir=dist,
        audit_log_enabled=False,
    )
    with TestClient(app_dist) as client:
        # Auth-exempt GET and HEAD on /workbench in api_key mode
        r_get = client.get("/workbench")
        assert r_get.status_code == 200
        assert r_get.text == spa_html
        assert r_get.headers["cache-control"] == "no-cache"
        csp = r_get.headers["content-security-policy"]
        assert "img-src 'self' data: blob:;" in csp
        assert "object-src 'none'" in csp

        r_head = client.head("/workbench")
        assert r_head.status_code == 200

    # When web/dist is missing, /workbench returns retired lightweight fallback
    app_fallback = create_app(
        PolymerKBService(),
        enable_mcp_http=False,
        web_dist_dir=tmp_path / "nonexistent",
        audit_log_enabled=False,
    )
    with TestClient(app_fallback) as client:
        r_fb = client.get("/workbench")
        assert r_fb.status_code == 200
        assert len(r_fb.text.encode("utf-8")) < 8192
        assert "<script" not in r_fb.text.lower()
        assert "web/dist" in r_fb.text


def test_retired_ui_module_size_zero_script_zero_cdn_and_escaping() -> None:
    ui_path = ROOT / "src" / "polymer_kb" / "api" / "ui.py"
    raw_source = ui_path.read_text(encoding="utf-8")
    assert len(raw_source.encode("utf-8")) < 6144
    assert "import awr" not in raw_source
    assert "scipy" not in raw_source
    assert "sklearn" not in raw_source

    html_doc = render_web_ui_html(
        title='<script>alert("x")</script>',
        active_profile='v1"x',
        db_name="db<1>",
        collection_name="col&1",
    )
    assert len(html_doc.encode("utf-8")) < 6144
    assert "<script" not in html_doc.lower()
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in html_doc
    assert "v1&quot;x" in html_doc
    assert "db&lt;1&gt;" in html_doc
    assert "col&amp;1" in html_doc
    for forbidden in ("http://", "https://", "innerHTML", "localStorage", "sessionStorage"):
        assert forbidden not in html_doc


def test_hard_redlines_15_path_openapi_zero_io_healthz_4_tool_mcp_and_sql006() -> None:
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
        paths = set(schema.json()["paths"])
        assert len(paths) == 15
        assert paths == _EXPECTED_OPENAPI_PATHS
        assert "/api/v1/evidence/{block_id}/page-image" not in paths
        assert "/api/v1/feedback" not in paths
        assert "/workbench" not in paths

    # FastMCP strictly 4 tools
    from polymer_kb.mcp.server import create_mcp_server

    tools = asyncio.run(create_mcp_server().list_tools())
    assert len(tools) == 4
    assert sorted(t.name for t in tools) == [
        "get_evidence_source",
        "query_structured_properties",
        "resolve_material_entity",
        "search_literature_evidence",
    ]

    # sql/006_answer_feedback.sql hygiene
    sql_path = ROOT / "sql" / "006_answer_feedback.sql"
    sql_text = sql_path.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS answer_feedback" in sql_text
    assert "CREATE INDEX IF NOT EXISTS idx_answer_feedback_scope_created" in sql_text
    assert "CHECK (rating IN ('up', 'down', 'flag'))" in sql_text
    for col in (
        "feedback_id",
        "created_at",
        "scope_tag",
        "request_id",
        "query",
        "resolved_query",
        "route_mode",
        "rating",
        "category",
        "note",
        "answer_excerpt",
        "citations_json",
        "client_role",
    ):
        assert col in sql_text

    # Reverse proxy CSP headers allow blob: for authenticated PDF page rendering
    for proxy_file in (ROOT / "deploy" / "Caddyfile", ROOT / "deploy" / "nginx.conf"):
        text = proxy_file.read_text(encoding="utf-8")
        assert "img-src 'self' data: blob:;" in text
        assert "object-src 'none'" in text


# ---------------------------------------------------------------------------
# 4. Wave 11.2 Adversarial Review Regression Tests (P0-3, P1-1, P2-1, P2-2)
# ---------------------------------------------------------------------------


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
                portal_extras_mod._render_pdf_page_png,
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
            # Simulates a pathological 300,000pt page at 0.01 scale -> 3000x4000 px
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
        png_bytes, n_pages, img_w, img_h = portal_extras_mod._render_pdf_page_png(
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


def test_feedback_get_missing_table_preserves_injected_intrans_connection() -> None:
    conn = _InMemoryPortalConn(
        live_db_name="polymer_kb_stress100",
        feedback_table_exists=False,
    )
    conn.info.transaction_status = TransactionStatus.INTRANS

    app = create_app(
        _PortalFakeService(conn),
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    with TestClient(app) as client:
        resp = client.get("/api/v1/feedback?caller_scope_filter=public")

    assert resp.status_code == 200
    assert resp.json() == {
        "scope_tag": "public",
        "total": 0,
        "limit": 20,
        "offset": 0,
        "items": [],
    }
    assert conn.rollback_calls == 0
    assert conn.tx_entry_statuses == [TransactionStatus.INTRANS]
    assert not any("create table" in sql.lower() for sql in conn.executed)


def test_workbench_auth_exempt_metrics_normalization_and_cors_pdf_headers(
    tmp_path: Path,
) -> None:
    # auth.py exempt path check
    assert is_auth_exempt_path("/workbench", "GET") is True
    assert is_auth_exempt_path("/workbench", "HEAD") is True
    assert is_auth_exempt_path("/workbench", "POST") is False

    # metrics.py path normalization check
    assert _normalize_path_group("/workbench") == "/workbench"
    assert _normalize_path_group("/api/v1/feedback") == "/api/v1/feedback"
    assert _normalize_path_group("/api/v1/evidence/blk1/page-image") == (
        "/api/v1/evidence/{id}/page-image"
    )
    assert _normalize_path_group("/api/v1/evidence/blk1/page-image?page_no=2&scale=1.5") == (
        "/api/v1/evidence/{id}/page-image"
    )
    assert _normalize_path_group("/api/v1/evidence/blk1") == "/api/v1/evidence/{id}"

    # CORS exposes X-PDF-* headers on PDF page-image endpoint & Vary preserves auth headers + Origin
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
        patch.object(portal_extras_mod, "get_settings", return_value=fake_settings),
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
