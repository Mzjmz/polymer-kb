"""Wave 6D REST routes: deterministic DoE, clone-run, and report-draft staging.

All routes are registered with ``include_in_schema=False`` so the locked
15-path public OpenAPI contract remains unchanged. Importing this module
performs no disk, database, or network IO.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
import zipfile
import zlib
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from polymer_kb.api.auth import (
    AuthPolicy,
    GatewayAuthError,
    LazyAuthPolicy,
    enforce_project_code_scope,
    get_current_principal,
    get_current_request_id,
)
from polymer_kb.api.middleware import error_envelope
from polymer_kb.api.schemas import ExperimentAdviseRequest, LiteratureSearchRequest
from polymer_kb.api.streaming import format_sse_event
from polymer_kb.api.workflows import (
    _check_conn_frozen_v1_write,
    _contains_nul,
    _frozen_db_names,
    _frozen_v1_blocked_response,
    _reject_nul_fields,
    _require_admin_role,
    _require_writer_role,
    _resolve_policy,
    _resolve_target_db_name,
    _safe_redact,
    _safe_source_name,
    _service_connection,
)
from polymer_kb.clients.dashscope import scoped_llm_cache
from polymer_kb.config import get_settings
from polymer_kb.experiments.advisor import advise_next_experiment as run_experiment_advisor
from polymer_kb.experiments.advisor import dashscope_experiment_stream_advisor
from polymer_kb.experiments.clone_and_draft import (
    MAX_REPORT_BYTES,
    CloneRunRequest,
    CloneRunResponse,
    ConfirmDraftRequest,
    PatchRunResultsRequest,
    PatchRunResultsResponse,
    ReportDraftExtractResponse,
    clone_and_commit_run,
    confirm_staged_report_draft,
    dashscope_report_draft_extractor,
    patch_run_results,
    stage_report_draft_for_review,
)
from polymer_kb.experiments.doe import generate_doe_recommendation
from polymer_kb.experiments.models import (
    DoeRecommendation,
    ExternalLiteratureRef,
    ProjectAnalysisSnapshot,
    deterministic_exp_doc_id,
    normalize_project_code,
    project_scope_tag,
)
from polymer_kb.query.retriever import RetrievalConfig

_audit_logger = logging.getLogger("polymer_kb.gateway.audit")
_MAX_BUFFERED_STREAM_CHARS = 65536


class _CancelOnExitStreamingResponse(StreamingResponse):
    """Ensure ``cancel_event`` is set even if disconnect cancels ``send()`` at a ``yield``."""

    def __init__(self, *args: Any, cancel_event: threading.Event, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._cancel_event = cancel_event

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._cancel_event.set()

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
        return _frozen_v1_blocked_response()
    return None


def _drain_scoped_sync[SyncRespT: (CloneRunResponse, PatchRunResultsResponse)](
    service: Any,
    project_code: str,
    result: SyncRespT,
) -> SyncRespT:
    """Drain MilvusSyncWorker scoped strictly to the mutated run doc_id."""
    retriever = getattr(service, "_retriever", None)
    index_store = getattr(retriever, "index_store", None) if retriever is not None else None
    embed_fn = getattr(retriever, "embed_fn", None) if retriever is not None else None
    db_url = getattr(service, "_database_url", None) or getattr(
        retriever, "database_url", None
    )

    sync_summary: dict[str, Any] | None = None
    extra_warnings: list[str] = []
    if index_store is not None and callable(embed_fn) and isinstance(db_url, str) and db_url:
        target_run_code = (
            result.new_run_code if isinstance(result, CloneRunResponse) else result.run_code
        )
        doc_id = deterministic_exp_doc_id(project_code, target_run_code)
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

                    cb_threshold = getattr(settings, "gateway_circuit_breaker_threshold", 5)
                    cb_reset_s = getattr(settings, "gateway_circuit_breaker_reset_s", 30.0)
                    client_kwargs: dict[str, Any] = {
                        "api_key": api_key,
                        "base_url": settings.dashscope_base_url,
                    }
                    optional_kwargs: dict[str, Any] = {
                        "tenant_prefix": getattr(settings, "llm_cache_tenant_prefix", "") or "",
                        "circuit_breaker_threshold": 5 if cb_threshold is None else cb_threshold,
                        "circuit_breaker_reset_s": 30.0 if cb_reset_s is None else cb_reset_s,
                        "share_circuit_breaker": True,
                    }
                    try:
                        sig = inspect.signature(DashScopeClient)
                        params = sig.parameters
                        has_var_kw = any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                        )
                    except (TypeError, ValueError):
                        params = {}
                        has_var_kw = True
                    for kw_name, kw_val in optional_kwargs.items():
                        if has_var_kw or kw_name in params:
                            client_kwargs[kw_name] = kw_val
                    owned_client = DashScopeClient(
                        settings.llm_cache_dir,
                        **client_kwargs,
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
    keepalive_interval_s: float = 10.0,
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
            if not body.dry_run:
                blocked_live = _check_conn_frozen_v1_write(
                    conn,
                    allow_v1_write=body.allow_v1_write,
                )
                if blocked_live is not None:
                    return blocked_live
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

    @router.patch(
        "/api/v1/projects/{project_code}/runs/{run_code}",
        response_model=PatchRunResultsResponse,
        include_in_schema=False,
    )
    def patch_project_run_results(
        project_code: str,
        run_code: str,
        body: PatchRunResultsRequest,
    ) -> PatchRunResultsResponse | JSONResponse:
        require_authenticated()
        policy = _resolve_policy(policy_provider)
        try:
            expected_scope = project_scope_tag(project_code)
        except ValueError:
            return JSONResponse(status_code=404, content={"detail": _NOT_FOUND})

        clean_run_code = run_code.strip()
        if not clean_run_code or "\x00" in run_code or len(clean_run_code) > 64:
            return error_envelope(
                status_code=422,
                code="INVALID_RUN_CODE",
                message="run_code must be non-empty, <= 64 chars, and contain no NUL bytes.",
                request_id=get_current_request_id(),
            )

        if policy.mode == "api_key":
            enforce_scope(expected_scope)
            if not body.dry_run:
                _require_writer_role(policy)
                if body.allow_v1_write:
                    _require_admin_role(policy)

        if _contains_nul(body.model_dump()):
            return error_envelope(
                status_code=422,
                code="INVALID_PATCH_REQUEST",
                message="Patch request must not contain NUL bytes.",
                request_id=get_current_request_id(),
            )

        if not body.dry_run:
            blocked = _check_frozen_v1_write(service, allow_v1_write=body.allow_v1_write)
            if blocked is not None:
                return blocked

        with _service_connection(service) as conn:
            if not body.dry_run:
                blocked_live = _check_conn_frozen_v1_write(
                    conn,
                    allow_v1_write=body.allow_v1_write,
                )
                if blocked_live is not None:
                    return blocked_live
            use_tx = (
                not body.dry_run
                and getattr(service, "_conn", None) is None
                and callable(getattr(conn, "transaction", None))
            )
            tx_ctx = conn.transaction() if use_tx else nullcontext()
            with tx_ctx:
                try:
                    res = patch_run_results(
                        conn,
                        project_code,
                        clean_run_code,
                        body,
                        caller_scope_filter=expected_scope,
                    )
                except ValueError as exc:
                    return error_envelope(
                        status_code=422,
                        code="INVALID_PATCH_REQUEST",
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
        allow_v1_write: bool,
    ) -> ReportDraftExtractResponse | JSONResponse:
        with (
            scoped_llm_cache(expected_scope),
            _optional_llm_extractor(service, use_llm=use_llm) as llm_extract_fn,
        ):
            try:
                with _service_connection(service) as conn:
                    blocked_live = _check_conn_frozen_v1_write(
                        conn,
                        allow_v1_write=allow_v1_write,
                    )
                    if blocked_live is not None:
                        return blocked_live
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
                allow_v1_write=allow_v1_write,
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
            blocked_live = _check_conn_frozen_v1_write(
                conn,
                allow_v1_write=body.allow_v1_write,
            )
            if blocked_live is not None:
                return blocked_live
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

    @router.post(
        "/api/v1/projects/{project_code}/advise/stream",
        response_model=None,
        include_in_schema=False,
    )
    async def advise_project_stream(
        project_code: str,
        body: ExperimentAdviseRequest,
        request: Request,
    ) -> StreamingResponse | JSONResponse:
        """Progressive SSE stream for Mode D experiment advisory."""
        require_authenticated()
        try:
            norm_code = normalize_project_code(project_code)
        except ValueError as exc:
            return error_envelope(
                status_code=422,
                code="INVALID_PROJECT_CODE",
                message=_safe_redact(str(exc)),
                request_id=get_current_request_id(),
            )

        if _contains_nul(body.model_dump()):
            return error_envelope(
                status_code=422,
                code="INVALID_ADVISE_REQUEST",
                message="Advise request must not contain NUL bytes.",
                request_id=get_current_request_id(),
            )

        policy = _resolve_policy(policy_provider)
        expected_scope = project_scope_tag(norm_code)
        effective_scope = enforce_scope(expected_scope)
        requested_scope = body.caller_scope_filter.strip()
        if policy.mode == "none":
            if requested_scope != expected_scope:
                return JSONResponse(status_code=404, content={"detail": _NOT_FOUND})
        elif requested_scope not in {"public", expected_scope}:
            return JSONResponse(status_code=404, content={"detail": _NOT_FOUND})

        snapshot = await run_in_threadpool(
            service.get_project_snapshot,
            norm_code,
            caller_scope_filter=effective_scope,
        )
        if snapshot is None:
            return JSONResponse(status_code=404, content={"detail": _NOT_FOUND})

        allow_public_literature = bool(body.include_literature)
        if allow_public_literature and policy.mode == "api_key":
            try:
                enforce_scope("public")
            except GatewayAuthError:
                allow_public_literature = False

        literature_search_fn: Callable[[str], list[ExternalLiteratureRef]] | None = None
        if allow_public_literature and callable(
            getattr(service, "search_literature_evidence", None)
        ):

            def _search_public_literature(lit_q: str) -> list[ExternalLiteratureRef]:
                from polymer_kb.api.service import (
                    PolymerKBService,
                    _build_mode_d_literature_excerpt,
                    build_mode_d_literature_retrieval_config,
                )

                items: Sequence[Any]
                with scoped_llm_cache("public"):
                    if (
                        isinstance(service, PolymerKBService)
                        and type(service).search_literature_evidence
                        is PolymerKBService.search_literature_evidence
                    ):
                        retriever = service._require_retriever()
                        base_cfg = getattr(retriever, "config", None)
                        config = build_mode_d_literature_retrieval_config(
                            base_cfg if isinstance(base_cfg, RetrievalConfig) else None,
                            top_k=body.top_k,
                        )
                        lit_result = retriever.search_literature(
                            lit_q,
                            caller_scope_filter="public",
                            config=config,
                        )
                        items = lit_result.items
                    else:
                        lit_resp = service.search_literature_evidence(
                            LiteratureSearchRequest(
                                query=lit_q,
                                caller_scope_filter="public",
                                top_k=body.top_k,
                                experiment_id="E4b",
                            )
                        )
                        items = lit_resp.results
                doc_ids = [item.doc_id for item in items if item.doc_id]
                lookup_fn = getattr(service, "_lookup_doc_file_names", None)
                file_names = (
                    lookup_fn(doc_ids, caller_scope_filter="public")
                    if callable(lookup_fn)
                    else {}
                )
                refs: list[ExternalLiteratureRef] = []
                for item in items:
                    excerpt = _build_mode_d_literature_excerpt(item, lit_q)
                    refs.append(
                        ExternalLiteratureRef(
                            doc_id=item.doc_id,
                            block_id=item.block_id or item.chunk_id,
                            page_no=item.page_no,
                            file_name=file_names.get(item.doc_id),
                            excerpt=excerpt,
                        )
                    )
                return refs

            literature_search_fn = _search_public_literature

        synthesize_fn: Callable[..., str] | None
        injected_advisor = getattr(service, "_experiment_advisor_fn", None)
        if injected_advisor is not None:
            synthesize_fn = injected_advisor
        elif getattr(service, "_synthesize_fn", None) is not None:
            # Pure-offline stub safety: never open live DashScope when only synthesize_fn is set.
            synthesize_fn = None
        elif callable(getattr(service, "_get_answer_client", None)):

            def _stream_advisor(
                system_prompt: str,
                user_prompt: str,
                *,
                on_token: Callable[[str], None] | None = None,
                cancel_event: threading.Event | None = None,
            ) -> str:
                if getattr(service, "_closed", False):
                    raise RuntimeError("PolymerKBService is closed")
                client = service._get_answer_client()
                stream_fn = dashscope_experiment_stream_advisor(client)
                return stream_fn(
                    system_prompt,
                    user_prompt,
                    on_token=on_token,
                    cancel_event=cancel_event,
                )

            synthesize_fn = _stream_advisor
        else:
            synthesize_fn = None

        cancel_event = threading.Event()

        async def event_stream() -> AsyncIterator[str]:
            started_at = time.perf_counter()
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[tuple[str, Any] | None] = asyncio.Queue()
            release_llm_slot: Callable[[], None] | None = None

            def _elapsed_ms() -> float:
                return round((time.perf_counter() - started_at) * 1000.0, 1)

            def _push(kind: str, payload: Any) -> None:
                if cancel_event.is_set():
                    return
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(queue.put_nowait, (kind, payload))

            def _on_snapshot(
                snap: ProjectAnalysisSnapshot,
                doe: DoeRecommendation,
            ) -> None:
                _push(
                    "snapshot",
                    {
                        "snapshot": snap.model_dump(mode="json"),
                        "doe_recommendation": doe.model_dump(mode="json"),
                    },
                )

            def _on_literature(refs: list[ExternalLiteratureRef]) -> None:
                _push(
                    "literature",
                    {
                        "literature_refs": [ref.model_dump(mode="json") for ref in refs],
                    },
                )

            def _on_token(delta: str) -> None:
                if delta:
                    _push("token", delta)

            def _worker() -> None:
                try:
                    if cancel_event.is_set():
                        return
                    with scoped_llm_cache(effective_scope):
                        result = run_experiment_advisor(
                            snapshot,
                            body.query,
                            literature_search_fn=literature_search_fn,
                            synthesize_fn=synthesize_fn,
                            on_snapshot=_on_snapshot,
                            on_literature=_on_literature,
                            on_token=_on_token,
                            cancel_event=cancel_event,
                        )
                    if cancel_event.is_set():
                        return
                    _push("done", result)
                except Exception as exc:  # noqa: BLE001 - report error over SSE cleanly
                    _audit_logger.error(
                        "Unhandled Mode D streaming error error=%s",
                        _safe_redact(f"{type(exc).__name__}: {exc}"),
                    )
                    _push(
                        "error",
                        {"code": "INTERNAL_ERROR", "message": "Internal server error."},
                    )
                finally:
                    if release_llm_slot is not None:
                        release_llm_slot()

            yield format_sse_event(
                "stage",
                {
                    "stage": "snapshot",
                    "label": "正在分析课题快照与确定性 DoE...",
                    "elapsed_ms": _elapsed_ms(),
                },
            )

            worker = threading.Thread(
                target=_worker,
                name="polymer-kb-sse-advise",
                daemon=True,
            )
            claim_fn = request.scope.get("_polymer_kb_claim_llm_slot")
            if callable(claim_fn):
                release_llm_slot = claim_fn()
            try:
                worker.start()
            except BaseException:
                if release_llm_slot is not None:
                    release_llm_slot()
                raise

            sent_synthesizing = False
            streamed_chunks: list[str] = []
            streamed_chars = 0
            streamed_truncated = False
            try:
                while True:
                    try:
                        item = await asyncio.wait_for(
                            queue.get(),
                            timeout=keepalive_interval_s,
                        )
                    except TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    if item is None:
                        break
                    kind, payload = item
                    if kind == "snapshot":
                        yield format_sse_event(
                            "snapshot",
                            {**payload, "elapsed_ms": _elapsed_ms()},
                        )
                    elif kind == "literature":
                        yield format_sse_event(
                            "literature",
                            {**payload, "elapsed_ms": _elapsed_ms()},
                        )
                    elif kind == "token":
                        if not sent_synthesizing:
                            sent_synthesizing = True
                            yield format_sse_event(
                                "stage",
                                {
                                    "stage": "synthesizing",
                                    "label": "正在生成下一轮对照实验建议...",
                                    "elapsed_ms": _elapsed_ms(),
                                },
                            )
                        delta_text = str(payload)
                        if not streamed_truncated:
                            if streamed_chars + len(delta_text) <= _MAX_BUFFERED_STREAM_CHARS:
                                streamed_chunks.append(delta_text)
                                streamed_chars += len(delta_text)
                            else:
                                streamed_truncated = True
                        yield format_sse_event(
                            "token",
                            {"delta": payload, "elapsed_ms": _elapsed_ms()},
                        )
                    elif kind == "done":
                        streamed_text = "".join(streamed_chunks)
                        had_stream = bool(streamed_text.strip()) or streamed_truncated
                        if had_stream and (
                            streamed_truncated
                            or payload.proposal_text.strip() != streamed_text.strip()
                            or payload.blocked_by_guardrail
                            or payload.self_repair_attempted
                        ):
                            yield format_sse_event(
                                "proposal_revised",
                                {
                                    "proposal_text": payload.proposal_text,
                                    "blocked_by_guardrail": payload.blocked_by_guardrail,
                                    "self_repair_attempted": payload.self_repair_attempted,
                                    "self_repair_succeeded": payload.self_repair_succeeded,
                                    "guardrail_warnings": [
                                        w.model_dump(mode="json")
                                        for w in payload.guardrail_warnings
                                    ],
                                    "elapsed_ms": _elapsed_ms(),
                                },
                            )
                        yield format_sse_event("done", payload)
                        break
                    elif kind == "error":
                        yield format_sse_event("error", payload)
                        break
            finally:
                cancel_event.set()

        return _CancelOnExitStreamingResponse(
            event_stream(),
            cancel_event=cancel_event,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    return router
