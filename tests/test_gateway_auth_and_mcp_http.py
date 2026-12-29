"""Offline end-to-end tests for gateway auth, scope isolation, /mcp HTTP mount, and CLI serve."""

from __future__ import annotations

import asyncio
import json
import threading
import types
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError

import polymer_kb.cli as cli_mod
import polymer_kb.mcp.server as mcp_server_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import (
    ANONYMOUS_PRINCIPAL,
    CURRENT_PRINCIPAL,
    AuthPolicy,
    AuthPrincipal,
)
from polymer_kb.api.schemas import (
    AnswerResponse,
    EvidenceSourceResponse,
    HealthResponse,
    LiteratureSearchResponse,
    ProjectListResponse,
    ReadinessResponse,
    ResolveEntityResponse,
    RouteDecisionPayload,
    RoutedQueryResponse,
)
from polymer_kb.config import get_settings
from polymer_kb.mcp.server import create_mcp_server
from polymer_kb.query.models import GatedQueryResult

_REST_PATHS = {
    "/healthz",
    "/readyz",
    "/api/v1/entities/resolve",
    "/api/v1/query/properties",
    "/api/v1/query",
    "/api/v1/answer",
    "/api/v1/search/literature",
    "/api/v1/evidence/{block_id}",
    "/api/v1/documents/{doc_id}/revisions",
    "/api/v1/projects",
    "/api/v1/projects/{project_code}/snapshot",
    "/api/v1/projects/{project_code}/advise",
    "/api/v1/catalog/overview",
    "/api/v1/catalog/documents",
    "/api/v1/catalog/grades",
}

_EXPECTED_MCP_TOOLS = [
    "get_evidence_source",
    "query_structured_properties",
    "resolve_material_entity",
    "search_literature_evidence",
]

_KEY_PUBLIC = "pk-test-public-reader"
_KEY_ALPHA = "pk-test-project-alpha"


class _FakeGatewayService:
    """In-memory spy service implementing the subset used by REST and MCP tests."""

    default_verify_answer = True

    def __init__(self) -> None:
        self.resolve_calls: list[dict[str, Any]] = []
        self.evidence_calls: list[dict[str, Any]] = []
        self.query_prop_calls: list[Any] = []
        self.routed_query_calls: list[Any] = []
        self.answer_calls: list[Any] = []
        self.lit_calls: list[Any] = []
        self.revisions_calls: list[Any] = []
        self.project_calls: list[Any] = []
        self.snapshot_calls: list[Any] = []
        self.advise_calls: list[Any] = []
        self.close_calls = 0
        self.answer_hook: Any = None

    def health(self) -> HealthResponse:
        return HealthResponse(status="ok", service="polymer-kb")

    def readiness(self) -> ReadinessResponse:
        return ReadinessResponse(
            status="ready",
            postgres_ok=True,
            index_ok=True,
            retrieval_backend="pg_local_fallback",
            documents_ready=2,
            active_blocks=5,
            searchable_properties=3,
            outbox_pending=0,
        )

    def resolve_material_entity(
        self,
        query: str,
        *,
        polymer_family: str | None = None,
        manufacturer: str | None = None,
        limit: int = 10,
    ) -> ResolveEntityResponse:
        self.resolve_calls.append(
            {
                "query": query,
                "polymer_family": polymer_family,
                "manufacturer": manufacturer,
                "limit": limit,
            }
        )
        return ResolveEntityResponse(
            query=query,
            status="matched",
            match_count=1,
            matches=[],
        )

    def get_evidence_source(
        self,
        block_id: str,
        *,
        prop_id: str | None = None,
        caller_scope_filter: str = "public",
    ) -> EvidenceSourceResponse:
        self.evidence_calls.append(
            {
                "block_id": block_id,
                "prop_id": prop_id,
                "caller_scope_filter": caller_scope_filter,
            }
        )
        return EvidenceSourceResponse(
            found=True,
            block_id=block_id,
            doc_id="doc-1",
            file_name="sample.pdf",
            block_type="text",
            page_no=1,
            section_path="1.0",
            content_text=f"content:{block_id}:{caller_scope_filter}",
            scope_tag=caller_scope_filter,
        )

    def query_structured_properties(self, body: Any) -> GatedQueryResult:
        self.query_prop_calls.append(body)
        return GatedQueryResult(
            abstained=False,
            allow_cross_doc_join=False,
            cross_document_synthesis_warning=False,
            multi_source_values=False,
            multi_condition_bucket_warning=False,
            rows=[],
            allowed_block_ids=[],
            buckets=[],
        )

    def routed_query(self, body: Any) -> RoutedQueryResponse:
        self.routed_query_calls.append(body)
        return RoutedQueryResponse(
            query=body.query,
            route=RouteDecisionPayload(
                mode="B",
                triggered_mode_a=False,
                trigger_reasons=[],
                has_mechanism_intent=True,
                routing_enabled=True,
            ),
            abstained=False,
        )

    def answer_query(self, body: Any) -> AnswerResponse:
        self.answer_calls.append(body)
        if self.answer_hook is not None:
            self.answer_hook()
        route = RouteDecisionPayload(
            mode="B",
            triggered_mode_a=False,
            trigger_reasons=[],
            has_mechanism_intent=True,
            routing_enabled=True,
        )
        return AnswerResponse(
            query=body.query,
            route=route,
            abstained=False,
            answer_text="ok",
            citations=[],
            warnings=[],
            query_response=RoutedQueryResponse(query=body.query, route=route, abstained=False),
        )

    def search_literature_evidence(self, body: Any) -> LiteratureSearchResponse:
        self.lit_calls.append(body)
        return LiteratureSearchResponse(abstained=False, items=[])

    def get_document_revisions(
        self,
        doc_id: str,
        *,
        caller_scope_filter: str = "public",
    ) -> Any:
        self.revisions_calls.append((doc_id, caller_scope_filter))
        return None

    def list_projects(self, *, caller_scope_filter: str = "public") -> ProjectListResponse:
        self.project_calls.append(caller_scope_filter)
        return ProjectListResponse(projects=[])

    def get_project_snapshot(
        self,
        project_code: str,
        *,
        caller_scope_filter: str = "public",
    ) -> Any:
        self.snapshot_calls.append((project_code, caller_scope_filter))
        return None

    def advise_next_experiment(self, project_code: str, body: Any) -> Any:
        self.advise_calls.append((project_code, body))
        return None

    def close(self) -> None:
        self.close_calls += 1


