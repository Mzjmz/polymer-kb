"""Offline tests for W12-02 Slice 1: Online PDF upload async queue & gateway governance."""

from __future__ import annotations

import io
import json
import logging
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import pypdfium2
import pytest
from fastapi.testclient import TestClient
from psycopg.pq import TransactionStatus

import polymer_kb.api.document_upload as upload_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal
from polymer_kb.api.document_upload import (
    MAX_PDF_UPLOAD_BYTES,
    DocumentUploadJobManager,
    create_document_upload_router,
)
from polymer_kb.api.metrics import GatewayMetricsRegistry, _normalize_path_group
from polymer_kb.api.middleware import (
    AUDIT_LOGGER_NAME,
    _classify_action,
    _is_rate_limited_path,
    is_heavy_llm_path,
)
from polymer_kb.api.schemas import HealthResponse
from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.ingestion.pipeline import IngestionResult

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


def _minimal_pdf_with_text(text: str = "PA66 GF30 Tensile Strength 190 MPa") -> bytes:
    """Build a tiny, valid single-page PDF containing extractable ASCII text."""

    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin-1")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream\nendobj\n"
        ),
    ]
    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(buf.tell())
        buf.write(obj)
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.write(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return buf.getvalue()


def _blank_pdf_bytes() -> bytes:
    """Build a valid single-page blank PDF using pypdfium2."""

    pdf = pypdfium2.PdfDocument.new()
    try:
        page = pdf.new_page(200.0, 300.0)
        page.close()
        buf = io.BytesIO()
        pdf.save(buf)
        return buf.getvalue()
    finally:
        pdf.close()


class _FakeCursor:
    def __init__(self, db_name: str, existing_docs: list[dict[str, str]] | None = None) -> None:
        self._db_name = db_name
        self._existing_docs = existing_docs if existing_docs is not None else []
        self._last: dict[str, str] | None = None
        self._last_rows: list[dict[str, str]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        if "current_database()" in sql:
            self._last = {"db_name": self._db_name}
            self._last_rows = [self._last]
        elif "FROM raw_documents" in sql:
            sha = params.get("sha256") if isinstance(params, dict) else None
            doc_id = params.get("doc_id") if isinstance(params, dict) else None
            self._last_rows = [
                row
                for row in self._existing_docs
                if row.get("sha256") == sha or row.get("doc_id") == doc_id
            ]
            self._last = self._last_rows[0] if self._last_rows else None
        else:
            self._last = None
            self._last_rows = []

    def fetchone(self) -> dict[str, str] | None:
        return self._last

    def fetchall(self) -> list[dict[str, str]]:
        return list(self._last_rows)


class _FakeConn:
    def __init__(
        self,
        db_name: str = "polymer_kb_test",
        existing_docs: list[dict[str, str]] | None = None,
    ) -> None:
        self._db_name = db_name
        self._existing_docs = existing_docs if existing_docs is not None else []
        self.autocommit = False
        self.info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)
        self.rolled_back = 0

    def cursor(self, **_kwargs: Any) -> _FakeCursor:
        return _FakeCursor(self._db_name, existing_docs=self._existing_docs)

    def rollback(self) -> None:
        self.rolled_back += 1

    @contextmanager
    def transaction(self) -> Iterator[None]:
        yield


class _FakeService:
    default_verify_answer = True

    def __init__(
        self,
        *,
        db_name: str = "polymer_kb_test",
        database_url: str | None = None,
        inject_conn: bool = True,
        existing_docs: list[dict[str, str]] | None = None,
    ) -> None:
        self._conn = _FakeConn(db_name, existing_docs=existing_docs) if inject_conn else None
        self._database_url = database_url or f"postgresql://polymer:pw@127.0.0.1:5432/{db_name}"
        self._retriever = None

    @contextmanager
    def _connection(self) -> Iterator[_FakeConn]:
        yield self._conn if self._conn is not None else _FakeConn("polymer_kb_test")

    def health(self) -> HealthResponse:
        return HealthResponse(status="ok", service="polymer-kb")

    def close(self) -> None:
        return None


def _make_auth_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-reader": AuthPrincipal(
                caller_id="reader_u",
                role="reader",
                allowed_scopes=frozenset({"public", "project:alpha"}),
                authenticated=True,
            ),
            "key-rev-alpha": AuthPrincipal(
                caller_id="rev_alpha",
                role="reviewer",
                allowed_scopes=frozenset({"public", "project:alpha"}),
                authenticated=True,
            ),
            "key-rev-beta": AuthPrincipal(
                caller_id="rev_beta",
                role="reviewer",
                allowed_scopes=frozenset({"project:beta"}),
                authenticated=True,
            ),
            "key-admin": AuthPrincipal(
                caller_id="admin_u",
                role="admin",
                allowed_scopes=frozenset({"*"}),
                authenticated=True,
            ),
        },
    )


