"""Offline tests for gateway auth policy, bind guardrails, and ASGI middleware."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from polymer_kb.api.auth import (
    ANONYMOUS_PRINCIPAL,
    CURRENT_PRINCIPAL,
    AuthPolicy,
    AuthPrincipal,
    GatewayAuthError,
    LazyAuthPolicy,
    enforce_current_scope,
    get_current_principal,
    get_current_request_id,
    is_auth_exempt_path,
    is_loopback_host,
    validate_public_bind_policy,
)
from polymer_kb.api.middleware import (
    AUDIT_LOGGER_NAME,
    error_envelope,
    install_gateway_middleware,
    is_heavy_llm_path,
)


def _settings(**overrides: object) -> SimpleNamespace:
    defaults: dict[str, object] = {
        "gateway_auth_mode": "none",
        "gateway_api_keys_json": "",
        "gateway_api_keys_file": None,
        "gateway_allow_insecure_public_bind": False,
        "gateway_cors_origins": "",
        "gateway_max_concurrent_llm": 4,
        "gateway_audit_log_enabled": True,
        "cors_origins_list": (),
        "pg_password": "pg-super-secret-value",
        "dashscope_api_key": "sk-dashscope-super-secret",
        "mineru_api_key": "mineru-super-secret",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _build_test_app(
    *,
    auth_policy: AuthPolicy | None = None,
    cors_origins: list[str] | None = None,
    max_concurrent_llm: int | None = None,
    audit_log_enabled: bool | None = None,
    acquire_timeout_s: float = 0.05,
    slow_delay_s: float = 0.2,
) -> FastAPI:
    app = FastAPI()
    install_gateway_middleware(
        app,
        auth_policy=auth_policy,
        cors_origins=cors_origins,
        max_concurrent_llm=max_concurrent_llm,
        audit_log_enabled=audit_log_enabled,
        acquire_timeout_s=acquire_timeout_s,
    )

    @app.get("/", response_class=HTMLResponse)
    def root() -> str:
        return "<h1>ok</h1>"

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> dict[str, str]:
        principal = get_current_principal()
        return {
            "status": "ready",
            "caller_id": principal.caller_id if principal else "none",
            "request_id": get_current_request_id() or "",
        }

    @app.get("/api/v1/projects")
    def list_projects(caller_scope_filter: str = "public") -> dict[str, str]:
        return {"scope": caller_scope_filter}

    @app.get("/api/v1/evidence/{block_id}")
    def get_evidence(block_id: str, caller_scope_filter: str = "public") -> dict[str, str]:
        return {"block_id": block_id, "scope": caller_scope_filter}

    @app.post("/api/v1/query")
    async def query_endpoint(request: Request) -> dict[str, object]:
        return await request.json()

    @app.post("/api/v1/answer")
    async def answer_endpoint(request: Request) -> dict[str, object]:
        body = await request.json()
        if body.get("slow"):
            await asyncio.sleep(slow_delay_s)
        return {"ok": True, "body": body}

    @app.post("/api/v1/projects/{project_code}/advise")
    async def advise_endpoint(project_code: str, request: Request) -> dict[str, object]:
        body = await request.json()
        return {"project_code": project_code, "body": body}

    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> StreamingResponse:
        async def _gen():
            yield b"event: message\ndata: chunk1\n\n"
            await asyncio.sleep(0)
            yield b"event: message\ndata: chunk2\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    @app.get("/api/v1/stream")
    async def stream_endpoint() -> StreamingResponse:
        async def _gen():
            yield b"part-1|"
            await asyncio.sleep(0)
            yield b"part-2"

        return StreamingResponse(_gen(), media_type="text/plain")

    @app.get("/api/v1/boom")
    def boom() -> JSONResponse:
        raise RuntimeError(
            "db failure with Bearer tok-secret-999 and sk-dashscope-super-secret"
        )

    @app.get("/api/v1/auth-boom")
    def auth_boom() -> JSONResponse:
        raise GatewayAuthError(403, "FORBIDDEN_SCOPE", "Denied project:x with sk-dashscope-super-secret")

    return app


def _make_api_key_policy() -> AuthPolicy:
    return AuthPolicy.from_settings(
        _settings(
            gateway_auth_mode="api_key",
            gateway_api_keys_json=json.dumps(
                [
                    {
                        "key": "pk-public-1",
                        "caller_id": "reader_public",
                        "role": "reader",
                        "allowed_scopes": ["public"],
                    },
                    {
                        "key": "pk-proj-a",
                        "caller_id": "proj_a_bot",
                        "role": "reviewer",
                        "allowed_scopes": ["project:alpha"],
                    },
                    {
                        "key": "pk-admin",
                        "caller_id": "admin_user",
                        "role": "admin",
                        "allowed_scopes": ["*"],
                    },
                ]
            ),
        )
    )


class TestAuthPolicyParsing:
    def test_none_mode_ignores_empty_keys(self) -> None:
        policy = AuthPolicy.from_settings(_settings(gateway_auth_mode="none"))
        assert policy.mode == "none"
        assert dict(policy.principals_by_key) == {}
        assert policy.authenticate_headers({}) is ANONYMOUS_PRINCIPAL

    def test_invalid_auth_mode_raises(self) -> None:
        with pytest.raises(ValueError, match="Invalid gateway auth mode"):
            AuthPolicy.from_settings(_settings(gateway_auth_mode="oauth"))

    def test_api_key_mode_with_zero_keys_is_fail_closed(self) -> None:
        policy = AuthPolicy.from_settings(_settings(gateway_auth_mode="api_key"))
        with pytest.raises(GatewayAuthError) as exc_info:
            policy.authenticate_headers({"Authorization": "Bearer anything"})
        assert exc_info.value.status_code == 401

    def test_list_and_alias_format(self) -> None:
        raw = json.dumps(
            [
                {
                    "api_key": "pk-1",
                    "name": "alice",
                    "role": "reviewer",
                    "scope": "project:*",
                },
                {
                    "token": "pk-2",
                    "caller_id": "bob",
                    "scopes": ["public", "project:beta"],
                },
            ]
        )
        policy = AuthPolicy.from_settings(
            _settings(gateway_auth_mode="api_key", gateway_api_keys_json=raw)
        )
        p1 = policy.principals_by_key["pk-1"]
        assert p1.caller_id == "alice"
        assert p1.role == "reviewer"
        assert p1.allowed_scopes == frozenset({"project:*"})
        assert p1.authenticated is True

        p2 = policy.principals_by_key["pk-2"]
        assert p2.caller_id == "bob"
        assert p2.role == "reader"
        assert p2.allowed_scopes == frozenset({"public", "project:beta"})

    def test_wrapper_dict_formats(self) -> None:
        for wrapper in ("keys", "api_keys"):
            raw = json.dumps(
                {wrapper: [{"key": f"pk-{wrapper}", "caller_id": "svc", "role": "admin"}]}
            )
            policy = AuthPolicy.from_settings(
                _settings(gateway_auth_mode="api_key", gateway_api_keys_json=raw)
            )
            assert f"pk-{wrapper}" in policy.principals_by_key
            assert policy.principals_by_key[f"pk-{wrapper}"].allowed_scopes == frozenset({"public"})

    def test_keyed_dict_and_named_dict_formats(self) -> None:
        keyed_raw = json.dumps(
            {
                "pk-direct": {
                    "caller_id": "direct_client",
                    "role": "reader",
                    "allowed_scopes": ["public"],
                }
            }
        )
        keyed = AuthPolicy.from_settings(
            _settings(gateway_auth_mode="api_key", gateway_api_keys_json=keyed_raw)
        )
        assert keyed.principals_by_key["pk-direct"].caller_id == "direct_client"

        named_raw = json.dumps(
            {
                "alice": {
                    "key": "pk-alice",
                    "allowed_scopes": ["project:a"],
                }
            }
        )
        named = AuthPolicy.from_settings(
            _settings(gateway_auth_mode="api_key", gateway_api_keys_json=named_raw)
        )
        assert named.principals_by_key["pk-alice"].caller_id == "alice"
        assert named.principals_by_key["pk-alice"].allowed_scopes == frozenset({"project:a"})

    def test_json_and_yaml_file_loading(self, tmp_path: Path) -> None:
        json_file = tmp_path / "keys.json"
        json_file.write_text(
            json.dumps([{"key": "pk-json", "caller_id": "json_user"}]),
            encoding="utf-8",
        )
        yaml_file = tmp_path / "keys.yaml"
        yaml_file.write_text(
            "keys:\n  - key: pk-yaml\n    caller_id: yaml_user\n    role: admin\n"
            "    allowed_scopes:\n      - '*'\n",
            encoding="utf-8",
        )

        p_json = AuthPolicy.from_settings(
            _settings(gateway_auth_mode="api_key", gateway_api_keys_file=json_file)
        )
        assert p_json.principals_by_key["pk-json"].caller_id == "json_user"

        p_yaml = AuthPolicy.from_settings(
            _settings(gateway_auth_mode="api_key", gateway_api_keys_file=yaml_file)
        )
        assert p_yaml.principals_by_key["pk-yaml"].role == "admin"
        assert p_yaml.principals_by_key["pk-yaml"].allows_scope("project:anything")

    def test_rejects_duplicate_keys_invalid_role_empty_scopes_and_missing_file(
        self, tmp_path: Path
    ) -> None:
        dup_json = json.dumps(
            [{"key": "pk-dup", "caller_id": "a"}, {"key": "pk-dup", "caller_id": "b"}]
        )
        with pytest.raises(ValueError, match="Duplicate API key"):
            AuthPolicy.from_settings(
                _settings(gateway_auth_mode="api_key", gateway_api_keys_json=dup_json)
            )

        bad_role = json.dumps([{"key": "pk-1", "caller_id": "a", "role": "superuser"}])
        with pytest.raises(ValueError, match="Invalid role"):
            AuthPolicy.from_settings(
                _settings(gateway_auth_mode="api_key", gateway_api_keys_json=bad_role)
            )

        empty_scopes = json.dumps([{"key": "pk-1", "caller_id": "a", "allowed_scopes": []}])
        with pytest.raises(ValueError, match="Empty allowed_scopes"):
            AuthPolicy.from_settings(
                _settings(gateway_auth_mode="api_key", gateway_api_keys_json=empty_scopes)
            )

        missing_file = tmp_path / "does_not_exist.yaml"
        with pytest.raises(ValueError, match="does not exist"):
            AuthPolicy.from_settings(
                _settings(gateway_auth_mode="api_key", gateway_api_keys_file=missing_file)
            )


class TestScopesHeadersAndBindPolicy:
    def test_allows_scope_rules(self) -> None:
        wildcard = AuthPrincipal(caller_id="w", allowed_scopes=frozenset({"*"}))
        assert wildcard.allows_scope("public") is True
        assert wildcard.allows_scope("project:alpha") is True
        assert wildcard.allows_scope("   ") is False

        prefix = AuthPrincipal(caller_id="p", allowed_scopes=frozenset({"project:*"}))
        assert prefix.allows_scope("project:alpha") is True
        assert prefix.allows_scope("project:123") is True
        assert prefix.allows_scope("project:") is False
        assert prefix.allows_scope("public") is False

        exact = AuthPrincipal(caller_id="e", allowed_scopes=frozenset({"public"}))
        assert exact.allows_scope("public") is True
        assert exact.allows_scope(" public ") is True
        assert exact.allows_scope("project:alpha") is False

    def test_authenticate_headers(self) -> None:
        policy = _make_api_key_policy()

        p_bearer = policy.authenticate_headers({"authorization": "bearer pk-public-1"})
        assert p_bearer.caller_id == "reader_public"

        p_xkey = policy.authenticate_headers({"X-API-KEY": "pk-proj-a"})
        assert p_xkey.caller_id == "proj_a_bot"

        p_both = policy.authenticate_headers(
            {"Authorization": "Bearer pk-admin", "X-API-Key": "pk-admin"}
        )
        assert p_both.caller_id == "admin_user"

        with pytest.raises(GatewayAuthError) as conflict_exc:
            policy.authenticate_headers(
                {"Authorization": "Bearer pk-admin", "X-API-Key": "pk-public-1"}
            )
        assert conflict_exc.value.status_code == 401
        assert conflict_exc.value.code == "UNAUTHORIZED"

        with pytest.raises(GatewayAuthError):
            policy.authenticate_headers({"Authorization": "Basic abc"})

        with pytest.raises(GatewayAuthError):
            policy.authenticate_headers({})

        with pytest.raises(GatewayAuthError):
            policy.authenticate_headers({"Authorization": "Bearer wrong-key"})

        with pytest.raises(GatewayAuthError):
            policy.authenticate_headers({"Authorization": "Bearer 密钥"})

    def test_enforce_current_scope_requires_context_in_api_key_mode(self) -> None:
        policy = _make_api_key_policy()
        with pytest.raises(GatewayAuthError) as exc_info:
            enforce_current_scope(policy, "public")
        assert exc_info.value.status_code == 401

        token = CURRENT_PRINCIPAL.set(ANONYMOUS_PRINCIPAL)
        try:
            with pytest.raises(GatewayAuthError) as anon_exc:
                enforce_current_scope(policy, "public")
            assert anon_exc.value.status_code == 401
        finally:
            CURRENT_PRINCIPAL.reset(token)

        none_policy = AuthPolicy(mode="none")
        assert enforce_current_scope(none_policy, "") == "public"

    def test_malformed_keyed_dict_error_does_not_leak_secret(self) -> None:
        raw = json.dumps({"pk-ultra-secret": "reader"})
        with pytest.raises(ValueError, match="index 0") as exc_info:
            AuthPolicy.from_settings(
                _settings(gateway_auth_mode="api_key", gateway_api_keys_json=raw)
            )
        assert "pk-ultra-secret" not in str(exc_info.value)

    def test_lazy_auth_policy_shares_single_instance(self) -> None:
        fake_settings = _settings(
            gateway_auth_mode="api_key",
            gateway_api_keys_json=json.dumps([{"key": "pk-shared", "caller_id": "shared"}]),
        )
        with patch(
            "polymer_kb.api.auth.get_settings", return_value=fake_settings
        ) as mock_get_settings:
            lazy = LazyAuthPolicy()
            assert mock_get_settings.call_count == 0
            p1 = lazy.get()
            p2 = lazy()
            assert p1 is p2
            assert mock_get_settings.call_count == 1

    def test_loopback_and_public_bind_policy(self) -> None:
        for host in ("127.0.0.1", "localhost", "LOCALHOST", "::1", "[::1]", "127.0.0.2"):
            assert is_loopback_host(host) is True
            validate_public_bind_policy(host=host, auth_mode="none")

        for host in ("0.0.0.0", "::", "192.168.1.5", "10.0.0.1", "api.example.com"):
            assert is_loopback_host(host) is False
            with pytest.raises(ValueError, match="GATEWAY_AUTH_MODE=api_key"):
                validate_public_bind_policy(host=host, auth_mode="none")
            validate_public_bind_policy(
                host=host, auth_mode="none", allow_insecure_public_bind=True
            )
            validate_public_bind_policy(host=host, auth_mode="api_key")

    def test_exempt_paths_and_heavy_llm_paths(self) -> None:
        assert is_auth_exempt_path("/healthz", "GET") is True
        assert is_auth_exempt_path("/healthz", "HEAD") is True
        assert is_auth_exempt_path("/", "GET") is False
        assert is_auth_exempt_path("/assets/app.js", "GET") is False
        assert is_auth_exempt_path("/assets/../api/v1/projects", "GET") is False
        assert is_auth_exempt_path("/assets/%2e%2e/api/v1/projects", "GET") is False
        assert is_auth_exempt_path("/assets/%2E%2E/api/v1/projects", "GET") is False
        assert is_auth_exempt_path("/assets\\..\\api\\v1\\projects", "GET") is False
        assert is_auth_exempt_path("/assets/a%2fb.js", "GET") is False
        assert is_auth_exempt_path("/assets/a%5cb.js", "GET") is False
        assert is_auth_exempt_path("/assets/", "GET") is False
        assert is_auth_exempt_path("/api/v1/auth/oidc-config", "GET") is False
        assert is_auth_exempt_path("/api/v1/answer", "OPTIONS") is False
        assert is_auth_exempt_path("/readyz", "GET") is False
        assert is_auth_exempt_path("/readyz", "HEAD") is False
        assert is_auth_exempt_path("/api/v1/projects", "GET") is False
        assert is_auth_exempt_path("/mcp", "POST") is False
        assert is_auth_exempt_path("/", "POST") is False

        assert is_heavy_llm_path("/api/v1/answer", "POST") is True
        assert is_heavy_llm_path("/api/v1/projects/alpha/advise", "POST") is False
        assert is_heavy_llm_path("/mcp", "POST") is True
        assert is_heavy_llm_path("/mcp/", "POST") is True
        assert is_heavy_llm_path("/api/v1/answer", "GET") is False
        assert is_heavy_llm_path("/api/v1/projects", "GET") is False


class TestGatewayGovernanceMiddleware:
    def test_exempt_routes_do_not_call_get_settings(self) -> None:
        app = _build_test_app()
        with (
            patch(
                "polymer_kb.api.middleware.get_settings",
                side_effect=AssertionError("get_settings must not be called for exempt routes"),
            ),
            TestClient(app) as client,
        ):
            r1 = client.get("/healthz")
        assert r1.status_code == 200
        assert r1.headers["X-Request-ID"].startswith("req_")
        assert r1.headers["X-Content-Type-Options"] == "nosniff"
        assert r1.headers["X-Frame-Options"] == "DENY"
        assert r1.headers["Referrer-Policy"] == "same-origin"
        assert is_auth_exempt_path("/", "GET") is False

    def test_request_id_preservation_and_replacement(self) -> None:
        app = _build_test_app(auth_policy=AuthPolicy(mode="none"))
        with TestClient(app) as client:
            preserved = client.get("/readyz", headers={"X-Request-ID": "trace_01.ab:9-z"})
            assert preserved.headers["X-Request-ID"] == "trace_01.ab:9-z"
            assert preserved.json()["request_id"] == "trace_01.ab:9-z"

            replaced = client.get("/readyz", headers={"X-Request-ID": "bad id; drop table"})
            assert replaced.headers["X-Request-ID"].startswith("req_")
            assert replaced.headers["X-Request-ID"] != "bad id; drop table"

            too_long = client.get("/readyz", headers={"X-Request-ID": "a" * 200})
            assert too_long.headers["X-Request-ID"].startswith("req_")

        assert get_current_principal() is None
        assert get_current_request_id() is None

    def test_cors_preflight_and_origin_enforcement(self) -> None:
        app = _build_test_app(
            auth_policy=_make_api_key_policy(),
            cors_origins=["https://ui.example.com"],
        )
        with TestClient(app) as client:
            pre_ok = client.options(
                "/api/v1/answer",
                headers={
                    "Origin": "https://ui.example.com",
                    "Access-Control-Request-Method": "POST",
                },
            )
            assert pre_ok.status_code == 204
            assert pre_ok.headers["Access-Control-Allow-Origin"] == "https://ui.example.com"
            assert "Mcp-Session-Id" in pre_ok.headers["Access-Control-Allow-Headers"]
            assert pre_ok.headers["Vary"] == "Origin"
            assert pre_ok.headers["X-Content-Type-Options"] == "nosniff"

            pre_bad = client.options(
                "/api/v1/answer",
                headers={
                    "Origin": "https://evil.example.com",
                    "Access-Control-Request-Method": "POST",
                },
            )
            assert pre_bad.status_code == 204
            assert "access-control-allow-origin" not in {
                k.lower() for k in pre_bad.headers
            }

            allowed = client.get("/healthz", headers={"Origin": "https://ui.example.com"})
            assert allowed.headers["Access-Control-Allow-Origin"] == "https://ui.example.com"
            assert allowed.headers["Access-Control-Expose-Headers"] == "X-Request-ID, Mcp-Session-Id"

            disallowed = client.get("/healthz", headers={"Origin": "https://evil.example.com"})
            assert "access-control-allow-origin" not in {
                k.lower() for k in disallowed.headers
            }
            assert "origin" in disallowed.headers.get("vary", "").lower()

            no_origin = client.get("/healthz")
            assert "origin" in no_origin.headers.get("vary", "").lower()

    def test_auth_and_scope_enforcement_query_and_body(self) -> None:
        policy = _make_api_key_policy()
        app = _build_test_app(auth_policy=policy)
        with TestClient(app) as client:
            unauth = client.get("/readyz")
            assert unauth.status_code == 401
            assert unauth.json()["error"]["code"] == "UNAUTHORIZED"

            # Implicit default "public" denied for project-only key on GET scope-bearing endpoint
            ev_default = client.get(
                "/api/v1/evidence/blk_1", headers={"X-API-Key": "pk-proj-a"}
            )
            assert ev_default.status_code == 403
            assert ev_default.json()["error"]["code"] == "FORBIDDEN_SCOPE"

            # Explicit allowed project scope succeeds on GET
            ev_ok = client.get(
                "/api/v1/evidence/blk_1?caller_scope_filter=project:alpha",
                headers={"X-API-Key": "pk-proj-a"},
            )
            assert ev_ok.status_code == 200

            # Public key cannot read project:alpha via query param
            pub_denied = client.get(
                "/api/v1/evidence/blk_1?caller_scope_filter=project:alpha",
                headers={"Authorization": "Bearer pk-public-1"},
            )
            assert pub_denied.status_code == 403

            # JSON body scope checks (top-level & nested structured_query)
            body_denied = client.post(
                "/api/v1/answer",
                headers={"X-API-Key": "pk-public-1"},
                json={"query": "hello", "caller_scope_filter": "project:alpha"},
            )
            assert body_denied.status_code == 403

            nested_denied = client.post(
                "/api/v1/query",
                headers={"X-API-Key": "pk-public-1"},
                json={
                    "query": "hello",
                    "structured_query": {"caller_scope_filter": "project:secret"},
                },
            )
            assert nested_denied.status_code == 403

            body_default_denied = client.post(
                "/api/v1/answer",
                headers={"X-API-Key": "pk-proj-a"},
                json={"query": "hello"},
            )
            assert body_default_denied.status_code == 403

            body_ok = client.post(
                "/api/v1/answer",
                headers={"X-API-Key": "pk-proj-a"},
                json={"query": "hello", "caller_scope_filter": "project:alpha"},
            )
            assert body_ok.status_code == 200
            assert body_ok.json()["body"]["caller_scope_filter"] == "project:alpha"

            # Streaming endpoints pass through without buffering errors
            stream_resp = client.get(
                "/api/v1/stream", headers={"X-API-Key": "pk-admin"}
            )
            assert stream_resp.status_code == 200
            assert stream_resp.text == "part-1|part-2"

            mcp_resp = client.post("/mcp", headers={"X-API-Key": "pk-admin"}, json={})
            assert mcp_resp.status_code == 200
            assert "chunk1" in mcp_resp.text and "chunk2" in mcp_resp.text

        assert get_current_principal() is None
        assert get_current_request_id() is None

    @pytest.mark.asyncio
    async def test_concurrency_limiter_returns_429(self) -> None:
        app = _build_test_app(
            auth_policy=AuthPolicy(mode="none"),
            max_concurrent_llm=1,
            acquire_timeout_s=0.05,
            slow_delay_s=0.25,
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r1, r2 = await asyncio.gather(
                client.post("/api/v1/answer", json={"slow": True}),
                client.post("/api/v1/answer", json={"slow": True}),
            )
        statuses = sorted([r1.status_code, r2.status_code])
        assert statuses == [200, 429]
        rejected = r1 if r1.status_code == 429 else r2
        assert rejected.json()["error"]["code"] == "TOO_MANY_REQUESTS"

    def test_error_envelope_and_audit_log_redaction(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake_settings = _settings(
            gateway_auth_mode="api_key",
            gateway_api_keys_json=json.dumps(
                [
                    {
                        "key": "pk-admin",
                        "caller_id": "admin_user",
                        "role": "admin",
                        "allowed_scopes": ["*"],
                    }
                ]
            ),
            dashscope_api_key="sk-dashscope-super-secret",
        )
        with patch("polymer_kb.runtime.get_settings", return_value=fake_settings):
            env = error_envelope(
                status_code=500,
                code="INTERNAL_ERROR",
                message="boom sk-dashscope-super-secret Bearer leak-999",
                request_id="req_abc",
            )
            payload = json.loads(env.body.decode("utf-8"))
            assert payload["error"]["request_id"] == "req_abc"
            assert "sk-dashscope-super-secret" not in payload["error"]["message"]
            assert "leak-999" not in payload["error"]["message"]
            assert env.headers["X-Request-ID"] == "req_abc"

        app = _build_test_app(
            auth_policy=None,
            audit_log_enabled=True,
        )
        with (
            patch("polymer_kb.api.middleware.get_settings", return_value=fake_settings),
            patch("polymer_kb.runtime.get_settings", return_value=fake_settings),
            caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME),
            TestClient(app, raise_server_exceptions=False) as client,
        ):
            r_boom = client.get("/api/v1/boom", headers={"X-API-Key": "pk-admin"})
            assert r_boom.status_code == 500
            assert "sk-dashscope-super-secret" not in r_boom.text
            assert "tok-secret-999" not in r_boom.text
            assert r_boom.json()["error"]["code"] == "INTERNAL_ERROR"

            r_auth_boom = client.get(
                "/api/v1/auth-boom", headers={"X-API-Key": "pk-admin"}
            )
            assert r_auth_boom.status_code == 403
            assert "sk-dashscope-super-secret" not in r_auth_boom.text

        audit_records = []
        for rec in caplog.records:
            if rec.name == AUDIT_LOGGER_NAME and rec.getMessage().startswith("{"):
                audit_records.append(json.loads(rec.getMessage()))
            assert "pk-admin" not in rec.getMessage()
            assert "sk-dashscope-super-secret" not in rec.getMessage()
            assert "tok-secret-999" not in rec.getMessage()

        assert len(audit_records) == 2
        assert audit_records[0]["caller_id"] == "admin_user"
        assert audit_records[0]["role"] == "admin"
        assert audit_records[0]["protocol"] == "rest"
        assert audit_records[0]["status_code"] == 500
        assert isinstance(audit_records[0]["latency_ms"], float)

    @pytest.mark.asyncio
    async def test_security_regression_exploits_blocked(self) -> None:
        policy = _make_api_key_policy()
        lazy = LazyAuthPolicy(policy)
        app = _build_test_app(auth_policy=lazy)

        async def _raw_asgi_call(
            *,
            method: str,
            path: str,
            headers: list[tuple[bytes, bytes]],
            body: bytes = b"",
        ) -> tuple[int, dict[str, str], bytes]:
            status = 0
            resp_headers: dict[str, str] = {}
            resp_chunks: list[bytes] = []
            sent = False

            async def _receive() -> dict[str, object]:
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            async def _send(message: dict[str, object]) -> None:
                nonlocal status
                if message["type"] == "http.response.start":
                    status = int(message["status"])  # type: ignore[arg-type]
                    for k, v in message.get("headers", ()):  # type: ignore[union-attr]
                        resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
                elif message["type"] == "http.response.body":
                    resp_chunks.append(message.get("body", b""))  # type: ignore[arg-type]

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": method,
                "scheme": "http",
                "path": path,
                "raw_path": path.encode("latin-1"),
                "query_string": b"",
                "headers": headers,
                "client": ("127.0.0.1", 12345),
                "server": ("test", 80),
            }
            await app(scope, _receive, _send)
            return status, resp_headers, b"".join(resp_chunks)

        # P0 #1: POST body > 2 MiB with unauthorized scope -> 413 PAYLOAD_TOO_LARGE
        oversized = json.dumps(
            {"query": "x" * (2 * 1024 * 1024 + 128), "caller_scope_filter": "project:secret"}
        ).encode("utf-8")
        st, _, raw = await _raw_asgi_call(
            method="POST",
            path="/api/v1/answer",
            headers=[
                (b"x-api-key", b"pk-public-1"),
                (b"content-type", b"application/json"),
            ],
            body=oversized,
        )
        assert st == 413
        assert json.loads(raw)["error"]["code"] == "PAYLOAD_TOO_LARGE"

        # P0 #2: application/*+json media types inspected for scope -> 403
        for ctype in (b"application/vnd.api+json", b"application/problem+json"):
            st, _, raw = await _raw_asgi_call(
                method="POST",
                path="/api/v1/answer",
                headers=[
                    (b"x-api-key", b"pk-public-1"),
                    (b"content-type", ctype),
                ],
                body=json.dumps(
                    {"query": "hi", "caller_scope_filter": "project:secret"}
                ).encode("utf-8"),
            )
            assert st == 403
            assert json.loads(raw)["error"]["code"] == "FORBIDDEN_SCOPE"

        # P0 #3: duplicate conflicting Content-Type headers -> 400
        st, _, raw = await _raw_asgi_call(
            method="POST",
            path="/api/v1/answer",
            headers=[
                (b"x-api-key", b"pk-public-1"),
                (b"content-type", b"application/json"),
                (b"content-type", b"text/plain"),
            ],
            body=b'{"query":"hi"}',
        )
        assert st == 400
        assert json.loads(raw)["error"]["code"] == "BAD_REQUEST"

        # Non-JSON POST to scope-bearing endpoint still enforces default "public"
        st, _, raw = await _raw_asgi_call(
            method="POST",
            path="/api/v1/answer",
            headers=[
                (b"x-api-key", b"pk-proj-a"),
                (b"content-type", b"text/plain"),
            ],
            body=b"plain",
        )
        assert st == 403
        assert json.loads(raw)["error"]["code"] == "FORBIDDEN_SCOPE"

        # P1 #5: /assets/ path traversal bypasses -> 401
        for bad_path in ("/assets/../api/v1/projects", "/assets/%2e%2e/api/v1/projects"):
            st, _, _ = await _raw_asgi_call(method="GET", path=bad_path, headers=[])
            assert st == 401

        # P2 #10: non-preflight OPTIONS and HEAD on protected endpoints -> 401
        for method, path in (
            ("OPTIONS", "/api/v1/answer"),
            ("HEAD", "/readyz"),
            ("HEAD", "/api/v1/projects"),
        ):
            st, _, _ = await _raw_asgi_call(method=method, path=path, headers=[])
            assert st == 401

        # P2 #11: duplicate trailing blank X-API-Key & case-variant Bearer -> 200
        st, _, _ = await _raw_asgi_call(
            method="GET",
            path="/readyz",
            headers=[(b"x-api-key", b"pk-public-1"), (b"x-api-key", b"   ")],
        )
        assert st == 200

        st, _, _ = await _raw_asgi_call(
            method="GET",
            path="/readyz",
            headers=[
                (b"authorization", b"Bearer pk-public-1"),
                (b"authorization", b"bearer pk-public-1"),
            ],
        )
        assert st == 200

        # Conflicting non-blank duplicate keys -> 401
        st, _, _ = await _raw_asgi_call(
            method="GET",
            path="/readyz",
            headers=[(b"x-api-key", b"pk-public-1"), (b"x-api-key", b"pk-admin")],
        )
        assert st == 401

    @pytest.mark.asyncio
    async def test_disconnect_and_exempt_error_do_not_call_get_settings(self) -> None:
        called = False
        app = FastAPI()
        install_gateway_middleware(app, auth_policy=_make_api_key_policy(), max_concurrent_llm=1)

        @app.get("/healthz")
        def broken_healthz() -> dict[str, str]:
            raise RuntimeError("boom Bearer secret-tok-123")

        @app.post("/api/v1/answer")
        async def answer(_request: Request) -> dict[str, bool]:
            nonlocal called
            called = True
            return {"ok": True}

        async def _disconnect_receive() -> dict[str, object]:
            return {"type": "http.disconnect"}

        sent_messages: list[dict[str, object]] = []

        async def _send(message: dict[str, object]) -> None:
            sent_messages.append(message)

        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/v1/answer",
                "raw_path": b"/api/v1/answer",
                "query_string": b"",
                "headers": [
                    (b"x-api-key", b"pk-public-1"),
                    (b"content-type", b"application/json"),
                ],
                "client": ("127.0.0.1", 12345),
                "server": ("test", 80),
            },
            _disconnect_receive,
            _send,
        )
        assert called is False

        with (
            patch(
                "polymer_kb.api.middleware.get_settings",
                side_effect=AssertionError("get_settings must not be called on exempt error"),
            ),
            TestClient(app, raise_server_exceptions=False) as client,
        ):
            r = client.get("/healthz")
        assert r.status_code == 500
        assert "secret-tok-123" not in r.text
