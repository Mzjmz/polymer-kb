"""Online PDF upload async queue routes and bounded in-memory job manager.

All routes are registered with ``include_in_schema=False`` so the locked
15-path public OpenAPI contract remains unchanged. Importing this module
performs no disk, database, or network IO.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse
from psycopg.errors import UndefinedTable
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
    _extract_dbname_from_dsn,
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
from polymer_kb.contracts.egress import PrivateEgressBlockedError, egress_scope_context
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
_PYPDF_FALLBACK_REVIEW_REASON = "pypdf_fallback_degraded"
_PYPDF_FALLBACK_REJECTED_ERROR = "pypdf_fallback_rejected_by_policy"
_PYPDF_FALLBACK_WARNING = (
    "MinerU 未配置或离线，已自动降级为 pypdf 文本抽取"
    "（仅提取正文文本块，不含复杂表格/公式版面识别）"
)
_NO_DASHSCOPE_WARNING = "未配置 DashScope API Key，已跳过 LLM 属性抽取（仅入库原文文本块供检索）"
_TERMINAL_STATES: frozenset[str] = frozenset({"completed", "failed"})
_STATUS_RANK: dict[str, int] = {
    "queued": 0,
    "parsing": 1,
    "ingesting": 2,
    "syncing": 3,
    "completed": 4,
    "failed": 4,
}
_DEFAULT_STALE_JOB_TIMEOUT_S = 1800.0
_STALE_JOB_ERROR = "Worker terminated or timed out before completing job."
_FROZEN_V1_DB_NAMES: frozenset[str] = frozenset({"polymer_kb"})
_DB_WRITE_STRIPES = 32
_MIN_DISCARD_TOMBSTONES = 1024
_CROSS_TENANT_CONFLICT_MSG = (
    "Document upload rejected due to a storage or workspace scope conflict."
)

_logger = logging.getLogger(__name__)


def _sql_status_rank(column: str) -> str:
    return (
        f"CASE {column} "
        "WHEN 'queued' THEN 0 "
        "WHEN 'parsing' THEN 1 "
        "WHEN 'ingesting' THEN 2 "
        "WHEN 'syncing' THEN 3 "
        "WHEN 'completed' THEN 4 "
        "WHEN 'failed' THEN 4 "
        "ELSE -1 END"
    )


_JOB_SELECT_COLUMNS = (
    "job_id, status, file_name, doc_type, polymer_family, scope_tag, "
    "parser_backend, doc_id, blocks_count, properties_count, "
    "outbox_enqueued, synced_chunks, warnings_json, error, "
    "worker_id, created_at, updated_at, completed_at"
)
_UPSERT_JOB_SQL = f"""
INSERT INTO document_upload_jobs (
    job_id, status, file_name, doc_type, polymer_family, scope_tag,
    parser_backend, doc_id, blocks_count, properties_count,
    outbox_enqueued, synced_chunks, warnings_json, error,
    worker_id, created_at, updated_at, completed_at
) VALUES (
    %(job_id)s, %(status)s, %(file_name)s, %(doc_type)s, %(polymer_family)s, %(scope_tag)s,
    %(parser_backend)s, %(doc_id)s, %(blocks_count)s, %(properties_count)s,
    %(outbox_enqueued)s, %(synced_chunks)s, %(warnings_json)s::jsonb, %(error)s,
    %(worker_id)s, NOW(), NOW(),
    CASE WHEN %(is_terminal)s THEN NOW() ELSE NULL END
)
ON CONFLICT (job_id) DO UPDATE SET
    status = EXCLUDED.status,
    file_name = EXCLUDED.file_name,
    doc_type = EXCLUDED.doc_type,
    polymer_family = EXCLUDED.polymer_family,
    scope_tag = EXCLUDED.scope_tag,
    parser_backend = EXCLUDED.parser_backend,
    doc_id = EXCLUDED.doc_id,
    blocks_count = EXCLUDED.blocks_count,
    properties_count = EXCLUDED.properties_count,
    outbox_enqueued = EXCLUDED.outbox_enqueued,
    synced_chunks = EXCLUDED.synced_chunks,
    warnings_json = EXCLUDED.warnings_json,
    error = EXCLUDED.error,
    worker_id = EXCLUDED.worker_id,
    updated_at = NOW(),
    completed_at = EXCLUDED.completed_at
WHERE document_upload_jobs.status NOT IN ('completed', 'failed')
  AND ({_sql_status_rank("EXCLUDED.status")}) >= ({_sql_status_rank("document_upload_jobs.status")})
"""
_UPDATE_JOB_SQL = f"""
UPDATE document_upload_jobs
SET status = %(status)s,
    parser_backend = %(parser_backend)s,
    doc_id = %(doc_id)s,
    blocks_count = %(blocks_count)s,
    properties_count = %(properties_count)s,
    outbox_enqueued = %(outbox_enqueued)s,
    synced_chunks = %(synced_chunks)s,
    warnings_json = %(warnings_json)s::jsonb,
    error = %(error)s,
    worker_id = %(worker_id)s,
    updated_at = NOW(),
    completed_at = CASE
        WHEN %(is_terminal)s THEN COALESCE(completed_at, NOW())
        ELSE NULL
    END
WHERE job_id = %(job_id)s
  AND status NOT IN ('completed', 'failed')
  AND %(status_rank)s >= ({_sql_status_rank("status")})
"""
_ADMISSION_LOCK_SQL = (
    "SELECT pg_advisory_xact_lock(hashtextextended('doc_upload_jobs:admission', 0))"
)
_COUNT_ACTIVE_EXCLUDING_SQL = """
SELECT COUNT(*)::int AS active_count
FROM document_upload_jobs
WHERE status IN ('queued', 'parsing', 'ingesting', 'syncing')
  AND updated_at >= NOW() - make_interval(secs => %(stale_s)s)
  AND job_id <> %(job_id)s
"""
_DELETE_JOB_SQL = "DELETE FROM document_upload_jobs WHERE job_id = %(job_id)s"
_SELECT_JOB_SQL = f"""
SELECT {_JOB_SELECT_COLUMNS}
FROM document_upload_jobs
WHERE job_id = %(job_id)s
"""
_LIST_JOBS_SQL = f"""
SELECT {_JOB_SELECT_COLUMNS}
FROM document_upload_jobs
WHERE scope_tag = %(scope_tag)s
ORDER BY created_at DESC
LIMIT %(limit)s
"""
_COUNT_ACTIVE_JOBS_SQL = """
SELECT COUNT(*)::int AS active_count
FROM document_upload_jobs
WHERE status IN ('queued', 'parsing', 'ingesting', 'syncing')
  AND updated_at >= NOW() - make_interval(secs => %(stale_s)s)
"""
_LIST_ACTIVE_CLUSTER_JOB_IDS_SQL = """
SELECT job_id
FROM document_upload_jobs
WHERE status IN ('queued', 'parsing', 'ingesting', 'syncing')
"""
_REAP_STALE_JOBS_SQL = """
UPDATE document_upload_jobs
SET status = 'failed',
    error = %(error)s,
    updated_at = NOW(),
    completed_at = NOW()
WHERE status IN ('queued', 'parsing', 'ingesting', 'syncing')
  AND updated_at < NOW() - make_interval(secs => %(stale_s)s)