def _fake_ingestion_result(doc_id: str = "doc_test_123", blocks: int = 2) -> IngestionResult:
    return IngestionResult(
        doc_id=doc_id,
        sha256="a" * 64,
        revision_group_key=doc_id,
        doc_revision="v1",
        parser_fingerprint="pypdf_fallback:v1",
        parse_status="ready_for_index",
        blocks_total=blocks,
        tables_total=0,
        tables_merged=0,
        headerless_safe_deferrals=0,
        blocks_extracted=0,
        candidates_extracted=0,
        properties_inserted=1,
        auto_approved_count=1,
        pending_review_count=0,
        conflict_count=0,
        safe_deferral_count=0,
        grades_created=0,
        outbox_parsed_chunk_count=blocks,
        outbox_property_card_count=1,
        superseded_doc_ids=[],
        extraction_parse_failures=0,
    )


def _build_settings(tmp_path: Path, *, mineru_key: str = "", dashscope_key: str = "") -> Any:
    return SimpleNamespace(
        parsed_cache_dir=tmp_path / "parsed_cache",
        llm_cache_dir=tmp_path / "llm_cache",
        mineru_api_key=mineru_key,
        mineru_api_base_url="https://mineru.net/api/v4",
        dashscope_api_key=dashscope_key,
        dashscope_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        llm_cache_tenant_prefix="",
        gateway_circuit_breaker_threshold=5,
        gateway_circuit_breaker_reset_s=30.0,
        pg_database="polymer_kb",
        database_url="postgresql://polymer:pw@127.0.0.1:5432/polymer_kb",
    )


def _make_test_app(
    tmp_path: Path,
    *,
    service: _FakeService | None = None,
    auth_policy: AuthPolicy | None = None,
    mineru_parse_fn: Any = None,
    sync_fn: Any = None,
    llm_rate_limit_per_min: int | None = None,
    llm_rate_limit_burst: int | None = None,
) -> tuple[Any, DocumentUploadJobManager]:
    svc = service or _FakeService(db_name="polymer_kb_test")
    app = create_app(
        svc,  # type: ignore[arg-type]
        auth_policy=auth_policy or AuthPolicy(mode="none"),
        enable_mcp_http=False,
        llm_rate_limit_per_min=llm_rate_limit_per_min,
        llm_rate_limit_burst=llm_rate_limit_burst,
        audit_log_enabled=True,
    )
    mgr: DocumentUploadJobManager = app.state.document_upload_manager
    mgr._mineru_parse_fn = mineru_parse_fn
    mgr._sync_fn = sync_fn
    return app, mgr


# ---------------------------------------------------------------------------
# 1. Hard redlines: zero-IO import, 15-path OpenAPI, zero-IO /healthz
# ---------------------------------------------------------------------------


def test_import_document_upload_zero_io_and_openapi_locked() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import socket, polymer_kb.api.document_upload as m; "
                "from polymer_kb.api.app import create_app; "
                "app = create_app(enable_mcp_http=False); "
                "print(len(app.openapi()['paths'])); "
                "assert app.state.document_upload_manager._executor is None"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert proc.stdout.strip() == "15"

    app = create_app(enable_mcp_http=False, auth_policy=AuthPolicy(mode="none"))
    assert frozenset(app.openapi()["paths"].keys()) == _EXPECTED_OPENAPI_PATHS
    with TestClient(app) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"


# ---------------------------------------------------------------------------
# 2. Job manager bounded LRU & exception isolation
# ---------------------------------------------------------------------------


def test_job_manager_lru_eviction_scope_and_exception_redaction() -> None:
    mgr = DocumentUploadJobManager(max_jobs=3, max_workers=1)
    try:
        j1 = mgr.create_job(
            file_name="a.pdf", doc_type="TDS", polymer_family="PA66", scope_tag="public"
        )
        mgr.update_job(j1.job_id, status="completed")
        j2 = mgr.create_job(
            file_name="b.pdf", doc_type="TDS", polymer_family="PC", scope_tag="project:alpha"
        )
        mgr.update_job(j2.job_id, status="completed")
        j3 = mgr.create_job(
            file_name="c.pdf", doc_type="PAPER", polymer_family="PEEK", scope_tag="public"
        )
        mgr.update_job(j3.job_id, status="completed")

        # Touch j1 so j2 becomes LRU terminal job
        assert mgr.get_job(j1.job_id) is not None
        j4 = mgr.create_job(
            file_name="d.pdf", doc_type="TDS", polymer_family="PPSU", scope_tag="public"
        )
        assert mgr.get_job(j2.job_id) is None
        assert mgr.get_job(j1.job_id) is not None
        assert mgr.get_job(j4.job_id) is not None

        pub_jobs = mgr.list_jobs("public", limit=10)
        assert [j.job_id for j in pub_jobs] == [j4.job_id, j3.job_id, j1.job_id]
        assert mgr.list_jobs("project:alpha", limit=10) == []

        def _boom() -> None:
            raise RuntimeError("boom Authorization: Bearer sk-secret-12345")

        mgr.submit(j4.job_id, _boom)
        done = mgr.wait_for_job(j4.job_id, timeout=5.0)
        assert done is not None
        assert done.status == "failed"
        assert done.error is not None
        assert "sk-secret-12345" not in done.error
    finally:
        mgr.shutdown(wait=True)


