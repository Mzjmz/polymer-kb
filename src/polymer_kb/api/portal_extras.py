"""Unified React V3 portal backend extras: PDF page rendering & answer feedback.

All routes are registered with ``include_in_schema=False`` so the locked
15-path public OpenAPI contract remains unchanged. Importing this module
performs no disk, database, or network IO.
"""

from __future__ import annotations

import io
import json
import logging
import math
import re
import threading
import uuid
from collections.abc import Callable
from contextlib import nullcontext, suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from psycopg import ProgrammingError
from psycopg.errors import UndefinedTable, UniqueViolation
from psycopg.rows import dict_row
from pydantic import BaseModel, Field, field_validator
from starlette.concurrency import run_in_threadpool

from polymer_kb.api.auth import (
    AuthPolicy,
    GatewayAuthError,
    LazyAuthPolicy,
    get_current_principal,
    get_current_request_id,
)
from polymer_kb.api.middleware import error_envelope
from polymer_kb.api.workflows import (
    _check_conn_frozen_v1_write,
    _contains_nul,
    _frozen_db_names,
    _frozen_v1_blocked_response,
    _reject_nul_fields,
    _require_admin_role,
    _resolve_policy,
    _resolve_target_db_name,
    _service_connection,
)
from polymer_kb.config import get_settings

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SAFE_CLIENT_CORRELATION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_ROLE_RANK: dict[str, int] = {"reader": 1, "reviewer": 2, "admin": 3}
_MAX_RENDER_WIDTH = 2400
_MAX_RENDER_HEIGHT = 3200
_MAX_CITATIONS_JSON_BYTES = 32 * 1024
_MAX_CITATION_KEYS = 20
_MAX_CITATION_KEY_LEN = 64
_MAX_CITATION_STR_LEN = 1024
_PDFIUM_LOCK = threading.Lock()
_FEEDBACK_DDL_LOCK = threading.Lock()
_FEEDBACK_AUDIT_LOGGER = logging.getLogger("polymer_kb.gateway.audit")

_CREATE_ANSWER_FEEDBACK_DDL = """
CREATE TABLE IF NOT EXISTS answer_feedback (
    feedback_id BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    scope_tag TEXT NOT NULL,
    request_id TEXT,
    query TEXT NOT NULL,
    resolved_query TEXT,
    route_mode TEXT,
    rating TEXT NOT NULL CHECK (rating IN ('up', 'down', 'flag')),
    category TEXT,
    note TEXT,
    answer_excerpt TEXT,
    citations_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    client_role TEXT
)
"""

_CREATE_ANSWER_FEEDBACK_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_answer_feedback_scope_created
    ON answer_feedback (scope_tag, created_at DESC)
