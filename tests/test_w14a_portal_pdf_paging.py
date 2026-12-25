"""Wave 14-A Slice A4 tests: authorized full-document PDF paging [1, page_count]."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import pypdfium2
from fastapi.testclient import TestClient

import polymer_kb.api.portal_extras as portal_extras_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal
from polymer_kb.api.service import PolymerKBService

_SHA = "e" * 64


def _write_pdf(path: Path, num_pages: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = pypdfium2.PdfDocument.new()
    try:
        for _ in range(num_pages):
            page = pdf.new_page(180.0, 240.0)
            page.close()
        pdf.save(str(path))
    finally:
        pdf.close()


class _FakeConn:
    def __init__(self, blocks: dict[tuple[str, str], dict[str, Any]]) -> None:
        self._blocks = blocks

    def cursor(self, **_kwargs: Any) -> Any:
        conn = self

        class _Cur:
            def __init__(self) -> None:
                self._row: dict[str, Any] | None = None

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

            def execute(self, sql: str, params: Any = None) -> Self:
                if "from parsed_blocks" in sql.lower():
                    bid, scope = params
                    found = conn._blocks.get((str(bid), str(scope)))
                    self._row = dict(found) if found is not None else None
                else:
                    self._row = None
                return self

            def fetchone(self) -> dict[str, Any] | None:
                return self._row

        return _Cur()


class _FakeService(PolymerKBService):
    def __init__(self, conn: _FakeConn) -> None:
        super().__init__(conn=conn, database_url="postgresql://polymer@127.0.0.1:5432/")
        self._pool_conn = conn

    @contextmanager
    def _connection(self) -> Iterator[_FakeConn]:
        yield self._pool_conn


def _policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-pub": AuthPrincipal(
                caller_id="pub",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
            "key-beta": AuthPrincipal(
                caller_id="beta",
                role="reader",
                allowed_scopes=frozenset({"public", "project:beta"}),
                authenticated=True,
            ),
        },
    )


def test_authorized_full_document_pdf_paging_and_scope_isolation(tmp_path: Path) -> None:
    cache_dir = tmp_path / "parsed_cache"
    pdf_path = cache_dir / _SHA / "vlm__deadbeef" / "datasheet_origin.pdf"
    _write_pdf(pdf_path, num_pages=6)

    conn = _FakeConn(
        blocks={
            ("blk_p3", "public"): {
                "block_id": "blk_p3",
                "doc_id": "doc_ds",
                "page_no": 3,
                "page_span": [3],
                "bbox": [100, 100, 400, 300],
                "sha256": _SHA,
                "parser_fingerprint": "vlm:deadbeef",
                "file_name": "datasheet.pdf",
                "scope_tag": "public",
            },
            ("blk_priv", "project:beta"): {
                "block_id": "blk_priv",
                "doc_id": "doc_priv",
                "page_no": 2,
                "page_span": [2],
                "bbox": [50, 50, 300, 200],
                "sha256": _SHA,
                "parser_fingerprint": "vlm:deadbeef",
                "file_name": "private.pdf",
                "scope_tag": "project:beta",
            },
        }
    )
    app = create_app(
        _FakeService(conn),
        auth_policy=_policy(),
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    fake_settings = SimpleNamespace(parsed_cache_dir=cache_dir)

    with (
        patch.object(portal_extras_mod, "get_settings", return_value=fake_settings),
        TestClient(app) as client,
    ):
        # Every page in [1, 6] is reachable for an authorized reader (no +/-1 403 truncation)
        for pg in (1, 2, 3, 4, 5, 6):
            resp = client.get(
                f"/api/v1/evidence/blk_p3/page-image?page_no={pg}",
                headers={"X-API-Key": "key-pub"},
            )
            assert resp.status_code == 200, f"expected 200 for page {pg}, got {resp.status_code}"
            assert resp.headers["x-pdf-page-no"] == str(pg)
            assert resp.headers["x-pdf-page-count"] == "6"
            assert resp.headers["x-pdf-block-page"] == "3"
            assert resp.content.startswith(b"\x89PNG\r\n\x1a\n")

        # page_no > page_count returns 400 (never 403) with page_count
        resp_hi = client.get(
            "/api/v1/evidence/blk_p3/page-image?page_no=7",
            headers={"X-API-Key": "key-pub"},
        )
        assert resp_hi.status_code == 400
        assert resp_hi.json() == {"detail": "page_out_of_range", "page_count": 6}

        # page_no < 1 rejected by query validation (422, never 403)
        resp_lo = client.get(
            "/api/v1/evidence/blk_p3/page-image?page_no=0",
            headers={"X-API-Key": "key-pub"},
        )
        assert resp_lo.status_code == 422

        # Cross-scope isolation strictly preserved
        resp_cross = client.get(
            "/api/v1/evidence/blk_priv/page-image?page_no=1&caller_scope_filter=public",
            headers={"X-API-Key": "key-pub"},
        )
        assert resp_cross.status_code == 404
        assert resp_cross.json() == {"detail": "not_found_or_out_of_scope"}

        resp_scope_denied = client.get(
            "/api/v1/evidence/blk_priv/page-image?page_no=1&caller_scope_filter=project:beta",
            headers={"X-API-Key": "key-pub"},
        )
        assert resp_scope_denied.status_code == 403

        # Authorized tenant caller can page the private doc across [1, 6]
        resp_beta = client.get(
            "/api/v1/evidence/blk_priv/page-image?page_no=6&caller_scope_filter=project:beta",
            headers={"X-API-Key": "key-beta"},
        )
        assert resp_beta.status_code == 200
        assert resp_beta.headers["x-pdf-page-no"] == "6"
        assert resp_beta.headers["x-pdf-block-page"] == "2"
