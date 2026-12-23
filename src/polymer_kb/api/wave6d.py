"""Wave 6D REST routes: deterministic DoE, clone-run, and report-draft staging.

All routes are registered with ``include_in_schema=False`` so the locked
15-path public OpenAPI contract remains unchanged. Importing this module
performs no disk, database, or network IO.
"""

from __future__ import annotations

import zipfile
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, Query, UploadFile
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from polymer_kb.api.auth import (
    AuthPolicy,
    LazyAuthPolicy,
    enforce_project_code_scope,
    get_current_principal,
    get_current_request_id,
)
from polymer_kb.api.middleware import error_envelope
from polymer_kb.api.workflows import (
    _contains_nul,
    _frozen_db_names,
    _reject_nul_fields,
    _require_admin_role,
    _require_writer_role,
    _resolve_policy,
    _resolve_target_db_name,
    _safe_redact,
    _safe_source_name,
    _service_connection,
)
from polymer_kb.config import get_settings
from polymer_kb.experiments.clone_and_draft import (
    MAX_REPORT_BYTES,
    CloneRunRequest,
    CloneRunResponse,
    ConfirmDraftRequest,
    ReportDraftExtractResponse,
    clone_and_commit_run,
    confirm_staged_report_draft,
    dashscope_report_draft_extractor,
    stage_report_draft_for_review,
)
from polymer_kb.experiments.doe import generate_doe_recommendation
from polymer_kb.experiments.models import (
    DoeRecommendation,
    deterministic_exp_doc_id,
    project_scope_tag,
)

_NOT_FOUND = "not_found_or_out_of_scope"
_REPORT_CHUNK_BYTES = 64 * 1024
_ALLOWED_REPORT_EXTENSIONS: frozenset[str] = frozenset({".docx", ".pdf", ".txt", ".md"})
VALID_DOE_METHODS: frozenset[str] = frozenset(
    {
        "orthogonal_l4",
        "orthogonal_l8",
        "orthogonal_l9",
        "rsm_ccd",
        "steepest_ascent",
    }
)


def _check_frozen_v1_write(service: Any, *, allow_v1_write: bool) -> JSONResponse | None:
    """Block mutations to the frozen v1 DB unless explicitly overridden by admin."""
    if allow_v1_write or getattr(service, "_conn", None) is not None:
        return None
    active_settings = get_settings()
    target_db = _resolve_target_db_name(service, settings=active_settings)
    frozen_dbs = _frozen_db_names(active_settings)
    if target_db and target_db.lower() in frozen_dbs:
        return error_envelope(
            status_code=409,
            code="FROZEN_V1_WRITE_BLOCKED",
            message=(
                "Refusing write to frozen v1 database; pass allow_v1_write=true "
                "or target an isolated database."
            ),
            request_id=get_current_request_id(),
        )
    return None


def _drain_scoped_sync(
    service: Any,
    project_code: str,
    result: CloneRunResponse,
) -> CloneRunResponse:
    """Drain MilvusSyncWorker scoped strictly to the newly committed run doc_id."""
    retriever = getattr(service, "_retriever", None)
    index_store = getattr(retriever, "index_store", None) if retriever is not None else None
    embed_fn = getattr(retriever, "embed_fn", None) if retriever is not None else None
    db_url = getattr(service, "_database_url", None) or getattr(
        retriever, "database_url", None
    )

    sync_summary: dict[str, Any] | None = None
    extra_warnings: list[str] = []
    if index_store is not None and callable(embed_fn) and isinstance(db_url, str) and db_url:
        doc_id = deterministic_exp_doc_id(project_code, result.new_run_code)
        try:
            from polymer_kb.sync.worker import MilvusSyncWorker

            worker = MilvusSyncWorker(
                database_url=db_url,
                index_store=index_store,
                embed_fn=embed_fn,
            )
            raw_summary = worker.drain(doc_ids=[doc_id]).as_dict()
            if isinstance(raw_summary.get("errors"), list):
                raw_summary = dict(raw_summary)
                raw_summary["errors"] = [
                    _safe_redact(str(err)) for err in raw_summary["errors"]
                ]
            sync_summary = raw_summary
        except Exception as exc:  # noqa: BLE001 - committed PG write still returns 200
            extra_warnings.append(f"sync_failed: {_safe_redact(str(exc))}")
    else:
        extra_warnings.append("sync_skipped: retriever not initialized or offline")

    model_fields = type(result).model_fields
    updates: dict[str, Any] = {}
    if "sync_summary" in model_fields and sync_summary is not None:
        updates["sync_summary"] = sync_summary
    if "warnings" in model_fields and extra_warnings:
        existing = list(getattr(result, "warnings", None) or [])
        updates["warnings"] = existing + extra_warnings
    return result.model_copy(update=updates) if updates else result