def _api_key_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            _KEY_PUBLIC: AuthPrincipal(
                caller_id="reader_public",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
            _KEY_ALPHA: AuthPrincipal(
                caller_id="reader_alpha",
                role="reader",
                allowed_scopes=frozenset({"project:alpha"}),
                authenticated=True,
            ),
        },
    )


def _asgi_client_factory(app: Any) -> Any:
    def _factory(**kwargs: Any) -> httpx2.AsyncClient:
        kwargs.setdefault("timeout", httpx2.Timeout(30.0, read=30.0))
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            **kwargs,
        )

    return _factory


def _mcp_init_payload() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "pytest-probe", "version": "0.1"},
        },
    }


def _mcp_headers() -> dict[str, str]:
    return {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }


def test_single_port_mcp_no_307_and_shares_service_with_rest() -> None:
    service = _FakeGatewayService()
    app = create_app(
        service,  # type: ignore[arg-type]
        enable_mcp_http=True,
        auth_policy=AuthPolicy(mode="none"),
        mcp_stateless_http=True,
    )

    assert app.state.service is service
    assert app.state.mcp_http_enabled is True
    assert app.state.ui_profile == "v1"
    assert app.state.ui_collection_name == "polymer_knowledge_chunks"

    with TestClient(app) as client:
        # Both POST /mcp (no trailing slash) and POST /mcp/ must return 200 with NO 307 redirect.
        no_slash = client.post(
            "/mcp",
            json=_mcp_init_payload(),
            headers=_mcp_headers(),
            follow_redirects=False,
        )
        with_slash = client.post(
            "/mcp/",
            json=_mcp_init_payload(),
            headers=_mcp_headers(),
            follow_redirects=False,
        )
        assert no_slash.status_code == 200, no_slash.text
        assert with_slash.status_code == 200, with_slash.text

        rest_resp = client.get("/api/v1/entities/resolve", params={"query": "Zytel 70G33L"})
        assert rest_resp.status_code == 200
        assert rest_resp.json()["query"] == "Zytel 70G33L"

    async def _run_mcp_client() -> None:
        async with app.router.lifespan_context(app):
            transport = StreamableHttpTransport(
                "http://testserver/mcp",
                httpx_client_factory=_asgi_client_factory(app),
            )
            async with Client(transport) as mcp_client:
                tools = await mcp_client.list_tools()
                assert sorted(tool.name for tool in tools) == _EXPECTED_MCP_TOOLS

                res_entity = await mcp_client.call_tool(
                    "resolve_material_entity",
                    {"query": "Ultramid A3EG6"},
                )
                assert not res_entity.is_error
                assert res_entity.structured_content is not None
                assert res_entity.structured_content["query"] == "Ultramid A3EG6"

                res_ev = await mcp_client.call_tool(
                    "get_evidence_source",
                    {"block_id": "blk-42"},
                )
                assert not res_ev.is_error
                assert res_ev.structured_content is not None
                assert res_ev.structured_content["block_id"] == "blk-42"

    asyncio.run(_run_mcp_client())

    assert [call["query"] for call in service.resolve_calls] == [
        "Zytel 70G33L",
        "Ultramid A3EG6",
    ]
    assert service.evidence_calls == [
        {"block_id": "blk-42", "prop_id": None, "caller_scope_filter": "public"}
    ]


