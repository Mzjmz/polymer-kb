"""FastAPI transport over ``PolymerKBService``.

``create_app()`` and the module-level ``app`` do not open PostgreSQL or
Milvus. The default service builds a retriever on the first retrieval call.
"""

from __future__ import annotations

import inspect
import math
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from polymer_kb.api.auth import (
    ANONYMOUS_PRINCIPAL,
    AuthPolicy,
    GatewayAuthError,
    LazyAuthPolicy,
    enforce_current_scope,
    enforce_project_code_scope,
    get_current_principal,
    get_current_request_id,
)
from polymer_kb.api.document_upload import (
    create_document_upload_router,
    create_upload_job_manager_for_service,
)
from polymer_kb.api.metrics import (
    PROMETHEUS_CONTENT_TYPE,
    GatewayMetricsRegistry,
    attach_dashscope_usage_observer,
    get_metrics_registry,
)
from polymer_kb.api.middleware import error_envelope, install_gateway_middleware
from polymer_kb.api.portal_extras import create_portal_extras_router
from polymer_kb.api.schemas import (
    AnswerRequest,
    AnswerResponse,
    CatalogCapabilities,
    CatalogDocumentsResponse,
    CatalogGradesResponse,
    CatalogOverviewResponse,
    DocumentRevisionsResponse,
    EvidenceSourceResponse,
    ExperimentAdviseRequest,
    ExperimentAdviseResult,
    HealthResponse,
    LiteratureSearchRequest,
    LiteratureSearchResponse,
    ProjectAnalysisSnapshot,
    ProjectListResponse,
    ReadinessResponse,
    ResolveEntityResponse,
    RoutedQueryRequest,
    RoutedQueryResponse,
)
from polymer_kb.api.service import PolymerKBService
from polymer_kb.api.streaming import create_streaming_router
from polymer_kb.api.ui import render_web_ui_html
from polymer_kb.api.wave6d import create_wave6d_router
from polymer_kb.api.workflows import create_workflows_router
from polymer_kb.query.models import GatedQueryResult, MultiPropertyFilterQuery

_DEFAULT_WEB_DIST_DIR = Path(__file__).resolve().parents[3] / "web" / "dist"


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())


def _resolve_spa_index(dist_dir: Path | None) -> Path | None:
    """Return resolved ``index.html`` inside ``dist_dir``, or ``None`` if absent/escaped."""

    if dist_dir is None:
        return None
    index_file = dist_dir / "index.html"
    if not index_file.is_file():
        return None
    dist_root = dist_dir.resolve()
    resolved_index = index_file.resolve()
    if not resolved_index.is_relative_to(dist_root) or not resolved_index.is_file():
        return None
    return resolved_index


def _ui_database_name() -> str:
    """Display label only. ``get_settings`` does not open PostgreSQL or Milvus."""

    from polymer_kb.config import get_settings

    return get_settings().pg_database