@contextmanager
def _optional_llm_extractor(
    service: Any,
    *,
    use_llm: bool,
) -> Iterator[Callable[[str, str], str] | None]:
    """Yield an LLM draft extractor while closing any client created locally."""
    if not use_llm:
        yield None
        return
    injected = getattr(service, "_report_draft_extractor", None) or getattr(
        service, "report_draft_extractor", None
    )
    if callable(injected):
        yield injected
        return
    if getattr(service, "_synthesize_fn", None) is not None:
        yield None
        return
    owned_client: Any = None
    extractor: Callable[[str, str], str] | None = None
    try:
        cached_client = getattr(service, "_answer_client", None)
        if cached_client is not None:
            extractor = dashscope_report_draft_extractor(cached_client)
        else:
            settings = get_settings()
            api_key = getattr(settings, "dashscope_api_key", None)
            if isinstance(api_key, str) and api_key.strip():
                getter = getattr(service, "_get_answer_client", None)
                if callable(getter):
                    client = getter()
                    extractor = dashscope_report_draft_extractor(client)
                else:
                    from polymer_kb.clients.dashscope import DashScopeClient

                    owned_client = DashScopeClient(
                        settings.llm_cache_dir,
                        api_key=api_key,
                        base_url=settings.dashscope_base_url,
                    )
                    extractor = dashscope_report_draft_extractor(owned_client)
    except Exception:  # noqa: BLE001 - fall back to deterministic heuristic extractor
        if owned_client is not None:
            close_fn = getattr(owned_client, "close", None)
            if callable(close_fn):
                with suppress(Exception):
                    close_fn()
            owned_client = None
        extractor = None
    try:
        yield extractor
    finally:
        if owned_client is not None:
            close_fn = getattr(owned_client, "close", None)
            if callable(close_fn):
                with suppress(Exception):
                    close_fn()