def test_auth_and_scope_enforced_across_rest_and_mcp_http() -> None:
    service = _FakeGatewayService()
    policy = _api_key_policy()
    app = create_app(
        service,  # type: ignore[arg-type]
        auth_policy=policy,
        enable_mcp_http=True,
        ui_db_name="polymer_kb",
        mcp_stateless_http=True,
    )

    with TestClient(app) as client:
        # Exempt endpoints stay open without API key; removed root SPA path is no longer exempt.
        assert client.get("/healthz").status_code == 200
        assert client.get("/").status_code == 401

        # Protected endpoints reject unauthenticated callers with unified envelope + X-Request-ID.
        for method, path in (
            ("GET", "/readyz"),
            ("GET", "/api/v1/entities/resolve?query=PA66"),
            ("POST", "/mcp"),
            ("POST", "/mcp/"),
        ):
            headers = _mcp_headers() if path.startswith("/mcp") else None
            payload = _mcp_init_payload() if path.startswith("/mcp") else None
            resp = client.request(
                method,
                path,
                json=payload,
                headers=headers,
                follow_redirects=False,
            )
            assert resp.status_code == 401, f"{method} {path} -> {resp.status_code}: {resp.text}"
            body = resp.json()
            assert body["error"]["code"] == "UNAUTHORIZED"
            assert resp.headers.get("x-request-id")
            assert body["error"]["request_id"] == resp.headers["x-request-id"]

        # REST scope checks for key A (public only).
        ev_ok = client.get(
            "/api/v1/evidence/blk-1",
            params={"caller_scope_filter": "public"},
            headers={"X-API-Key": _KEY_PUBLIC},
        )
        assert ev_ok.status_code == 200
        assert ev_ok.json()["block_id"] == "blk-1"

        ev_denied = client.get(
            "/api/v1/evidence/blk-1",
            params={"caller_scope_filter": "project:alpha"},
            headers={"X-API-Key": _KEY_PUBLIC},
        )
        assert ev_denied.status_code == 403
        assert ev_denied.json()["error"]["code"] == "FORBIDDEN_SCOPE"

    service.evidence_calls.clear()

    async def _run_mcp_auth_checks() -> None:
        async with app.router.lifespan_context(app):
            # Key A (public only): public succeeds, project:alpha is denied before calling service.
            transport_a = StreamableHttpTransport(
                "http://testserver/mcp",
                headers={"X-API-Key": _KEY_PUBLIC},
                httpx_client_factory=_asgi_client_factory(app),
            )
            async with Client(transport_a) as client_a:
                ok_res = await client_a.call_tool(
                    "get_evidence_source",
                    {"block_id": "blk-1", "caller_scope_filter": "public"},
                )
                assert not ok_res.is_error
                assert ok_res.structured_content is not None
                assert ok_res.structured_content["content_text"] == "content:blk-1:public"

                with pytest.raises(ToolError):
                    await client_a.call_tool(
                        "get_evidence_source",
                        {"block_id": "blk-1", "caller_scope_filter": "project:alpha"},
                    )

            # Key B (project:alpha only): implicit "public" is denied, project:alpha succeeds.
            transport_b = StreamableHttpTransport(
                "http://testserver/mcp",
                headers={"Authorization": f"Bearer {_KEY_ALPHA}"},
                httpx_client_factory=_asgi_client_factory(app),
            )
            async with Client(transport_b) as client_b:
                with pytest.raises(ToolError):
                    await client_b.call_tool("get_evidence_source", {"block_id": "blk-1"})

                alpha_res = await client_b.call_tool(
                    "get_evidence_source",
                    {"block_id": "blk-alpha", "caller_scope_filter": "project:alpha"},
                )
                assert not alpha_res.is_error
                assert alpha_res.structured_content is not None
                assert (
                    alpha_res.structured_content["content_text"]
                    == "content:blk-alpha:project:alpha"
                )

    asyncio.run(_run_mcp_auth_checks())

    # Forbidden MCP calls must NEVER have reached fake_service.get_evidence_source.
    assert service.evidence_calls == [
        {"block_id": "blk-1", "prop_id": None, "caller_scope_filter": "public"},
        {"block_id": "blk-alpha", "prop_id": None, "caller_scope_filter": "project:alpha"},
    ]


