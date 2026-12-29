"""Four thin FastMCP tools over ``PolymerKBService``.

Importing this module does not open PostgreSQL or Milvus. The default
service builds a retriever on the first retrieval call. ``python -m
polymer_kb.mcp.server`` serves the tools on stdio by default, or on
streamable HTTP when ``--transport http`` is supplied.
"""

from __future__ import annotations

import argparse
import inspect
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal

import uvicorn
from fastmcp import FastMCP

from polymer_kb.api.auth import (
    AuthPolicy,
    GatewayAuthError,
    LazyAuthPolicy,
    enforce_current_scope,
    get_current_principal,
    validate_public_bind_policy,
)
from polymer_kb.api.schemas import (
    EvidenceSourceResponse,
    LiteratureSearchRequest,
    LiteratureSearchResponse,
    ResolveEntityResponse,
)
from polymer_kb.api.service import PolymerKBService
from polymer_kb.config import get_settings
from polymer_kb.query.models import (
    GatedQueryResult,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)
from polymer_kb.runtime import (
    PROFILES,
    build_runtime,
    redact_secrets,
    resolve_profile_target,
)

DocTypeName = Literal["TDS", "PAPER", "PATENT", "LAB_EXPERIMENT", "PROJECT_REPORT"]
TrustLevelName = Literal["model_extracted", "expert_verified"]


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())


def create_mcp_server(
    service: PolymerKBService | None = None,
    *,
    auth_policy: AuthPolicy | LazyAuthPolicy | Callable[[], AuthPolicy | None] | None = None,
) -> FastMCP:
    """Register the four PRD tools. Pass ``service`` in tests.

    When ``auth_policy`` is provided and its mode is not ``"none"``, tool
    invocations enforce authentication context and caller scope as defense in
    depth before delegating to ``PolymerKBService``.
    """

    resolved = service if service is not None else PolymerKBService()
    mcp = FastMCP(
        "polymer-kb",
        instructions=(
            "Resolve polymer grades, query gated properties, search literature, "
            "and open one evidence block."
        ),
    )

    def _resolve_policy() -> AuthPolicy | None:
        if auth_policy is None:
            return None
        if isinstance(auth_policy, LazyAuthPolicy):
            return auth_policy.get()
        if callable(auth_policy):
            return auth_policy()
        return auth_policy

    def _require_principal() -> None:
        policy = _resolve_policy()
        if policy is None or policy.mode == "none":
            return
        principal = get_current_principal()
        if principal is None or not principal.authenticated:
            raise PermissionError("Missing authentication context.")

    def _enforce_scope(scope: str) -> str:
        policy = _resolve_policy()
        if policy is None or policy.mode == "none":
            return scope
        try:
            return enforce_current_scope(policy, scope)
        except GatewayAuthError as exc:
            raise PermissionError(exc.message) from exc

    @mcp.tool
    def resolve_material_entity(
        query: str,
        polymer_family: str | None = None,
        manufacturer: str | None = None,
        limit: int = 10,
        caller_scope_filter: str = "public",
    ) -> ResolveEntityResponse:
        """Resolve a grade by canonical name, approved alias, or exact token."""

        _require_principal()
        effective_scope = _enforce_scope(caller_scope_filter)
        if _accepts_kwarg(resolved.resolve_material_entity, "caller_scope_filter"):
            return resolved.resolve_material_entity(
                query,
                polymer_family=polymer_family,
                manufacturer=manufacturer,
                limit=limit,
                caller_scope_filter=effective_scope,
            )
        policy = _resolve_policy()
        if policy is not None and policy.mode == "api_key" and effective_scope != "public":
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

    @mcp.tool
    def query_structured_properties(
        predicates: list[PropertyPredicate],
        grade: str | None = None,
        polymer_family: str | None = None,
        manufacturer: str | None = None,
        allow_cross_doc_join: bool = False,
        caller_scope_filter: str = "public",
        min_trust_level: TrustLevelName | None = None,
    ) -> GatedQueryResult:
        """Query gated properties. The body is one MultiPropertyFilterQuery."""

        effective_scope = _enforce_scope(caller_scope_filter)
        structured = MultiPropertyFilterQuery(
            predicates=predicates,
            grade=grade,
            polymer_family=polymer_family,
            manufacturer=manufacturer,
            allow_cross_doc_join=allow_cross_doc_join,
            caller_scope_filter=effective_scope,
            min_trust_level=min_trust_level,
        )
        return resolved.query_structured_properties(structured)

    @mcp.tool
    def search_literature_evidence(
        query: str,
        caller_scope_filter: str = "public",
        polymer_family: str | None = None,
        doc_type: DocTypeName | None = None,
        grade: str | None = None,
        include_property_cards: bool = True,
        top_k: int = 5,
        allow_taxonomy_analogy: bool = False,
    ) -> LiteratureSearchResponse:
        """Search Mode B literature. Raw table numbers stay unverified."""

        effective_scope = _enforce_scope(caller_scope_filter)
        request = LiteratureSearchRequest(
            query=query,
            caller_scope_filter=effective_scope,
            polymer_family=polymer_family,
            doc_type=doc_type,
            grade=grade,
            include_property_cards=include_property_cards,
            top_k=top_k,
            allow_taxonomy_analogy=allow_taxonomy_analogy,
        )
        return resolved.search_literature_evidence(request)

    @mcp.tool
    def get_evidence_source(
        block_id: str,
        prop_id: str | None = None,
        caller_scope_filter: str = "public",
    ) -> EvidenceSourceResponse:
        """Open one block in the caller scope, with a fact or an audit row."""

        effective_scope = _enforce_scope(caller_scope_filter)
        return resolved.get_evidence_source(
            block_id,
            prop_id=prop_id,
            caller_scope_filter=effective_scope,
        )

    return mcp