class _McpPathNormalizeMiddleware:
    """Pure ASGI middleware rewriting exact ``/mcp`` to ``/mcp/`` to avoid 307 redirects."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and scope.get("path") == "/mcp":
            updated = dict(scope)
            updated["path"] = "/mcp/"
            raw_path = scope.get("raw_path")
            if isinstance(raw_path, (bytes, bytearray)):
                raw_bytes = bytes(raw_path)
                if raw_bytes == b"/mcp":
                    updated["raw_path"] = b"/mcp/"
                elif raw_bytes.startswith(b"/mcp?"):
                    updated["raw_path"] = b"/mcp/?" + raw_bytes[5:]
            scope = updated
        await self.app(scope, receive, send)


def create_app(
    service: PolymerKBService | None = None,
    *,
    ui_profile: str | None = None,
    ui_db_name: str | None = None,
    ui_collection_name: str | None = None,
    auth_policy: AuthPolicy | None = None,
    enable_mcp_http: bool = True,
    enable_openai_compat: bool = False,
    cors_origins: Sequence[str] | None = None,
    max_concurrent_llm: int | None = None,
    llm_queue_timeout_s: float | None = None,
    max_queue_depth: int | None = None,
    llm_rate_limit_per_min: int | None = None,
    llm_rate_limit_burst: int | None = None,
    trusted_proxies: str | Sequence[str] | None = None,
    redis_url: str | None = None,
    metrics_registry: GatewayMetricsRegistry | None = None,
    audit_log_enabled: bool | None = None,
    mcp_stateless_http: bool = True,
    web_dist_dir: Path | str | None = None,
) -> FastAPI:
    """Build the REST app (and optional ``/mcp`` Streamable HTTP mount).

    A service created here is closed on shutdown. An injected service is not.
    UI labels are display-only and this factory never calls ``get_settings()``
    or opens PostgreSQL or Milvus.
    """

    owns_service = service is None
    resolved = service if service is not None else PolymerKBService()
    policy_provider = LazyAuthPolicy(auth_policy)
    mcp_http_app: Any | None = None

    if enable_mcp_http:
        from polymer_kb.mcp.server import create_mcp_http_app

        mcp_http_app = create_mcp_http_app(
            resolved,
            auth_policy=policy_provider,
            stateless_http=mcp_stateless_http,
        )

    upload_manager = create_upload_job_manager_for_service(resolved)

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            if mcp_http_app is not None:
                await stack.enter_async_context(mcp_http_app.lifespan(fastapi_app))
            try:
                yield
            finally:
                upload_manager.shutdown(wait=False, cancel_futures=True)
                if owns_service:
                    resolved.close()

    app = FastAPI(title="polymer-kb", version="0.1.0", lifespan=lifespan)
    app.state.service = resolved
    app.state.document_upload_manager = upload_manager
    app.state.auth_policy_provider = policy_provider
    if auth_policy is not None:
        app.state.auth_policy = auth_policy
    app.state.mcp_http_enabled = bool(enable_mcp_http)
    app.state.openai_compat_enabled = bool(enable_openai_compat)
    app.state.ui_profile = ui_profile or "v1"
    app.state.ui_db_name = ui_db_name
    app.state.ui_collection_name = ui_collection_name or "polymer_knowledge_chunks"
    resolved_web_dist: Path | None = (
        Path(web_dist_dir)
        if web_dist_dir is not None
        and (
            (isinstance(web_dist_dir, str) and bool(web_dist_dir.strip()))
            or (isinstance(web_dist_dir, Path) and web_dist_dir != Path(""))
        )
        else None
    )
    app.state.web_dist_dir = resolved_web_dist

    @app.exception_handler(GatewayAuthError)
    async def _gateway_auth_error_handler(
        _request: Request,
        exc: GatewayAuthError,
    ) -> JSONResponse:
        return error_envelope(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            request_id=get_current_request_id(),
        )

    def _sanitize_non_finite(value: Any) -> Any:
        if isinstance(value, float) and not math.isfinite(value):
            return str(value)
        if isinstance(value, dict):
            return {k: _sanitize_non_finite(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_sanitize_non_finite(item) for item in value]
        if isinstance(value, tuple):
            return [_sanitize_non_finite(item) for item in value]
        return value

    @app.exception_handler(RequestValidationError)
    async def _request_validation_error_handler(
        _request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"detail": jsonable_encoder(_sanitize_non_finite(exc.errors()))},
        )

    def _require_authenticated() -> None:
        policy = policy_provider.get()
        if policy.mode == "none":
            return
        principal = get_current_principal()
        if principal is None or not principal.authenticated:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Missing authentication context.")

    def _enforce_scope(scope: str) -> str:
        policy = policy_provider.get()
        if policy.mode == "none":
            return scope
        return enforce_current_scope(policy, scope)

    if mcp_http_app is not None:
        app.mount("/mcp", mcp_http_app)
        app.add_middleware(_McpPathNormalizeMiddleware)

    resolved_metrics = metrics_registry if metrics_registry is not None else get_metrics_registry()
    attach_dashscope_usage_observer(resolved_metrics)
    app.state.metrics_registry = resolved_metrics

    install_gateway_middleware(
        app,
        auth_policy=policy_provider,
        cors_origins=cors_origins,
        max_concurrent_llm=max_concurrent_llm,
        llm_queue_timeout_s=llm_queue_timeout_s,
        max_queue_depth=max_queue_depth,
        llm_rate_limit_per_min=llm_rate_limit_per_min,
        llm_rate_limit_burst=llm_rate_limit_burst,
        trusted_proxies=trusted_proxies,
        redis_url=redis_url,
        metrics_registry=resolved_metrics,
        audit_log_enabled=audit_log_enabled,
    )

    @app.get("/healthz", response_model=HealthResponse)
    def healthz() -> HealthResponse:
        return resolved.health()

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        _require_authenticated()
        return Response(
            content=resolved_metrics.render_prometheus(),
            media_type=PROMETHEUS_CONTENT_TYPE,
        )

    @app.get("/readyz", response_model=ReadinessResponse)
    def readyz(response: Response) -> ReadinessResponse:
        _require_authenticated()
        body = resolved.readiness()
        if body.status != "ready":
            response.status_code = 503
        return body

    @app.get("/api/v1/entities/resolve", response_model=ResolveEntityResponse)
    def resolve_entity(
        query: str,
        polymer_family: str | None = None,
        manufacturer: str | None = None,
        limit: int = Query(default=10, ge=1, le=100),
        caller_scope_filter: str = "public",
    ) -> ResolveEntityResponse:
        _require_authenticated()
        effective_scope = _enforce_scope(caller_scope_filter)
        if _accepts_kwarg(resolved.resolve_material_entity, "caller_scope_filter"):
            return resolved.resolve_material_entity(
                query,
                polymer_family=polymer_family,
                manufacturer=manufacturer,
                limit=limit,
                caller_scope_filter=effective_scope,
            )
        if policy_provider.get().mode == "api_key" and effective_scope != "public":
            raise TypeError(
                "resolve_material_entity must accept caller_scope_filter "
                "for non-public scope enforcement"
            )
        return resolved.resolve_material_entity(
            query,
            polymer_family=polymer_family,
            manufacturer=manufacturer,
            limit=limit,
        )

    def _enforce_structured_scopes(
        sq: MultiPropertyFilterQuery,
    ) -> MultiPropertyFilterQuery:
        sq_updates: dict[str, Any] = {}
        eff_scope = _enforce_scope(sq.caller_scope_filter)
        if eff_scope != sq.caller_scope_filter:
            sq_updates["caller_scope_filter"] = eff_scope
        if sq.extra_scope_filters:
            eff_extras = [_enforce_scope(item) for item in sq.extra_scope_filters]
            if eff_extras != sq.extra_scope_filters:
                sq_updates["extra_scope_filters"] = eff_extras
        if sq_updates:
            return sq.model_copy(update=sq_updates)
        return sq

    @app.post("/api/v1/query/properties", response_model=GatedQueryResult)
    def query_properties(body: MultiPropertyFilterQuery) -> GatedQueryResult:
        body = _enforce_structured_scopes(body)
        return resolved.query_structured_properties(body)

    @app.post("/api/v1/query", response_model=RoutedQueryResponse)
    def routed_query(body: RoutedQueryRequest) -> RoutedQueryResponse:
        effective_scope = _enforce_scope(body.caller_scope_filter)
        updates: dict[str, Any] = {}
        if effective_scope != body.caller_scope_filter:
            updates["caller_scope_filter"] = effective_scope
        if body.structured_query is not None:
            scoped_sq = _enforce_structured_scopes(body.structured_query)
            if scoped_sq is not body.structured_query:
                updates["structured_query"] = scoped_sq
        if updates:
            body = body.model_copy(update=updates)
        return resolved.routed_query(body)

    @app.post("/api/v1/answer", response_model=AnswerResponse)
    def answer(body: AnswerRequest) -> AnswerResponse:
        effective_scope = _enforce_scope(body.caller_scope_filter)
        updates: dict[str, Any] = {}
        if effective_scope != body.caller_scope_filter:
            updates["caller_scope_filter"] = effective_scope
        if body.structured_query is not None:
            scoped_sq = _enforce_structured_scopes(body.structured_query)
            if scoped_sq is not body.structured_query:
                updates["structured_query"] = scoped_sq
        if updates:
            body = body.model_copy(update=updates)
        return resolved.answer_query(body)

    @app.post("/api/v1/search/literature", response_model=LiteratureSearchResponse)
    def search_literature(body: LiteratureSearchRequest) -> LiteratureSearchResponse:
        effective_scope = _enforce_scope(body.caller_scope_filter)
        if effective_scope != body.caller_scope_filter:
            body = body.model_copy(update={"caller_scope_filter": effective_scope})
        return resolved.search_literature_evidence(body)

    @app.get("/api/v1/evidence/{block_id}", response_model=EvidenceSourceResponse)
    def evidence_source(
        block_id: str,
        prop_id: str | None = None,
        caller_scope_filter: str = "public",
    ) -> EvidenceSourceResponse | JSONResponse:
        effective_scope = _enforce_scope(caller_scope_filter)
        found = resolved.get_evidence_source(
            block_id,
            prop_id=prop_id,
            caller_scope_filter=effective_scope,
        )
        if not found.found:
            return JSONResponse(status_code=404, content=found.model_dump(mode="json"))
        return found

    @app.get(
        "/api/v1/documents/{doc_id}/revisions",
        response_model=DocumentRevisionsResponse,
    )
    def document_revisions(
        doc_id: str,
        caller_scope_filter: str = "public",
    ) -> DocumentRevisionsResponse | JSONResponse:
        effective_scope = _enforce_scope(caller_scope_filter)
        found = resolved.get_document_revisions(
            doc_id,
            caller_scope_filter=effective_scope,
        )
        if found is None:
            return JSONResponse(
                status_code=404,
                content={"detail": "not_found_or_out_of_scope"},
            )
        return found

    @app.get("/api/v1/projects", response_model=ProjectListResponse)
    def list_projects(
        caller_scope_filter: str | None = None,
        discover: bool = False,
    ) -> ProjectListResponse:
        if caller_scope_filter is not None:
            effective_scope = _enforce_scope(caller_scope_filter)
            return resolved.list_projects(caller_scope_filter=effective_scope)
        policy = policy_provider.get()
        if policy.mode == "api_key":
            _require_authenticated()
            principal = get_current_principal()
            assert principal is not None
            if hasattr(resolved, "list_authorized_projects"):
                return resolved.list_authorized_projects(principal)
            effective_scope = _enforce_scope("public")
            return resolved.list_projects(caller_scope_filter=effective_scope)
        if discover and hasattr(resolved, "list_authorized_projects"):
            return resolved.list_authorized_projects(ANONYMOUS_PRINCIPAL)
        return resolved.list_projects(caller_scope_filter="public")

    @app.get(
        "/api/v1/projects/{project_code}/snapshot",
        response_model=ProjectAnalysisSnapshot,
    )
    def project_snapshot(
        project_code: str,
        caller_scope_filter: str = "public",
    ) -> ProjectAnalysisSnapshot | JSONResponse:
        effective_scope = _enforce_scope(caller_scope_filter)
        policy = policy_provider.get()
        if policy.mode == "api_key":
            try:
                enforce_project_code_scope(policy, get_current_principal(), project_code)
            except ValueError:
                return JSONResponse(
                    status_code=404,
                    content={"detail": "not_found_or_out_of_scope"},
                )
        found = resolved.get_project_snapshot(
            project_code,
            caller_scope_filter=effective_scope,
        )
        if found is None:
            return JSONResponse(
                status_code=404,
                content={"detail": "not_found_or_out_of_scope"},
            )
        return found

    @app.post(
        "/api/v1/projects/{project_code}/advise",
        response_model=ExperimentAdviseResult,
    )
    def project_advise(
        project_code: str,
        body: ExperimentAdviseRequest,
    ) -> ExperimentAdviseResult | JSONResponse:
        effective_scope = _enforce_scope(body.caller_scope_filter)
        policy = policy_provider.get()
        if policy.mode == "api_key":
            try:
                enforce_project_code_scope(policy, get_current_principal(), project_code)
            except ValueError:
                return JSONResponse(
                    status_code=404,
                    content={"detail": "not_found_or_out_of_scope"},
                )
        if effective_scope != body.caller_scope_filter:
            body = body.model_copy(update={"caller_scope_filter": effective_scope})
        if body.include_literature and policy.mode == "api_key":
            try:
                _enforce_scope("public")
            except GatewayAuthError:
                body = body.model_copy(update={"include_literature": False})
        found = resolved.advise_next_experiment(project_code, body)
        if found is None:
            return JSONResponse(
                status_code=404,
                content={"detail": "not_found_or_out_of_scope"},
            )
        return found

    @app.get("/api/v1/catalog/overview", response_model=CatalogOverviewResponse)
    def catalog_overview(
        caller_scope_filter: str = Query(default="public", max_length=100),
    ) -> CatalogOverviewResponse:
        if "\x00" in caller_scope_filter:
            raise HTTPException(
                status_code=422,
                detail="caller_scope_filter must not contain NUL bytes",
            )
        effective_scope = _enforce_scope(caller_scope_filter)
        capabilities = CatalogCapabilities(
            mcp_http_enabled=bool(enable_mcp_http),
            mcp_endpoint="/mcp",
            openai_compat_enabled=bool(enable_openai_compat),
            auth_mode=policy_provider.get().mode,
        )
        resolved_db_name = ui_db_name if ui_db_name is not None else _ui_database_name()
        return resolved.get_catalog_overview(
            caller_scope_filter=effective_scope,
            profile=ui_profile or "v1",
            db_name=resolved_db_name,
            collection_name=ui_collection_name or "polymer_knowledge_chunks",
            capabilities=capabilities,
        )

    @app.get("/api/v1/catalog/documents", response_model=CatalogDocumentsResponse)
    def catalog_documents(
        caller_scope_filter: str = Query(default="public", max_length=100),
        polymer_family: str | None = Query(default=None, max_length=100),
        doc_type: str | None = Query(default=None, max_length=100),
        q: str | None = Query(default=None, max_length=256),
        latest_only: bool = True,
        limit: int = Query(default=20, ge=1, le=100),
        offset: int = Query(default=0, ge=0, le=1_000_000),
    ) -> CatalogDocumentsResponse:
        for field_name, field_val in (
            ("caller_scope_filter", caller_scope_filter),
            ("polymer_family", polymer_family),
            ("doc_type", doc_type),
            ("q", q),
        ):
            if field_val is not None and "\x00" in field_val:
                raise HTTPException(
                    status_code=422,
                    detail=f"{field_name} must not contain NUL bytes",
                )
        effective_scope = _enforce_scope(caller_scope_filter)
        return resolved.list_catalog_documents(
            caller_scope_filter=effective_scope,
            polymer_family=polymer_family,
            doc_type=doc_type,
            q=q,
            latest_only=latest_only,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/v1/catalog/grades", response_model=CatalogGradesResponse)
    def catalog_grades(
        caller_scope_filter: str = Query(default="public", max_length=100),
        polymer_family: str | None = Query(default=None, max_length=100),
        manufacturer: str | None = Query(default=None, max_length=100),
        has_manufacturer: bool | None = Query(default=None),
        q: str | None = Query(default=None, max_length=256),
        limit: int = Query(default=20, ge=1, le=100),
        offset: int = Query(default=0, ge=0, le=1_000_000),
    ) -> CatalogGradesResponse:
        for field_name, field_val in (
            ("caller_scope_filter", caller_scope_filter),
            ("polymer_family", polymer_family),
            ("manufacturer", manufacturer),
            ("q", q),
        ):
            if field_val is not None and "\x00" in field_val:
                raise HTTPException(
                    status_code=422,
                    detail=f"{field_name} must not contain NUL bytes",
                )
        effective_scope = _enforce_scope(caller_scope_filter)
        extra_kwargs: dict[str, Any] = {}
        if has_manufacturer is not None:
            extra_kwargs["has_manufacturer"] = has_manufacturer
        return resolved.list_catalog_grades(
            caller_scope_filter=effective_scope,
            polymer_family=polymer_family,
            manufacturer=manufacturer,
            q=q,
            limit=limit,
            offset=offset,
            **extra_kwargs,
        )

    app.include_router(
        create_streaming_router(
            resolved,
            enforce_scope=_enforce_scope,
        )
    )
    app.include_router(
        create_workflows_router(
            resolved,
            policy_provider=policy_provider,
            require_authenticated=_require_authenticated,
            enforce_scope=_enforce_scope,
            ui_db_name=ui_db_name,
        )
    )
    app.include_router(
        create_wave6d_router(
            resolved,
            policy_provider=policy_provider,
            require_authenticated=_require_authenticated,
            enforce_scope=_enforce_scope,
        )
    )
    app.include_router(
        create_portal_extras_router(
            resolved,
            policy_provider=policy_provider,
            require_authenticated=_require_authenticated,
            enforce_scope=_enforce_scope,
            ui_db_name=ui_db_name,
        )
    )
    app.include_router(
        create_document_upload_router(
            resolved,
            policy_provider=policy_provider,
            require_authenticated=_require_authenticated,
            enforce_scope=_enforce_scope,
            job_manager=upload_manager,
        )
    )

    if enable_openai_compat:
        from polymer_kb.api.openai_compat import create_openai_compat_router

        app.include_router(
            create_openai_compat_router(
                resolved,
                require_authenticated=_require_authenticated,
                enforce_scope=_enforce_scope,
                metrics_registry=resolved_metrics,
            )
        )

    def _render_legacy_console() -> HTMLResponse:
        return HTMLResponse(
            render_web_ui_html(
                active_profile=ui_profile or "v1",
                db_name=ui_db_name or _ui_database_name(),
                collection_name=ui_collection_name or "polymer_knowledge_chunks",
                default_verify_answer=resolved.default_verify_answer,
            )
        )

    def _serve_spa_entry() -> Response:
        index_path = _resolve_spa_index(resolved_web_dist)
        if index_path is not None:
            return FileResponse(
                index_path,
                media_type="text/html; charset=utf-8",
                headers={"Cache-Control": "no-cache"},
            )
        return _render_legacy_console()

    @app.api_route("/", methods=["GET", "HEAD"], response_model=None, include_in_schema=False)
    def web_console() -> Response:
        """Browser portal SPA shell with fallback to the legacy inline Q&A console."""

        return _serve_spa_entry()

    @app.api_route("/explorer", methods=["GET", "HEAD"], response_model=None, include_in_schema=False)
    def spa_explorer() -> Response:
        return _serve_spa_entry()

    @app.api_route("/workbench", methods=["GET", "HEAD"], response_model=None, include_in_schema=False)
    def spa_workbench() -> Response:
        return _serve_spa_entry()

    @app.api_route("/catalog", methods=["GET", "HEAD"], response_model=None, include_in_schema=False)
    def spa_catalog() -> Response:
        return _serve_spa_entry()

    @app.api_route("/integrations", methods=["GET", "HEAD"], response_model=None, include_in_schema=False)
    def spa_integrations() -> Response:
        return _serve_spa_entry()

    @app.api_route(
        "/assets/{asset_path:path}",
        methods=["GET", "HEAD"],
        response_model=None,
        include_in_schema=False,
    )
    def spa_asset(asset_path: str) -> Response:
        if resolved_web_dist is None:
            raise HTTPException(status_code=404, detail="not_found")
        if (
            not asset_path
            or asset_path.startswith("/")
            or "\x00" in asset_path
            or "\\" in asset_path
            or any(part in {"", ".", ".."} for part in asset_path.split("/"))
        ):
            raise HTTPException(status_code=404, detail="not_found")
        dist_root = resolved_web_dist.resolve()
        assets_root = (resolved_web_dist / "assets").resolve()
        if not assets_root.is_dir() or not assets_root.is_relative_to(dist_root):
            raise HTTPException(status_code=404, detail="not_found")
        target = (assets_root / asset_path).resolve()
        if not target.is_relative_to(assets_root) or not target.is_file():
            raise HTTPException(status_code=404, detail="not_found")
        return FileResponse(
            target,
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    return app


app = create_app(web_dist_dir=_DEFAULT_WEB_DIST_DIR)


__all__ = ["app", "create_app"]