def test_mcp_tool_direct_defense_in_depth_without_principal() -> None:
    service = _FakeGatewayService()
    server = create_mcp_server(service, auth_policy=_api_key_policy())  # type: ignore[arg-type]

    async def _invoke() -> None:
        with pytest.raises(ToolError):
            await server.call_tool("resolve_material_entity", {"query": "PA66"})
        with pytest.raises(ToolError):
            await server.call_tool("get_evidence_source", {"block_id": "blk-1"})

    asyncio.run(_invoke())
    assert service.resolve_calls == []
    assert service.evidence_calls == []


def test_mcp_tool_rejects_unauthenticated_anonymous_principal() -> None:
    service = _FakeGatewayService()
    server = create_mcp_server(service, auth_policy=_api_key_policy())  # type: ignore[arg-type]

    async def _invoke() -> None:
        token = CURRENT_PRINCIPAL.set(ANONYMOUS_PRINCIPAL)
        try:
            with pytest.raises(ToolError):
                await server.call_tool("resolve_material_entity", {"query": "PA66"})
            with pytest.raises(ToolError):
                await server.call_tool("get_evidence_source", {"block_id": "blk-1"})
        finally:
            CURRENT_PRINCIPAL.reset(token)

    asyncio.run(_invoke())
    assert service.resolve_calls == []
    assert service.evidence_calls == []


def test_rest_endpoint_defense_in_depth_blocks_non_json_and_unauthenticated() -> None:
    service = _FakeGatewayService()
    policy = _api_key_policy()
    app = create_app(
        service,  # type: ignore[arg-type]
        auth_policy=policy,
        enable_mcp_http=False,
    )

    with TestClient(app) as client:
        # 1) Non-standard JSON Content-Type bypasses middleware body sniffing,
        #    so endpoint-level _enforce_scope must STILL reject project:secret with 403.
        headers = {
            "X-API-Key": _KEY_PUBLIC,
            "Content-Type": "application/vnd.api+json",
        }
        r_props = client.post(
            "/api/v1/query/properties",
            content=json.dumps(
                {
                    "predicates": [
                        {
                            "property_name_std": "tensile_strength",
                            "comparator": "gte",
                            "value_si": 100,
                        }
                    ],
                    "caller_scope_filter": "project:secret",
                }
            ),
            headers=headers,
        )
        assert r_props.status_code == 403
        assert r_props.json()["error"]["code"] == "FORBIDDEN_SCOPE"

        # 2) Nested structured_query.caller_scope_filter on /api/v1/query and /api/v1/answer
        for path in ("/api/v1/query", "/api/v1/answer"):
            r_nested = client.post(
                path,
                content=json.dumps(
                    {
                        "query": "PA66 tensile",
                        "caller_scope_filter": "public",
                        "structured_query": {
                            "predicates": [
                                {
                                    "property_name_std": "tensile_strength",
                                    "comparator": "gte",
                                    "value_si": 100,
                                }
                            ],
                            "caller_scope_filter": "project:secret",
                        },
                    }
                ),
                headers=headers,
            )
            assert r_nested.status_code == 403, f"{path}: {r_nested.text}"
            assert r_nested.json()["error"]["code"] == "FORBIDDEN_SCOPE"

        # 3) Literature and Mode D advise with non-standard Content-Type
        r_lit = client.post(
            "/api/v1/search/literature",
            content=json.dumps({"query": "PA66", "caller_scope_filter": "project:secret"}),
            headers=headers,
        )
        assert r_lit.status_code == 403
        assert r_lit.json()["error"]["code"] == "FORBIDDEN_SCOPE"

        r_adv = client.post(
            "/api/v1/projects/secret/advise",
            content=json.dumps({"query": "next?", "caller_scope_filter": "project:secret"}),
            headers=headers,
        )
        assert r_adv.status_code == 403
        assert r_adv.json()["error"]["code"] == "FORBIDDEN_SCOPE"

    # 4) Calling endpoint handlers directly with ANONYMOUS_PRINCIPAL (authenticated=False)
    #    must fail closed with 401 via _require_authenticated / _enforce_scope.
    routes = {getattr(r, "path", None): r for r in app.routes}
    token = CURRENT_PRINCIPAL.set(ANONYMOUS_PRINCIPAL)
    try:
        from polymer_kb.api.auth import GatewayAuthError

        with pytest.raises(GatewayAuthError) as exc_resolve:
            routes["/api/v1/entities/resolve"].endpoint(query="PA66")
        assert exc_resolve.value.status_code == 401

        with pytest.raises(GatewayAuthError) as exc_ev:
            routes["/api/v1/evidence/{block_id}"].endpoint(block_id="blk-1")
        assert exc_ev.value.status_code == 401
    finally:
        CURRENT_PRINCIPAL.reset(token)

    assert service.query_prop_calls == []
    assert service.routed_query_calls == []
    assert service.answer_calls == []
    assert service.lit_calls == []
    assert service.advise_calls == []
    assert service.resolve_calls == []
    assert service.evidence_calls == []