# ---------------------------------------------------------------------------
# 3. Upload happy path, pypdf fallback, MinerU fallback & sync resilience
# ---------------------------------------------------------------------------


def test_upload_pypdf_fallback_with_real_pdf_and_origin_persistence(
    tmp_path: Path,
) -> None:
    captured: dict[str, Any] = {}
    synced_doc_ids: list[str] = []

    def _fake_ingest(conn: Any, payload: Any, metadata: Any, **kwargs: Any) -> IngestionResult:
        captured["payload"] = payload
        captured["metadata"] = metadata
        captured["kwargs"] = kwargs
        return _fake_ingestion_result("doc_pypdf_1", blocks=len(payload))

    def _fake_sync(doc_id: str) -> dict[str, Any]:
        synced_doc_ids.append(doc_id)
        return {
            "upserted_parsed_chunks": 2,
            "upserted_property_cards": 1,
            "deleted_parsed_chunks": 0,
            "deleted_property_cards": 0,
            "errors": [],
        }

    settings = _build_settings(tmp_path)
    app, mgr = _make_test_app(tmp_path, sync_fn=_fake_sync)
    pdf_bytes = _minimal_pdf_with_text("Zytel 70G33L PA66 GF30 Tensile 190 MPa")

    with (
        patch.object(upload_mod, "get_settings", return_value=settings),
        patch.object(upload_mod, "ingest_mineru_payload", side_effect=_fake_ingest),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/v1/documents/upload",
            files={"file": ("../../evil/Zytel_70G33L.pdf", pdf_bytes, "application/pdf")},
            data={
                "doc_type": "TDS",
                "polymer_family": "PA66",
                "caller_scope_filter": "public",
                "title": "Zytel 70G33L TDS",
                "manufacturer": "DuPont",
                "sync": "true",
            },
        )
        assert resp.status_code == 202
        queued = resp.json()
        assert queued["status"] == "queued"
        assert queued["file_name"] == "Zytel_70G33L.pdf"
        assert queued["doc_type"] == "TDS"
        assert queued["polymer_family"] == "PA66"
        assert queued["scope_tag"] == "public"

        done = mgr.wait_for_job(queued["job_id"], timeout=10.0)
        assert done is not None
        assert done.status == "completed"
        assert done.parser_backend == "pypdf_fallback"
        assert done.doc_id == "doc_pypdf_1"
        assert done.blocks_count == 2  # title + 1 text page
        assert done.properties_count == 1
        assert done.outbox_enqueued == 3
        assert done.synced_chunks == 3
        assert any("MinerU 未配置或离线，已自动降级为 pypdf 文本抽取" in w for w in done.warnings)
        assert synced_doc_ids == ["doc_pypdf_1"]

        # Real PDF text was extracted into content_list
        texts = [item["text"] for item in captured["payload"]]
        assert "Zytel 70G33L TDS" in texts[0]
        assert "190 MPa" in texts[1]
        assert captured["metadata"].manufacturer == "DuPont"

        # Temp upload dir cleaned up; origin PDF persisted safely for red-box rendering
        upload_dir = settings.parsed_cache_dir / "_uploads" / queued["job_id"]
        assert not upload_dir.exists()
        origin_matches = list(settings.parsed_cache_dir.rglob("*_origin.pdf"))
        assert len(origin_matches) == 1
        assert origin_matches[0].read_bytes() == pdf_bytes

        poll = client.get(f"/api/v1/documents/jobs/{queued['job_id']}")
        assert poll.status_code == 200
        assert poll.json()["status"] == "completed"


