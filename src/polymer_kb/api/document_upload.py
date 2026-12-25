"""Online PDF upload async queue routes and bounded in-memory job manager.

All routes are registered with ``include_in_schema=False`` so the locked
15-path public OpenAPI contract remains unchanged. Importing this module
performs no disk, database, or network IO.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import tempfile
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

from polymer_kb.api.auth import (
    AuthPolicy,
    GatewayAuthError,
    LazyAuthPolicy,
    get_current_request_id,
)
from polymer_kb.api.middleware import error_envelope
from polymer_kb.api.workflows import (
    _check_conn_frozen_v1_write,
    _frozen_db_names,
    _frozen_v1_blocked_response,
    _is_psycopg_connection,
    _require_admin_role,
    _require_writer_role,
    _resolve_policy,
    _resolve_target_db_name,
    _safe_redact,
    _service_connection,
)
from polymer_kb.clients.mineru import MinerUClient, fingerprint_cache_dirname
from polymer_kb.config import get_settings
from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.ingestion.pipeline import DocumentMetadata, ingest_mineru_payload

MAX_PDF_UPLOAD_BYTES = 30 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 64 * 1024
_PDF_MAGIC_SEARCH_BYTES = 1024
_MAX_JOB_HISTORY = 200
_MAX_ACTIVE_JOBS = 16
_MAX_WORKERS = 2
_MAX_PYPDF_PAGES = 200
_MAX_PYPDF_CHARS = 500_000
_MAX_FILENAME_LEN = 128
_MAX_TITLE_LEN = 256
_MAX_MANUFACTURER_LEN = 100
_MAX_SCOPE_LEN = 64

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_PYPDF_FALLBACK_FINGERPRINT = "pypdf_fallback:v1"
_PYPDF_FALLBACK_WARNING = (
    "MinerU 未配置或离线，已自动降级为 pypdf 文本抽取"
    "（仅提取正文文本块，不含复杂表格/公式版面识别）"
)
_NO_DASHSCOPE_WARNING = "未配置 DashScope API Key，已跳过 LLM 属性抽取（仅入库原文文本块供检索）"
_TERMINAL_STATES: frozenset[str] = frozenset({"completed", "failed"})
_CROSS_TENANT_CONFLICT_MSG = (
    "Document upload rejected due to a storage or workspace scope conflict."
)


class UploadQueueFullError(RuntimeError):
    """Raised when active jobs or non-evictable history reach bounded capacity."""


class UploadManagerClosedError(RuntimeError):
    """Raised when submitting or creating jobs after manager shutdown."""


class _CrossTenantDocumentConflictError(RuntimeError):
    """Raised when uploaded PDF matches an existing document in another scope."""

DocumentUploadDocType = Literal["TDS", "PAPER", "PATENT", "PROJECT_REPORT"]
DocumentUploadJobState = Literal[
    "queued", "parsing", "ingesting", "syncing", "completed", "failed"
]
DocumentParserBackend = Literal["mineru", "pypdf_fallback"]

MineruParseFn = Callable[[bytes, str], Any]
ScopedSyncFn = Callable[[str], Mapping[str, Any] | int | None]


class DocumentUploadJobStatus(BaseModel):
    """Status snapshot for one asynchronous PDF upload & ingestion job."""

    job_id: str
    status: DocumentUploadJobState
    file_name: str
    doc_type: DocumentUploadDocType
    polymer_family: str
    scope_tag: str
    parser_backend: DocumentParserBackend | None = None
    doc_id: str | None = None
    blocks_count: int = 0
    properties_count: int = 0
    outbox_enqueued: int = 0
    synced_chunks: int = 0
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    created_at: str
    updated_at: str


class DocumentUploadJobListResponse(BaseModel):
    """Scoped list of recent PDF upload jobs ordered newest-first."""

    scope_tag: str
    jobs: list[DocumentUploadJobStatus]


@dataclass(slots=True)
class _JobRecord:
    status: DocumentUploadJobStatus
    seq: int
    done: threading.Event


class _OfflineNoopDashScopeClient:
    """Minimal fallback client used when DashScope credentials are unconfigured."""

    def extract_structured(self, **_kwargs: Any) -> Any:
        from polymer_kb.clients.dashscope import DashScopeError

        raise DashScopeError("DashScope API key is not configured.")

    def close(self) -> None:
        return None


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _sanitize_pdf_filename(filename: str | None) -> str | None:
    """Return a safe basename ending in ``.pdf``, or ``None`` if invalid."""

    if filename is None:
        return None
    normalized = filename.replace("\\", "/")
    base = PurePosixPath(normalized).name
    cleaned = _CONTROL_CHARS_RE.sub("", base).strip()
    if not cleaned or cleaned in {".", ".."}:
        return None
    if not cleaned.lower().endswith(".pdf"):
        return None
    if len(cleaned) > _MAX_FILENAME_LEN:
        stem = cleaned[:-4][: _MAX_FILENAME_LEN - 4].rstrip(" .")
        if not stem:
            return None
        return f"{stem}.pdf"
    return cleaned


def _is_valid_pdf_magic(raw_bytes: bytes) -> bool:
    """Require the ``%PDF-`` signature (allowing small leading whitespace)."""

    header = raw_bytes[:_PDF_MAGIC_SEARCH_BYTES]
    return header.lstrip().startswith(b"%PDF-")


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".org_",
        suffix=".tmp",
        dir=target.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
        os.replace(tmp_path, target)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise


def _persist_origin_pdf(
    cache_root: Path,
    *,
    sha256: str,
    parser_fingerprint: str,
    pdf_bytes: bytes,
) -> Path | None:
    """Store ``{sha256}_origin.pdf`` strictly inside ``cache_root`` for red-box lookup."""

    try:
        safe_fp = fingerprint_cache_dirname(parser_fingerprint)
    except Exception:  # noqa: BLE001 - fall back to fixed safe dirname
        safe_fp = "pypdf_fallback__v1"
    origin_dir = (cache_root / sha256 / safe_fp).resolve()
    if not origin_dir.is_relative_to(cache_root):
        return None
    origin_path = (origin_dir / f"{sha256[:16]}_origin.pdf").resolve()
    if not origin_path.is_relative_to(origin_dir):
        return None
    if not origin_path.exists():
        _atomic_write_bytes(origin_path, pdf_bytes)
    return origin_path


def _extract_pypdf_content_list(
    pdf_bytes: bytes,
    *,
    file_name: str,
    title: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract bounded text blocks from PDF bytes using ``pypdf``."""

    import pypdf

    warnings: list[str] = []
    content_list: list[dict[str, Any]] = []
    if title:
        content_list.append(
            {
                "type": "title",
                "page_idx": 0,
                "text": title,
                "text_level": 1,
            }
        )

    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    if getattr(reader, "is_encrypted", False):
        try:
            decrypt_res = reader.decrypt("")
        except Exception as exc:
            raise ValueError("PDF is encrypted and cannot be extracted without password.") from exc
        if decrypt_res == 0:
            raise ValueError("PDF is encrypted and cannot be extracted without password.")

    total_pages = len(reader.pages)
    if total_pages > _MAX_PYPDF_PAGES:
        warnings.append(
            f"PDF 共 {total_pages} 页，pypdf 降级模式仅抽取前 {_MAX_PYPDF_PAGES} 页。"
        )
    page_limit = min(total_pages, _MAX_PYPDF_PAGES)

    chars_used = 0
    truncated_by_chars = False
    extracted_any_text = False
    page_errors = 0

    for page_idx in range(page_limit):
        if chars_used >= _MAX_PYPDF_CHARS:
            truncated_by_chars = True
            break
        page = reader.pages[page_idx]
        try:
            raw_text = page.extract_text() or ""
        except Exception:  # noqa: BLE001 - isolate per-page extraction failure
            page_errors += 1
            continue
        cleaned = raw_text.replace("\x00", "").strip()
        if not cleaned:
            continue
        remaining = _MAX_PYPDF_CHARS - chars_used
        if len(cleaned) > remaining:
            cleaned = cleaned[:remaining]
            truncated_by_chars = True
        chars_used += len(cleaned)
        item: dict[str, Any] = {
            "type": "text",
            "page_idx": page_idx,
            "text": cleaned,
        }
        mediabox = getattr(page, "mediabox", None)
        if mediabox is not None:
            with suppress(TypeError, ValueError):
                item["page_size"] = [float(mediabox.width), float(mediabox.height)]
        content_list.append(item)
        extracted_any_text = True

    if page_errors > 0:
        warnings.append(f"pypdf 文本抽取过程中有 {page_errors} 页解析异常已跳过。")
    if truncated_by_chars:
        warnings.append(f"pypdf 抽取正文超过 {_MAX_PYPDF_CHARS} 字符上限，已自动截断。")
    if not extracted_any_text:
        content_list.append(
            {
                "type": "text",
                "page_idx": 0,
                "text": f"[PDF] {file_name}（未检测到可提取文本层，可能是扫描件或空白页）",
            }
        )
        warnings.append("PDF 未检测到可提取文本层（可能是扫描件或空白页）。")

    return content_list, warnings