def create_wave6d_router(
    service: Any,
    *,
    policy_provider: LazyAuthPolicy | Callable[[], AuthPolicy],
    require_authenticated: Callable[[], None],
    enforce_scope: Callable[[str], str],
) -> APIRouter:
    """Build an APIRouter exposing Wave 6D DoE, clone-run, and report-draft endpoints."""

    router = APIRouter()

    @router.get(
        "/api/v1/projects/{project_code}/doe",
        response_model=DoeRecommendation,
        include_in_schema=False,
    )
    def get_project_doe(
        project_code: str,
        caller_scope_filter: str = Query(default="public", max_length=100),
        method: str | None = Query(default=None, max_length=64),
        max_candidates: int = Query(default=4, ge=1, le=8),
    ) -> DoeRecommendation | JSONResponse:
        _reject_nul_fields(
            {
                "caller_scope_filter": caller_scope_filter,
                "method": method,
            }
        )
        effective_scope = enforce_scope(caller_scope_filter)
        policy = _resolve_policy(policy_provider)
        if policy.mode == "api_key":
            try:
                enforce_project_code_scope(policy, get_current_principal(), project_code)
            except ValueError:
                return JSONResponse(status_code=404, content={"detail": _NOT_FOUND})
        else:
            try:
                project_scope_tag(project_code)
            except ValueError:
                return JSONResponse(status_code=404, content={"detail": _NOT_FOUND})

        clean_method = method.strip() if isinstance(method, str) and method.strip() else None
        if clean_method is not None and clean_method not in VALID_DOE_METHODS:
            allowed = ", ".join(sorted(VALID_DOE_METHODS))
            return error_envelope(
                status_code=422,
                code="INVALID_DOE_METHOD",
                message=f"Unsupported DoE method {clean_method!r}; allowed: {allowed}.",
                request_id=get_current_request_id(),
            )

        snapshot = service.get_project_snapshot(
            project_code,
            caller_scope_filter=effective_scope,
        )
        if snapshot is None:
            return JSONResponse(status_code=404, content={"detail": _NOT_FOUND})

        return generate_doe_recommendation(
            snapshot,
            method=clean_method,
            max_candidates=max_candidates,
        )

    @router.post(
        "/api/v1/projects/{project_code}/runs/clone",
        response_model=CloneRunResponse,
        include_in_schema=False,
    )
    def clone_project_run(
        project_code: str,
        body: CloneRunRequest,
    ) -> CloneRunResponse | JSONResponse:
        require_authenticated()
        policy = _resolve_policy(policy_provider)
        try:
            expected_scope = project_scope_tag(project_code)
        except ValueError:
            return JSONResponse(status_code=404, content={"detail": _NOT_FOUND})

        if policy.mode == "api_key":
            enforce_scope(expected_scope)
            if not body.dry_run:
                _require_writer_role(policy)
                if body.allow_v1_write:
                    _require_admin_role(policy)

        if _contains_nul(body.model_dump()):
            return error_envelope(
                status_code=422,
                code="INVALID_CLONE_REQUEST",
                message="Clone request must not contain NUL bytes.",
                request_id=get_current_request_id(),
            )

        if not body.dry_run:
            blocked = _check_frozen_v1_write(service, allow_v1_write=body.allow_v1_write)
            if blocked is not None:
                return blocked

        with _service_connection(service) as conn:
            use_tx = (
                not body.dry_run
                and getattr(service, "_conn", None) is None
                and callable(getattr(conn, "transaction", None))
            )
            tx_ctx = conn.transaction() if use_tx else nullcontext()
            with tx_ctx:
                try:
                    res = clone_and_commit_run(
                        conn,
                        project_code,
                        body,
                        caller_scope_filter=expected_scope,
                    )
                except ValueError as exc:
                    return error_envelope(
                        status_code=422,
                        code="INVALID_CLONE_REQUEST",
                        message=_safe_redact(str(exc)),
                        request_id=get_current_request_id(),
                    )

        if res is None:
            return JSONResponse(status_code=404, content={"detail": _NOT_FOUND})

        if body.sync and not body.dry_run and res.valid and body.enqueue_outbox and res.outbox_enqueued > 0:
            res = _drain_scoped_sync(service, project_code, res)
        return res

    def _stage_report_sync(
        raw_bytes: bytes,
        safe_filename: str,
        *,
        project_code: str,
        expected_scope: str,
        use_llm: bool,
    ) -> ReportDraftExtractResponse | JSONResponse:
        with _optional_llm_extractor(service, use_llm=use_llm) as llm_extract_fn:
            try:
                with _service_connection(service) as conn:
                    use_tx = (
                        getattr(service, "_conn", None) is None
                        and callable(getattr(conn, "transaction", None))
                    )
                    tx_ctx = conn.transaction() if use_tx else nullcontext()
                    with tx_ctx:
                        res = stage_report_draft_for_review(
                            conn,
                            project_code=project_code,
                            caller_scope_filter=expected_scope,
                            raw_bytes=raw_bytes,
                            filename=safe_filename,
                            llm_extract_fn=llm_extract_fn,
                        )
            except (
                ValueError,
                RecursionError,
                zipfile.BadZipFile,
                zipfile.LargeZipFile,
                zlib.error,
            ) as exc:
                return error_envelope(
                    status_code=422,
                    code="INVALID_REPORT",
                    message=_safe_redact(str(exc)),
                    request_id=get_current_request_id(),
                )
        if res is None:
            return JSONResponse(status_code=404, content={"detail": _NOT_FOUND})
        return res

    @router.post(
        "/api/v1/projects/{project_code}/report-drafts/extract",
        response_model=ReportDraftExtractResponse,
        include_in_schema=False,
    )
    async def extract_report_draft(
        project_code: str,
        file: Annotated[UploadFile, File()],
        use_llm: bool = Form(True),
        allow_v1_write: bool = Form(False),
    ) -> ReportDraftExtractResponse | JSONResponse:
        try:
            require_authenticated()
            policy = _resolve_policy(policy_provider)
            if policy.mode == "api_key":
                _require_writer_role(policy)
                if allow_v1_write:
                    _require_admin_role(policy)
            try:
                expected_scope = project_scope_tag(project_code)
            except ValueError:
                return JSONResponse(status_code=404, content={"detail": _NOT_FOUND})
            enforce_scope(expected_scope)

            raw_filename = file.filename or ""
            suffix = Path(raw_filename).suffix.lower()
            if suffix not in _ALLOWED_REPORT_EXTENSIONS:
                return error_envelope(
                    status_code=422,
                    code="UNSUPPORTED_FILE_TYPE",
                    message=(
                        f"Unsupported file extension {suffix or '(none)'!r}; "
                        "only .docx, .pdf, .txt, and .md are allowed."
                    ),
                    request_id=get_current_request_id(),
                )

            chunks: list[bytes] = []
            total_bytes = 0
            while True:
                chunk = await file.read(_REPORT_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_REPORT_BYTES:
                    return error_envelope(
                        status_code=413,
                        code="PAYLOAD_TOO_LARGE",
                        message=f"Report file exceeds maximum size of {MAX_REPORT_BYTES} bytes.",
                        request_id=get_current_request_id(),
                    )
                chunks.append(chunk)
            raw_bytes = b"".join(chunks)
            if not raw_bytes:
                return error_envelope(
                    status_code=422,
                    code="EMPTY_FILE",
                    message="Uploaded report file is empty.",
                    request_id=get_current_request_id(),
                )

            blocked = _check_frozen_v1_write(service, allow_v1_write=allow_v1_write)
            if blocked is not None:
                return blocked

            safe_filename = _safe_source_name(raw_filename, suffix)
            return await run_in_threadpool(
                _stage_report_sync,
                raw_bytes,
                safe_filename,
                project_code=project_code,
                expected_scope=expected_scope,
                use_llm=use_llm,
            )
        finally:
            await file.close()

    @router.post(
        "/api/v1/projects/{project_code}/report-drafts/{review_id}/confirm",
        response_model=CloneRunResponse,
        include_in_schema=False,
    )
    def confirm_report_draft(
        project_code: str,
        review_id: int,
        body: ConfirmDraftRequest,
    ) -> CloneRunResponse | JSONResponse:
        require_authenticated()
        if review_id <= 0:
            return error_envelope(
                status_code=422,
                code="INVALID_REVIEW_ID",
                message="review_id must be a positive integer.",
                request_id=get_current_request_id(),
            )
        policy = _resolve_policy(policy_provider)
        if policy.mode == "api_key":
            _require_writer_role(policy)
            if body.allow_v1_write:
                _require_admin_role(policy)
        try:
            expected_scope = project_scope_tag(project_code)
        except ValueError:
            return JSONResponse(status_code=404, content={"detail": _NOT_FOUND})
        enforce_scope(expected_scope)

        if _contains_nul(body.model_dump()):
            return error_envelope(
                status_code=422,
                code="INVALID_DRAFT_REQUEST",
                message="Draft confirm request must not contain NUL bytes.",
                request_id=get_current_request_id(),
            )

        blocked = _check_frozen_v1_write(service, allow_v1_write=body.allow_v1_write)
        if blocked is not None:
            return blocked

        with _service_connection(service) as conn:
            use_tx = (
                getattr(service, "_conn", None) is None
                and callable(getattr(conn, "transaction", None))
            )
            tx_ctx = conn.transaction() if use_tx else nullcontext()
            with tx_ctx:
                status, res = confirm_staged_report_draft(
                    conn,
                    project_code=project_code,
                    review_id=review_id,
                    caller_scope_filter=expected_scope,
                    request=body,
                )

        if status == "not_found":
            return JSONResponse(status_code=404, content={"detail": _NOT_FOUND})
        if status == "already_closed":
            return error_envelope(
                status_code=409,
                code="REVIEW_ALREADY_CLOSED",
                message=f"Review item {review_id} is already closed.",
                request_id=get_current_request_id(),
            )
        if status == "wrong_kind":
            return error_envelope(
                status_code=422,
                code="INVALID_DRAFT_REVIEW",
                message=f"Review item {review_id} is not an experiment report draft.",
                request_id=get_current_request_id(),
            )
        if status == "invalid":
            if res is not None:
                payload = res.model_dump(mode="json")
                payload.setdefault("detail", "invalid_draft")
                return JSONResponse(status_code=422, content=payload)
            return error_envelope(
                status_code=422,
                code="INVALID_DRAFT",
                message="Report draft failed validation.",
                request_id=get_current_request_id(),
            )
        if status != "ok" or res is None:
            return JSONResponse(status_code=404, content={"detail": _NOT_FOUND})

        if body.sync and res.valid and body.enqueue_outbox and res.outbox_enqueued > 0:
            res = _drain_scoped_sync(service, project_code, res)
        return res

    return router