def test_shared_lazy_auth_policy_loads_once_across_rest_and_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = json.dumps(
        [
            {
                "key": _KEY_PUBLIC,
                "caller_id": "lazy_once",
                "role": "reader",
                "allowed_scopes": ["public"],
            }
        ]
    )
    monkeypatch.setenv("GATEWAY_AUTH_MODE", "api_key")
    monkeypatch.setenv("GATEWAY_API_KEYS_JSON", keys)
    get_settings.cache_clear()

    load_count = 0
    real_from_settings = AuthPolicy.from_settings

    def spy_from_settings(*args: Any, **kwargs: Any) -> AuthPolicy:
        nonlocal load_count
        load_count += 1
        return real_from_settings(*args, **kwargs)

    monkeypatch.setattr(AuthPolicy, "from_settings", staticmethod(spy_from_settings))
    try:
        service = _FakeGatewayService()
        app = create_app(service, enable_mcp_http=True, mcp_stateless_http=True)  # type: ignore[arg-type]
        assert load_count == 0  # zero-IO factory

        with TestClient(app) as client:
            assert (
                client.get(
                    "/api/v1/entities/resolve",
                    params={"query": "PA66"},
                    headers={"X-API-Key": _KEY_PUBLIC},
                ).status_code
                == 200
            )
            assert (
                client.get(
                    "/api/v1/evidence/blk-1",
                    headers={"X-API-Key": _KEY_PUBLIC},
                ).status_code
                == 200
            )

        async def _call_mcp() -> None:
            async with app.router.lifespan_context(app):
                transport = StreamableHttpTransport(
                    "http://testserver/mcp",
                    headers={"X-API-Key": _KEY_PUBLIC},
                    httpx_client_factory=_asgi_client_factory(app),
                )
                async with Client(transport) as mcp_client:
                    res = await mcp_client.call_tool("get_evidence_source", {"block_id": "blk-2"})
                    assert not res.is_error
                    res2 = await mcp_client.call_tool("get_evidence_source", {"block_id": "blk-3"})
                    assert not res2.is_error

        asyncio.run(_call_mcp())
        assert load_count == 1
        assert app.state.auth_policy_provider.get().mode == "api_key"
    finally:
        get_settings.cache_clear()


def test_mcp_not_blocked_when_heavy_llm_slot_saturated() -> None:
    started = threading.Event()
    release = threading.Event()
    service = _FakeGatewayService()

    def slow_hook() -> None:
        started.set()
        release.wait(timeout=5.0)

    service.answer_hook = slow_hook
    app = create_app(
        service,  # type: ignore[arg-type]
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=True,
        max_concurrent_llm=1,
        mcp_stateless_http=True,
    )

    answer_status: list[int] = []
    with TestClient(app) as client:

        def _hold_llm() -> None:
            resp = client.post("/api/v1/answer", json={"query": "slow query"})
            answer_status.append(resp.status_code)

        t = threading.Thread(target=_hold_llm)
        t.start()
        try:
            assert started.wait(timeout=2.0)
            mcp_resp = client.post(
                "/mcp",
                json=_mcp_init_payload(),
                headers=_mcp_headers(),
                follow_redirects=False,
            )
            assert mcp_resp.status_code == 200, mcp_resp.text
        finally:
            release.set()
            t.join(timeout=5.0)

    assert answer_status == [200]