def _extract_synced_chunk_count(raw_result: Any) -> int:
    if isinstance(raw_result, bool):
        return 0
    if isinstance(raw_result, int):
        return max(0, raw_result)
    if isinstance(raw_result, Mapping):
        if "synced_chunks" in raw_result:
            val = raw_result.get("synced_chunks")
            if isinstance(val, int) and not isinstance(val, bool):
                return max(0, val)
        total = 0
        for key in (
            "upserted_parsed_chunks",
            "deleted_parsed_chunks",
            "upserted_property_cards",
            "deleted_property_cards",
        ):
            val = raw_result.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                total += max(0, val)
        return total
    return 0


def _coerce_mineru_result(raw: Any) -> tuple[Any, str]:
    """Normalize return value of an injected or real MinerU parse call."""

    if hasattr(raw, "payload"):
        payload = raw.payload
        fp = str(getattr(raw, "parser_fingerprint", "") or "mineru:v1").strip()
        return payload, fp[:_MAX_SCOPE_LEN]
    if isinstance(raw, tuple) and len(raw) == 2:
        payload, fp = raw
        return payload, str(fp or "mineru:v1").strip()[:_MAX_SCOPE_LEN]
    return raw, "mineru:v1"


class DocumentUploadJobManager:
    """Thread-safe, memory-bounded async job manager for online PDF ingestion."""

    def __init__(
        self,
        *,
        max_jobs: int = _MAX_JOB_HISTORY,
        max_active_jobs: int = _MAX_ACTIVE_JOBS,
        max_workers: int = _MAX_WORKERS,
        mineru_parse_fn: MineruParseFn | None = None,
        sync_fn: ScopedSyncFn | None = None,
        dashscope_client_factory: Callable[[Any], Any] | None = None,
    ) -> None:
        if max_jobs < 1:
            raise ValueError("max_jobs must be >= 1")
        if max_active_jobs < 1:
            raise ValueError("max_active_jobs must be >= 1")
        if max_workers < 1:
            raise ValueError("max_workers must be >= 1")
        self._max_jobs = int(max_jobs)
        self._max_active_jobs = int(max_active_jobs)
        self._max_workers = int(max_workers)
        self._mineru_parse_fn = mineru_parse_fn
        self._sync_fn = sync_fn
        self._dashscope_client_factory = dashscope_client_factory

        self._lock = threading.RLock()
        self._jobs: OrderedDict[str, _JobRecord] = OrderedDict()
        self._reserved_slots = 0
        self._seq = 0
        self._executor: ThreadPoolExecutor | None = None
        self._closed = False

    def _get_executor_locked(self) -> ThreadPoolExecutor:
        if self._closed:
            raise UploadManagerClosedError("DocumentUploadJobManager has been shut down.")
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=self._max_workers,
                thread_name_prefix="polymer-kb-upload",
            )
        return self._executor

    def _active_count_locked(self) -> int:
        return sum(
            1
            for record in self._jobs.values()
            if record.status.status not in _TERMINAL_STATES
        )

    def _evict_if_needed_locked(self) -> None:
        if self._active_count_locked() + self._reserved_slots >= self._max_active_jobs:
            raise UploadQueueFullError(
                "Document upload queue is full. Please retry shortly."
            )
        while len(self._jobs) >= self._max_jobs:
            evict_key: str | None = None
            for key, record in self._jobs.items():
                if record.status.status in _TERMINAL_STATES:
                    evict_key = key
                    break
            if evict_key is None:
                raise UploadQueueFullError(
                    "Document upload queue is full. Please retry shortly."
                )
            del self._jobs[evict_key]

    def reserve_slot(self, *, job_id: str | None = None) -> str:
        """Reserve an active queue slot without exposing an unvalidated job record."""

        resolved_id = job_id or f"job_{uuid.uuid4().hex}"
        with self._lock:
            if self._closed:
                raise UploadManagerClosedError("DocumentUploadJobManager has been shut down.")
            capacity = min(self._max_active_jobs, self._max_jobs)
            if self._active_count_locked() + self._reserved_slots >= capacity:
                raise UploadQueueFullError(
                    "Document upload queue is full. Please retry shortly."
                )
            self._reserved_slots += 1
        return resolved_id

    def release_slot(self) -> None:
        """Release a previously reserved upload slot."""

        with self._lock:
            if self._reserved_slots > 0:
                self._reserved_slots -= 1

    def commit_reserved_job(
        self,
        job_id: str,
        *,
        file_name: str,
        doc_type: DocumentUploadDocType,
        polymer_family: str,
        scope_tag: str,
    ) -> DocumentUploadJobStatus:
        """Atomically convert a reserved slot into a visible queued job record."""

        now = _utc_now_iso()
        status = DocumentUploadJobStatus(
            job_id=job_id,
            status="queued",
            file_name=file_name,
            doc_type=doc_type,
            polymer_family=polymer_family,
            scope_tag=scope_tag,
            created_at=now,
            updated_at=now,
        )
        with self._lock:
            if self._closed:
                raise UploadManagerClosedError("DocumentUploadJobManager has been shut down.")
            if self._reserved_slots <= 0:
                raise RuntimeError("No reserved upload slot available to commit.")
            self._reserved_slots -= 1
            try:
                self._evict_if_needed_locked()
                self._seq += 1
                self._jobs[job_id] = _JobRecord(
                    status=status,
                    seq=self._seq,
                    done=threading.Event(),
                )
                self._jobs.move_to_end(job_id)
            except BaseException:
                self._reserved_slots += 1
                raise
        return status.model_copy(deep=True)

    def create_job(
        self,
        *,
        file_name: str,
        doc_type: DocumentUploadDocType,
        polymer_family: str,
        scope_tag: str,
        job_id: str | None = None,
    ) -> DocumentUploadJobStatus:
        """Register a new queued job, evicting oldest terminal entries past ``max_jobs``."""

        resolved_id = job_id or f"job_{uuid.uuid4().hex}"
        now = _utc_now_iso()
        status = DocumentUploadJobStatus(
            job_id=resolved_id,
            status="queued",
            file_name=file_name,
            doc_type=doc_type,
            polymer_family=polymer_family,
            scope_tag=scope_tag,
            created_at=now,
            updated_at=now,
        )
        with self._lock:
            if self._closed:
                raise UploadManagerClosedError("DocumentUploadJobManager has been shut down.")
            self._evict_if_needed_locked()
            self._seq += 1
            self._jobs[resolved_id] = _JobRecord(
                status=status,
                seq=self._seq,
                done=threading.Event(),
            )
            self._jobs.move_to_end(resolved_id)
        return status.model_copy(deep=True)

    def discard_job(self, job_id: str) -> None:
        """Remove a queued job entry if staging or submission fails."""

        with self._lock:
            record = self._jobs.pop(job_id, None)
            if record is not None:
                record.done.set()

    def update_job(self, job_id: str, **updates: Any) -> DocumentUploadJobStatus | None:
        """Atomically patch fields on an existing job record."""

        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return None
            updates["updated_at"] = _utc_now_iso()
            if "warnings" in updates and isinstance(updates["warnings"], list):
                updates["warnings"] = list(updates["warnings"])
            new_status = record.status.model_copy(update=updates)
            record.status = new_status
            self._jobs.move_to_end(job_id)
            if new_status.status in _TERMINAL_STATES:
                record.done.set()
            return new_status.model_copy(deep=True)

    def append_warning(self, job_id: str, message: str) -> None:
        """Append a redacted warning string to a job's warning list."""

        safe_msg = _safe_redact(message)
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return
            warnings = list(record.status.warnings)
            warnings.append(safe_msg)
            record.status = record.status.model_copy(
                update={"warnings": warnings, "updated_at": _utc_now_iso()}
            )
            self._jobs.move_to_end(job_id)

    def peek_job(self, job_id: str) -> DocumentUploadJobStatus | None:
        """Return a detached copy of one job status without mutating LRU order."""

        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return None
            return record.status.model_copy(deep=True)

    def touch_job(self, job_id: str) -> None:
        """Refresh LRU position of ``job_id`` after authorization succeeds."""

        with self._lock:
            if job_id in self._jobs:
                self._jobs.move_to_end(job_id)

    def get_job(self, job_id: str) -> DocumentUploadJobStatus | None:
        """Return a detached copy of one job status and refresh its LRU position."""

        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return None
            self._jobs.move_to_end(job_id)
            return record.status.model_copy(deep=True)

    def list_jobs(
        self,
        scope_tag: str,
        *,
        limit: int = 20,
    ) -> list[DocumentUploadJobStatus]:
        """Return up to ``limit`` jobs strictly matching ``scope_tag``, newest-first."""

        with self._lock:
            matching = [
                record
                for record in self._jobs.values()
                if record.status.scope_tag == scope_tag
            ]
            matching.sort(
                key=lambda rec: (rec.status.created_at, rec.seq),
                reverse=True,
            )
            return [rec.status.model_copy(deep=True) for rec in matching[:limit]]

    def submit(self, job_id: str, task_fn: Callable[[], None]) -> Future[None]:
        """Submit background work with guaranteed exception capture and redaction."""

        def _guarded() -> None:
            try:
                task_fn()
            except BaseException as exc:  # noqa: BLE001 - isolate worker failures
                safe_error = _safe_redact(f"{type(exc).__name__}: {exc}")
                self.update_job(job_id, status="failed", error=safe_error)
            finally:
                with self._lock:
                    record = self._jobs.get(job_id)
                    if record is not None:
                        record.done.set()

        with self._lock:
            executor = self._get_executor_locked()
            try:
                return executor.submit(_guarded)
            except RuntimeError as exc:
                if self._closed:
                    raise UploadManagerClosedError(
                        "DocumentUploadJobManager has been shut down."
                    ) from exc
                raise

    def wait_for_job(
        self,
        job_id: str,
        *,
        timeout: float = 10.0,
    ) -> DocumentUploadJobStatus | None:
        """Block until ``job_id`` reaches a terminal state (primarily for tests)."""

        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return None
            event = record.done
        event.wait(timeout=timeout)
        return self.get_job(job_id)

    def shutdown(self, *, wait: bool = False, cancel_futures: bool = True) -> None:
        """Shut down the backing thread pool safely."""

        with self._lock:
            self._closed = True
            executor = self._executor
            self._executor = None
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=cancel_futures)


