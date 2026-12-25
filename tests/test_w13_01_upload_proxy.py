"""Tests for W13-01 Slice 2: proxy upload ceiling, streaming upload, and neutral conflict error."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import pytest
from fastapi.responses import JSONResponse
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
from polymer_kb.api.schemas import HealthResponse
from polymer_kb.ingestion.pipeline import IngestionResult

ROOT = Path(__file__).resolve().parents[1]


class _CountingUploadFile:
    """Async UploadFile double tracking read calls, bytes read, and close state."""

    def __init__(
        self,
        *,
        filename: str,
        chunks: list[bytes] | None = None,
        chunk_generator: Callable[[int, int], bytes] | None = None,
    ) -> None:
        self.filename = filename
        self._chunks = list(chunks or [])
        self._chunk_generator = chunk_generator
        self._idx = 0
        self.read_calls = 0
        self.bytes_read = 0
        self.closed = False

    async def read(self, size: int = -1) -> bytes:
        self.read_calls += 1
        if self._chunk_generator is not None:
            data = self._chunk_generator(self._idx, size)
            self._idx += 1
            self.bytes_read += len(data)
            return data
        if self._idx >= len(self._chunks):
            return b""
        data = self._chunks[self._idx]
        self._idx += 1
        self.bytes_read += len(data)
        return data

    async def close(self) -> None:
        self.closed = True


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

    def cursor(self, **_kwargs: Any) -> _FakeCursor:
        return _FakeCursor(self._db_name, existing_docs=self._existing_docs)

    def rollback(self) -> None:
        return None

    @contextmanager
    def transaction(self) -> Iterator[None]:
        yield


class _FakeService:
    default_verify_answer = True

    def __init__(
        self,
        *,
        db_name: str = "polymer_kb_test",
        existing_docs: list[dict[str, str]] | None = None,
    ) -> None:
        self._conn = _FakeConn(db_name, existing_docs=existing_docs)
        self._database_url = f"postgresql://polymer:pw@127.0.0.1:5432/{db_name}"
        self._retriever = None

    @contextmanager
    def _connection(self) -> Iterator[_FakeConn]:
        yield self._conn

    def health(self) -> HealthResponse:
        return HealthResponse(status="ok", service="polymer-kb")

    def close(self) -> None:
        return None


def _build_settings(tmp_path: Path) -> Any:
    return SimpleNamespace(
        parsed_cache_dir=tmp_path / "parsed_cache",
        llm_cache_dir=tmp_path / "llm_cache",
        mineru_api_key="",
        mineru_api_base_url="https://mineru.net/api/v4",
        dashscope_api_key="",
        dashscope_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        llm_cache_tenant_prefix="",
        gateway_circuit_breaker_threshold=5,
        gateway_circuit_breaker_reset_s=30.0,
        pg_database="polymer_kb",
        database_url="postgresql://polymer:pw@127.0.0.1:5432/polymer_kb",
    )


def _get_upload_endpoint(manager: DocumentUploadJobManager, service: _FakeService | None = None) -> Any:
    router = create_document_upload_router(
        service or _FakeService(),
        policy_provider=lambda: AuthPolicy(mode="none"),
        require_authenticated=lambda: None,
        enforce_scope=lambda s: s,
        job_manager=manager,
    )
    for route in router.routes:
        if getattr(route, "path", None) == "/api/v1/documents/upload":
            return route.endpoint
    raise AssertionError("upload endpoint not found")


def _json_body(resp: JSONResponse) -> dict[str, Any]:
    return json.loads(bytes(resp.body).decode("utf-8"))


def test_proxy_templates_allow_35m_upload_ceiling() -> None:
    caddy = (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    nginx = (ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
    assert re.search(r"\bmax_size\s+35MB\b", caddy)
    assert re.search(r"\bclient_max_body_size\s+35m;", nginx)
    assert not re.search(r"\bmax_size\s+12MB\b", caddy)
    assert not re.search(r"\bclient_max_body_size\s+12m;", nginx)


def test_queue_full_returns_429_without_reading_any_file_bytes(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    mgr = DocumentUploadJobManager(max_jobs=1, max_active_jobs=1, max_workers=1)
    try:
        # Occupy the sole active slot.
        mgr.create_job(
            file_name="active.pdf",
            doc_type="TDS",
            polymer_family="PA66",
            scope_tag="public",
        )
        endpoint = _get_upload_endpoint(mgr)
        upload = _CountingUploadFile(
            filename="should_not_read.pdf",
            chunks=[b"%PDF-1.4\nhello"],
        )
        with patch.object(upload_mod, "get_settings", return_value=settings):
            resp = asyncio.run(endpoint(file=upload))

        assert isinstance(resp, JSONResponse)
        assert resp.status_code == 429
        assert resp.headers.get("Retry-After") == "1"
        assert _json_body(resp)["error"]["code"] == "TOO_MANY_REQUESTS"
        assert upload.read_calls == 0
        assert upload.bytes_read == 0
        assert upload.closed is True
        assert not (settings.parsed_cache_dir / "_uploads").exists()
    finally:
        mgr.shutdown(wait=True)


def test_streaming_write_aborts_immediately_over_30mib_and_cleans_up(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    mgr = DocumentUploadJobManager(max_jobs=2, max_active_jobs=1, max_workers=1)
    chunk_size = upload_mod._UPLOAD_CHUNK_BYTES
    limit_chunks = MAX_PDF_UPLOAD_BYTES // chunk_size
    assert MAX_PDF_UPLOAD_BYTES % chunk_size == 0

    def _gen(idx: int, _size: int) -> bytes:
        # First chunk after crossing 30 MiB triggers 413; any further read fails the test.
        if idx > limit_chunks + 1:
            raise AssertionError("Handler continued reading after exceeding MAX_PDF_UPLOAD_BYTES")
        if idx == 0:
            return b"%PDF-1.4\n" + b"a" * (chunk_size - 9)
        return b"b" * chunk_size

    try:
        endpoint = _get_upload_endpoint(mgr)
        upload = _CountingUploadFile(filename="huge.pdf", chunk_generator=_gen)
        with patch.object(upload_mod, "get_settings", return_value=settings):
            resp = asyncio.run(endpoint(file=upload))

        assert isinstance(resp, JSONResponse)
        assert resp.status_code == 413
        assert _json_body(resp)["error"]["code"] == "PAYLOAD_TOO_LARGE"
        # Stopped right at the chunk that exceeded MAX_PDF_UPLOAD_BYTES.
        assert upload.bytes_read == MAX_PDF_UPLOAD_BYTES + chunk_size
        assert upload.read_calls == limit_chunks + 1
        assert upload.closed is True
        assert mgr.list_jobs("public") == []
        uploads_root = settings.parsed_cache_dir / "_uploads"
        assert not uploads_root.exists() or list(uploads_root.iterdir()) == []
    finally:
        mgr.shutdown(wait=True)


def test_empty_and_invalid_pdf_cleanup_temp_dir_and_release_job_slot(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    mgr = DocumentUploadJobManager(max_jobs=2, max_active_jobs=1, max_workers=1)
    try:
        endpoint = _get_upload_endpoint(mgr)
        uploads_root = settings.parsed_cache_dir / "_uploads"

        with patch.object(upload_mod, "get_settings", return_value=settings):
            empty_upload = _CountingUploadFile(filename="empty.pdf", chunks=[])
            r_empty = asyncio.run(endpoint(file=empty_upload))
            assert isinstance(r_empty, JSONResponse)
            assert r_empty.status_code == 422
            assert _json_body(r_empty)["error"]["code"] == "EMPTY_FILE"
            assert empty_upload.closed is True
            assert mgr.list_jobs("public") == []
            assert not uploads_root.exists() or list(uploads_root.iterdir()) == []

            # Slot is freed so a subsequent invalid-magic upload runs (and also releases its slot).
            bad_upload = _CountingUploadFile(
                filename="fake.pdf",
                chunks=[b"not a pdf header at all"],
            )
            r_bad = asyncio.run(endpoint(file=bad_upload))
            assert isinstance(r_bad, JSONResponse)
            assert r_bad.status_code == 422
            assert _json_body(r_bad)["error"]["code"] == "INVALID_PDF"
            assert bad_upload.closed is True
            assert mgr.list_jobs("public") == []
            assert not uploads_root.exists() or list(uploads_root.iterdir()) == []

            # Confirm the sole active slot is still completely free.
            slot_check = mgr.create_job(
                file_name="after.pdf",
                doc_type="TDS",
                polymer_family="PA66",
                scope_tag="public",
            )
            assert slot_check.status == "queued"
    finally:
        mgr.shutdown(wait=True)


def test_mid_stream_error_closes_file_cleans_dir_and_releases_slot(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    mgr = DocumentUploadJobManager(max_jobs=2, max_active_jobs=1, max_workers=1)

    def _boom_gen(idx: int, _size: int) -> bytes:
        if idx == 0:
            return b"%PDF-1.4\npartial"
        raise RuntimeError("client disconnected mid-stream")

    try:
        endpoint = _get_upload_endpoint(mgr)
        upload = _CountingUploadFile(filename="drop.pdf", chunk_generator=_boom_gen)
        with (
            patch.object(upload_mod, "get_settings", return_value=settings),
            pytest.raises(RuntimeError, match="client disconnected mid-stream"),
        ):
            asyncio.run(endpoint(file=upload))

        assert upload.closed is True
        assert mgr.list_jobs("public") == []
        uploads_root = settings.parsed_cache_dir / "_uploads"
        assert not uploads_root.exists() or list(uploads_root.iterdir()) == []
    finally:
        mgr.shutdown(wait=True)


def _minimal_valid_pdf(text: str = "Confidential PA66 sample") -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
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


def test_cross_tenant_conflict_uses_neutral_non_leaking_message(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    pdf_bytes = _minimal_valid_pdf()
    sha256 = hashlib.sha256(pdf_bytes).hexdigest()
    alpha_doc_id = f"doc_{sha256[:12]}"
    existing_docs = [{"doc_id": alpha_doc_id, "sha256": sha256, "scope_tag": "project:alpha"}]

    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-beta": AuthPrincipal(
                caller_id="rev_beta",
                role="reviewer",
                allowed_scopes=frozenset({"project:beta"}),
                authenticated=True,
            ),
        },
    )
    svc = _FakeService(db_name="polymer_kb_test", existing_docs=existing_docs)
    app = create_app(svc, auth_policy=policy, enable_mcp_http=False)  # type: ignore[arg-type]
    mgr: DocumentUploadJobManager = app.state.document_upload_manager

    def _unexpected_ingest(*_args: Any, **_kwargs: Any) -> IngestionResult:
        raise AssertionError("ingest_mineru_payload must not run on cross-tenant conflict")

    with (
        patch.object(upload_mod, "get_settings", return_value=settings),
        patch.object(upload_mod, "ingest_mineru_payload", side_effect=_unexpected_ingest),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/v1/documents/upload",
            headers={"X-API-Key": "key-beta"},
            files={"file": ("dup.pdf", pdf_bytes, "application/pdf")},
            data={"caller_scope_filter": "project:beta", "sync": "false"},
        )
        assert resp.status_code == 202
        done = mgr.wait_for_job(resp.json()["job_id"], timeout=10.0)
        assert done is not None
        assert done.status == "failed"
        assert done.error is not None
        lowered = done.error.lower()
        assert "same content" not in lowered
        assert "another workspace" not in lowered
        assert "project:alpha" not in done.error
        assert alpha_doc_id not in done.error
        assert (
            done.error
            == "Document upload rejected due to a storage or workspace scope conflict."
        )


def test_split_chunk_pdf_magic_header_accepted(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    pdf_bytes = _minimal_valid_pdf("split magic ok")
    # Split `%PDF-` directly across two chunks with leading whitespace.
    raw = b"  " + pdf_bytes
    chunks = [raw[:5], raw[5:]]  # b"  %PD", b"F-1.4\n..."
    mgr = DocumentUploadJobManager(max_jobs=2, max_active_jobs=1, max_workers=1)
    try:
        endpoint = _get_upload_endpoint(mgr)
        upload = _CountingUploadFile(filename="split.pdf", chunks=chunks)
        with (
            patch.object(upload_mod, "get_settings", return_value=settings),
            patch.object(
                upload_mod,
                "ingest_mineru_payload",
                return_value=IngestionResult(
                    doc_id="doc_split_1",
                    sha256="b" * 64,
                    revision_group_key="doc_split_1",
                    doc_revision="v1",
                    parser_fingerprint="pypdf_fallback:v1",
                    parse_status="ready_for_index",
                    blocks_total=1,
                    tables_total=0,
                    tables_merged=0,
                    headerless_safe_deferrals=0,
                    blocks_extracted=0,
                    candidates_extracted=0,
                    properties_inserted=0,
                    auto_approved_count=0,
                    pending_review_count=0,
                    conflict_count=0,
                    safe_deferral_count=0,
                    grades_created=0,
                    outbox_parsed_chunk_count=1,
                    outbox_property_card_count=0,
                    superseded_doc_ids=[],
                    extraction_parse_failures=0,
                ),
            ),
        ):
            job = asyncio.run(endpoint(file=upload, sync=False))
            assert job.status == "queued"
            done = mgr.wait_for_job(job.job_id, timeout=10.0)
            assert done is not None
            assert done.status == "completed"
            assert done.doc_id == "doc_split_1"
    finally:
        mgr.shutdown(wait=True)


def test_leading_whitespace_over_1024b_rejected_with_zero_disk_write(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    mgr = DocumentUploadJobManager(max_jobs=2, max_active_jobs=1, max_workers=1)
    uploads_root = settings.parsed_cache_dir / "_uploads"
    try:
        endpoint = _get_upload_endpoint(mgr)
        chunks = [b" " * 600, b" " * 500, b"%PDF-1.4\nshould_not_read"]
        upload = _CountingUploadFile(filename="ws_pad.pdf", chunks=chunks)
        with patch.object(upload_mod, "get_settings", return_value=settings):
            resp = asyncio.run(endpoint(file=upload))

        assert isinstance(resp, JSONResponse)
        assert resp.status_code == 422
        assert _json_body(resp)["error"]["code"] == "INVALID_PDF"
        # Stopped as soon as header_buf hit 1024 B without reading chunk 3.
        assert upload.read_calls == 2
        assert upload.closed is True
        assert not uploads_root.exists()
        assert mgr.list_jobs("public") == []
        assert mgr._reserved_slots == 0
    finally:
        mgr.shutdown(wait=True)


def test_large_non_pdf_aborts_on_first_chunk_with_zero_disk_write(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    mgr = DocumentUploadJobManager(max_jobs=2, max_active_jobs=1, max_workers=1)
    uploads_root = settings.parsed_cache_dir / "_uploads"
    chunk_size = upload_mod._UPLOAD_CHUNK_BYTES

    def _junk_gen(idx: int, _size: int) -> bytes:
        if idx > 0:
            raise AssertionError("Non-PDF must abort on first chunk without reading more")
        return b"NOTPDF" + b"X" * (chunk_size - 6)

    try:
        endpoint = _get_upload_endpoint(mgr)
        upload = _CountingUploadFile(filename="junk.pdf", chunk_generator=_junk_gen)
        with patch.object(upload_mod, "get_settings", return_value=settings):
            resp = asyncio.run(endpoint(file=upload))

        assert isinstance(resp, JSONResponse)
        assert resp.status_code == 422
        assert _json_body(resp)["error"]["code"] == "INVALID_PDF"
        assert upload.read_calls == 1
        assert upload.closed is True
        assert not uploads_root.exists()
        assert mgr.list_jobs("public") == []
        assert mgr._reserved_slots == 0
    finally:
        mgr.shutdown(wait=True)


def test_no_ghost_queued_job_visible_during_upload_validation(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    mgr = DocumentUploadJobManager(max_jobs=2, max_active_jobs=1, max_workers=1)
    observed_jobs_during_read: list[int] = []
    observed_reserved_during_read: list[int] = []

    class _InspectingUpload(_CountingUploadFile):
        async def read(self, size: int = -1) -> bytes:
            observed_jobs_during_read.append(len(mgr.list_jobs("public")))
            observed_reserved_during_read.append(mgr._reserved_slots)
            return await super().read(size)

    try:
        endpoint = _get_upload_endpoint(mgr)
        upload = _InspectingUpload(filename="slow_bad.pdf", chunks=[b"  %PD", b"XX"])
        with patch.object(upload_mod, "get_settings", return_value=settings):
            resp = asyncio.run(endpoint(file=upload))

        assert isinstance(resp, JSONResponse)
        assert resp.status_code == 422
        assert _json_body(resp)["error"]["code"] == "INVALID_PDF"
        assert observed_jobs_during_read == [0, 0]
        assert observed_reserved_during_read == [1, 1]
        assert mgr.list_jobs("public") == []
        assert mgr._reserved_slots == 0
    finally:
        mgr.shutdown(wait=True)


def test_cancelled_error_and_write_oserror_cleanup_handle_dir_and_slot(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    uploads_root = settings.parsed_cache_dir / "_uploads"

    # Case 1: asyncio.CancelledError mid-stream after file handle opened
    mgr1 = DocumentUploadJobManager(max_jobs=2, max_active_jobs=1, max_workers=1)

    def _cancel_gen(idx: int, _size: int) -> bytes:
        if idx == 0:
            return b"%PDF-1.4\npartial"
        raise asyncio.CancelledError()

    try:
        endpoint1 = _get_upload_endpoint(mgr1)
        upload1 = _CountingUploadFile(filename="cancel.pdf", chunk_generator=_cancel_gen)
        with (
            patch.object(upload_mod, "get_settings", return_value=settings),
            pytest.raises(asyncio.CancelledError),
        ):
            asyncio.run(endpoint1(file=upload1))

        assert upload1.closed is True
        assert mgr1.list_jobs("public") == []
        assert mgr1._reserved_slots == 0
        assert not uploads_root.exists() or list(uploads_root.iterdir()) == []
    finally:
        mgr1.shutdown(wait=True)

    # Case 2: OSError during disk write after file handle opened
    mgr2 = DocumentUploadJobManager(max_jobs=2, max_active_jobs=1, max_workers=1)
    real_open = upload_mod._open_upload_file
    closed_handles: list[bool] = []

    class _FailingHandle:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def write(self, data: bytes) -> int:
            raise OSError("simulated ENOSPC")

        def close(self) -> None:
            closed_handles.append(True)
            self._inner.close()

    def _wrapped_open(cache_root: Path, *, job_id: str) -> tuple[Path, Path, Any]:
        d, p, h = real_open(cache_root, job_id=job_id)
        return d, p, _FailingHandle(h)

    try:
        endpoint2 = _get_upload_endpoint(mgr2)
        upload2 = _CountingUploadFile(filename="diskfull.pdf", chunks=[b"%PDF-1.4\nhello"])
        with (
            patch.object(upload_mod, "get_settings", return_value=settings),
            patch.object(upload_mod, "_open_upload_file", side_effect=_wrapped_open),
            pytest.raises(OSError, match="simulated ENOSPC"),
        ):
            asyncio.run(endpoint2(file=upload2))

        assert closed_handles == [True]
        assert upload2.closed is True
        assert mgr2.list_jobs("public") == []
        assert mgr2._reserved_slots == 0
        assert not uploads_root.exists() or list(uploads_root.iterdir()) == []
    finally:
        mgr2.shutdown(wait=True)