def test_lazy_env_auth_policy_applies_to_mcp_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = json.dumps(
        [
            {
                "key": _KEY_ALPHA,
                "caller_id": "env_alpha",
                "role": "reader",
                "allowed_scopes": ["project:alpha"],
            }
        ]
    )
    monkeypatch.setenv("GATEWAY_AUTH_MODE", "api_key")
    monkeypatch.setenv("GATEWAY_API_KEYS_JSON", keys)
    get_settings.cache_clear()
    try:
        service = _FakeGatewayService()
        app = create_app(service, enable_mcp_http=True, mcp_stateless_http=True)  # type: ignore[arg-type]

        async def _check() -> None:
            async with app.router.lifespan_context(app):
                transport = StreamableHttpTransport(
                    "http://testserver/mcp",
                    headers={"X-API-Key": _KEY_ALPHA},
                    httpx_client_factory=_asgi_client_factory(app),
                )
                async with Client(transport) as mcp_client:
                    with pytest.raises(ToolError):
                        await mcp_client.call_tool("get_evidence_source", {"block_id": "blk-pub"})

                    ok = await mcp_client.call_tool(
                        "get_evidence_source",
                        {"block_id": "blk-a", "caller_scope_filter": "project:alpha"},
                    )
                    assert not ok.is_error

        asyncio.run(_check())
        assert service.evidence_calls == [
            {"block_id": "blk-a", "prop_id": None, "caller_scope_filter": "project:alpha"}
        ]
    finally:
        get_settings.cache_clear()


def test_openapi_omits_mcp_and_disable_flag_returns_404() -> None:
    service = _FakeGatewayService()
    enabled_app = create_app(service, enable_mcp_http=True)  # type: ignore[arg-type]
    with TestClient(enabled_app) as client:
        schema = client.get("/openapi.json")
        assert schema.status_code == 200
        paths = set(schema.json()["paths"])
        assert paths == _REST_PATHS
        assert "/mcp" not in paths
        assert "/mcp/" not in paths

    disabled_app = create_app(service, enable_mcp_http=False)  # type: ignore[arg-type]
    assert disabled_app.state.mcp_http_enabled is False
    with TestClient(disabled_app) as client:
        resp = client.post("/mcp", json=_mcp_init_payload(), headers=_mcp_headers())
        assert resp.status_code == 404