def _assert_no_cross_tenant_conflict(
    conn: Any,
    *,
    sha256: str,
    doc_id: str,
    scope_tag: str,
) -> None:
    """Reject uploads colliding with an existing document in another scope.

    Must run inside the same transaction as ``ingest_mineru_payload``.
    """

    cursor_fn = getattr(conn, "cursor", None)
    if not callable(cursor_fn):
        return
    is_real_pg = _is_psycopg_connection(conn)
    try:
        cursor_ctx = cursor_fn(row_factory=dict_row)
    except TypeError:
        if is_real_pg:
            raise
        cursor_ctx = cursor_fn()

    with cursor_ctx as cursor:
        if is_real_pg:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%(lock_key)s, 0))",
                {"lock_key": f"doc_upload:{sha256}"},
            )
        cursor.execute(
            """
            SELECT doc_id, scope_tag
            FROM raw_documents
            WHERE sha256 = %(sha256)s OR doc_id = %(doc_id)s
            FOR UPDATE
            """,
            {"sha256": sha256, "doc_id": doc_id},
        )
        rows: Any
        fetchall_fn = getattr(cursor, "fetchall", None)
        if callable(fetchall_fn):
            rows = fetchall_fn() or []
        else:
            one = cursor.fetchone()
            rows = [one] if one is not None else []

    for row in rows:
        existing_scope: Any = None
        if isinstance(row, Mapping):
            existing_scope = row.get("scope_tag")
        elif isinstance(row, (tuple, list)) and len(row) >= 2:
            existing_scope = row[1]
        if existing_scope is not None and str(existing_scope) != scope_tag:
            raise _CrossTenantDocumentConflictError(_CROSS_TENANT_CONFLICT_MSG)