"""


class _PdfRendererUnavailableError(RuntimeError):
    """Raised when pypdfium2 or Pillow is not installed."""


class _PdfPageOutOfRangeError(ValueError):
    """Raised when requested 1-indexed PDF page exceeds document bounds."""

    def __init__(self, message: str, *, page_count: int | None = None) -> None:
        super().__init__(message)
        self.page_count = page_count


class AnswerFeedbackRequest(BaseModel):
    """Payload for submitting scoped answer feedback."""

    query: str = Field(min_length=1, max_length=4000)
    rating: Literal["up", "down", "flag"]
    caller_scope_filter: str = Field(default="public", max_length=100)
    request_id: str | None = Field(default=None, max_length=128)
    resolved_query: str | None = Field(default=None, max_length=4000)
    route_mode: str | None = Field(default=None, max_length=32)
    category: str | None = Field(default=None, max_length=64)
    note: str | None = Field(default=None, max_length=2000)
    answer_excerpt: str | None = Field(default=None, max_length=1500)
    citations: list[dict[str, Any]] = Field(default_factory=list, max_length=30)
    allow_v1_write: bool = False

    @field_validator("query")
    @classmethod
    def _strip_query(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("query must not contain NUL bytes")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("query must not be blank")
        return cleaned

    @field_validator("caller_scope_filter")
    @classmethod
    def _validate_scope(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("caller_scope_filter must not contain NUL bytes")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("caller_scope_filter must not be blank")
        return cleaned

    @field_validator("citations")
    @classmethod
    def _validate_citations(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for idx, item in enumerate(value):
            if not isinstance(item, dict):
                raise ValueError(f"citations[{idx}] must be an object")  # noqa: TRY004
            if len(item) > _MAX_CITATION_KEYS:
                raise ValueError(
                    f"citations[{idx}] exceeds maximum key count ({_MAX_CITATION_KEYS})"
                )
            for key, val in item.items():
                if not isinstance(key, str) or len(key) > _MAX_CITATION_KEY_LEN:
                    raise ValueError(f"citations[{idx}] contains invalid key")
                if isinstance(val, (dict, list)):
                    raise ValueError(  # noqa: TRY004
                        f"citations[{idx}].{key} must be a scalar value (nested structures rejected)"
                    )
                if val is not None and not isinstance(val, (str, int, float, bool)):
                    raise ValueError(f"citations[{idx}].{key} must be a JSON scalar")
                if isinstance(val, float) and not math.isfinite(val):
                    raise ValueError(
                        f"citations[{idx}].{key} must be a finite number (NaN/Infinity rejected)"
                    )
                if isinstance(val, str) and len(val) > _MAX_CITATION_STR_LEN:
                    raise ValueError(
                        f"citations[{idx}].{key} exceeds maximum string length ({_MAX_CITATION_STR_LEN})"
                    )
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(encoded) > _MAX_CITATIONS_JSON_BYTES:
            raise ValueError(
                f"citations payload exceeds maximum size ({_MAX_CITATIONS_JSON_BYTES} bytes)"
            )
        return value


class AnswerFeedbackCreateResponse(BaseModel):
    """Response returned upon persisting an answer feedback record."""

    feedback_id: int
    created_at: datetime | str
    scope_tag: str
    rating: Literal["up", "down", "flag"]
    category: str | None = None
    request_id: str | None = None


class AnswerFeedbackItem(BaseModel):
    """Single scoped answer feedback record."""

    feedback_id: int
    created_at: datetime | str
    scope_tag: str
    request_id: str | None = None
    query: str
    resolved_query: str | None = None
    route_mode: str | None = None
    rating: Literal["up", "down", "flag"]
    category: str | None = None
    note: str | None = None
    answer_excerpt: str | None = None
    citations: list[dict[str, Any]] = Field(default_factory=list)
    client_role: str | None = None


class AnswerFeedbackListResponse(BaseModel):
    """Paginated scoped answer feedback list."""

    scope_tag: str
    total: int
    limit: int
    offset: int
    items: list[AnswerFeedbackItem] = Field(default_factory=list)


def _text_or_none(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _normalize_citations(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        raw = parsed
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def _is_missing_feedback_table_error(exc: BaseException) -> bool:
    if isinstance(exc, UndefinedTable):
        return True
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate == "42P01":
        return True
    msg = str(exc).lower()
    return "answer_feedback" in msg and ("does not exist" in msg or "undefined" in msg)


def _conn_tx_state(conn: Any) -> tuple[bool, bool]:
    """Return ``(was_idle, was_intrans)`` for a non-autocommit DB connection."""

    if bool(getattr(conn, "autocommit", False)):
        return False, False
    info = getattr(conn, "info", None)
    tx_status = getattr(info, "transaction_status", None)
    tx_name = getattr(tx_status, "name", "")
    was_idle = (not isinstance(tx_status, bool) and tx_status == 0) or tx_name == "IDLE"
    was_intrans = (not isinstance(tx_status, bool) and tx_status == 2) or tx_name == "INTRANS"
    return was_idle, was_intrans


def _locate_cached_pdf(
    cache_dir: Path,
    *,
    sha256: str | None,
    parser_fingerprint: str | None,
) -> Path | None:
    """Locate original PDF strictly inside ``cache_dir`` without symlink escapes."""

    raw_sha = (sha256 or "").strip()
    if not _SHA256_RE.fullmatch(raw_sha):
        return None

    cache_root = cache_dir.resolve()
    if not cache_root.is_dir():
        return None

    doc_dir = cache_root / raw_sha
    if not doc_dir.exists():
        return None
    try:
        resolved_doc_dir = doc_dir.resolve()
    except OSError:
        return None
    if not resolved_doc_dir.is_relative_to(cache_root) or not resolved_doc_dir.is_dir():
        return None

    candidate_dirs: list[Path] = []
    seen_dirs: set[Path] = set()

    def _add_candidate_dir(cand: Path) -> None:
        if not cand.exists():
            return
        try:
            resolved = cand.resolve()
        except OSError:
            return
        if not resolved.is_relative_to(cache_root) or not resolved.is_dir():
            return
        if resolved not in seen_dirs:
            seen_dirs.add(resolved)
            candidate_dirs.append(resolved)

    fp = (parser_fingerprint or "").strip()
    if fp and "/" not in fp and "\\" not in fp and ".." not in fp and "\x00" not in fp:
        safe_fp = fp.replace(":", "__")
        _add_candidate_dir(resolved_doc_dir / safe_fp)

    try:
        children = sorted(resolved_doc_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        children = []
    for child in children:
        if child.is_dir():
            _add_candidate_dir(child)
    _add_candidate_dir(resolved_doc_dir)

    for cand_dir in candidate_dirs:
        try:
            entries = sorted(cand_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        origin_pdfs: list[Path] = []
        other_pdfs: list[Path] = []
        for entry in entries:
            lower_name = entry.name.lower()
            if not lower_name.endswith(".pdf"):
                continue
            try:
                resolved_file = entry.resolve()
            except OSError:
                continue
            if not resolved_file.is_relative_to(cache_root) or not resolved_file.is_file():
                continue
            if lower_name.endswith("_origin.pdf"):
                origin_pdfs.append(resolved_file)
            else:
                other_pdfs.append(resolved_file)
        if origin_pdfs:
            return origin_pdfs[0]
        if other_pdfs:
            return other_pdfs[0]

    return None


def _render_pdf_page_png(
    pdf_path: Path,
    *,
    target_page: int,
    scale: float,
) -> tuple[bytes, int, int, int]:
    """Render one 1-indexed PDF page to PNG bytes, capping output dimensions safely."""

    try:
        import pypdfium2
        from PIL import Image  # noqa: F401 - required by bitmap.to_pil()
    except ImportError as exc:
        raise _PdfRendererUnavailableError("pypdfium2 or Pillow is unavailable") from exc

    detached_img: Any = None
    with _PDFIUM_LOCK:
        pdf = pypdfium2.PdfDocument(str(pdf_path))
        page = None
        bitmap = None
        pil_img = None
        try:
            n_pages = len(pdf)
            if target_page < 1 or target_page > n_pages:
                raise _PdfPageOutOfRangeError(
                    f"Page {target_page} out of range 1..{n_pages}",
                    page_count=n_pages,
                )
            page = pdf[target_page - 1]
            page_width, page_height = page.get_size()
            effective_scale = float(scale)
            if page_width > 0 and page_width * effective_scale > _MAX_RENDER_WIDTH:
                effective_scale = min(effective_scale, _MAX_RENDER_WIDTH / float(page_width))
            if page_height > 0 and page_height * effective_scale > _MAX_RENDER_HEIGHT:
                effective_scale = min(effective_scale, _MAX_RENDER_HEIGHT / float(page_height))
            effective_scale = max(0.01, effective_scale)

            bitmap = page.render(scale=effective_scale)
            pil_img = bitmap.to_pil()
            detached_img = pil_img.copy()
        finally:
            if pil_img is not None:
                with suppress(Exception):
                    pil_img.close()
            if bitmap is not None:
                with suppress(Exception):
                    bitmap.close()
            if page is not None:
                with suppress(Exception):
                    page.close()
            with suppress(Exception):
                pdf.close()

    try:
        if (
            detached_img.width > _MAX_RENDER_WIDTH
            or detached_img.height > _MAX_RENDER_HEIGHT
        ):
            detached_img.thumbnail((_MAX_RENDER_WIDTH, _MAX_RENDER_HEIGHT))
        img_w, img_h = detached_img.size
        buf = io.BytesIO()
        detached_img.save(buf, format="PNG")
        return buf.getvalue(), n_pages, int(img_w), int(img_h)
    finally:
        with suppress(Exception):
            detached_img.close()


def _lookup_evidence_pdf_row(
    service: Any,
    *,
    block_id: str,
    effective_scope: str,
) -> dict[str, Any] | None:
    sql = """
        SELECT b.block_id, b.doc_id, b.page_no, b.page_span, b.bbox,
               d.sha256, d.parser_fingerprint, d.file_name, d.scope_tag
        FROM parsed_blocks b
        JOIN raw_documents d ON d.doc_id = b.doc_id
        WHERE b.block_id = %s AND d.scope_tag = %s
        LIMIT 1
    """
    with _service_connection(service) as conn, conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(sql, (block_id, effective_scope))
        row = cursor.fetchone()
        if row is None and block_id.startswith("card_"):
            cursor.execute(
                """
                SELECT pb.block_id
                FROM material_properties mp
                JOIN raw_documents rd ON mp.doc_id = rd.doc_id
                JOIN parsed_blocks pb ON mp.block_id = pb.block_id
                WHERE rd.scope_tag = %s
                  AND mp.review_status IN ('auto_approved', 'approved')
                  AND mp.is_latest_revision = TRUE
                  AND mp.conflict_group_id IS NULL
                  AND mp.value_role IN ('typical', 'nominal')
                  AND pb.is_active_parse = TRUE
                  AND (
                    ('card_' || mp.grade_id || '_' || mp.doc_id) = %s
                    OR (
                      LENGTH('card_' || mp.grade_id || '_' || mp.doc_id) > 110
                      AND (
                        'card_'
                        || encode(sha256(('card_' || mp.grade_id || '_' || mp.doc_id)::bytea), 'hex')
                      ) = %s
                    )
                  )
                ORDER BY mp.prop_id ASC
                LIMIT 1
                """,
                (effective_scope, block_id, block_id),
            )
            backing = cursor.fetchone()
            if backing is not None and backing.get("block_id"):
                cursor.execute(sql, (str(backing["block_id"]), effective_scope))
                row = cursor.fetchone()
        return dict(row) if row is not None else None


def create_portal_extras_router(
    service: Any,
    *,
    policy_provider: LazyAuthPolicy | AuthPolicy | Callable[[], AuthPolicy],
    require_authenticated: Callable[[], None],
    enforce_scope: Callable[[str], str],
    ui_db_name: str | None = None,
) -> APIRouter:
    """Build an APIRouter exposing PDF page rendering and scoped answer feedback."""

    _ = ui_db_name  # display-only label must never govern frozen-v1 write checks
    router = APIRouter()

    @router.get(
        "/api/v1/evidence/{block_id}/page-image",
        include_in_schema=False,
    )
    async def evidence_page_image(
        block_id: str,
        page_no: int | None = Query(default=None, ge=1, le=5000),
        caller_scope_filter: str = Query(default="public", max_length=100),
        scale: float = Query(default=1.5, ge=0.75, le=2.5),
    ) -> Response:
        _reject_nul_fields(
            {
                "block_id": block_id,
                "caller_scope_filter": caller_scope_filter,
            }
        )
        require_authenticated()
        effective_scope = enforce_scope(caller_scope_filter)

        row = await run_in_threadpool(
            _lookup_evidence_pdf_row,
            service,
            block_id=block_id,
            effective_scope=effective_scope,
        )
        if row is None:
            return JSONResponse(
                status_code=404,
                content={"detail": "not_found_or_out_of_scope"},
            )

        block_page = max(1, int(row.get("page_no") or 1))
        target_page = page_no if page_no is not None else block_page
        # Authorized callers within effective_scope may page across the full document [1, page_count].

        settings = get_settings()
        pdf_path = await run_in_threadpool(
            _locate_cached_pdf,
            Path(settings.parsed_cache_dir),
            sha256=_text_or_none(row.get("sha256")),
            parser_fingerprint=_text_or_none(row.get("parser_fingerprint")),
        )
        if pdf_path is None:
            return JSONResponse(
                status_code=404,
                content={"detail": "pdf_source_unavailable"},
            )

        try:
            png_bytes, n_pages, img_w, img_h = await run_in_threadpool(
                _render_pdf_page_png,
                pdf_path,
                target_page=target_page,
                scale=scale,
            )
        except _PdfRendererUnavailableError:
            return JSONResponse(
                status_code=503,
                content={"detail": "pdf_renderer_unavailable"},
            )
        except _PdfPageOutOfRangeError as exc:
            content: dict[str, Any] = {"detail": "page_out_of_range"}
            if exc.page_count is not None:
                content["page_count"] = exc.page_count
            return JSONResponse(
                status_code=400,
                content=content,
            )
        except Exception:  # noqa: BLE001 - never leak internal pdfium paths or tracebacks
            return error_envelope(
                status_code=500,
                code="PDF_RENDER_FAILED",
                message="Failed to render PDF page.",
                request_id=get_current_request_id(),
            )

        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={
                "Cache-Control": "private, no-store",
                "Vary": "Authorization, X-API-Key",
                "X-PDF-Page-No": str(target_page),
                "X-PDF-Page-Count": str(n_pages),
                "X-PDF-Block-Page": str(block_page),
                "X-PDF-Page-Width": str(img_w),
                "X-PDF-Page-Height": str(img_h),
                "X-PDF-BBox-Space": "normalized_1000",
            },
        )

    @router.post(
        "/api/v1/feedback",
        status_code=201,
        response_model=AnswerFeedbackCreateResponse,
        include_in_schema=False,
    )
    def submit_answer_feedback(
        body: AnswerFeedbackRequest,
    ) -> AnswerFeedbackCreateResponse | JSONResponse:
        require_authenticated()
        if _contains_nul(body.model_dump()):
            raise HTTPException(
                status_code=422,
                detail="Feedback payload must not contain NUL bytes",
            )
        effective_scope = enforce_scope(body.caller_scope_filter)
        policy = _resolve_policy(policy_provider)
        active_settings = get_settings()
        principal = get_current_principal()
        if policy.mode == "api_key":
            configured_min_role = (
                str(getattr(active_settings, "gateway_feedback_min_role", "") or "")
                .strip()
                .lower()
            )
            if configured_min_role in _ROLE_RANK:
                min_role = configured_min_role
            elif (
                str(
                    getattr(active_settings, "gateway_deployment_profile", "local_dev")
                    or "local_dev"
                )
                .strip()
                .lower()
                == "production"
            ):
                min_role = "reviewer"
            else:
                min_role = "reader"
            if principal is None or not principal.authenticated:
                raise GatewayAuthError(401, "UNAUTHORIZED", "Missing authentication context.")
            if _ROLE_RANK.get(principal.role, 0) < _ROLE_RANK[min_role]:
                raise GatewayAuthError(
                    403,
                    "FORBIDDEN_ROLE",
                    f"Role {min_role!r} or higher is required to submit feedback.",
                )
            if body.allow_v1_write:
                _require_admin_role(policy)

        client_role = principal.role if principal is not None else "anonymous"
        caller_id = principal.caller_id if principal is not None else "anonymous"
        http_request_id = get_current_request_id()
        server_request_id = f"fb_{uuid.uuid4().hex[:16]}"
        client_correlation_id: str | None = None
        if isinstance(body.request_id, str):
            raw_corr = body.request_id.strip()
            if raw_corr and _SAFE_CLIENT_CORRELATION_ID_RE.fullmatch(raw_corr):
                client_correlation_id = raw_corr

        frozen_dbs = _frozen_db_names(active_settings)
        if not body.allow_v1_write and getattr(service, "_conn", None) is None:
            target_db = _resolve_target_db_name(service, settings=active_settings)
            if target_db and target_db.lower() in frozen_dbs:
                return _frozen_v1_blocked_response()

        insert_sql = """
            INSERT INTO answer_feedback (
                scope_tag, request_id, query, resolved_query, route_mode,
                rating, category, note, answer_excerpt, citations_json, client_role
            )
            VALUES (
                %(scope_tag)s, %(request_id)s, %(query)s, %(resolved_query)s,
                %(route_mode)s, %(rating)s, %(category)s, %(note)s,
                %(answer_excerpt)s, %(citations_json)s::jsonb, %(client_role)s
            )
            RETURNING feedback_id, created_at
        """
        insert_params = {
            "scope_tag": effective_scope,
            "request_id": server_request_id,
            "query": body.query,
            "resolved_query": body.resolved_query,
            "route_mode": body.route_mode,
            "rating": body.rating,
            "category": body.category,
            "note": body.note,
            "answer_excerpt": body.answer_excerpt,
            "citations_json": json.dumps(body.citations, ensure_ascii=False, allow_nan=False),
            "client_role": client_role,
        }

        with _service_connection(service) as conn:
            blocked = _check_conn_frozen_v1_write(
                conn,
                allow_v1_write=body.allow_v1_write,
                settings=active_settings,
            )
            if blocked is not None:
                return blocked

            inserted: dict[str, Any] | None = None
            tx_fn = getattr(conn, "transaction", None)
            try:
                tx_ctx = tx_fn() if callable(tx_fn) else nullcontext()
                with tx_ctx, conn.cursor(row_factory=dict_row) as cursor:
                    cursor.execute(insert_sql, insert_params)
                    inserted = cursor.fetchone()
            except ProgrammingError as exc:
                if not _is_missing_feedback_table_error(exc):
                    raise
                info = getattr(conn, "info", None)
                tx_status = getattr(info, "transaction_status", None)
                tx_name = getattr(tx_status, "name", "")
                is_inerror = (not isinstance(tx_status, bool) and tx_status == 3) or tx_name == "INERROR"
                if is_inerror and not bool(getattr(conn, "autocommit", False)):
                    rollback_fn = getattr(conn, "rollback", None)
                    if callable(rollback_fn):
                        with suppress(Exception):
                            rollback_fn()
                with _FEEDBACK_DDL_LOCK:
                    try:
                        ddl_tx_ctx = tx_fn() if callable(tx_fn) else nullcontext()
                        with ddl_tx_ctx, conn.cursor(row_factory=dict_row) as cursor:
                            cursor.execute(_CREATE_ANSWER_FEEDBACK_DDL)
                            cursor.execute(_CREATE_ANSWER_FEEDBACK_INDEX_DDL)
                    except Exception as ddl_exc:
                        sqlstate = getattr(ddl_exc, "sqlstate", None)
                        is_concurrent_ddl_race = (
                            isinstance(ddl_exc, UniqueViolation)
                            or sqlstate == "23505"
                            or "pg_type_typname_nsp_index" in str(ddl_exc).lower()
                        )
                        if not is_concurrent_ddl_race:
                            raise
                        ddl_info = getattr(conn, "info", None)
                        ddl_tx_status = getattr(ddl_info, "transaction_status", None)
                        ddl_tx_name = getattr(ddl_tx_status, "name", "")
                        ddl_inerror = (
                            (not isinstance(ddl_tx_status, bool) and ddl_tx_status == 3)
                            or ddl_tx_name == "INERROR"
                        )
                        if ddl_inerror and not bool(getattr(conn, "autocommit", False)):
                            rollback_fn = getattr(conn, "rollback", None)
                            if callable(rollback_fn):
                                with suppress(Exception):
                                    rollback_fn()
                retry_tx_ctx = tx_fn() if callable(tx_fn) else nullcontext()
                with retry_tx_ctx, conn.cursor(row_factory=dict_row) as cursor:
                    cursor.execute(insert_sql, insert_params)
                    inserted = cursor.fetchone()

        if inserted is None:
            return error_envelope(
                status_code=500,
                code="FEEDBACK_PERSIST_FAILED",
                message="Failed to persist answer feedback.",
                request_id=get_current_request_id(),
            )

        audit_payload: dict[str, Any] = {
            "event": "answer_feedback_submitted",
            "feedback_id": int(inserted["feedback_id"]),
            "request_id": server_request_id,
            "caller_id": caller_id,
            "role": client_role,
            "scope_tag": effective_scope,
            "rating": body.rating,
            "category": body.category,
        }
        if client_correlation_id is not None:
            audit_payload["client_correlation_id"] = client_correlation_id
        if http_request_id is not None:
            audit_payload["http_request_id"] = http_request_id
        _FEEDBACK_AUDIT_LOGGER.info(json.dumps(audit_payload, ensure_ascii=False))

        return AnswerFeedbackCreateResponse(
            feedback_id=int(inserted["feedback_id"]),
            created_at=inserted["created_at"],
            scope_tag=effective_scope,
            rating=body.rating,
            category=body.category,
            request_id=server_request_id,
        )

    @router.get(
        "/api/v1/feedback",
        response_model=AnswerFeedbackListResponse,
        include_in_schema=False,
    )
    def list_answer_feedback(
        caller_scope_filter: str = Query(default="public", max_length=100),
        rating: Literal["up", "down", "flag"] | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        offset: int = Query(default=0, ge=0, le=10000),
    ) -> AnswerFeedbackListResponse:
        _reject_nul_fields({"caller_scope_filter": caller_scope_filter})
        require_authenticated()
        effective_scope = enforce_scope(caller_scope_filter)

        clauses = ["scope_tag = %(scope)s"]
        params: dict[str, Any] = {
            "scope": effective_scope,
            "limit": limit,
            "offset": offset,
        }
        if rating is not None:
            clauses.append("rating = %(rating)s")
            params["rating"] = rating
        where_sql = " AND ".join(clauses)

        with _service_connection(service) as conn:
            was_idle, was_intrans = _conn_tx_state(conn)
            tx_fn = getattr(conn, "transaction", None)
            savepoint_ctx = tx_fn() if (was_intrans and callable(tx_fn)) else nullcontext()
            try:
                with savepoint_ctx, conn.cursor(row_factory=dict_row) as cursor:
                    cursor.execute(
                        f"SELECT COUNT(*)::int AS total FROM answer_feedback WHERE {where_sql}",
                        params,
                    )
                    count_row = cursor.fetchone()
                    total = int(count_row["total"]) if count_row is not None else 0

                    cursor.execute(
                        f"""
                        SELECT
                            feedback_id, created_at, scope_tag, request_id, query,
                            resolved_query, route_mode, rating, category, note,
                            answer_excerpt, citations_json, client_role
                        FROM answer_feedback
                        WHERE {where_sql}
                        ORDER BY created_at DESC, feedback_id DESC
                        LIMIT %(limit)s OFFSET %(offset)s
                        """,
                        params,
                    )
                    rows = [dict(r) for r in cursor.fetchall()]
            except ProgrammingError as exc:
                if _is_missing_feedback_table_error(exc):
                    if was_idle:
                        rollback_fn = getattr(conn, "rollback", None)
                        if callable(rollback_fn):
                            with suppress(Exception):
                                rollback_fn()
                    return AnswerFeedbackListResponse(
                        scope_tag=effective_scope,
                        total=0,
                        limit=limit,
                        offset=offset,
                        items=[],
                    )
                raise

        items = [
            AnswerFeedbackItem(
                feedback_id=int(row["feedback_id"]),
                created_at=row["created_at"],
                scope_tag=str(row["scope_tag"]),
                request_id=_text_or_none(row.get("request_id")),
                query=str(row["query"]),
                resolved_query=_text_or_none(row.get("resolved_query")),
                route_mode=_text_or_none(row.get("route_mode")),
                rating=row["rating"],
                category=_text_or_none(row.get("category")),
                note=_text_or_none(row.get("note")),
                answer_excerpt=_text_or_none(row.get("answer_excerpt")),
                citations=_normalize_citations(row.get("citations_json")),
                client_role=_text_or_none(row.get("client_role")),
            )
            for row in rows
        ]
        return AnswerFeedbackListResponse(
            scope_tag=effective_scope,
            total=total,
            limit=limit,
            offset=offset,
            items=items,
        )

    return router


__all__ = [
    "AnswerFeedbackCreateResponse",
    "AnswerFeedbackItem",
    "AnswerFeedbackListResponse",
    "AnswerFeedbackRequest",
    "create_portal_extras_router",
]