def create_mcp_http_app(
    service: PolymerKBService,
    *,
    auth_policy: AuthPolicy | LazyAuthPolicy | Callable[[], AuthPolicy | None] | None = None,
    stateless_http: bool = True,
    path: str = "/",
    include_governance_middleware: bool = True,
    governance_middleware_kwargs: Mapping[str, Any] | None = None,
    _server: Any | None = None,
) -> Any:
    """Build a mountable Streamable HTTP Starlette app for the four MCP tools.

    When ``include_governance_middleware=True`` (standalone HTTP default),
    mounts ``GatewayGovernanceMiddleware`` using explicit
    ``governance_middleware_kwargs`` without calling ``get_settings()``.
    Callers that already wrap the app with ``install_gateway_middleware``
    (such as ``polymer_kb.api.app.create_app``) must pass
    ``include_governance_middleware=False`` to avoid double middleware.
    """

    if _server is not None:
        server = _server
    else:
        server_params = inspect.signature(create_mcp_server).parameters
        accepts_auth = "auth_policy" in server_params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in server_params.values()
        )
        if accepts_auth and auth_policy is not None:
            server = create_mcp_server(service, auth_policy=auth_policy)
        else:
            server = create_mcp_server(service)

    http_app_kwargs: dict[str, Any] = {
        "path": path,
        "transport": "streamable-http",
    }
    http_app_params = inspect.signature(server.http_app).parameters
    if "stateless_http" in http_app_params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in http_app_params.values()
    ):
        http_app_kwargs["stateless_http"] = stateless_http
    http_app = server.http_app(**http_app_kwargs)

    if include_governance_middleware:
        from polymer_kb.api.middleware import GatewayGovernanceMiddleware

        mw_candidates: dict[str, Any] = dict(governance_middleware_kwargs or {})
        if auth_policy is not None and "auth_policy" not in mw_candidates:
            mw_candidates["auth_policy"] = auth_policy
        mw_params = inspect.signature(GatewayGovernanceMiddleware.__init__).parameters
        mw_has_var_kw = any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in mw_params.values()
        )
        mw_kwargs = {
            key: value
            for key, value in mw_candidates.items()
            if mw_has_var_kw or key in mw_params
        }
        http_app.add_middleware(GatewayGovernanceMiddleware, **mw_kwargs)

    return http_app