def _close_quietly(handle: Any) -> None:
    with suppress(OSError, ValueError):
        handle.close()


def _write_chunks(handle: Any, chunks: list[bytes]) -> None:
    for part in chunks:
        handle.write(part)


def _open_upload_file(
    cache_root: Path,
    *,
    job_id: str,
) -> tuple[Path, Path, Any]:
    """Create a bounded per-job upload directory under ``cache_root`` and open temp file."""

    resolved_root = cache_root.resolve()
    upload_dir = (resolved_root / "_uploads" / job_id).resolve()
    if not upload_dir.is_relative_to(resolved_root):
        raise ValueError("Upload directory escapes parsed_cache_dir.")
    upload_path = (upload_dir / f"upload_{job_id}.pdf").resolve()
    if not upload_path.is_relative_to(upload_dir):
        raise ValueError("Upload file path escapes upload directory.")
    upload_dir.mkdir(parents=True, exist_ok=True)
    try:
        handle = upload_path.open("wb")
    except BaseException:
        shutil.rmtree(upload_dir, ignore_errors=True)
        raise
    return upload_dir, upload_path, handle


def _run_upload_pipeline(
    *,
    manager: DocumentUploadJobManager,
    service: Any,
    job_id: str,
    upload_dir: Path,
    upload_path: Path,
    cache_root: Path,
    file_name: str,
    doc_type: DocumentUploadDocType,
    polymer_family: str,
    scope_tag: str,
    title: str | None,
    manufacturer: str | None,
    sync: bool,
) -> None:
    settings = get_settings()
    resolved_cache_root = cache_root.resolve()
    resolved_upload_dir = upload_dir.resolve()
    resolved_upload_path = upload_path.resolve()
    if not resolved_upload_dir.is_relative_to(resolved_cache_root):
        raise ValueError("Upload directory escapes parsed_cache_dir.")
    if not resolved_upload_path.is_relative_to(resolved_upload_dir):
        raise ValueError("Upload file path escapes upload directory.")

    warnings: list[str] = []
    parser_backend: DocumentParserBackend = "pypdf_fallback"
    parser_fingerprint = _PYPDF_FALLBACK_FINGERPRINT
    payload: Any = None

    try:
        raw_bytes = resolved_upload_path.read_bytes()
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        candidate_doc_id = f"doc_{sha256[:12]}"

        # Stage 1: Parse (MinerU if configured/injected, otherwise transparent pypdf fallback)
        manager.update_job(job_id, status="parsing")

        mineru_token = (
            getattr(settings, "mineru_api_key", "")
            or getattr(settings, "mineru_api_token", "")
            or ""
        ).strip()
        mineru_fn = manager._mineru_parse_fn

        if mineru_fn is not None:
            try:
                raw_mineru = mineru_fn(raw_bytes, file_name)
                payload, parser_fingerprint = _coerce_mineru_result(raw_mineru)
                parser_backend = "mineru"
            except Exception as exc:  # noqa: BLE001 - approved D4 degradation
                warnings.append(_PYPDF_FALLBACK_WARNING)
                warnings.append(f"MinerU 解析失败回退原因: {_safe_redact(type(exc).__name__)}")
                payload = None
        elif mineru_token:
            try:
                with MinerUClient(
                    resolved_cache_root,
                    api_key=mineru_token,
                    base_url=settings.mineru_api_base_url,
                ) as mineru_client:
                    parsed = mineru_client.parse_pdf(raw_bytes, file_name=file_name)
                payload = parsed.payload
                parser_fingerprint = parsed.parser_fingerprint
                parser_backend = "mineru"
            except Exception as exc:  # noqa: BLE001 - approved D4 degradation
                warnings.append(_PYPDF_FALLBACK_WARNING)
                warnings.append(f"MinerU 解析失败回退原因: {_safe_redact(type(exc).__name__)}")
                payload = None
        else:
            warnings.append(_PYPDF_FALLBACK_WARNING)

        if payload is None:
            parser_backend = "pypdf_fallback"
            parser_fingerprint = _PYPDF_FALLBACK_FINGERPRINT
            payload, pypdf_warnings = _extract_pypdf_content_list(
                raw_bytes,
                file_name=file_name,
                title=title,
            )
            warnings.extend(pypdf_warnings)

        # Stage 2: Ingest into PostgreSQL in a single atomic transaction
        manager.update_job(
            job_id,
            status="ingesting",
            parser_backend=parser_backend,
            warnings=warnings,
        )

        metadata = DocumentMetadata(
            doc_id=candidate_doc_id,
            sha256=sha256,
            doc_type=doc_type,
            polymer_family=polymer_family,  # type: ignore[arg-type]
            manufacturer=manufacturer,
            scope_tag=scope_tag,
            file_name=file_name,
            parser_fingerprint=parser_fingerprint[:_MAX_SCOPE_LEN],
        )

        dashscope_key = (getattr(settings, "dashscope_api_key", "") or "").strip()
        owned_client: Any = None
        if manager._dashscope_client_factory is not None:
            dashscope_client = manager._dashscope_client_factory(settings)
            extract_mode: Literal["auto", "all", "none"] = "auto"
        elif dashscope_key:
            from polymer_kb.clients.dashscope import DashScopeClient

            owned_client = DashScopeClient(
                settings.llm_cache_dir,
                api_key=dashscope_key,
                base_url=settings.dashscope_base_url,
                tenant_prefix=getattr(settings, "llm_cache_tenant_prefix", ""),
                circuit_breaker_threshold=getattr(
                    settings, "gateway_circuit_breaker_threshold", 5
                ),
                circuit_breaker_reset_s=getattr(
                    settings, "gateway_circuit_breaker_reset_s", 30.0
                ),
                share_circuit_breaker=True,
            )
            dashscope_client = owned_client
            extract_mode = "auto"
        else:
            dashscope_client = _OfflineNoopDashScopeClient()
            extract_mode = "none"
            warnings.append(_NO_DASHSCOPE_WARNING)

        try:
            with _service_connection(service) as conn:
                use_tx = (
                    getattr(service, "_conn", None) is None
                    and callable(getattr(conn, "transaction", None))
                )
                tx_ctx = conn.transaction() if use_tx else nullcontext()
                with tx_ctx:
                    _assert_no_cross_tenant_conflict(
                        conn,
                        sha256=sha256,
                        doc_id=candidate_doc_id,
                        scope_tag=scope_tag,
                    )
                    result = ingest_mineru_payload(
                        conn,
                        payload,
                        metadata,
                        dashscope_client=dashscope_client,
                        extract_text_blocks=extract_mode,
                    )
        finally:
            if owned_client is not None:
                with suppress(Exception):
                    owned_client.close()

        # Persist canonical origin PDF only after conflict check & DB commit succeed.
        with suppress(OSError):
            _persist_origin_pdf(
                resolved_cache_root,
                sha256=sha256,
                parser_fingerprint=parser_fingerprint,
                pdf_bytes=raw_bytes,
            )

        outbox_enqueued = int(result.outbox_parsed_chunk_count) + int(
            result.outbox_property_card_count
        )
        manager.update_job(
            job_id,
            doc_id=result.doc_id,
            blocks_count=int(result.blocks_total),
            properties_count=int(result.properties_inserted),
            outbox_enqueued=outbox_enqueued,
            warnings=warnings,
        )

        # Stage 3: Scoped vector sync (never rolls back committed PG data)
        synced_chunks = 0
        if sync and outbox_enqueued > 0 and result.doc_id:
            manager.update_job(job_id, status="syncing", warnings=warnings)
            sync_fn = manager._sync_fn
            if sync_fn is not None:
                try:
                    raw_sync = sync_fn(result.doc_id)
                    synced_chunks = _extract_synced_chunk_count(raw_sync)
                    if isinstance(raw_sync, Mapping) and isinstance(raw_sync.get("errors"), list):
                        for err in raw_sync["errors"]:
                            warnings.append(f"sync_error: {_safe_redact(str(err))}")
                except Exception as exc:  # noqa: BLE001 - keep PG commit intact
                    warnings.append(f"sync_failed: {_safe_redact(str(exc))}")
            else:
                retriever = getattr(service, "_retriever", None)
                index_store = (
                    getattr(retriever, "index_store", None) if retriever is not None else None
                )
                embed_fn = getattr(retriever, "embed_fn", None) if retriever is not None else None
                db_url = getattr(service, "_database_url", None) or getattr(
                    retriever, "database_url", None
                )
                if (
                    index_store is not None
                    and callable(embed_fn)
                    and isinstance(db_url, str)
                    and db_url
                ):
                    try:
                        from polymer_kb.sync.worker import MilvusSyncWorker

                        worker = MilvusSyncWorker(
                            database_url=db_url,
                            index_store=index_store,
                            embed_fn=embed_fn,
                        )
                        raw_summary = worker.drain(doc_ids=[result.doc_id]).as_dict()
                        synced_chunks = _extract_synced_chunk_count(raw_summary)
                        if isinstance(raw_summary.get("errors"), list):
                            for err in raw_summary["errors"]:
                                warnings.append(f"sync_error: {_safe_redact(str(err))}")
                    except Exception as exc:  # noqa: BLE001 - keep PG commit intact
                        warnings.append(f"sync_failed: {_safe_redact(str(exc))}")
                else:
                    warnings.append("sync_skipped: 向量库或 Embedding 未初始化（PG 入库已提交）")

        # Remove temporary upload directory before publishing terminal status.
        shutil.rmtree(resolved_upload_dir, ignore_errors=True)
        manager.update_job(
            job_id,
            status="completed",
            synced_chunks=synced_chunks,
            warnings=warnings,
        )
    except _CrossTenantDocumentConflictError:
        shutil.rmtree(resolved_upload_dir, ignore_errors=True)
        manager.update_job(
            job_id,
            status="failed",
            parser_backend=parser_backend,
            warnings=warnings,
            error=_CROSS_TENANT_CONFLICT_MSG,
        )
    except BaseException as exc:  # noqa: BLE001 - redact and surface cleanly
        shutil.rmtree(resolved_upload_dir, ignore_errors=True)
        safe_error = _safe_redact(f"{type(exc).__name__}: {exc}")
        manager.update_job(
            job_id,
            status="failed",
            parser_backend=parser_backend,
            warnings=warnings,
            error=safe_error,
        )
    finally:
        shutil.rmtree(resolved_upload_dir, ignore_errors=True)


