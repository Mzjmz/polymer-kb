"""PDF evidence page rendering REST API route.

Registered with ``include_in_schema=False`` so the public v2.0
``/openapi.json`` contract remains strictly limited to the 12 pure-RAG paths.
Importing this module performs no disk, database, or network IO.
"""

from __future__ import annotations

import io
import re
import threading
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query, Response
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from starlette.concurrency import run_in_threadpool

from polymer_kb.api._helpers import _reject_nul_fields, _service_connection
from polymer_kb.api.auth import AuthPolicy, LazyAuthPolicy, get_current_request_id
from polymer_kb.api.middleware import error_envelope
from polymer_kb.config import get_settings

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_MAX_RENDER_WIDTH = 2400
_MAX_RENDER_HEIGHT = 3200
_PDFIUM_LOCK = threading.Lock()


class _PdfRendererUnavailableError(RuntimeError):
    """Raised when pypdfium2 or Pillow is not installed."""


class _PdfPageOutOfRangeError(ValueError):
    """Raised when requested 1-indexed PDF page exceeds document bounds."""

    def __init__(self, message: str, *, page_count: int | None = None) -> None:
        super().__init__(message)
        self.page_count = page_count


def _text_or_none(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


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


def create_evidence_router(
    service: Any,
    *,
    policy_provider: LazyAuthPolicy | AuthPolicy | Callable[[], AuthPolicy] | None = None,
    require_authenticated: Callable[[], None],
    enforce_scope: Callable[[str], str],
    ui_db_name: str | None = None,
) -> APIRouter:
    """Build an APIRouter exposing PDF evidence page image rendering."""

    _ = (policy_provider, ui_db_name)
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

    return router


__all__ = [
    "create_evidence_router",
]