mcp = create_mcp_server()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polymer_kb.mcp.server",
        description="Serve the four polymer-kb FastMCP tools over stdio or streamable HTTP.",
    )
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--path", default="/mcp")
    parser.add_argument(
        "--auth-mode",
        choices=("none", "api_key"),
        default=None,
        help="Gateway auth mode for HTTP transport (defaults to GATEWAY_AUTH_MODE).",
    )
    parser.add_argument(
        "--allow-insecure-public",
        action="store_true",
        help="Allow non-loopback HTTP bind with auth_mode=none.",
    )
    parser.add_argument("--profile", choices=PROFILES, default="v1")
    parser.add_argument("--db-name", default=None)
    parser.add_argument("--collection", default=None)
    parser.add_argument(
        "--direct",
        action="store_true",
        help="Ignore HTTP(S)_PROXY (trust_env=False) for domestic endpoints.",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Disable Mode B stage-2 answer verification.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Serve the four tools on stdio (default) or streamable HTTP."""

    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except argparse.ArgumentError as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2
    except SystemExit as exc:
        code = exc.code
        if code is None or code == 0:
            return 0
        return code if isinstance(code, int) else 2

    is_default_stdio = (
        args.transport == "stdio"
        and args.profile == "v1"
        and args.db_name is None
        and args.collection is None
        and not args.direct
        and not args.no_verify
        and args.auth_mode is None
        and not args.allow_insecure_public
    )
    if is_default_stdio:
        try:
            mcp.run(transport="stdio")
            return 0
        except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
            print(redact_secrets(f"{type(exc).__name__}: {exc}"), file=sys.stderr)
            return 1

    try:
        target = resolve_profile_target(
            profile=args.profile,
            db_name=args.db_name,
            collection=args.collection,
        )
    except ValueError as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2

    auth_policy: AuthPolicy | None = None
    settings: Any = None
    if args.transport == "http":
        settings = get_settings()
        effective_auth_mode = args.auth_mode or getattr(settings, "gateway_auth_mode", "none")
        allow_insecure = bool(
            args.allow_insecure_public
            or getattr(settings, "gateway_allow_insecure_public_bind", False)
        )
        try:
            auth_policy = AuthPolicy.from_settings(settings, auth_mode=effective_auth_mode)
            validate_public_bind_policy(
                host=args.host,
                auth_mode=effective_auth_mode,
                allow_insecure_public_bind=allow_insecure,
                database_url=getattr(settings, "database_url", None),
                pg_password=getattr(settings, "pg_password", None),
                deployment_profile=getattr(
                    settings, "gateway_deployment_profile", "local_dev"
                ),
                has_auth_credentials=bool(auth_policy.has_credentials),
                trusted_proxies=getattr(settings, "gateway_trusted_proxies", None),
                minio_secret_key=getattr(settings, "minio_secret_key", None),
                redis_url=getattr(settings, "gateway_redis_url", None),
                redis_require_tls=getattr(settings, "gateway_redis_require_tls", True),
                workers=getattr(settings, "gateway_workers", None),
            )
            if (
                getattr(settings, "gateway_deployment_profile", "local_dev") == "production"
                and callable(getattr(settings, "validate_pg_connection_budget", None))
            ):
                settings.validate_pg_connection_budget()
        except ValueError as exc:
            print(redact_secrets(str(exc)), file=sys.stderr)
            return 2

    handle = None
    try:
        handle = build_runtime(
            target,
            direct=bool(args.direct),
            enable_verification=not args.no_verify,
        )
        server_params = inspect.signature(create_mcp_server).parameters
        accepts_auth = "auth_policy" in server_params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in server_params.values()
        )
        if accepts_auth and auth_policy is not None:
            server = create_mcp_server(handle.service, auth_policy=auth_policy)
        else:
            server = create_mcp_server(handle.service)
        if args.transport == "http":
            stateless_http = bool(getattr(settings, "gateway_mcp_stateless_http", True))
            if hasattr(server, "http_app") and callable(server.http_app):
                mw_kwargs: dict[str, Any] = {
                    "auth_policy": auth_policy,
                    "cors_origins": getattr(settings, "cors_origins_list", ()),
                    "max_concurrent_llm": getattr(settings, "gateway_max_concurrent_llm", 12),
                    "llm_queue_timeout_s": getattr(settings, "gateway_llm_queue_timeout_s", 15.0),
                    "llm_rate_limit_per_min": getattr(
                        settings, "gateway_llm_rate_limit_per_min", 0
                    ),
                    "llm_rate_limit_burst": getattr(settings, "gateway_llm_rate_limit_burst", 0),
                    "trusted_proxies": getattr(settings, "gateway_trusted_proxies", ""),
                    "redis_url": getattr(settings, "gateway_redis_url", ""),
                    "audit_log_enabled": getattr(settings, "gateway_audit_log_enabled", True),
                }
                http_app = create_mcp_http_app(
                    handle.service,
                    auth_policy=auth_policy,
                    stateless_http=stateless_http,
                    path=args.path,
                    include_governance_middleware=True,
                    governance_middleware_kwargs=mw_kwargs,
                    _server=server,
                )
                uvicorn.run(http_app, host=args.host, port=args.port)
            else:
                run_kwargs: dict[str, Any] = {
                    "transport": "streamable-http",
                    "host": args.host,
                    "port": args.port,
                    "path": args.path,
                }
                run_params = inspect.signature(server.run).parameters
                if "stateless_http" in run_params or any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in run_params.values()
                ):
                    run_kwargs["stateless_http"] = stateless_http
                server.run(**run_kwargs)
        else:
            server.run(transport="stdio")
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
        print(redact_secrets(f"{type(exc).__name__}: {exc}"), file=sys.stderr)
        return 1
    finally:
        if handle is not None:
            try:
                handle.close()
            except Exception as exc:  # noqa: BLE001 - closing must not hide result
                print(redact_secrets(f"{type(exc).__name__}: {exc}"), file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["create_mcp_http_app", "create_mcp_server", "main", "mcp"]