def _check_upload_frozen_v1_sync(
    service: Any,
    *,
    allow_v1_write: bool,
) -> JSONResponse | None:
    if allow_v1_write:
        return None
    active_settings = get_settings()
    frozen_dbs = _frozen_db_names(active_settings)
    if getattr(service, "_conn", None) is None:
        target_db = _resolve_target_db_name(service, settings=active_settings)
        if target_db and target_db.lower() in frozen_dbs:
            return _frozen_v1_blocked_response()
    with _service_connection(service) as conn:
        return _check_conn_frozen_v1_write(
            conn,
            allow_v1_write=allow_v1_write,
            settings=active_settings,
        )


def create_document_upload_router(
    service: Any,
    *,
    policy_provider: LazyAuthPolicy | Callable[[], AuthPolicy],
    require_authenticated: Callable[[], None],
    enforce_scope: Callable[[str], str],
    job_manager: DocumentUploadJobManager | None = None,
) -> APIRouter:
    """Build an APIRouter exposing async PDF upload and scoped job status routes."""

    manager = job_manager if job_manager is not None else DocumentUploadJobManager()
    router = APIRouter()

    @router.post(
        "/api/v1/documents/upload",
        status_code=202,
        response_model=DocumentUploadJobStatus,
        include_in_schema=False,
    )
    async def upload_document(
        file: Annotated[UploadFile, File()],
        doc_type: Annotated[DocumentUploadDocType, Form()] = "TDS",
        polymer_family: Annotated[str, Form()] = "MULTI",
        caller_scope_filter: Annotated[str, Form()] = "public",
        title: Annotated[str | None, Form()] = None,
        manufacturer: Annotated[str | None, Form()] = None,
        sync: Annotated[bool, Form()] = True,
        allow_v1_write: Annotated[bool, Form()] = False,
    ) -> DocumentUploadJobStatus | JSONResponse:
        try:
            # 1. NUL byte checks across all text fields & raw filename
            for field_name, field_value in (
                ("file.filename", file.filename),
                ("polymer_family", polymer_family),
                ("caller_scope_filter", caller_scope_filter),
                ("title", title),
                ("manufacturer", manufacturer),
            ):
                if field_value is not None and "\x00" in field_value:
                    raise HTTPException(
                        status_code=422,
                        detail=f"{field_name} must not contain NUL bytes",
                    )

            # 2. Auth, scope, and RBAC gates
            require_authenticated()
            policy = _resolve_policy(policy_provider)
            effective_scope = enforce_scope(caller_scope_filter)
            if not effective_scope.strip() or len(effective_scope) > _MAX_SCOPE_LEN:
                return error_envelope(
                    status_code=422,
                    code="INVALID_SCOPE_TAG",
                    message=f"scope_tag must be non-empty and <= {_MAX_SCOPE_LEN} characters.",
                    request_id=get_current_request_id(),
                )
            if policy.mode == "api_key":
                _require_writer_role(policy)
                if allow_v1_write:
                    _require_admin_role(policy)

            # 3. Validate polymer family against all 34 canonical families
            if polymer_family not in POLYMER_FAMILIES:
                return error_envelope(
                    status_code=422,
                    code="INVALID_POLYMER_FAMILY",
                    message=f"Unsupported polymer_family: {polymer_family!r}.",
                    request_id=get_current_request_id(),
                )

            cleaned_title: str | None = None
            if title is not None:
                stripped_title = title.strip()
                if len(stripped_title) > _MAX_TITLE_LEN:
                    return error_envelope(
                        status_code=422,
                        code="INVALID_TITLE",
                        message=f"title exceeds {_MAX_TITLE_LEN} characters.",
                        request_id=get_current_request_id(),
                    )
                cleaned_title = stripped_title or None

            cleaned_manufacturer: str | None = None
            if manufacturer is not None:
                stripped_mfg = manufacturer.strip()
                if len(stripped_mfg) > _MAX_MANUFACTURER_LEN:
                    return error_envelope(
                        status_code=422,
                        code="INVALID_MANUFACTURER",
                        message=f"manufacturer exceeds {_MAX_MANUFACTURER_LEN} characters.",
                        request_id=get_current_request_id(),
                    )
                cleaned_manufacturer = stripped_mfg or None

            # Sanitize filename & enforce .pdf extension
            safe_file_name = _sanitize_pdf_filename(file.filename)
            if safe_file_name is None:
                return error_envelope(
                    status_code=422,
                    code="UNSUPPORTED_FILE_TYPE",
                    message="Uploaded file must have a valid .pdf filename.",
                    request_id=get_current_request_id(),
                )

            # 4. Static + live frozen-v1 DB write guard BEFORE reading bytes or enqueueing
            from starlette.concurrency import run_in_threadpool

            if not allow_v1_write:
                blocked = await run_in_threadpool(
                    _check_upload_frozen_v1_sync,
                    service,
                    allow_v1_write=allow_v1_write,
                )
                if blocked is not None:
                    return blocked

            # 5. Reserve an active slot BEFORE reading any uploaded file bytes
            try:
                job_id = manager.reserve_slot()
            except UploadManagerClosedError:
                return error_envelope(
                    status_code=503,
                    code="SERVICE_UNAVAILABLE",
                    message="Document upload service is shutting down.",
                    request_id=get_current_request_id(),
                )
            except UploadQueueFullError:
                resp = error_envelope(
                    status_code=429,
                    code="TOO_MANY_REQUESTS",
                    message="Document upload queue is full. Please retry shortly.",
                    request_id=get_current_request_id(),
                )
                resp.headers["Retry-After"] = "1"
                return resp

            # 6. Early %PDF- magic validation + streaming direct-to-disk write
            upload_dir: Path | None = None
            upload_path: Path | None = None
            handle: Any = None
            slot_reserved = True
            job_committed = False
            submitted = False
            header_buf = bytearray()
            pending_chunks: list[bytes] = []
            magic_confirmed = False
            total_bytes = 0

            async def _abort_upload() -> None:
                nonlocal handle, upload_dir, slot_reserved, job_committed
                if handle is not None:
                    h = handle
                    handle = None
                    await run_in_threadpool(_close_quietly, h)
                if upload_dir is not None:
                    d = upload_dir
                    upload_dir = None
                    await run_in_threadpool(shutil.rmtree, d, True)
                if job_committed:
                    manager.discard_job(job_id)
                    job_committed = False
                elif slot_reserved:
                    manager.release_slot()
                    slot_reserved = False

            try:
                cache_root = Path(get_settings().parsed_cache_dir).resolve()
                while True:
                    chunk = await file.read(_UPLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > MAX_PDF_UPLOAD_BYTES:
                        await _abort_upload()
                        return error_envelope(
                            status_code=413,
                            code="PAYLOAD_TOO_LARGE",
                            message=(
                                f"PDF upload exceeds maximum size of {MAX_PDF_UPLOAD_BYTES} bytes."
                            ),
                            request_id=get_current_request_id(),
                        )
                    if not magic_confirmed:
                        if len(header_buf) < _PDF_MAGIC_SEARCH_BYTES:
                            need = _PDF_MAGIC_SEARCH_BYTES - len(header_buf)
                            header_buf.extend(chunk[:need])
                        stripped = bytes(header_buf).lstrip()
                        if stripped.startswith(b"%PDF-"):
                            # Only touch disk once %PDF- header is confirmed.
                            magic_confirmed = True
                            pending_chunks.append(chunk)
                            upload_dir, upload_path, handle = await run_in_threadpool(
                                _open_upload_file,
                                cache_root,
                                job_id=job_id,
                            )
                            await run_in_threadpool(_write_chunks, handle, pending_chunks)
                            pending_chunks.clear()
                        elif (
                            (stripped and not b"%PDF-".startswith(stripped))
                            or len(header_buf) >= _PDF_MAGIC_SEARCH_BYTES
                        ):
                            await _abort_upload()
                            return error_envelope(
                                status_code=422,
                                code="INVALID_PDF",
                                message="Uploaded file does not have a valid %PDF- header.",
                                request_id=get_current_request_id(),
                            )
                        else:
                            pending_chunks.append(chunk)
                    else:
                        await run_in_threadpool(handle.write, chunk)

                # 7. Reject empty upload
                if total_bytes == 0:
                    await _abort_upload()
                    return error_envelope(
                        status_code=422,
                        code="EMPTY_FILE",
                        message="Uploaded PDF file is empty.",
                        request_id=get_current_request_id(),
                    )

                # 8. Reject truncated/whitespace-only payloads lacking %PDF- header
                if not magic_confirmed or upload_dir is None or upload_path is None:
                    await _abort_upload()
                    return error_envelope(
                        status_code=422,
                        code="INVALID_PDF",
                        message="Uploaded file does not have a valid %PDF- header.",
                        request_id=get_current_request_id(),
                    )

                # Flush and close staged file handle before committing & handing to worker pool
                if handle is not None:
                    h = handle
                    handle = None
                    await run_in_threadpool(h.close)

                staged_dir = upload_dir
                staged_path = upload_path

                # Commit reserved slot into visible job only after full validation succeeds
                job = manager.commit_reserved_job(
                    job_id,
                    file_name=safe_file_name,
                    doc_type=doc_type,
                    polymer_family=polymer_family,
                    scope_tag=effective_scope,
                )
                slot_reserved = False
                job_committed = True

                # 10. Submit background task passing only file paths (zero-byte closure)
                manager.submit(
                    job.job_id,
                    lambda: _run_upload_pipeline(
                        manager=manager,
                        service=service,
                        job_id=job.job_id,
                        upload_dir=staged_dir,
                        upload_path=staged_path,
                        cache_root=cache_root,
                        file_name=safe_file_name,
                        doc_type=doc_type,
                        polymer_family=polymer_family,
                        scope_tag=effective_scope,
                        title=cleaned_title,
                        manufacturer=cleaned_manufacturer,
                        sync=sync,
                    ),
                )
                submitted = True
            except UploadManagerClosedError:
                await _abort_upload()
                return error_envelope(
                    status_code=503,
                    code="SERVICE_UNAVAILABLE",
                    message="Document upload service is shutting down.",
                    request_id=get_current_request_id(),
                )
            except BaseException:
                # 9. Always close handle, delete temp dir, and release slot on error/cancel
                if not submitted:
                    if handle is not None:
                        _close_quietly(handle)
                        handle = None
                    if upload_dir is not None:
                        shutil.rmtree(upload_dir, ignore_errors=True)
                        upload_dir = None
                    if job_committed:
                        manager.discard_job(job_id)
                        job_committed = False
                    elif slot_reserved:
                        manager.release_slot()
                        slot_reserved = False
                raise
            return job
        finally:
            await file.close()

    @router.get(
        "/api/v1/documents/jobs/{job_id}",
        response_model=DocumentUploadJobStatus,
        include_in_schema=False,
    )
    def get_document_job(job_id: str) -> DocumentUploadJobStatus | JSONResponse:
        require_authenticated()
        job = manager.peek_job(job_id)
        if job is None:
            return JSONResponse(status_code=404, content={"detail": "job_not_found"})
        policy = _resolve_policy(policy_provider)
        if policy.mode == "api_key":
            try:
                enforce_scope(job.scope_tag)
            except GatewayAuthError:
                return JSONResponse(status_code=404, content={"detail": "job_not_found"})
        manager.touch_job(job_id)
        return job

    @router.get(
        "/api/v1/documents/jobs",
        response_model=DocumentUploadJobListResponse,
        include_in_schema=False,
    )
    def list_document_jobs(
        caller_scope_filter: str = Query(default="public", max_length=100),
        limit: int = Query(default=20, ge=1, le=100),
    ) -> DocumentUploadJobListResponse:
        require_authenticated()
        if "\x00" in caller_scope_filter:
            raise HTTPException(
                status_code=422,
                detail="caller_scope_filter must not contain NUL bytes",
            )
        effective_scope = enforce_scope(caller_scope_filter)
        return DocumentUploadJobListResponse(
            scope_tag=effective_scope,
            jobs=manager.list_jobs(effective_scope, limit=limit),
        )

    return router


__all__ = [
    "MAX_PDF_UPLOAD_BYTES",
    "DocumentUploadJobListResponse",
    "DocumentUploadJobManager",
    "DocumentUploadJobStatus",
    "UploadManagerClosedError",
    "UploadQueueFullError",
    "create_document_upload_router",
]