def test_upload_mineru_success_and_failure_fallback_with_sync_error_resilience(
    tmp_path: Path,
) -> None:
    settings = _build_settings(tmp_path)
    pdf_bytes = _blank_pdf_bytes()

    def _ok_mineru(_raw: bytes, _name: str) -> tuple[list[dict[str, Any]], str]:
        return ([{"type": "text", "page_idx": 0, "text": "MinerU parsed block"}], "vlm:abcd1234")

    app_ok, mgr_ok = _make_test_app(tmp_path, mineru_parse_fn=_ok_mineru)
    with (
        patch.object(upload_mod, "get_settings", return_value=settings),
        patch.object(
            upload_mod,
            "ingest_mineru_payload",
            return_value=_fake_ingestion_result("doc_mineru_1", blocks=1),
        ),
        TestClient(app_ok) as client,
    ):
        resp = client.post(
            "/api/v1/documents/upload",
            files={"file": ("sample.pdf", b"  \n" + pdf_bytes, "application/pdf")},
            data={"doc_type": "PAPER", "polymer_family": "PPSU", "sync": "false"},
        )
        assert resp.status_code == 202
        done = mgr_ok.wait_for_job(resp.json()["job_id"], timeout=10.0)
        assert done is not None
        assert done.status == "completed"
        assert done.parser_backend == "mineru"
        assert not any("pypdf" in w for w in done.warnings)

    def _fail_mineru(_raw: bytes, _name: str) -> Any:
        raise RuntimeError("MinerU timeout Bearer mineru-secret-xyz")

    def _fail_sync(_doc_id: str) -> dict[str, Any]:
        raise ConnectionError("Milvus offline postgresql://user:pass@host/db")

    app_fb, mgr_fb = _make_test_app(tmp_path, mineru_parse_fn=_fail_mineru, sync_fn=_fail_sync)
    with (
        patch.object(upload_mod, "get_settings", return_value=settings),
        patch.object(
            upload_mod,
            "ingest_mineru_payload",
            return_value=_fake_ingestion_result("doc_fb_1", blocks=1),
        ),
        TestClient(app_fb) as client,
    ):
        resp = client.post(
            "/api/v1/documents/upload",
            files={"file": ("scan.pdf", pdf_bytes, "application/pdf")},
            data={"doc_type": "PROJECT_REPORT", "polymer_family": "PA10T", "sync": "true"},
        )
        assert resp.status_code == 202
        done = mgr_fb.wait_for_job(resp.json()["job_id"], timeout=10.0)
        assert done is not None
        assert done.status == "completed"
        assert done.parser_backend == "pypdf_fallback"
        joined = "\n".join(done.warnings)
        assert "MinerU 未配置或离线，已自动降级为 pypdf 文本抽取" in joined
        assert "sync_failed:" in joined
        assert "mineru-secret-xyz" not in joined
        assert "user:pass" not in joined


# ---------------------------------------------------------------------------
# 4. Validation, 30 MiB 413, frozen v1 409, RBAC & cross-tenant 404
# ---------------------------------------------------------------------------


def test_upload_validation_errors_and_30mib_limit(tmp_path: Path) -> None:
    app, _ = _make_test_app(tmp_path)
    pdf_bytes = _minimal_pdf_with_text("ok")

    with TestClient(app) as client:
        # Empty file -> 422
        r_empty = client.post(
            "/api/v1/documents/upload",
            files={"file": ("empty.pdf", b"", "application/pdf")},
        )
        assert r_empty.status_code == 422
        assert r_empty.json()["error"]["code"] == "EMPTY_FILE"

        # Bad extension -> 422
        r_ext = client.post(
            "/api/v1/documents/upload",
            files={"file": ("notes.txt", pdf_bytes, "text/plain")},
        )
        assert r_ext.status_code == 422
        assert r_ext.json()["error"]["code"] == "UNSUPPORTED_FILE_TYPE"

        # Invalid PDF magic -> 422
        r_magic = client.post(
            "/api/v1/documents/upload",
            files={"file": ("fake.pdf", b"not a pdf at all", "application/pdf")},
        )
        assert r_magic.status_code == 422
        assert r_magic.json()["error"]["code"] == "INVALID_PDF"

        # Unknown polymer family -> 422
        r_fam = client.post(
            "/api/v1/documents/upload",
            files={"file": ("doc.pdf", pdf_bytes, "application/pdf")},
            data={"polymer_family": "NOT_A_FAMILY"},
        )
        assert r_fam.status_code == 422
        assert r_fam.json()["error"]["code"] == "INVALID_POLYMER_FAMILY"
        assert len(POLYMER_FAMILIES) == 34

        # Invalid doc_type -> 422
        r_type = client.post(
            "/api/v1/documents/upload",
            files={"file": ("doc.pdf", pdf_bytes, "application/pdf")},
            data={"doc_type": "LAB_EXPERIMENT"},
        )
        assert r_type.status_code == 422

        # NUL bytes in fields -> 422
        for data_patch in (
            {"polymer_family": "PA66\x00"},
            {"caller_scope_filter": "public\x00"},
            {"title": "hello\x00world"},
            {"manufacturer": "BASF\x00"},
        ):
            r_nul = client.post(
                "/api/v1/documents/upload",
                files={"file": ("doc.pdf", pdf_bytes, "application/pdf")},
                data=data_patch,
            )
            assert r_nul.status_code == 422

        # > 30 MiB -> 413 PAYLOAD_TOO_LARGE
        oversized = b"%PDF-1.4\n" + (b"0" * MAX_PDF_UPLOAD_BYTES)
        r_big = client.post(
            "/api/v1/documents/upload",
            files={"file": ("big.pdf", oversized, "application/pdf")},
        )
        assert r_big.status_code == 413
        assert r_big.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


