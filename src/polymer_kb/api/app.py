"""FastAPI transport over ``PolymerKBService``.

``create_app()`` and the module-level ``app`` do not open PostgreSQL or
Milvus. The default service builds a retriever on the first retrieval call.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import math
import re
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.routing import APIRoute, RouteContext, iter_route_contexts

from polymer_kb.api.auth import (
    ANONYMOUS_PRINCIPAL,
    AuthPolicy,
    GatewayAuthError,
    LazyAuthPolicy,
    enforce_current_scope,
    enforce_project_code_scope,
    get_current_principal,
    get_current_request_id,
    is_loopback_host,
)
from polymer_kb.api.document_upload import (
    _is_frozen_v1_target_db,
    cleanup_orphan_upload_dirs,
    create_document_upload_router,
    create_upload_job_manager_for_service,
)
from polymer_kb.api.lifecycle import create_lifecycle_router
from polymer_kb.api.metrics import (
    PROMETHEUS_CONTENT_TYPE,
    GatewayMetricsRegistry,
    attach_dashscope_usage_observer,
    attach_milvus_metrics_observer,
    get_metrics_registry,
)
from polymer_kb.api.middleware import error_envelope, install_gateway_middleware
from polymer_kb.api.portal_extras import create_portal_extras_router
from polymer_kb.api.schemas import (
    AnswerRequest,
    AnswerResponse,
    AuthMeResponse,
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
    OidcBrowserConfigResponse,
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
from polymer_kb.api.workflows import _extract_dbname_from_dsn, create_workflows_router
from polymer_kb.query.models import GatedQueryResult, MultiPropertyFilterQuery

_DEFAULT_WEB_DIST_DIR = Path(__file__).resolve().parents[3] / "web" / "dist"
_OPENAPI_FULL_EXCLUDED_PATHS: frozenset[str] = frozenset(
    {
        "/openapi-full.json",
        "/docs-full",
        "/",
        "/explorer",
        "/catalog",
        "/integrations",
        "/workbench",
        "/favicon.ico",
        "/assets/{asset_path:path}",
    }
)
_logger = logging.getLogger(__name__)
_OUTBOX_STATUS_METRICS_SQL = """
SELECT status, COUNT(*)::int AS cnt
FROM milvus_sync_outbox
WHERE status IN ('pending', 'failed')
GROUP BY status
"""


_OIDC_SCOPE_SPLIT_RE = re.compile(r"[\s,]+")


def _safe_get_setting(attr: str, default: Any) -> Any:
    try:
        from polymer_kb.config import get_settings

        return getattr(get_settings(), attr, default)
    except Exception:  # noqa: BLE001 - keep startup/tests resilient
        return default


def _validate_oidc_browser_url(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return None
    try:
        parsed = urlsplit(cleaned)
        _ = parsed.port
    except ValueError:
        return None
    hostname = (parsed.hostname or "").strip()
    if not hostname or parsed.username is not None or parsed.password is not None:
        return None
    if parsed.fragment:
        return None
    scheme = parsed.scheme.lower()
    if scheme == "https":
        return cleaned
    if scheme == "http" and is_loopback_host(hostname):
        return cleaned
    return None


def _validate_oidc_browser_redirect_path(raw: Any) -> str | None:
    if raw is None:
        return "/"
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return "/"
    if (
        not cleaned.startswith("/")
        or cleaned.startswith("//")
        or "\\" in cleaned
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
    ):
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme or parsed.netloc:
        return None
    return cleaned


def _build_oidc_browser_config() -> OidcBrowserConfigResponse:
    raw_auth = _safe_get_setting("gateway_oidc_browser_authorize_url", "")
    raw_token = _safe_get_setting("gateway_oidc_browser_token_url", "")
    raw_client = _safe_get_setting("gateway_oidc_browser_client_id", "")
    raw_scopes = _safe_get_setting("gateway_oidc_browser_scopes", "openid profile email")
    raw_redirect = _safe_get_setting("gateway_oidc_browser_redirect_path", "/")

    auth_url = _validate_oidc_browser_url(raw_auth)
    token_url = _validate_oidc_browser_url(raw_token)
    client_id = raw_client.strip() if isinstance(raw_client, str) else ""
    redirect_path = _validate_oidc_browser_redirect_path(raw_redirect)

    if (
        not auth_url
        or not token_url
        or not client_id
        or redirect_path is None
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in client_id)
    ):
        return OidcBrowserConfigResponse(enabled=False)

    scopes: list[str] = []
    seen: set[str] = set()
    if isinstance(raw_scopes, str):
        for part in _OIDC_SCOPE_SPLIT_RE.split(raw_scopes.strip()):
            token = part.strip()
            if token and token not in seen:
                seen.add(token)
                scopes.append(token)
    if not scopes:
        scopes = ["openid", "profile", "email"]

    return OidcBrowserConfigResponse(
        enabled=True,
        authorization_endpoint=auth_url,
        token_endpoint=token_url,
        client_id=client_id,
        scopes=scopes,
        redirect_path=redirect_path,
        pkce_method="S256",
    )


def _is_service_frozen_db(service: Any, ui_db_name: str | None = None) -> bool:
    raw_url = getattr(service, "_database_url", None)
    if isinstance(raw_url, str) and raw_url.strip():
        return _is_frozen_v1_target_db(_extract_dbname_from_dsn(raw_url))
    if isinstance(ui_db_name, str) and ui_db_name.strip():
        return _is_frozen_v1_target_db(ui_db_name)
    return False


def _build_outbox_metrics_provider(
    service: Any,
    *,
    ui_db_name: str | None = None,
) -> Callable[[], dict[str, int]]:
    def _provider() -> dict[str, int]:
        if getattr(service, "_conn", None) is not None:
            return {}
        raw_url = getattr(service, "_database_url", None)
        if not isinstance(raw_url, str) or not raw_url.strip():
            return {}
        if _is_service_frozen_db(service, ui_db_name=ui_db_name):
            return {}
        try:
            from polymer_kb.db.connection import connect

            counts: dict[str, int] = {"pending": 0, "failed": 0}
            with connect(raw_url) as conn:
                try:
                    with conn.cursor() as cur:
                        cur.execute(_OUTBOX_STATUS_METRICS_SQL)
                        rows = cur.fetchall() or []
                        for row in rows:
                            if isinstance(row, dict):
                                st = str(row.get("status") or "")
                                cnt = int(row.get("cnt") or 0)
                            elif isinstance(row, (tuple, list)) and len(row) >= 2:
                                st = str(row[0] or "")
                                cnt = int(row[1] or 0)
                            else:
                                continue
                            if st in counts:
                                counts[st] = max(0, cnt)
                finally:
                    if not bool(getattr(conn, "autocommit", False)):
                        with suppress(Exception):
                            conn.rollback()
            return counts
        except Exception:  # noqa: BLE001 - /metrics must never fail on transient DB errors
            return {}

    return _provider


def _run_outbox_sync_once(service: Any, *, ui_db_name: str | None = None) -> int:
    if _is_service_frozen_db(service, ui_db_name=ui_db_name):
        return 0
    raw_url = getattr(service, "_database_url", None)
    if not isinstance(raw_url, str) or not raw_url.strip():
        return 0
    retriever = getattr(service, "_retriever", None)
    if retriever is None and getattr(service, "_conn", None) is None:
        ensure_fn = (
            getattr(service, "_ensure_retriever", None)
            or getattr(service, "_get_retriever", None)
            or getattr(service, "_require_retriever", None)
        )
        if callable(ensure_fn):
            retriever = ensure_fn()
    index_store = getattr(retriever, "index_store", None) if retriever is not None else None
    embed_fn = getattr(retriever, "embed_fn", None) if retriever is not None else None
    if index_store is None or not callable(embed_fn):
        return 0
    from polymer_kb.sync.worker import MilvusSyncWorker

    worker = MilvusSyncWorker(
        database_url=raw_url,
        index_store=index_store,
        embed_fn=embed_fn,
    )
    summary = worker.run_once(max_chunks=32)
    return int(getattr(summary, "claimed_chunks", 0) or 0)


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
    audit_log_per_worker: bool | None = None,
    mcp_stateless_http: bool = True,
    web_dist_dir: Path | str | None = None,
    probe_token: str | None = None,
    probe_allow_cidrs: str | Sequence[str] | None = None,
    metrics_token: str | None = None,
    feedback_rate_limit_per_min: int | None = None,
    upload_reap_interval_s: float | None = None,
    upload_shutdown_timeout_s: float | None = None,
    outbox_bg_sync_enabled: bool | None = None,
    outbox_bg_sync_interval_s: float | None = None,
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
            include_governance_middleware=False,
        )

    upload_manager = create_upload_job_manager_for_service(resolved)

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
        if _safe_get_setting("gateway_deployment_profile", "local_dev") == "production":
            from polymer_kb.config import get_settings

            get_settings().validate_pg_connection_budget()

        stop_event = asyncio.Event()
        reaper_task: asyncio.Task[None] | None = None
        outbox_task: asyncio.Task[None] | None = None
        bg_in_flight: set[asyncio.Future[Any]] = set()

        def _on_bg_done(fut: asyncio.Future[Any]) -> None:
            bg_in_flight.discard(fut)
            if not fut.cancelled():
                with suppress(BaseException):
                    fut.exception()

        async def _run_bg_thread(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            fut = asyncio.ensure_future(asyncio.to_thread(fn, *args, **kwargs))
            bg_in_flight.add(fut)
            fut.add_done_callback(_on_bg_done)
            return await asyncio.shield(fut)

        async def _reaper_loop(interval_s: float) -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
                    break
                except TimeoutError:
                    pass
                if stop_event.is_set():
                    break
                try:
                    await _run_bg_thread(upload_manager.reap_stale_jobs)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - keep reaper loop alive
                    _logger.warning("Background upload job reaper failed: %s", type(exc).__name__)

        async def _outbox_sync_loop(interval_s: float) -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
                    break
                except TimeoutError:
                    pass
                if stop_event.is_set():
                    break
                try:
                    await _run_bg_thread(_run_outbox_sync_once, resolved, ui_db_name=ui_db_name)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - keep background sync alive
                    _logger.warning("Background outbox sync iteration failed: %s", type(exc).__name__)

        async with AsyncExitStack() as stack:
            if mcp_http_app is not None:
                await stack.enter_async_context(mcp_http_app.lifespan(fastapi_app))

            # 1) Best-effort cleanup of orphan _uploads/ dirs (never creates directories)
            raw_cache_dir = _safe_get_setting("parsed_cache_dir", None)
            if raw_cache_dir is not None:
                with suppress(Exception):
                    cache_root = Path(raw_cache_dir)
                    uploads_dir = cache_root / "_uploads"
                    if uploads_dir.is_dir():
                        def _has_aged_dir(target: Path, min_age_s: float = 600.0) -> bool:
                            import time as _time

                            now_ts = _time.time()
                            for entry in target.iterdir():
                                try:
                                    if entry.is_symlink() or not entry.is_dir():
                                        continue
                                    if (now_ts - entry.stat(follow_symlinks=False).st_mtime) >= min_age_s:
                                        return True
                                except OSError:
                                    continue
                            return False

                        if await asyncio.to_thread(_has_aged_dir, uploads_dir):
                            cluster_active = await asyncio.to_thread(
                                upload_manager.active_cluster_job_ids
                            )
                            if cluster_active is not None:
                                await asyncio.to_thread(
                                    cleanup_orphan_upload_dirs,
                                    cache_root,
                                    active_job_ids=cluster_active,
                                )

            # 2) Periodic stale upload job reaper (only with active non-frozen PG persistence)
            eff_reap_interval = (
                float(upload_reap_interval_s)
                if upload_reap_interval_s is not None
                else float(_safe_get_setting("gateway_upload_reap_interval_s", 60.0) or 0.0)
            )
            if (
                math.isfinite(eff_reap_interval)
                and eff_reap_interval > 0
                and upload_manager._has_persistence()
                and not upload_manager._is_frozen_v1_dsn()
            ):
                reaper_task = asyncio.create_task(
                    _reaper_loop(eff_reap_interval),
                    name="polymer-kb-upload-reaper",
                )

            # 3) Optional background Outbox sync worker (non-frozen DB only)
            eff_bg_enabled = (
                bool(outbox_bg_sync_enabled)
                if outbox_bg_sync_enabled is not None
                else bool(_safe_get_setting("gateway_outbox_bg_sync_enabled", False))
            )
            eff_bg_interval = (
                float(outbox_bg_sync_interval_s)
                if outbox_bg_sync_interval_s is not None
                else float(_safe_get_setting("gateway_outbox_bg_sync_interval_s", 5.0) or 0.0)
            )
            if (
                eff_bg_enabled
                and math.isfinite(eff_bg_interval)
                and eff_bg_interval > 0
                and not _is_service_frozen_db(resolved, ui_db_name=ui_db_name)
            ):
                outbox_task = asyncio.create_task(
                    _outbox_sync_loop(eff_bg_interval),
                    name="polymer-kb-outbox-bg-sync",
                )

            try:
                yield
            finally:
                stop_event.set()
                for task in (reaper_task, outbox_task):
                    if task is not None:
                        task.cancel()
                        with suppress(asyncio.CancelledError):
                            await task
                eff_shutdown_timeout = (
                    float(upload_shutdown_timeout_s)
                    if upload_shutdown_timeout_s is not None
                    else float(_safe_get_setting("gateway_upload_shutdown_timeout_s", 15.0) or 15.0)
                )
                if bg_in_flight:
                    wait_bg_timeout = min(5.0, max(0.05, eff_shutdown_timeout))
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(*list(bg_in_flight), return_exceptions=True),
                            timeout=wait_bg_timeout,
                        )
                    except TimeoutError:
                        _logger.warning(
                            "Background reaper/outbox thread(s) did not finish within %.2fs; "
                            "continuing shutdown.",
                            wait_bg_timeout,
                        )
                await asyncio.to_thread(
                    upload_manager.shutdown,
                    wait=True,
                    cancel_futures=True,
                    timeout_s=eff_shutdown_timeout,
                )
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
    attach_milvus_metrics_observer(resolved_metrics)
    resolved_metrics.register_upload_metrics_provider(upload_manager.queue_metrics_snapshot)
    resolved_metrics.register_outbox_metrics_provider(
        _build_outbox_metrics_provider(resolved, ui_db_name=ui_db_name)
    )
    app.state.metrics_registry = resolved_metrics

    mw_kwargs: dict[str, Any] = {
        "auth_policy": policy_provider,
        "cors_origins": cors_origins,
        "max_concurrent_llm": max_concurrent_llm,
        "llm_queue_timeout_s": llm_queue_timeout_s,
        "max_queue_depth": max_queue_depth,
        "llm_rate_limit_per_min": llm_rate_limit_per_min,
        "llm_rate_limit_burst": llm_rate_limit_burst,
        "trusted_proxies": trusted_proxies,
        "redis_url": redis_url,
        "metrics_registry": resolved_metrics,
        "audit_log_enabled": audit_log_enabled,
    }
    for opt_name, opt_val in (
        ("probe_token", probe_token),
        ("probe_allow_cidrs", probe_allow_cidrs),
        ("metrics_token", metrics_token),
        ("feedback_rate_limit_per_min", feedback_rate_limit_per_min),
        ("audit_log_per_worker", audit_log_per_worker),
    ):
        if _accepts_kwarg(install_gateway_middleware, opt_name):
            mw_kwargs[opt_name] = opt_val

    install_gateway_middleware(app, **mw_kwargs)

    @app.get("/healthz", response_model=HealthResponse)
    def healthz() -> HealthResponse:
        return resolved.health()

    full_openapi_cache: dict[str, Any] | None = None

    @app.get("/openapi-full.json", include_in_schema=False)
    def openapi_full() -> JSONResponse:
        nonlocal full_openapi_cache
        _require_authenticated()
        if full_openapi_cache is None:
            cloned_routes: list[RouteContext] = []
            for route_ctx in iter_route_contexts(app.routes):
                original = route_ctx.original_route
                if not isinstance(original, APIRoute):
                    continue
                route_path = route_ctx.path or original.path
                if route_path in _OPENAPI_FULL_EXCLUDED_PATHS:
                    continue
                route_copy = copy.copy(original)
                route_copy.include_in_schema = True
                if route_path != route_copy.path:
                    route_copy.path = route_path
                cloned_routes.append(RouteContext(route=route_copy))
            full_openapi_cache = get_openapi(
                title=app.title,
                version=app.version,
                openapi_version=app.openapi_version,
                description=app.description,
                routes=cloned_routes,
            )
        return JSONResponse(content=full_openapi_cache)

    @app.get("/docs-full", include_in_schema=False)
    def docs_full() -> HTMLResponse:
        _require_authenticated()
        return get_swagger_ui_html(
            openapi_url="/openapi-full.json",
            title="Polymer-KB Full Commercial API Docs",
        )

    @app.get(
        "/api/v1/auth/oidc-config",
        response_model=OidcBrowserConfigResponse,
        include_in_schema=False,
    )
    def auth_oidc_config() -> OidcBrowserConfigResponse:
        """Non-sensitive browser OIDC Authorization Code + PKCE discovery endpoint."""

        return _build_oidc_browser_config()

    @app.get("/api/v1/auth/me", response_model=AuthMeResponse, include_in_schema=False)
    def auth_me() -> AuthMeResponse:
        _require_authenticated()
        policy = policy_provider.get()
        if policy.mode == "none":
            return AuthMeResponse(
                authenticated=False,
                auth_mode="none",
                caller_id="anonymous",
                role="admin",
                allowed_scopes=["*"],
                auth_method="none",
                can_write=True,
                can_admin=True,
            )
        principal = get_current_principal()
        if principal is None or not principal.authenticated:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Missing authentication context.")
        return AuthMeResponse(
            authenticated=True,
            auth_mode=policy.mode,
            caller_id=principal.caller_id,
            role=principal.role,
            allowed_scopes=sorted(principal.allowed_scopes),
            auth_method=principal.auth_method,
            can_write=principal.role in {"reviewer", "admin"},
            can_admin=principal.role == "admin",
        )

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        _require_authenticated()
        policy = policy_provider.get()
        if policy.mode == "api_key":
            principal = get_current_principal()
            if principal is None or principal.role != "admin":
                raise GatewayAuthError(
                    403,
                    "FORBIDDEN_ROLE",
                    "Admin role is required to access /metrics.",
                )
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
        create_lifecycle_router(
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