def test_cli_serve_public_bind_guardrails_and_mcp_banner(
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    monkeypatch.setenv("GATEWAY_AUTH_MODE", "none")
    monkeypatch.setenv("GATEWAY_ALLOW_INSECURE_PUBLIC_BIND", "false")
    monkeypatch.setenv("GATEWAY_ENABLE_MCP_HTTP", "true")
    monkeypatch.setenv("GATEWAY_API_KEYS_JSON", "")
    monkeypatch.delenv("GATEWAY_API_KEYS_FILE", raising=False)
    get_settings.cache_clear()

    service = _FakeGatewayService()
    calls: dict[str, Any] = {"build": 0, "run": 0, "create_kwargs": []}

    def fake_build(*_args: Any, **_kwargs: Any) -> tuple[Any, Any]:
        calls["build"] += 1
        return service, lambda: None

    def fake_create_app(_svc: Any, **kwargs: Any) -> str:
        calls["create_kwargs"].append(kwargs)
        return "fake-app"

    def fake_run(*_args: Any, **_kwargs: Any) -> None:
        calls["run"] += 1

    monkeypatch.setattr("polymer_kb.cli.build_cli_service", fake_build)
    monkeypatch.setattr("polymer_kb.cli.create_app", fake_create_app)
    monkeypatch.setattr("polymer_kb.cli.uvicorn.run", fake_run)

    try:
        # 1) Non-loopback bind with auth_mode=none fails closed BEFORE building service or uvicorn.
        code_blocked = cli_mod.main(["serve", "--host", "0.0.0.0"])
        err_blocked = capsys.readouterr().err
        assert code_blocked == 2
        assert "0.0.0.0" in err_blocked
        assert calls["build"] == 0
        assert calls["run"] == 0

        # 2) Explicit --allow-insecure-public allows proceeding to uvicorn.run.
        code_insecure = cli_mod.main(["serve", "--host", "0.0.0.0", "--allow-insecure-public"])
        out_insecure = capsys.readouterr().out
        assert code_insecure == 0
        assert calls["build"] == 1
        assert calls["run"] == 1
        assert "MCP HTTP: http://0.0.0.0:8000/mcp" in out_insecure
        assert "Auth: none" in out_insecure
        assert calls["create_kwargs"][-1]["enable_mcp_http"] is True
        assert calls["create_kwargs"][-1]["auth_policy"].mode == "none"

        # 3) --auth-mode api_key still fails closed on default weak DB password,
        #    and allows non-loopback bind once a strong PG_PASSWORD is configured.
        monkeypatch.setenv("PG_PASSWORD", "polymer_local_dev")
        get_settings.cache_clear()
        code_weak = cli_mod.main(["serve", "--host", "0.0.0.0", "--auth-mode", "api_key"])
        err_weak = capsys.readouterr().err
        assert code_weak == 2
        assert "weak database password" in err_weak
        assert calls["build"] == 1
        assert calls["run"] == 1

        monkeypatch.setenv("PG_PASSWORD", "Strong_Test_Pg_Pass_2026!")
        get_settings.cache_clear()
        code_nokeys = cli_mod.main(["serve", "--host", "0.0.0.0", "--auth-mode", "api_key"])
        err_nokeys = capsys.readouterr().err
        assert code_nokeys == 2
        assert "no API keys or OIDC credentials" in err_nokeys
        assert calls["build"] == 1
        assert calls["run"] == 1

        monkeypatch.setenv(
            "GATEWAY_API_KEYS_JSON",
            '[{"key":"pk-cli-test-strong","caller_id":"cli","role":"reader","allowed_scopes":["public"]}]',
        )
        get_settings.cache_clear()
        code_key = cli_mod.main(["serve", "--host", "0.0.0.0", "--auth-mode", "api_key"])
        out_key = capsys.readouterr().out
        assert code_key == 0
        assert calls["build"] == 2
        assert calls["run"] == 2
        assert "Auth: api_key" in out_key
        assert calls["create_kwargs"][-1]["auth_policy"].mode == "api_key"

        # 4) --no-mcp omits MCP HTTP banner and passes enable_mcp_http=False.
        code_nomcp = cli_mod.main(["serve", "--no-mcp"])
        out_nomcp = capsys.readouterr().out
        assert code_nomcp == 0
        assert "MCP HTTP:" not in out_nomcp
        assert calls["create_kwargs"][-1]["enable_mcp_http"] is False

        # 5) Other non-loopback hosts also fail closed without auth or override.
        for bad_host in ("::", "192.168.1.10", "0:0:0:0:0:0:0:0", "example.com"):
            prev_build = calls["build"]
            prev_run = calls["run"]
            code_bad = cli_mod.main(["serve", "--host", bad_host])
            err_bad = capsys.readouterr().err
            assert code_bad == 2, f"{bad_host} should exit 2, got {code_bad}"
            assert bad_host in err_bad
            assert calls["build"] == prev_build
            assert calls["run"] == prev_run
    finally:
        get_settings.cache_clear()


def test_standalone_mcp_http_bind_guardrails_and_auth(
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    keys = json.dumps(
        [
            {
                "key": _KEY_PUBLIC,
                "caller_id": "standalone_reader",
                "role": "reader",
                "allowed_scopes": ["public"],
            }
        ]
    )
    monkeypatch.setenv("GATEWAY_AUTH_MODE", "none")
    monkeypatch.setenv("GATEWAY_ALLOW_INSECURE_PUBLIC_BIND", "false")
    monkeypatch.setenv("GATEWAY_API_KEYS_JSON", keys)
    monkeypatch.delenv("GATEWAY_API_KEYS_FILE", raising=False)
    get_settings.cache_clear()

    service = _FakeGatewayService()
    cli_calls: dict[str, Any] = {"build": 0, "uvicorn_apps": [], "server_runs": 0}

    def fake_cli_build(*_args: Any, **_kwargs: Any) -> tuple[Any, Any]:
        cli_calls["build"] += 1
        return service, lambda: None

    def fake_cli_uvicorn_run(app: Any, host: str = "", port: int = 0) -> None:
        cli_calls["uvicorn_apps"].append((app, host, port))

    class _FakeHandle:
        def __init__(self, svc: Any) -> None:
            self.service = svc
            self.closed = 0

        def close(self) -> None:
            self.closed += 1

    mod_calls: dict[str, Any] = {"build": 0, "uvicorn_apps": [], "server_runs": 0}

    def fake_mod_build(*_args: Any, **_kwargs: Any) -> _FakeHandle:
        mod_calls["build"] += 1
        return _FakeHandle(service)

    def fake_mod_uvicorn_run(app: Any, host: str = "", port: int = 0) -> None:
        mod_calls["uvicorn_apps"].append((app, host, port))

    monkeypatch.setattr("polymer_kb.cli.build_cli_service", fake_cli_build)
    monkeypatch.setattr(
        "polymer_kb.cli.uvicorn",
        types.SimpleNamespace(run=fake_cli_uvicorn_run),
    )
    monkeypatch.setattr(mcp_server_mod, "build_runtime", fake_mod_build)
    monkeypatch.setattr(
        mcp_server_mod,
        "uvicorn",
        types.SimpleNamespace(run=fake_mod_uvicorn_run),
    )

    try:
        # 1) Both entrypoints fail closed on 0.0.0.0 with auth_mode=none.
        assert cli_mod.main(["mcp", "--transport", "http", "--host", "0.0.0.0"]) == 2
        assert "0.0.0.0" in capsys.readouterr().err
        assert cli_calls["build"] == 0
        assert cli_calls["uvicorn_apps"] == []

        assert mcp_server_mod.main(["--transport", "http", "--host", "0.0.0.0"]) == 2
        assert "0.0.0.0" in capsys.readouterr().err
        assert mod_calls["build"] == 0
        assert mod_calls["uvicorn_apps"] == []

        # 2) With --auth-mode api_key, CLI fails closed on default weak DB password,
        #    then both wrap the HTTP app with GatewayGovernanceMiddleware once strong PG_PASSWORD is set.
        monkeypatch.setenv("PG_PASSWORD", "polymer_local_dev")
        get_settings.cache_clear()
        assert (
            cli_mod.main(
                [
                    "mcp",
                    "--transport",
                    "http",
                    "--host",
                    "0.0.0.0",
                    "--port",
                    "8015",
                    "--auth-mode",
                    "api_key",
                ]
            )
            == 2
        )
        assert "weak database password" in capsys.readouterr().err
        assert cli_calls["build"] == 0
        assert cli_calls["uvicorn_apps"] == []

        monkeypatch.setenv("PG_PASSWORD", "Strong_Test_Pg_Pass_2026!")
        get_settings.cache_clear()
        assert (
            cli_mod.main(
                [
                    "mcp",
                    "--transport",
                    "http",
                    "--host",
                    "0.0.0.0",
                    "--port",
                    "8015",
                    "--auth-mode",
                    "api_key",
                ]
            )
            == 0
        )
        assert len(cli_calls["uvicorn_apps"]) == 1
        cli_app, cli_host, cli_port = cli_calls["uvicorn_apps"][0]
        assert (cli_host, cli_port) == ("0.0.0.0", 8015)

        with TestClient(cli_app) as client:
            unauth = client.post("/mcp", json=_mcp_init_payload(), headers=_mcp_headers())
            assert unauth.status_code == 401
            assert unauth.json()["error"]["code"] == "UNAUTHORIZED"
            authed = client.post(
                "/mcp",
                json=_mcp_init_payload(),
                headers={**_mcp_headers(), "X-API-Key": _KEY_PUBLIC},
            )
            assert authed.status_code == 200, authed.text

        assert (
            mcp_server_mod.main(
                [
                    "--transport",
                    "http",
                    "--host",
                    "0.0.0.0",
                    "--port",
                    "8016",
                    "--auth-mode",
                    "api_key",
                ]
            )
            == 0
        )
        assert len(mod_calls["uvicorn_apps"]) == 1
        mod_app, mod_host, mod_port = mod_calls["uvicorn_apps"][0]
        assert (mod_host, mod_port) == ("0.0.0.0", 8016)

        with TestClient(mod_app) as client:
            unauth = client.post("/mcp", json=_mcp_init_payload(), headers=_mcp_headers())
            assert unauth.status_code == 401
            authed = client.post(
                "/mcp",
                json=_mcp_init_payload(),
                headers={**_mcp_headers(), "X-API-Key": _KEY_PUBLIC},
            )
            assert authed.status_code == 200, authed.text
    finally:
        get_settings.cache_clear()