def test_upload_multipart_above_2mib_json_guard_passes_middleware(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    app, mgr = _make_test_app(tmp_path)
    large_valid_pdf = _minimal_pdf_with_text("PA66 test") + (b"\n% " + b"x" * (3 * 1024 * 1024))

    with (
        patch.object(upload_mod, "get_settings", return_value=settings),
        patch.object(
            upload_mod,
            "ingest_mineru_payload",
            return_value=_fake_ingestion_result("doc_3mb", blocks=1),
        ),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/v1/documents/upload",
            files={"file": ("large.pdf", large_valid_pdf, "application/pdf")},
            data={"polymer_family": "PTFE", "sync": "false"},
        )
        assert resp.status_code == 202
        done = mgr.wait_for_job(resp.json()["job_id"], timeout=10.0)
        assert done is not None
        assert done.status == "completed"


def test_upload_frozen_v1_guard_static_and_live_409(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    pdf_bytes = _minimal_pdf_with_text("frozen check")

    # Static DSN pointing at frozen polymer_kb
    static_svc = _FakeService(
        db_name="polymer_kb",
        database_url="postgresql://polymer:pw@127.0.0.1:5432/polymer_kb",
        inject_conn=False,
    )
    app_static, mgr_static = _make_test_app(tmp_path, service=static_svc)
    with (
        patch.object(upload_mod, "get_settings", return_value=settings),
        TestClient(app_static) as client,
    ):
        r = client.post(
            "/api/v1/documents/upload",
            files={"file": ("a.pdf", pdf_bytes, "application/pdf")},
        )
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
        assert mgr_static.list_jobs("public") == []
        assert not (settings.parsed_cache_dir / "_uploads").exists()

    # Live SELECT current_database() returning polymer_kb even with non-v1 DSN label
    live_svc = _FakeService(
        db_name="polymer_kb",
        database_url="postgresql://polymer:pw@127.0.0.1:5432/other_alias",
        inject_conn=True,
    )
    app_live, mgr_live = _make_test_app(tmp_path, service=live_svc)
    with (
        patch.object(upload_mod, "get_settings", return_value=settings),
        TestClient(app_live) as client,
    ):
        r = client.post(
            "/api/v1/documents/upload",
            files={"file": ("a.pdf", pdf_bytes, "application/pdf")},
        )
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
        assert live_svc._conn is not None
        assert live_svc._conn.rolled_back >= 1
        assert mgr_live.list_jobs("public") == []


def test_upload_rbac_and_cross_tenant_404_anti_enumeration(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    policy = _make_auth_policy()
    svc = _FakeService(db_name="polymer_kb", inject_conn=True)
    app, mgr = _make_test_app(tmp_path, service=svc, auth_policy=policy)
    pdf_bytes = _minimal_pdf_with_text("scoped")

    with (
        patch.object(upload_mod, "get_settings", return_value=settings),
        patch.object(
            upload_mod,
            "ingest_mineru_payload",
            return_value=_fake_ingestion_result("doc_alpha", blocks=1),
        ),
        TestClient(app) as client,
    ):
        # Missing key -> 401
        r_unauth = client.post(
            "/api/v1/documents/upload",
            files={"file": ("a.pdf", pdf_bytes, "application/pdf")},
        )
        assert r_unauth.status_code == 401

        # Reader role -> 403
        r_reader = client.post(
            "/api/v1/documents/upload",
            headers={"X-API-Key": "key-reader"},
            files={"file": ("a.pdf", pdf_bytes, "application/pdf")},
            data={"caller_scope_filter": "project:alpha", "allow_v1_write": "true"},
        )
        assert r_reader.status_code == 403

        # Reviewer cannot override frozen v1 write
        r_rev_override = client.post(
            "/api/v1/documents/upload",
            headers={"X-API-Key": "key-rev-alpha"},
            files={"file": ("a.pdf", pdf_bytes, "application/pdf")},
            data={"caller_scope_filter": "project:alpha", "allow_v1_write": "true"},
        )
        assert r_rev_override.status_code == 403

        # Reviewer cannot upload outside allowed scope
        r_cross = client.post(
            "/api/v1/documents/upload",
            headers={"X-API-Key": "key-rev-alpha"},
            files={"file": ("a.pdf", pdf_bytes, "application/pdf")},
            data={"caller_scope_filter": "project:beta"},
        )
        assert r_cross.status_code == 403

        # Admin can override frozen v1 and upload to project:alpha
        r_ok = client.post(
            "/api/v1/documents/upload",
            headers={"X-API-Key": "key-admin"},
            files={"file": ("alpha.pdf", pdf_bytes, "application/pdf")},
            data={
                "caller_scope_filter": "project:alpha",
                "allow_v1_write": "true",
                "sync": "false",
            },
        )
        assert r_ok.status_code == 202
        alpha_job_id = r_ok.json()["job_id"]
        mgr.wait_for_job(alpha_job_id, timeout=10.0)

        # Cross-tenant GET returns identical 404 body to nonexistent job
        r_other_tenant = client.get(
            f"/api/v1/documents/jobs/{alpha_job_id}",
            headers={"X-API-Key": "key-rev-beta"},
        )
        r_missing = client.get(
            "/api/v1/documents/jobs/job_does_not_exist",
            headers={"X-API-Key": "key-rev-beta"},
        )
        assert r_other_tenant.status_code == 404
        assert r_missing.status_code == 404
        assert r_other_tenant.json() == r_missing.json() == {"detail": "job_not_found"}

        # Scoped list endpoint hides project:alpha jobs from project:beta caller
        r_list_beta = client.get(
            "/api/v1/documents/jobs?caller_scope_filter=project:beta",
            headers={"X-API-Key": "key-rev-beta"},
        )
        assert r_list_beta.status_code == 200
        assert r_list_beta.json() == {"scope_tag": "project:beta", "jobs": []}

        r_list_alpha = client.get(
            "/api/v1/documents/jobs?caller_scope_filter=project:alpha",
            headers={"X-API-Key": "key-rev-alpha"},
        )
        assert r_list_alpha.status_code == 200
        assert len(r_list_alpha.json()["jobs"]) == 1
        assert r_list_alpha.json()["jobs"][0]["job_id"] == alpha_job_id


# ---------------------------------------------------------------------------
# 5. Gateway governance: metrics normalization, rate limit & audit actions
# ---------------------------------------------------------------------------


def test_metrics_and_middleware_governance_for_upload_and_patch_run(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert _normalize_path_group("/api/v1/documents/upload") == "/api/v1/documents/upload"
    assert _normalize_path_group("/api/v1/documents/jobs") == "/api/v1/documents/jobs"
    assert _normalize_path_group("/api/v1/documents/jobs/job_abc123") == (
        "/api/v1/documents/jobs/{job_id}"
    )
    assert _normalize_path_group("/api/v1/projects/alpha/runs/R01") == (
        "/api/v1/projects/{project_code}/runs/{run_code}"
    )
    assert _normalize_path_group("/api/v1/projects/alpha/runs/clone") == (
        "/api/v1/projects/{code}/runs/clone"
    )

    assert _classify_action("POST", "/api/v1/documents/upload") == "upload_document"
    assert _classify_action("GET", "/api/v1/documents/jobs") == "list_document_jobs"
    assert _classify_action("GET", "/api/v1/documents/jobs/job_1") == "get_document_job"
    assert _classify_action("PATCH", "/api/v1/projects/alpha/runs/R01") == "patch_run"
    assert _classify_action("POST", "/api/v1/projects/alpha/runs/clone") == "clone_run"

    assert _is_rate_limited_path("/api/v1/documents/upload", "POST") is True
    assert _is_rate_limited_path("/api/v1/projects/alpha/runs/R01", "PATCH") is True
    assert is_heavy_llm_path("/api/v1/documents/upload", "POST") is False
    assert is_heavy_llm_path("/api/v1/projects/alpha/runs/R01", "PATCH") is False

    settings = _build_settings(tmp_path)
    app, mgr = _make_test_app(
        tmp_path,
        llm_rate_limit_per_min=60,
        llm_rate_limit_burst=1,
    )
    pdf_bytes = _minimal_pdf_with_text("rate limit test")

    with (
        caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME),
        patch.object(upload_mod, "get_settings", return_value=settings),
        patch.object(
            upload_mod,
            "ingest_mineru_payload",
            return_value=_fake_ingestion_result("doc_rl_1", blocks=1),
        ),
        TestClient(app) as client,
    ):
        r1 = client.post(
            "/api/v1/documents/upload",
            files={"file": ("rl.pdf", pdf_bytes, "application/pdf")},
            data={"sync": "false"},
        )
        assert r1.status_code == 202
        mgr.wait_for_job(r1.json()["job_id"], timeout=10.0)

        r2 = client.post(
            "/api/v1/documents/upload",
            files={"file": ("rl2.pdf", pdf_bytes, "application/pdf")},
            data={"sync": "false"},
        )
        assert r2.status_code == 429
        assert r2.json()["error"]["code"] == "TOO_MANY_REQUESTS"

        audit_records = [
            json.loads(rec.getMessage())
            for rec in caplog.records
            if rec.name == AUDIT_LOGGER_NAME and rec.getMessage().startswith("{")
        ]
        assert any(rec["action"] == "upload_document" for rec in audit_records)
        reg: GatewayMetricsRegistry = app.state.metrics_registry
        prom = reg.render_prometheus()
        assert 'path_group="/api/v1/documents/upload"' in prom


def test_standalone_router_factory_works_directly() -> None:
    mgr = DocumentUploadJobManager(max_jobs=10, max_workers=1)
    try:
        router = create_document_upload_router(
            _FakeService(),
            policy_provider=lambda: AuthPolicy(mode="none"),
            require_authenticated=lambda: None,
            enforce_scope=lambda s: s,
            job_manager=mgr,
        )
        paths = {route.path for route in router.routes}
        assert paths == {
            "/api/v1/documents/upload",
            "/api/v1/documents/jobs/{job_id}",
            "/api/v1/documents/jobs",
        }
        assert all(not getattr(route, "include_in_schema", True) for route in router.routes)
    finally:
        mgr.shutdown(wait=True)


# ---------------------------------------------------------------------------
# 6. Toxic-review regressions: B1, M1, m1, m2, m5
# ---------------------------------------------------------------------------


def test_b1_cross_tenant_same_sha256_conflict_rejected_without_leak(tmp_path: Path) -> None:
    import hashlib

    settings = _build_settings(tmp_path)
    pdf_bytes = _minimal_pdf_with_text("Confidential PA66 formulation")
    sha256 = hashlib.sha256(pdf_bytes).hexdigest()
    alpha_doc_id = f"doc_{sha256[:12]}"
    existing_docs = [
        {"doc_id": alpha_doc_id, "sha256": sha256, "scope_tag": "project:alpha"}
    ]
    svc = _FakeService(db_name="polymer_kb_test", existing_docs=existing_docs)
    app, mgr = _make_test_app(tmp_path, service=svc, auth_policy=_make_auth_policy())
    ingest_called = False

    def _should_not_run(*_args: Any, **_kwargs: Any) -> IngestionResult:
        nonlocal ingest_called
        ingest_called = True
        return _fake_ingestion_result("doc_hijacked")

    with (
        patch.object(upload_mod, "get_settings", return_value=settings),
        patch.object(upload_mod, "ingest_mineru_payload", side_effect=_should_not_run),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/v1/documents/upload",
            headers={"X-API-Key": "key-rev-beta"},
            files={"file": ("dup.pdf", pdf_bytes, "application/pdf")},
            data={"caller_scope_filter": "project:beta", "sync": "false"},
        )
        assert resp.status_code == 202
        job_id = resp.json()["job_id"]
        done = mgr.wait_for_job(job_id, timeout=10.0)
        assert done is not None
        assert done.status == "failed"
        assert ingest_called is False
        assert done.error is not None
        assert (
            done.error
            == "Document upload rejected due to a storage or workspace scope conflict."
        )
        assert "same content" not in done.error.lower()
        assert "another workspace" not in done.error.lower()
        assert "project:alpha" not in done.error
        assert alpha_doc_id not in done.error
        # Original tenant doc intact, no origin PDF or temp upload dir written
        assert existing_docs[0]["scope_tag"] == "project:alpha"
        assert list(settings.parsed_cache_dir.rglob("*_origin.pdf")) == []
        assert not (settings.parsed_cache_dir / "_uploads" / job_id).exists()


def test_m1_active_queue_backpressure_returns_429_without_evicting_active_jobs(
    tmp_path: Path,
) -> None:
    import threading

    settings = _build_settings(tmp_path)
    pdf_bytes = _minimal_pdf_with_text("backpressure")
    release = threading.Event()
    started = threading.Event()
    started_count = 0
    started_lock = threading.Lock()

    def _blocking_parse(_raw: bytes, _name: str) -> tuple[list[dict[str, Any]], str]:
        nonlocal started_count
        with started_lock:
            started_count += 1
            if started_count >= 1:
                started.set()
        release.wait(timeout=5.0)
        return ([{"type": "text", "page_idx": 0, "text": "ok"}], "vlm:12345678")

    app, mgr = _make_test_app(tmp_path, mineru_parse_fn=_blocking_parse)
    mgr._max_jobs = 2
    mgr._max_active_jobs = 2

    with (
        patch.object(upload_mod, "get_settings", return_value=settings),
        patch.object(
            upload_mod,
            "ingest_mineru_payload",
            return_value=_fake_ingestion_result("doc_bp", blocks=1),
        ),
        TestClient(app) as client,
    ):
        r1 = client.post(
            "/api/v1/documents/upload",
            files={"file": ("one.pdf", pdf_bytes, "application/pdf")},
            data={"sync": "false"},
        )
        r2 = client.post(
            "/api/v1/documents/upload",
            files={"file": ("two.pdf", pdf_bytes, "application/pdf")},
            data={"sync": "false"},
        )
        assert r1.status_code == 202
        assert r2.status_code == 202
        assert started.wait(timeout=5.0)
        j1_id = r1.json()["job_id"]
        j2_id = r2.json()["job_id"]

        # 3rd upload must be rejected with 429 and Retry-After without evicting active jobs
        r3 = client.post(
            "/api/v1/documents/upload",
            files={"file": ("three.pdf", pdf_bytes, "application/pdf")},
            data={"sync": "false"},
        )
        assert r3.status_code == 429
        assert r3.json()["error"]["code"] == "TOO_MANY_REQUESTS"
        assert int(r3.headers["Retry-After"]) >= 1
        assert mgr.peek_job(j1_id) is not None
        assert mgr.peek_job(j2_id) is not None

        release.set()
        d1 = mgr.wait_for_job(j1_id, timeout=10.0)
        d2 = mgr.wait_for_job(j2_id, timeout=10.0)
        assert d1 is not None and d1.status == "completed"
        assert d2 is not None and d2.status == "completed"

        # Now capacity freed -> new upload accepted
        r4 = client.post(
            "/api/v1/documents/upload",
            files={"file": ("four.pdf", pdf_bytes, "application/pdf")},
            data={"sync": "false"},
        )
        assert r4.status_code == 202
        mgr.wait_for_job(r4.json()["job_id"], timeout=10.0)


def test_m1_cross_tenant_get_does_not_refresh_lru(tmp_path: Path) -> None:
    app, mgr = _make_test_app(tmp_path, auth_policy=_make_auth_policy())
    j_alpha = mgr.create_job(
        file_name="alpha.pdf", doc_type="TDS", polymer_family="PA66", scope_tag="project:alpha"
    )
    mgr.update_job(j_alpha.job_id, status="completed")
    j_beta = mgr.create_job(
        file_name="beta.pdf", doc_type="TDS", polymer_family="PC", scope_tag="project:beta"
    )
    mgr.update_job(j_beta.job_id, status="completed")

    assert list(mgr._jobs.keys()) == [j_alpha.job_id, j_beta.job_id]
    with TestClient(app) as client:
        # Unauthorized cross-tenant probe must NOT reorder LRU
        r_probe = client.get(
            f"/api/v1/documents/jobs/{j_alpha.job_id}",
            headers={"X-API-Key": "key-rev-beta"},
        )
        assert r_probe.status_code == 404
        assert r_probe.json() == {"detail": "job_not_found"}
        assert list(mgr._jobs.keys()) == [j_alpha.job_id, j_beta.job_id]

        # Authorized read refreshes LRU
        r_ok = client.get(
            f"/api/v1/documents/jobs/{j_alpha.job_id}",
            headers={"X-API-Key": "key-rev-alpha"},
        )
        assert r_ok.status_code == 200
        assert list(mgr._jobs.keys()) == [j_beta.job_id, j_alpha.job_id]


def test_m2_shutdown_returns_503_without_orphan_job_or_temp_files(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    pdf_bytes = _minimal_pdf_with_text("shutdown test")
    app, mgr = _make_test_app(tmp_path)

    with (
        patch.object(upload_mod, "get_settings", return_value=settings),
        TestClient(app) as client,
    ):
        # Case A: manager already closed before create_job
        mgr.shutdown(wait=True)
        r_closed = client.post(
            "/api/v1/documents/upload",
            files={"file": ("s1.pdf", pdf_bytes, "application/pdf")},
        )
        assert r_closed.status_code == 503
        assert r_closed.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
        assert mgr.list_jobs("public") == []
        assert not (settings.parsed_cache_dir / "_uploads").exists()

        # Case B: manager closes between create_job and submit
        mgr2 = DocumentUploadJobManager(max_jobs=10, max_workers=1)
        mgr2._closed = False
        app.state.document_upload_manager = mgr2

        def _closed_submit(_job_id: str, _fn: Any) -> Any:
            raise upload_mod.UploadManagerClosedError("shutting down")

        # Recreate app wired to mgr2 for clean closure binding
        app2 = create_app(
            _FakeService(),  # type: ignore[arg-type]
            auth_policy=AuthPolicy(mode="none"),
            enable_mcp_http=False,
        )
        mgr_race: DocumentUploadJobManager = app2.state.document_upload_manager
        with (
            patch.object(mgr_race, "submit", side_effect=_closed_submit),
            TestClient(app2) as client2,
        ):
            r_race = client2.post(
                "/api/v1/documents/upload",
                files={"file": ("s2.pdf", pdf_bytes, "application/pdf")},
            )
            assert r_race.status_code == 503
            assert r_race.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
            assert mgr_race.list_jobs("public") == []
            uploads_dir = settings.parsed_cache_dir / "_uploads"
            assert not uploads_dir.exists() or list(uploads_dir.iterdir()) == []


def test_m5_dashscope_client_shares_circuit_breaker(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path, dashscope_key="sk-fake-key-for-ctor-check")
    captured_kwargs: dict[str, Any] = {}

    class _DummyDSClient:
        def __init__(self, *_args: Any, **kwargs: Any) -> None:
            captured_kwargs.update(kwargs)

        def close(self) -> None:
            return None

    app, mgr = _make_test_app(tmp_path)
    pdf_bytes = _minimal_pdf_with_text("cb share test")

    with (
        patch.object(upload_mod, "get_settings", return_value=settings),
        patch("polymer_kb.clients.dashscope.DashScopeClient", _DummyDSClient),
        patch.object(
            upload_mod,
            "ingest_mineru_payload",
            return_value=_fake_ingestion_result("doc_cb", blocks=1),
        ),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/v1/documents/upload",
            files={"file": ("cb.pdf", pdf_bytes, "application/pdf")},
            data={"sync": "false"},
        )
        assert resp.status_code == 202
        done = mgr.wait_for_job(resp.json()["job_id"], timeout=10.0)
        assert done is not None and done.status == "completed"
        assert captured_kwargs.get("share_circuit_breaker") is True