RETURNING job_id
"""


class UploadQueueFullError(RuntimeError):
    """Raised when active jobs or non-evictable history reach bounded capacity."""


class UploadManagerClosedError(RuntimeError):
    """Raised when submitting or creating jobs after manager shutdown."""


class UploadJobStoreUnavailableError(RuntimeError):
    """Raised when the persistent upload job store is transiently unavailable."""


class _CrossTenantDocumentConflictError(RuntimeError):
    """Raised when uploaded PDF matches an existing document in another scope."""


class _PypdfFallbackRejectedError(RuntimeError):
    """Raised when policy forbids degraded ``pypdf_fallback`` ingestion."""


def _should_reject_pypdf_fallback(settings: Any) -> bool:
    if hasattr(settings, "gateway_reject_pypdf_fallback"):
        explicit = settings.gateway_reject_pypdf_fallback
        if explicit is not None:
            return bool(explicit)
    return os.getenv("GATEWAY_REJECT_PYPDF_FALLBACK", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }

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


def _default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"[:128]


def _validate_custom_job_id(job_id: str | None) -> str:
    if job_id is None:
        return f"job_{uuid.uuid4().hex}"
    if not isinstance(job_id, str):
        raise TypeError("job_id must be a string")
    cleaned = job_id.strip()
    if not cleaned or len(cleaned) > 64 or _CONTROL_CHARS_RE.search(cleaned):
        raise ValueError(
            "job_id must be non-empty, <= 64 characters, and contain no control characters"
        )
    return cleaned


def _frozen_job_store_db_names() -> frozenset[str] | None:
    """Return explicit frozen v1 baseline database names for the upload job ledger.

    Aligned with ``workflows._frozen_db_names`` and ``config.Settings.frozen_v1_db_names``:
    never adds an active non-``polymer_kb`` ``settings.pg_database`` (e.g.
    ``polymer_kb_stress100`` or ``polymer_kb_v2``) so real multi-worker deployments
    keep PG job persistence enabled.
    Returns ``None`` (fail-closed) if settings cannot be loaded.
    """

    try:
        settings = get_settings()
    except Exception:  # noqa: BLE001 - fail closed when settings cannot be loaded
        return None
    names: set[str] = set(_frozen_db_names(settings))
    names.update(_FROZEN_V1_DB_NAMES)
    return frozenset(names)


def _is_frozen_v1_target_db(db_name: str | None) -> bool:
    frozen = _frozen_job_store_db_names()
    if frozen is None:
        return True
    if not db_name:
        return False
    return db_name.strip().rstrip("/").lower() in frozen


def _iso_from_db(value: Any) -> str:
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return _utc_now_iso()


def _parse_iso_dt(value: str) -> datetime:
    try:
        normalized = value.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=UTC)


def _is_undefined_table_error(exc: BaseException) -> bool:
    if isinstance(exc, UndefinedTable):
        return True
    if getattr(exc, "sqlstate", None) == "42P01":
        return True
    msg = str(exc).lower()
    return "document_upload_jobs" in msg and (
        "does not exist" in msg or "undefined" in msg
    )


def _decode_warnings(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(item) for item in raw]
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return [raw] if raw else []
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
    return []


def _row_to_job_status(row: Mapping[str, Any]) -> DocumentUploadJobStatus:
    return DocumentUploadJobStatus(
        job_id=str(row["job_id"]),
        status=str(row["status"]),  # type: ignore[arg-type]
        file_name=str(row["file_name"]),
        doc_type=str(row["doc_type"]),  # type: ignore[arg-type]
        polymer_family=str(row["polymer_family"]),
        scope_tag=str(row["scope_tag"]),
        parser_backend=(
            str(row["parser_backend"])  # type: ignore[arg-type]
            if row.get("parser_backend") is not None
            else None
        ),
        doc_id=str(row["doc_id"]) if row.get("doc_id") is not None else None,
        blocks_count=max(0, int(row.get("blocks_count") or 0)),
        properties_count=max(0, int(row.get("properties_count") or 0)),
        outbox_enqueued=max(0, int(row.get("outbox_enqueued") or 0)),
        synced_chunks=max(0, int(row.get("synced_chunks") or 0)),
        warnings=_decode_warnings(row.get("warnings_json")),
        error=str(row["error"]) if row.get("error") is not None else None,
        created_at=_iso_from_db(row.get("created_at")),
        updated_at=_iso_from_db(row.get("updated_at")),
    )


def _merge_job_status(
    local: DocumentUploadJobStatus,
    remote: DocumentUploadJobStatus,
) -> DocumentUploadJobStatus:
    local_terminal = local.status in _TERMINAL_STATES
    remote_terminal = remote.status in _TERMINAL_STATES
    if remote_terminal and not local_terminal:
        return remote
    if local_terminal and not remote_terminal:
        return local
    local_ts = _parse_iso_dt(local.updated_at)
    remote_ts = _parse_iso_dt(remote.updated_at)
    if remote_ts > local_ts:
        return remote
    if local_ts > remote_ts:
        return local
    if _STATUS_RANK.get(remote.status, -1) > _STATUS_RANK.get(local.status, -1):
        return remote
    return local


def _open_cursor(conn: Any) -> Any:
    cursor_fn = getattr(conn, "cursor", None)
    if not callable(cursor_fn):
        raise TypeError("Database connection does not provide cursor().")
    is_real_pg = _is_psycopg_connection(conn)
    try:
        return cursor_fn(row_factory=dict_row)
    except TypeError:
        if is_real_pg:
            raise
        return cursor_fn()


def _safe_rollback(conn: Any) -> None:
    if bool(getattr(conn, "autocommit", False)):
        return
    rollback_fn = getattr(conn, "rollback", None)
    if callable(rollback_fn):
        with suppress(Exception):
            rollback_fn()


def _safe_commit(conn: Any) -> None:
    if bool(getattr(conn, "autocommit", False)):
        return
    commit_fn = getattr(conn, "commit", None)
    if callable(commit_fn):
        commit_fn()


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
    """Thread-safe, memory-bounded async job manager with optional PG persistence."""

    def __init__(
        self,
        *,
        max_jobs: int = _MAX_JOB_HISTORY,
        max_active_jobs: int = _MAX_ACTIVE_JOBS,
        max_workers: int = _MAX_WORKERS,
        mineru_parse_fn: MineruParseFn | None = None,
        sync_fn: ScopedSyncFn | None = None,
        dashscope_client_factory: Callable[[Any], Any] | None = None,
        database_url: str | None = None,
        conn_provider: Callable[[], Any] | None = None,
        worker_id: str | None = None,
        stale_job_timeout_s: float = _DEFAULT_STALE_JOB_TIMEOUT_S,
    ) -> None:
        if max_jobs < 1:
            raise ValueError("max_jobs must be >= 1")
        if max_active_jobs < 1:
            raise ValueError("max_active_jobs must be >= 1")
        if max_workers < 1:
            raise ValueError("max_workers must be >= 1")
        if not math.isfinite(stale_job_timeout_s) or stale_job_timeout_s <= 0:
            raise ValueError("stale_job_timeout_s must be a positive finite number")
        self._max_jobs = int(max_jobs)
        self._max_active_jobs = int(max_active_jobs)
        self._max_workers = int(max_workers)
        self._mineru_parse_fn = mineru_parse_fn
        self._sync_fn = sync_fn
        self._dashscope_client_factory = dashscope_client_factory
        self._database_url = database_url.strip() if isinstance(database_url, str) and database_url.strip() else None
        self._conn_provider = conn_provider
        self._worker_id = (
            worker_id.strip() if isinstance(worker_id, str) and worker_id.strip() else _default_worker_id()
        )[:128]
        self._stale_job_timeout_s = float(stale_job_timeout_s)
        self._table_missing_logged = False

        self._lock = threading.RLock()
        self._db_write_stripes: tuple[threading.Lock, ...] = tuple(
            threading.Lock() for _ in range(_DB_WRITE_STRIPES)
        )
        self._jobs: OrderedDict[str, _JobRecord] = OrderedDict()
        self._discarded_ids: OrderedDict[str, None] = OrderedDict()
        self._max_discard_tombstones = max(self._max_jobs * 4, _MIN_DISCARD_TOMBSTONES)
        self._reserved_slots = 0
        self._seq = 0
        self._executor: ThreadPoolExecutor | None = None
        self._closed = False

    def _job_write_lock(self, job_id: str) -> threading.Lock:
        return self._db_write_stripes[hash(job_id) % _DB_WRITE_STRIPES]

    def _mark_discarded_locked(self, job_id: str) -> None:
        self._discarded_ids[job_id] = None
        self._discarded_ids.move_to_end(job_id)
        while len(self._discarded_ids) > self._max_discard_tombstones:
            self._discarded_ids.popitem(last=False)

    def _is_discarded(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._discarded_ids

    @property
    def worker_id(self) -> str:
        return self._worker_id

    def _has_persistence(self) -> bool:
        return self._conn_provider is not None or bool(self._database_url)

    def _is_frozen_v1_dsn(self) -> bool:
        if not self._database_url:
            return False
        dsn_db = _extract_dbname_from_dsn(self._database_url)
        return _is_frozen_v1_target_db(dsn_db)

    def _is_frozen_v1_conn(self, conn: Any) -> bool:
        if self._is_frozen_v1_dsn():
            return True
        info = getattr(conn, "info", None)
        live_db = getattr(info, "dbname", None)
        if isinstance(live_db, str) and live_db.strip():
            return _is_frozen_v1_target_db(live_db)
        return False

    @contextmanager
    def _open_db(self) -> Iterator[Any]:
        """Yield a dedicated PG connection for one short operation.

        Contract for ``conn_provider``:
        - Preferred: return a context manager (e.g. ``polymer_kb.db.connection.connect``)
          whose ``__exit__`` returns the connection to its pool or closes it.
        - Compatible fallback: return a connection-like object directly (caller retains
          ownership of pooling/closing it).
        When only ``database_url`` is configured, ``connect(self._database_url)`` checks
        out a pooled connection and always returns/closes it on exit.
        """

        if self._conn_provider is not None:
            provided = self._conn_provider()
            if (
                hasattr(provided, "__enter__")
                and hasattr(provided, "__exit__")
                and not callable(getattr(provided, "cursor", None))
            ):
                with provided as conn:
                    yield conn
                return
            yield provided
            return
        if self._database_url:
            from polymer_kb.db.connection import connect

            with connect(self._database_url) as conn:
                yield conn
            return
        yield None

    def _handle_db_error(self, op: str, exc: BaseException, *, raise_on_transient: bool) -> None:
        if _is_undefined_table_error(exc):
            if not self._table_missing_logged:
                self._table_missing_logged = True
                _logger.info(
                    "document_upload_jobs table is absent; falling back to in-memory job tracking."
                )
            return
        safe_detail = _safe_redact(f"{type(exc).__name__}: {exc}")
        if raise_on_transient:
            _logger.warning(
                "document_upload_jobs %s unavailable (%s); failing explicitly to prevent split-brain.",
                op,
                safe_detail,
            )
            raise UploadJobStoreUnavailableError(
                f"Document upload job store unavailable during {op}."
            ) from exc
        _logger.warning(
            "document_upload_jobs %s failed (%s); continuing local cleanup.",
            op,
            safe_detail,
        )

    def _log_db_error(self, op: str, exc: BaseException) -> None:
        self._handle_db_error(op, exc, raise_on_transient=False)

    def _job_db_params(self, status: DocumentUploadJobStatus) -> dict[str, Any]:
        is_terminal = status.status in _TERMINAL_STATES
        return {
            "job_id": status.job_id,
            "status": status.status,
            "status_rank": _STATUS_RANK.get(status.status, -1),
            "file_name": status.file_name[:256],
            "doc_type": status.doc_type,
            "polymer_family": status.polymer_family[:32],
            "scope_tag": status.scope_tag[:128],
            "parser_backend": status.parser_backend,
            "doc_id": status.doc_id[:64] if status.doc_id else None,
            "blocks_count": max(0, int(status.blocks_count)),
            "properties_count": max(0, int(status.properties_count)),
            "outbox_enqueued": max(0, int(status.outbox_enqueued)),
            "synced_chunks": max(0, int(status.synced_chunks)),
            "warnings_json": json.dumps(list(status.warnings), ensure_ascii=False),
            "error": status.error,
            "worker_id": self._worker_id,
            "is_terminal": is_terminal,
        }

    def _persist_upsert_job(
        self,
        status: DocumentUploadJobStatus,
        *,
        enforce_admission: bool = False,
    ) -> None:
        if not self._has_persistence() or self._is_frozen_v1_dsn():
            return
        with self._job_write_lock(status.job_id):
            if self._is_discarded(status.job_id):
                return
            try:
                with self._open_db() as conn:
                    if conn is None or self._is_frozen_v1_conn(conn):
                        return
                    try:
                        with _open_cursor(conn) as cursor:
                            if enforce_admission and _is_psycopg_connection(conn):
                                cursor.execute(_ADMISSION_LOCK_SQL)
                                cursor.execute(
                                    _COUNT_ACTIVE_EXCLUDING_SQL,
                                    {
                                        "stale_s": self._stale_job_timeout_s,
                                        "job_id": status.job_id,
                                    },
                                )
                                row = cursor.fetchone()
                                active_count = (
                                    int(row.get("active_count") or 0)
                                    if isinstance(row, Mapping)
                                    else int(row[0] or 0)
                                    if isinstance(row, (tuple, list)) and row
                                    else 0
                                )
                                if active_count >= self._max_active_jobs:
                                    _safe_rollback(conn)
                                    raise UploadQueueFullError(
                                        "Document upload queue is full. Please retry shortly."
                                    )
                            cursor.execute(_UPSERT_JOB_SQL, self._job_db_params(status))
                        _safe_commit(conn)
                    except UploadQueueFullError:
                        raise
                    except Exception:
                        _safe_rollback(conn)
                        raise
            except (UploadQueueFullError, UploadJobStoreUnavailableError):
                raise
            except Exception as exc:  # noqa: BLE001 - fail closed on transient PG errors
                self._handle_db_error("upsert", exc, raise_on_transient=True)

    def _persist_update_job(self, status: DocumentUploadJobStatus) -> None:
        if not self._has_persistence() or self._is_frozen_v1_dsn():
            return
        with self._job_write_lock(status.job_id):
            if self._is_discarded(status.job_id):
                return
            try:
                with self._open_db() as conn:
                    if conn is None or self._is_frozen_v1_conn(conn):
                        return
                    try:
                        with _open_cursor(conn) as cursor:
                            cursor.execute(_UPDATE_JOB_SQL, self._job_db_params(status))
                        _safe_commit(conn)
                    except Exception:
                        _safe_rollback(conn)
                        raise
            except UploadJobStoreUnavailableError:
                raise
            except Exception as exc:  # noqa: BLE001 - fail closed on transient PG errors
                self._handle_db_error("update", exc, raise_on_transient=True)

    def _persist_delete_job(self, job_id: str) -> None:
        if not self._has_persistence() or self._is_frozen_v1_dsn():
            return
        try:
            with self._open_db() as conn:
                if conn is None or self._is_frozen_v1_conn(conn):
                    return
                try:
                    with _open_cursor(conn) as cursor:
                        cursor.execute(_DELETE_JOB_SQL, {"job_id": job_id})
                    _safe_commit(conn)
                except Exception:
                    _safe_rollback(conn)
                    raise
        except Exception as exc:  # noqa: BLE001 - best-effort persistence
            self._log_db_error("delete", exc)

    def _fetch_job_from_db(self, job_id: str) -> DocumentUploadJobStatus | None:
        if not self._has_persistence() or self._is_frozen_v1_dsn():
            return None
        try:
            with self._open_db() as conn:
                if conn is None or self._is_frozen_v1_conn(conn):
                    return None
                try:
                    with _open_cursor(conn) as cursor:
                        cursor.execute(_SELECT_JOB_SQL, {"job_id": job_id})
                        row = cursor.fetchone()
                    _safe_rollback(conn)
                except Exception:
                    _safe_rollback(conn)
                    raise
        except UploadJobStoreUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 - fail closed on transient PG errors
            self._handle_db_error("select", exc, raise_on_transient=True)
            return None
        if not row or not isinstance(row, Mapping):
            return None
        try:
            return _row_to_job_status(row)
        except Exception as exc:  # noqa: BLE001 - guard against malformed row
            self._log_db_error("decode_row", exc)
            return None

    def _fetch_jobs_from_db(
        self,
        scope_tag: str,
        *,
        limit: int,
    ) -> list[DocumentUploadJobStatus]:
        if not self._has_persistence() or self._is_frozen_v1_dsn():
            return []
        try:
            with self._open_db() as conn:
                if conn is None or self._is_frozen_v1_conn(conn):
                    return []
                try:
                    with _open_cursor(conn) as cursor:
                        cursor.execute(
                            _LIST_JOBS_SQL,
                            {"scope_tag": scope_tag, "limit": int(limit)},
                        )
                        fetchall_fn = getattr(cursor, "fetchall", None)
                        rows = fetchall_fn() if callable(fetchall_fn) else []
                    _safe_rollback(conn)
                except Exception:
                    _safe_rollback(conn)
                    raise
        except UploadJobStoreUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 - fail closed on transient PG errors
            self._handle_db_error("list", exc, raise_on_transient=True)
            return []
        results: list[DocumentUploadJobStatus] = []
        for row in rows or []:
            if not isinstance(row, Mapping):
                continue
            try:
                job = _row_to_job_status(row)
            except Exception as exc:  # noqa: BLE001 - isolate bad row
                self._log_db_error("decode_row", exc)
                continue
            if job.scope_tag == scope_tag:
                results.append(job)
        return results

    def _query_cluster_active_jobs_or_none(
        self,
        *,
        stale_after_s: float | None = None,
    ) -> int | None:
        if not self._has_persistence() or self._is_frozen_v1_dsn():
            return None
        effective_stale = float(
            self._stale_job_timeout_s if stale_after_s is None else stale_after_s
        )
        try:
            with self._open_db() as conn:
                if conn is None or self._is_frozen_v1_conn(conn):
                    return None
                try:
                    with _open_cursor(conn) as cursor:
                        cursor.execute(
                            _COUNT_ACTIVE_JOBS_SQL,
                            {"stale_s": effective_stale},
                        )
                        row = cursor.fetchone()
                    _safe_rollback(conn)
                except Exception:
                    _safe_rollback(conn)
                    raise
        except UploadJobStoreUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 - fail closed on transient PG errors
            self._handle_db_error("count_active", exc, raise_on_transient=True)
            return None
        if isinstance(row, Mapping):
            return max(0, int(row.get("active_count") or 0))
        if isinstance(row, (tuple, list)) and row:
            return max(0, int(row[0] or 0))
        return None

    def count_cluster_active_jobs(
        self,
        *,
        stale_after_s: float | None = None,
    ) -> int:
        """Return active (non-terminal, non-stale) job count across the cluster."""

        if stale_after_s is not None and (
            not math.isfinite(stale_after_s) or stale_after_s <= 0
        ):
            raise ValueError("stale_after_s must be a positive finite number")
        remote = self._query_cluster_active_jobs_or_none(stale_after_s=stale_after_s)
        if remote is not None:
            return remote
        with self._lock:
            return self._active_count_locked()

    def reap_stale_jobs(self, *, stale_after_s: float | None = None) -> int:
        """Mark stale active jobs as failed and free cluster capacity."""

        effective_stale = float(
            self._stale_job_timeout_s if stale_after_s is None else stale_after_s
        )
        if not math.isfinite(effective_stale) or effective_stale <= 0:
            raise ValueError("stale_after_s must be a positive finite number")

        reaped_db_ids: set[str] = set()
        reaped_db_rowcount = 0
        if self._has_persistence() and not self._is_frozen_v1_dsn():
            try:
                with self._open_db() as conn:
                    if conn is not None and not self._is_frozen_v1_conn(conn):
                        try:
                            with _open_cursor(conn) as cursor:
                                cursor.execute(
                                    _REAP_STALE_JOBS_SQL,
                                    {
                                        "error": _STALE_JOB_ERROR,
                                        "stale_s": effective_stale,
                                    },
                                )
                                fetchall_fn = getattr(cursor, "fetchall", None)
                                if callable(fetchall_fn):
                                    with suppress(Exception):
                                        rows = fetchall_fn() or []
                                        for row in rows:
                                            if isinstance(row, Mapping) and row.get("job_id"):
                                                reaped_db_ids.add(str(row["job_id"]))
                                            elif isinstance(row, (tuple, list)) and row:
                                                reaped_db_ids.add(str(row[0]))
                                reaped_db_rowcount = max(
                                    0, int(getattr(cursor, "rowcount", 0) or 0)
                                )
                            _safe_commit(conn)
                        except Exception:
                            _safe_rollback(conn)
                            raise
            except Exception as exc:  # noqa: BLE001 - best-effort stale reaper
                self._log_db_error("reap_stale", exc)

        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        reaped_local_ids: set[str] = set()
        with self._lock:
            for job_id, record in self._jobs.items():
                if record.status.status in _TERMINAL_STATES:
                    continue
                is_db_reaped = job_id in reaped_db_ids
                age_s = (now_dt - _parse_iso_dt(record.status.updated_at)).total_seconds()
                if is_db_reaped or age_s > effective_stale:
                    record.status = record.status.model_copy(
                        update={
                            "status": "failed",
                            "error": _STALE_JOB_ERROR,
                            "updated_at": now_iso,
                        }
                    )
                    record.done.set()
                    reaped_local_ids.add(job_id)

        if reaped_db_ids:
            return len(reaped_db_ids | reaped_local_ids)
        return max(reaped_db_rowcount, len(reaped_local_ids))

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
        """Reserve an active queue slot without exposing an unvalidated job record.

        Performs a fast soft cluster-capacity check outside ``self._lock``; on real
        PostgreSQL connections, ``commit_reserved_job`` re-verifies admission under
        ``pg_advisory_xact_lock`` so concurrent workers cannot exceed ``max_active_jobs``.
        """

        resolved_id = _validate_custom_job_id(job_id)
        with self._lock:
            if self._closed:
                raise UploadManagerClosedError("DocumentUploadJobManager has been shut down.")
            capacity = min(self._max_active_jobs, self._max_jobs)
            if self._active_count_locked() + self._reserved_slots >= capacity:
                raise UploadQueueFullError(
                    "Document upload queue is full. Please retry shortly."
                )
            self._reserved_slots += 1

        if self._has_persistence() and not self._is_frozen_v1_dsn():
            released_on_err = False
            try:
                cluster_active = self._query_cluster_active_jobs_or_none()
                if cluster_active is not None:
                    with self._lock:
                        if cluster_active + (self._reserved_slots - 1) >= self._max_active_jobs:
                            if self._reserved_slots > 0:
                                self._reserved_slots -= 1
                            released_on_err = True
                            raise UploadQueueFullError(
                                "Document upload queue is full. Please retry shortly."
                            )
            except BaseException:
                if not released_on_err:
                    with self._lock:
                        if self._reserved_slots > 0:
                            self._reserved_slots -= 1
                raise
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

        validated_id = _validate_custom_job_id(job_id)
        now = _utc_now_iso()
        status = DocumentUploadJobStatus(
            job_id=validated_id,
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
                self._jobs[validated_id] = _JobRecord(
                    status=status,
                    seq=self._seq,
                    done=threading.Event(),
                )
                self._jobs.move_to_end(validated_id)
            except BaseException:
                self._reserved_slots += 1
                raise
            snapshot = status.model_copy(deep=True)
        try:
            self._persist_upsert_job(snapshot, enforce_admission=True)
        except BaseException:
            with self._lock:
                self._mark_discarded_locked(validated_id)
                record = self._jobs.pop(validated_id, None)
                if record is not None:
                    record.done.set()
                # Preserve caller's reserved slot contract on any commit failure
                self._reserved_slots += 1
            raise
        return snapshot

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

        resolved_id = _validate_custom_job_id(job_id)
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
            snapshot = status.model_copy(deep=True)
        try:
            self._persist_upsert_job(snapshot, enforce_admission=True)
        except (UploadQueueFullError, UploadJobStoreUnavailableError):
            self._discard_job_local_only(resolved_id)
            raise
        return snapshot

    def _discard_job_local_only(self, job_id: str) -> None:
        with self._lock:
            self._mark_discarded_locked(job_id)
            record = self._jobs.pop(job_id, None)
            if record is not None:
                record.done.set()

    def discard_job(self, job_id: str) -> None:
        """Remove a queued job entry if staging or submission fails."""

        with self._job_write_lock(job_id):
            self._discard_job_local_only(job_id)
            self._persist_delete_job(job_id)

    def update_job(self, job_id: str, **updates: Any) -> DocumentUploadJobStatus | None:
        """Atomically patch fields on an existing job record with monotonic state guards.

        When PostgreSQL persistence is active, persists to PG BEFORE mutating
        in-memory state or signalling ``done`` so transient DB outages never
        commit a false local terminal state.
        """

        with self._lock:
            record = self._jobs.get(job_id)
            if record is None or job_id in self._discarded_ids:
                return None
            if record.status.status in _TERMINAL_STATES:
                return record.status.model_copy(deep=True)
            if "status" in updates:
                current_rank = _STATUS_RANK.get(record.status.status, -1)
                next_rank = _STATUS_RANK.get(str(updates["status"]), -1)
                if next_rank < current_rank:
                    return record.status.model_copy(deep=True)
            updates["updated_at"] = _utc_now_iso()
            if "warnings" in updates and isinstance(updates["warnings"], list):
                updates["warnings"] = list(updates["warnings"])
            candidate = record.status.model_copy(update=updates)
            candidate_snapshot = candidate.model_copy(deep=True)
            candidate_rank = _STATUS_RANK.get(candidate_snapshot.status, -1)
            persist_needed = self._has_persistence() and not self._is_frozen_v1_dsn()

        if persist_needed:
            self._persist_update_job(candidate_snapshot)

        with self._lock:
            record = self._jobs.get(job_id)
            if record is None or job_id in self._discarded_ids:
                return None
            if record.status.status in _TERMINAL_STATES:
                return record.status.model_copy(deep=True)
            current_rank = _STATUS_RANK.get(record.status.status, -1)
            if candidate_rank < current_rank:
                return record.status.model_copy(deep=True)
            record.status = candidate_snapshot
            self._jobs.move_to_end(job_id)
            if candidate_snapshot.status in _TERMINAL_STATES:
                record.done.set()
            return candidate_snapshot.model_copy(deep=True)

    def append_warning(self, job_id: str, message: str) -> None:
        """Append a redacted warning string to a job's warning list.

        Persists to PG before mutating local state when persistence is active.
        """

        safe_msg = _safe_redact(message)
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None or job_id in self._discarded_ids:
                return
            if record.status.status in _TERMINAL_STATES:
                return
            warnings = list(record.status.warnings)
            warnings.append(safe_msg)
            candidate_snapshot = record.status.model_copy(
                update={"warnings": warnings, "updated_at": _utc_now_iso()}
            ).model_copy(deep=True)
            candidate_rank = _STATUS_RANK.get(candidate_snapshot.status, -1)
            persist_needed = self._has_persistence() and not self._is_frozen_v1_dsn()

        if persist_needed:
            self._persist_update_job(candidate_snapshot)

        with self._lock:
            record = self._jobs.get(job_id)
            if record is None or job_id in self._discarded_ids:
                return
            if record.status.status in _TERMINAL_STATES:
                return
            current_rank = _STATUS_RANK.get(record.status.status, -1)
            if candidate_rank < current_rank:
                return
            record.status = candidate_snapshot
            self._jobs.move_to_end(job_id)

    def _get_or_refresh_job(
        self,
        job_id: str,
        *,
        touch: bool,
    ) -> DocumentUploadJobStatus | None:
        with self._lock:
            record = self._jobs.get(job_id)
            if record is not None:
                if touch:
                    self._jobs.move_to_end(job_id)
                local_snapshot = record.status.model_copy(deep=True)
            else:
                local_snapshot = None

        if local_snapshot is not None:
            if (
                local_snapshot.status in _TERMINAL_STATES
                or not self._has_persistence()
                or self._is_frozen_v1_dsn()
            ):
                return local_snapshot
            remote = self._fetch_job_from_db(job_id)
            if remote is None:
                return local_snapshot
            merged = _merge_job_status(local_snapshot, remote)
            if merged != local_snapshot:
                with self._lock:
                    current = self._jobs.get(job_id)
                    if current is not None:
                        re_merged = _merge_job_status(current.status, remote)
                        current.status = re_merged
                        if re_merged.status in _TERMINAL_STATES:
                            current.done.set()
                        return re_merged.model_copy(deep=True)
            return merged

        return self._fetch_job_from_db(job_id)

    def peek_job(self, job_id: str) -> DocumentUploadJobStatus | None:
        """Return a detached copy of one job status without mutating LRU order."""

        return self._get_or_refresh_job(job_id, touch=False)

    def touch_job(self, job_id: str) -> None:
        """Refresh LRU position of ``job_id`` after authorization succeeds."""

        with self._lock:
            if job_id in self._jobs:
                self._jobs.move_to_end(job_id)

    def get_job(self, job_id: str) -> DocumentUploadJobStatus | None:
        """Return a detached copy of one job status and refresh its LRU position."""

        return self._get_or_refresh_job(job_id, touch=True)

    def list_jobs(
        self,
        scope_tag: str,
        *,
        limit: int = 20,
    ) -> list[DocumentUploadJobStatus]:
        """Return up to ``limit`` jobs strictly matching ``scope_tag``, newest-first."""

        with self._lock:
            local_records = [
                (record.status.model_copy(deep=True), record.seq)
                for record in self._jobs.values()
                if record.status.scope_tag == scope_tag
            ]

        merged: dict[str, tuple[DocumentUploadJobStatus, int]] = {
            status.job_id: (status, seq) for status, seq in local_records
        }
        advanced_local: list[DocumentUploadJobStatus] = []
        if self._has_persistence() and not self._is_frozen_v1_dsn():
            for remote in self._fetch_jobs_from_db(scope_tag, limit=limit):
                existing = merged.get(remote.job_id)
                if existing is None:
                    merged[remote.job_id] = (remote, -1)
                else:
                    local_status, local_seq = existing
                    combined = _merge_job_status(local_status, remote)
                    merged[remote.job_id] = (combined, local_seq)
                    if (
                        local_status.status not in _TERMINAL_STATES
                        and combined.status in _TERMINAL_STATES
                    ):
                        advanced_local.append(combined)

        if advanced_local:
            with self._lock:
                for updated in advanced_local:
                    rec = self._jobs.get(updated.job_id)
                    if rec is not None and rec.status.status not in _TERMINAL_STATES:
                        rec.status = updated
                        rec.done.set()

        ordered = sorted(
            merged.values(),
            key=lambda item: (_parse_iso_dt(item[0].created_at), item[1], item[0].job_id),
            reverse=True,
        )
        return [item[0].model_copy(deep=True) for item in ordered[:limit]]

    def submit(self, job_id: str, task_fn: Callable[[], None]) -> Future[None]:
        """Submit background work with guaranteed exception capture and redaction."""

        def _guarded() -> None:
            try:
                task_fn()
            except BaseException as exc:  # noqa: BLE001 - isolate worker failures
                safe_error = _safe_redact(f"{type(exc).__name__}: {exc}")
                try:
                    self.update_job(job_id, status="failed", error=safe_error)
                except UploadJobStoreUnavailableError as store_exc:
                    _logger.warning(
                        "Failed to persist terminal failure status for upload job %s (%s); "
                        "leaving local state non-terminal.",
                        job_id,
                        _safe_redact(f"{type(store_exc).__name__}: {store_exc}"),
                    )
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

    def queue_metrics_snapshot(self) -> dict[str, int]:
        """Return a safe, lock-bounded snapshot of local queue counters."""

        try:
            now_dt = datetime.now(UTC)
            with self._lock:
                active = 0
                stale = 0
                for record in self._jobs.values():
                    if record.status.status in _TERMINAL_STATES:
                        continue
                    active += 1
                    age_s = (now_dt - _parse_iso_dt(record.status.updated_at)).total_seconds()
                    if age_s > self._stale_job_timeout_s:
                        stale += 1
                reserved = max(0, int(self._reserved_slots))
            return {"active": active, "reserved": reserved, "stale": stale}
        except Exception:  # noqa: BLE001 - metrics provider must never raise
            return {"active": 0, "reserved": 0, "stale": 0}

    def active_local_job_ids(self) -> list[str]:
        """Return IDs of non-terminal local jobs (used by orphan upload cleanup)."""

        with self._lock:
            return [
                job_id
                for job_id, record in self._jobs.items()
                if record.status.status not in _TERMINAL_STATES
            ]

    def active_cluster_job_ids(self) -> set[str] | None:
        """Return union of local and PG active job IDs, or ``None`` on DB failure (fail-closed)."""

        active: set[str] = set(self.active_local_job_ids())
        if not (self._has_persistence() and not self._is_frozen_v1_dsn()):
            return active
        try:
            with self._open_db() as conn:
                if conn is None or self._is_frozen_v1_conn(conn):
                    return active
                try:
                    with _open_cursor(conn) as cursor:
                        cursor.execute(_LIST_ACTIVE_CLUSTER_JOB_IDS_SQL)
                        rows = cursor.fetchall() or []
                        for row in rows:
                            raw_id: Any = None
                            if isinstance(row, Mapping):
                                raw_id = row.get("job_id")
                            elif isinstance(row, (tuple, list)) and row:
                                raw_id = row[0]
                            if raw_id is not None:
                                job_id = str(raw_id).strip()
                                if job_id:
                                    active.add(job_id)
                finally:
                    _safe_rollback(conn)
            return active
        except Exception as exc:  # noqa: BLE001 - fail-closed on cluster query error
            if _is_undefined_table_error(exc):
                _logger.warning(
                    "document_upload_jobs table is absent during startup orphan check; "
                    "using local active job IDs only."
                )
                return active
            _logger.warning(
                "Failed to query active cluster upload jobs (%s); skipping startup orphan cleanup.",
                _safe_redact(f"{type(exc).__name__}: {exc}"),
            )
            return None

    def shutdown(
        self,
        *,
        wait: bool = False,
        cancel_futures: bool = True,
        timeout_s: float | None = None,
    ) -> None:
        """Shut down the backing thread pool safely with optional bounded wait."""

        with self._lock:
            self._closed = True
            executor = self._executor
            self._executor = None
        if executor is None:
            return
        if wait and timeout_s is not None and math.isfinite(timeout_s) and timeout_s > 0:
            waiter = threading.Thread(
                target=executor.shutdown,
                kwargs={"wait": True, "cancel_futures": cancel_futures},
                name="polymer-kb-upload-shutdown",
                daemon=True,
            )
            waiter.start()
            waiter.join(timeout=timeout_s)
            if waiter.is_alive():
                _logger.warning(
                    "DocumentUploadJobManager shutdown timed out after %.2fs; continuing exit.",
                    timeout_s,
                )
                with suppress(Exception):
                    executor.shutdown(wait=False, cancel_futures=True)
            return
        executor.shutdown(wait=wait, cancel_futures=cancel_futures)


def cleanup_orphan_upload_dirs(
    cache_root: Path,
    *,
    active_job_ids: Collection[str] = (),
    min_age_seconds: float = 600.0,
) -> int:
    """Safely remove orphaned temporary upload directories under ``cache_root/_uploads``.

    Performs zero directory creation when ``_uploads/`` does not exist. Enforces
    strict ``is_relative_to`` containment, never follows symlinks, and skips any
    directory whose ``mtime`` is newer than ``min_age_seconds`` so concurrent
    multi-worker streaming uploads are never deleted before PG registration.
    """

    resolved_root = cache_root.resolve()
    uploads_root = (resolved_root / "_uploads").resolve()
    if not uploads_root.is_relative_to(resolved_root) or not uploads_root.is_dir():
        return 0
    min_age = max(0.0, float(min_age_seconds)) if math.isfinite(min_age_seconds) else 600.0
    now_ts = time.time()
    active_set = {str(jid).strip() for jid in active_job_ids if str(jid).strip()}
    removed = 0
    for entry in list(uploads_root.iterdir()):
        try:
            if entry.is_symlink():
                continue
            resolved_entry = entry.resolve()
            if not resolved_entry.is_relative_to(uploads_root):
                continue
            if entry.name in active_set:
                continue
            if not entry.is_dir():
                continue
            if min_age > 0.0:
                mtime = entry.stat(follow_symlinks=False).st_mtime
                if (now_ts - mtime) < min_age:
                    continue
            shutil.rmtree(resolved_entry, ignore_errors=False)
            removed += 1
        except OSError:
            _logger.warning(
                "Failed to remove orphan upload directory %s",
                _safe_redact(entry.name),
            )
    return removed


def _record_pypdf_fallback_review(
    conn: Any,
    *,
    doc_id: str,
    sha256: str,
    scope_tag: str,
    file_name: str,
    blocks_count: int,
    warnings: Collection[str],
) -> bool:
    """Idempotently enqueue a human review reminder for ``pypdf_fallback`` ingestions.

    Runs inside a ``SAVEPOINT`` when called on an active psycopg transaction so
    test mocks or legacy schemas lacking ``review_queue`` never roll back the
    committed document ingestion.
    """

    cursor_fn = getattr(conn, "cursor", None)
    if not doc_id or not callable(cursor_fn):
        return False
    is_real_pg = _is_psycopg_connection(conn)
    sp_name = "_polymer_kb_pypdf_review_sp"
    use_sp = False
    use_tx = False
    if is_real_pg:
        info = getattr(conn, "info", None)
        tx_status = getattr(info, "transaction_status", None)
        autocommit = bool(getattr(conn, "autocommit", False))
        status_name = (
            str(getattr(tx_status, "name", tx_status)).upper()
            if tx_status is not None
            else ""
        )
        use_sp = status_name == "INTRANS" or tx_status == 2
        use_tx = (not use_sp) and (not autocommit) and (status_name == "IDLE" or tx_status == 0)

    def _open_cur() -> Any:
        try:
            return cursor_fn(row_factory=dict_row)
        except TypeError:
            if is_real_pg:
                raise
            return cursor_fn()

    def _run_body() -> bool:
        with _open_cur() as cursor:
            if is_real_pg:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%(lock_key)s, 0))",
                    {"lock_key": f"pypdf_review:{doc_id}"},
                )
            cursor.execute(
                """
                SELECT 1
                FROM review_queue
                WHERE doc_id = %(doc_id)s
                  AND reason_code = %(reason_code)s
                  AND status = 'open'
                LIMIT 1
                """,
                {"doc_id": doc_id, "reason_code": _PYPDF_FALLBACK_REVIEW_REASON},
            )
            if cursor.fetchone() is not None:
                return False

            cursor.execute(
                """
                SELECT block_id
                FROM parsed_blocks
                WHERE doc_id = %(doc_id)s
                  AND is_active_parse IS TRUE
                ORDER BY reading_order_idx ASC, block_id ASC
                LIMIT 1
                """,
                {"doc_id": doc_id},
            )
            block_row = cursor.fetchone()
            block_id: str | None = None
            if isinstance(block_row, Mapping) and block_row.get("block_id"):
                block_id = str(block_row["block_id"])
            elif isinstance(block_row, (tuple, list)) and block_row and block_row[0]:
                block_id = str(block_row[0])
            if not block_id:
                return False

            payload_json = json.dumps(
                {
                    "parser_backend": "pypdf_fallback",
                    "scope_tag": scope_tag,
                    "file_name": file_name,
                    "sha256": sha256,
                    "blocks_count": int(blocks_count),
                    "zero_text_scanned": int(blocks_count) == 0,
                    "warnings": [str(w) for w in warnings][:10],
                },
                ensure_ascii=False,
            )
            cursor.execute(
                """
                INSERT INTO review_queue (
                    prop_id, block_id, doc_id, reason_code, is_safe_deferral,
                    status, payload_json
                ) VALUES (
                    NULL, %(block_id)s, %(doc_id)s, %(reason_code)s, TRUE,
                    'open', %(payload_json)s::jsonb
                )
                """,
                {
                    "block_id": block_id,
                    "doc_id": doc_id,
                    "reason_code": _PYPDF_FALLBACK_REVIEW_REASON,
                    "payload_json": payload_json,
                },
            )
            return True

    try:
        if use_sp:
            with _open_cur() as sp_cur:
                sp_cur.execute(f"SAVEPOINT {sp_name}")
            inserted = _run_body()
            with suppress(Exception), _open_cur() as sp_cur:
                sp_cur.execute(f"RELEASE SAVEPOINT {sp_name}")
            return inserted
        if use_tx and callable(getattr(conn, "transaction", None)):
            with conn.transaction():
                return _run_body()
        return _run_body()
    except Exception as exc:  # noqa: BLE001 - best-effort review reminder
        if use_sp:
            with suppress(Exception), _open_cur() as sp_cur:
                sp_cur.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                sp_cur.execute(f"RELEASE SAVEPOINT {sp_name}")
        _logger.warning(
            "Failed to enqueue pypdf_fallback review reminder for %s (%s).",
            doc_id,
            _safe_redact(type(exc).__name__),
        )
        return False


def _assert_no_cross_tenant_conflict(
    conn: Any,
    *,
    sha256: str,
    doc_id: str,
    scope_tag: str,
    for_update: bool = True,
) -> None:
    """Reject uploads colliding with an existing document in another scope.

    With ``for_update=True``, must run inside the same transaction as
    ``ingest_mineru_payload``. With ``for_update=False``, performs a fast
    read-only precheck before invoking external MinerU cloud parsing.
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
        if for_update and is_real_pg:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%(lock_key)s, 0))",
                {"lock_key": f"doc_upload:{sha256}"},
            )
        lock_clause = " FOR UPDATE" if for_update else ""
        cursor.execute(
            f"""
            SELECT doc_id, scope_tag
            FROM raw_documents
            WHERE sha256 = %(sha256)s OR doc_id = %(doc_id)s{lock_clause}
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


def _precheck_cross_tenant_conflict(
    service: Any,
    *,
    sha256: str,
    doc_id: str,
    scope_tag: str,
) -> None:
    """Fast read-only conflict check BEFORE MinerU cloud parsing to avoid quota waste.

    Preserves caller-owned outer transactions: rolls back only when the
    connection entered in ``IDLE`` (or unknown) non-autocommit state, and uses
    a ``SAVEPOINT`` when already ``INTRANS``.
    """

    from psycopg.pq import TransactionStatus

    with _service_connection(service) as conn:
        autocommit = bool(getattr(conn, "autocommit", False))
        info = getattr(conn, "info", None)
        tx_status = getattr(info, "transaction_status", None) if info is not None else None
        is_intrans = tx_status == TransactionStatus.INTRANS
        is_idle = tx_status == TransactionStatus.IDLE or tx_status is None
        if autocommit:
            _assert_no_cross_tenant_conflict(
                conn,
                sha256=sha256,
                doc_id=doc_id,
                scope_tag=scope_tag,
                for_update=False,
            )
            return
        if is_intrans:
            sp_name = "sp_upload_precheck"
            sp_created = False
            with _open_cursor(conn) as sp_cur:
                try:
                    sp_cur.execute(f"SAVEPOINT {sp_name}")
                    sp_created = True
                except Exception:  # noqa: BLE001 - mock/restricted cursor fallback
                    sp_created = False
            try:
                _assert_no_cross_tenant_conflict(
                    conn,
                    sha256=sha256,
                    doc_id=doc_id,
                    scope_tag=scope_tag,
                    for_update=False,
                )
            except BaseException:
                if sp_created:
                    with suppress(Exception), _open_cursor(conn) as sp_cur:
                        sp_cur.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        sp_cur.execute(f"RELEASE SAVEPOINT {sp_name}")
                raise
            if sp_created:
                with suppress(Exception), _open_cursor(conn) as sp_cur:
                    sp_cur.execute(f"RELEASE SAVEPOINT {sp_name}")
            return
        try:
            _assert_no_cross_tenant_conflict(
                conn,
                sha256=sha256,
                doc_id=doc_id,
                scope_tag=scope_tag,
                for_update=False,
            )
        finally:
            if is_idle:
                _safe_rollback(conn)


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

        # Stage 0: Fast read-only cross-tenant conflict precheck BEFORE calling MinerU
        _precheck_cross_tenant_conflict(
            service,
            sha256=sha256,
            doc_id=candidate_doc_id,
            scope_tag=scope_tag,
        )

        # Stage 1: Parse (MinerU if configured/injected, otherwise transparent pypdf fallback)
        manager.update_job(job_id, status="parsing")

        mineru_token = (
            getattr(settings, "mineru_api_key", "")
            or getattr(settings, "mineru_api_token", "")
            or ""
        ).strip()
        mineru_fn = manager._mineru_parse_fn

        mineru_failure_note: str | None = None
        if mineru_fn is not None:
            try:
                with egress_scope_context(scope_tag):
                    raw_mineru = mineru_fn(raw_bytes, file_name)
                payload, parser_fingerprint = _coerce_mineru_result(raw_mineru)
                parser_backend = "mineru"
            except PrivateEgressBlockedError:
                raise
            except Exception as exc:  # noqa: BLE001 - approved D4 degradation
                mineru_failure_note = f"MinerU 解析失败回退原因: {_safe_redact(type(exc).__name__)}"
                payload = None
        elif mineru_token:
            try:
                with egress_scope_context(scope_tag), MinerUClient(
                    resolved_cache_root,
                    api_key=mineru_token,
                    base_url=settings.mineru_api_base_url,
                    allow_fake_ip_proxy=(
                        getattr(settings, "mineru_allow_fake_ip_proxy", False) is True
                    ),
                    scope_tag=scope_tag,
                    private_egress_policy=getattr(
                        settings, "gateway_private_egress_policy", None
                    ),
                    private_egress_allowlist_hosts=getattr(
                        settings, "private_egress_allowlist_hosts_tuple", ()
                    ),
                    deployment_profile=getattr(
                        settings, "gateway_deployment_profile", "local_dev"
                    ),
                ) as mineru_client:
                    parsed = mineru_client.parse_pdf(
                        raw_bytes,
                        file_name=file_name,
                        scope_tag=scope_tag,
                    )
                payload = parsed.payload
                parser_fingerprint = parsed.parser_fingerprint
                parser_backend = "mineru"
            except PrivateEgressBlockedError:
                raise
            except Exception as exc:  # noqa: BLE001 - approved D4 degradation
                mineru_failure_note = f"MinerU 解析失败回退原因: {_safe_redact(type(exc).__name__)}"
                payload = None

        if payload is None:
            parser_backend = "pypdf_fallback"
            parser_fingerprint = _PYPDF_FALLBACK_FINGERPRINT
            if _should_reject_pypdf_fallback(settings):
                if mineru_failure_note is not None:
                    warnings.append(mineru_failure_note)
                warnings.append(_PYPDF_FALLBACK_REJECTED_ERROR)
                raise _PypdfFallbackRejectedError(_PYPDF_FALLBACK_REJECTED_ERROR)
            warnings.append(_PYPDF_FALLBACK_WARNING)
            if mineru_failure_note is not None:
                warnings.append(mineru_failure_note)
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
                scope_tag=scope_tag,
                private_egress_policy=getattr(
                    settings, "gateway_private_egress_policy", None
                ),
                private_egress_allowlist_hosts=getattr(
                    settings, "private_egress_allowlist_hosts_tuple", ()
                ),
                deployment_profile=getattr(
                    settings, "gateway_deployment_profile", "local_dev"
                ),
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
                        for_update=True,
                    )
                    cache_ctx: Any = nullcontext()
                    dashscope_mod = sys.modules.get("polymer_kb.clients.dashscope")
                    if dashscope_mod is None and owned_client is not None:
                        with suppress(Exception):
                            from polymer_kb.clients import dashscope as dashscope_mod
                    scoped_cache_fn = (
                        getattr(dashscope_mod, "scoped_llm_cache", None)
                        if dashscope_mod is not None
                        else None
                    )
                    if callable(scoped_cache_fn):
                        cache_ctx = scoped_cache_fn(scope_tag)
                    with cache_ctx, egress_scope_context(scope_tag):
                        result = ingest_mineru_payload(
                            conn,
                            payload,
                            metadata,
                            dashscope_client=dashscope_client,
                            extract_text_blocks=extract_mode,
                        )
                    if parser_backend == "pypdf_fallback" and result.doc_id:
                        _record_pypdf_fallback_review(
                            conn,
                            doc_id=result.doc_id,
                            sha256=sha256,
                            scope_tag=scope_tag,
                            file_name=file_name,
                            blocks_count=int(result.blocks_total),
                            warnings=warnings,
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
                db_url = getattr(service, "_database_url", None) or getattr(
                    retriever, "database_url", None
                )
                if (
                    retriever is None
                    and getattr(service, "_conn", None) is None
                    and isinstance(db_url, str)
                    and db_url
                ):
                    ensure_fn = (
                        getattr(service, "_ensure_retriever", None)
                        or getattr(service, "_get_retriever", None)
                        or getattr(service, "_require_retriever", None)
                    )
                    if callable(ensure_fn):
                        try:
                            retriever = ensure_fn()
                        except Exception as exc:  # noqa: BLE001 - defer to background outbox worker
                            _logger.warning(
                                "Deferred retriever initialization failed during upload sync (%s); "
                                "background outbox worker will retry.",
                                _safe_redact(f"{type(exc).__name__}: {exc}"),
                            )
                            retriever = None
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
                    warnings.append(
                        "sync_skipped: 向量库或 Embedding 未初始化（PG 入库已提交，将由后台 Outbox Worker 接管）"
                    )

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
    except PrivateEgressBlockedError as exc:
        shutil.rmtree(resolved_upload_dir, ignore_errors=True)
        safe_error = _safe_redact(f"{type(exc).__name__}: {exc}")
        manager.update_job(
            job_id,
            status="failed",
            parser_backend=None,
            warnings=warnings,
            error=safe_error,
        )
    except _PypdfFallbackRejectedError:
        shutil.rmtree(resolved_upload_dir, ignore_errors=True)
        manager.update_job(
            job_id,
            status="failed",
            parser_backend=parser_backend,
            warnings=warnings,
            error=_PYPDF_FALLBACK_REJECTED_ERROR,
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


def _build_service_conn_provider(
    service: Any,
) -> tuple[str | None, Callable[[], Any] | None]:
    """Derive optional isolated PG persistence bindings without borrowing ``service._conn``.

    Performs no database or network IO. Returns ``(None, None)`` when ``service``
    has no explicit ``_database_url``, holds a shared ``_conn``, targets a frozen
    v1 baseline database, or when settings cannot be loaded (fail-closed).
    """

    raw_db_url = getattr(service, "_database_url", None)
    db_url = raw_db_url.strip() if isinstance(raw_db_url, str) and raw_db_url.strip() else None
    if not db_url:
        return None, None
    if _is_frozen_v1_target_db(_extract_dbname_from_dsn(db_url)):
        return None, None
    # Never share or borrow service._conn across HTTP and background worker threads.
    if getattr(service, "_conn", None) is not None:
        return None, None

    conn_factory = getattr(service, "_connection", None)
    if callable(conn_factory):
        def _provider() -> Any:
            return conn_factory()

        return db_url, _provider

    return db_url, None


def create_upload_job_manager_for_service(
    service: Any,
    **kwargs: Any,
) -> DocumentUploadJobManager:
    """Create a ``DocumentUploadJobManager`` bound to ``service`` when non-frozen PG is present.

    Performs no database or network IO. If ``service`` targets a frozen v1 database
    or has no real PostgreSQL binding, returns an in-memory manager.
    """

    db_url, conn_provider = _build_service_conn_provider(service)
    if db_url is not None or conn_provider is not None:
        kwargs.setdefault("database_url", db_url)
        kwargs.setdefault("conn_provider", conn_provider)
    return DocumentUploadJobManager(**kwargs)


def create_document_upload_router(
    service: Any,
    *,
    policy_provider: LazyAuthPolicy | Callable[[], AuthPolicy],
    require_authenticated: Callable[[], None],
    enforce_scope: Callable[[str], str],
    job_manager: DocumentUploadJobManager | None = None,
) -> APIRouter:
    """Build an APIRouter exposing async PDF upload and scoped job status routes."""

    manager = (
        job_manager
        if job_manager is not None
        else create_upload_job_manager_for_service(service)
    )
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
                job_id = await run_in_threadpool(manager.reserve_slot)
            except UploadManagerClosedError:
                return error_envelope(
                    status_code=503,
                    code="SERVICE_UNAVAILABLE",
                    message="Document upload service is shutting down.",
                    request_id=get_current_request_id(),
                )
            except UploadJobStoreUnavailableError:
                return error_envelope(
                    status_code=503,
                    code="SERVICE_UNAVAILABLE",
                    message="Document upload job store is temporarily unavailable.",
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
                    await run_in_threadpool(manager.discard_job, job_id)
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
                job = await run_in_threadpool(
                    manager.commit_reserved_job,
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
            except UploadQueueFullError:
                await _abort_upload()
                resp = error_envelope(
                    status_code=429,
                    code="TOO_MANY_REQUESTS",
                    message="Document upload queue is full. Please retry shortly.",
                    request_id=get_current_request_id(),
                )
                resp.headers["Retry-After"] = "1"
                return resp
            except UploadManagerClosedError:
                await _abort_upload()
                return error_envelope(
                    status_code=503,
                    code="SERVICE_UNAVAILABLE",
                    message="Document upload service is shutting down.",
                    request_id=get_current_request_id(),
                )
            except UploadJobStoreUnavailableError:
                await _abort_upload()
                return error_envelope(
                    status_code=503,
                    code="SERVICE_UNAVAILABLE",
                    message="Document upload job store is temporarily unavailable.",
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
                        try:
                            await run_in_threadpool(manager.discard_job, job_id)
                        except BaseException:  # noqa: BLE001 - ensure local cleanup on cancel
                            manager._discard_job_local_only(job_id)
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
        try:
            job = manager.peek_job(job_id)
        except UploadJobStoreUnavailableError:
            return error_envelope(
                status_code=503,
                code="SERVICE_UNAVAILABLE",
                message="Document upload job store is temporarily unavailable.",
                request_id=get_current_request_id(),
            )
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
    ) -> DocumentUploadJobListResponse | JSONResponse:
        require_authenticated()
        if "\x00" in caller_scope_filter:
            raise HTTPException(
                status_code=422,
                detail="caller_scope_filter must not contain NUL bytes",
            )
        effective_scope = enforce_scope(caller_scope_filter)
        try:
            jobs = manager.list_jobs(effective_scope, limit=limit)
        except UploadJobStoreUnavailableError:
            return error_envelope(
                status_code=503,
                code="SERVICE_UNAVAILABLE",
                message="Document upload job store is temporarily unavailable.",
                request_id=get_current_request_id(),
            )
        return DocumentUploadJobListResponse(
            scope_tag=effective_scope,
            jobs=jobs,
        )

    return router


__all__ = [
    "MAX_PDF_UPLOAD_BYTES",
    "DocumentUploadJobListResponse",
    "DocumentUploadJobManager",
    "DocumentUploadJobStatus",
    "UploadJobStoreUnavailableError",
    "UploadManagerClosedError",
    "UploadQueueFullError",
    "cleanup_orphan_upload_dirs",
    "create_document_upload_router",
    "create_upload_job_manager_for_service",
]
