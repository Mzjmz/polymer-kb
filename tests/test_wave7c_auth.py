"""Offline unit tests for Wave 7C Track 1 (W7C-01): auth hardening & MCP/healthz invariants."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from polymer_kb.api.app import create_app
from polymer_kb.api.auth import (
    ANONYMOUS_PRINCIPAL,
    AuthPolicy,
    AuthPrincipal,
    GatewayAuthError,
    enforce_project_code_scope,
    validate_public_bind_policy,
)
from polymer_kb.mcp.server import create_mcp_server


def _settings(**overrides: object) -> SimpleNamespace:
    defaults: dict[str, object] = {
        "gateway_auth_mode": "none",
        "gateway_api_keys_json": "",
        "gateway_api_keys_file": None,
        "gateway_allow_insecure_public_bind": False,
        "gateway_cors_origins": "",
        "gateway_max_concurrent_llm": 4,
        "gateway_audit_log_enabled": True,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class TestAuthPrincipalHelpers:
    def test_has_project_scope_access(self) -> None:
        assert AuthPrincipal(caller_id="pub", allowed_scopes=frozenset({"public"})).has_project_scope_access() is False
        assert AuthPrincipal(caller_id="empty", allowed_scopes=frozenset()).has_project_scope_access() is False
        assert (
            AuthPrincipal(
                caller_id="mix", allowed_scopes=frozenset({"public", "project:alpha"})
            ).has_project_scope_access()
            is True
        )
        assert (
            AuthPrincipal(
                caller_id="proj_wc", allowed_scopes=frozenset({"project:*"})
            ).has_project_scope_access()
            is True
        )
        assert (
            AuthPrincipal(
                caller_id="admin", allowed_scopes=frozenset({"*"})
            ).has_project_scope_access()
            is True
        )

    def test_filter_authorized_scopes(self) -> None:
        candidates = [
            "public",
            " project:alpha ",
            "public",
            "project:beta",
            "project:secret",
            "",
            "   ",
            "project:alpha\x00",
        ]

        pub = AuthPrincipal(caller_id="pub", allowed_scopes=frozenset({"public"}))
        assert pub.filter_authorized_scopes(candidates) == ["public"]

        mix = AuthPrincipal(
            caller_id="mix", allowed_scopes=frozenset({"public", "project:alpha"})
        )
        assert mix.filter_authorized_scopes(candidates) == ["public", "project:alpha"]

        proj_wc = AuthPrincipal(caller_id="proj_wc", allowed_scopes=frozenset({"project:*"}))
        assert proj_wc.filter_authorized_scopes(candidates) == [
            "project:alpha",
            "project:beta",
            "project:secret",
        ]

        star = AuthPrincipal(caller_id="star", allowed_scopes=frozenset({"*"}))
        assert star.filter_authorized_scopes(candidates) == [
            "public",
            "project:alpha",
            "project:beta",
            "project:secret",
        ]

        empty = AuthPrincipal(caller_id="empty", allowed_scopes=frozenset())
        assert empty.filter_authorized_scopes(candidates) == []
        assert star.filter_authorized_scopes(["", "   ", "\x00", "project:a\x00b"]) == []

    def test_allows_scope_rejects_nul_bytes_even_for_wildcard(self) -> None:
        star = AuthPrincipal(caller_id="star", allowed_scopes=frozenset({"*"}))
        assert star.allows_scope("project:alpha\x00") is False
        assert star.allows_scope("\x00public") is False


class TestEnforceScopeHardening:
    def test_rejects_nul_bytes_empty_and_wildcard_smuggling(self) -> None:
        policy = AuthPolicy(mode="api_key")
        star = AuthPrincipal(
            caller_id="admin",
            role="admin",
            allowed_scopes=frozenset({"*"}),
            authenticated=True,
        )
        proj_wc = AuthPrincipal(
            caller_id="proj_wc",
            role="reviewer",
            allowed_scopes=frozenset({"project:*"}),
            authenticated=True,
        )
        alpha_only = AuthPrincipal(
            caller_id="alpha",
            role="reader",
            allowed_scopes=frozenset({"project:alpha"}),
            authenticated=True,
        )

        # NUL bytes rejected even for wildcard principal.
        for bad in ("project:alpha\x00", "\x00", "public\x00ignored"):
            with pytest.raises(GatewayAuthError) as exc_info:
                policy.enforce_scope(star, bad)
            assert exc_info.value.status_code == 403
            assert exc_info.value.code == "FORBIDDEN_SCOPE"

        # Empty / whitespace rejected.
        for empty in ("", "   "):
            with pytest.raises(GatewayAuthError) as exc_info:
                policy.enforce_scope(star, empty)
            assert exc_info.value.status_code == 403
            assert exc_info.value.code == "FORBIDDEN_SCOPE"

        # Wildcard smuggling rejected even for principals holding "*" or "project:*".
        for principal in (star, proj_wc, alpha_only):
            for smuggled in ("*", "project:*", "project:a*", " * "):
                with pytest.raises(GatewayAuthError) as exc_info:
                    policy.enforce_scope(principal, smuggled)
                assert exc_info.value.status_code == 403
                assert exc_info.value.code == "FORBIDDEN_SCOPE"
                assert "Wildcard" in exc_info.value.message

        # Forged cross-project scope denied.
        with pytest.raises(GatewayAuthError) as exc_info:
            policy.enforce_scope(alpha_only, "project:other")
        assert exc_info.value.status_code == 403
        assert exc_info.value.code == "FORBIDDEN_SCOPE"

        # Concrete authorized scopes allowed.
        assert policy.enforce_scope(star, " public ") == "public"
        assert policy.enforce_scope(proj_wc, "project:alpha") == "project:alpha"
        assert policy.enforce_scope(alpha_only, "project:alpha") == "project:alpha"


class TestEnforceProjectCodeScope:
    def test_none_mode_returns_canonical_scope_and_validates_code(self) -> None:
        policy = AuthPolicy(mode="none")
        assert enforce_project_code_scope(policy, None, "Alpha_01") == "project:alpha_01"
        assert enforce_project_code_scope(policy, ANONYMOUS_PRINCIPAL, "my project") == "project:my_project"

        with pytest.raises(ValueError, match="invalid project_code"):
            enforce_project_code_scope(policy, None, "../secret")

    def test_api_key_mode_auth_scope_and_invalid_code(self) -> None:
        policy = AuthPolicy(mode="api_key")
        alpha = AuthPrincipal(
            caller_id="alpha",
            role="reader",
            allowed_scopes=frozenset({"project:alpha"}),
            authenticated=True,
        )
        proj_wc = AuthPrincipal(
            caller_id="wc",
            role="admin",
            allowed_scopes=frozenset({"project:*"}),
            authenticated=True,
        )

        # Unauthenticated contexts fail closed with 401.
        for principal in (None, ANONYMOUS_PRINCIPAL):
            with pytest.raises(GatewayAuthError) as exc_info:
                enforce_project_code_scope(policy, principal, "alpha")
            assert exc_info.value.status_code == 401
            assert exc_info.value.code == "UNAUTHORIZED"

        # Authorized concrete code returns canonical project:<code>.
        assert enforce_project_code_scope(policy, alpha, " Alpha ") == "project:alpha"
        assert enforce_project_code_scope(policy, proj_wc, "beta_02") == "project:beta_02"

        # Unauthorized project code fails with 403.
        with pytest.raises(GatewayAuthError) as exc_info:
            enforce_project_code_scope(policy, alpha, "secret")
        assert exc_info.value.status_code == 403
        assert exc_info.value.code == "FORBIDDEN_SCOPE"

        # Invalid project code re-raises ValueError so caller can return 404.
        for bad_code in ("x", "../etc/passwd", "project:alpha", "alpha\x00beta"):
            with pytest.raises(ValueError, match="invalid project_code"):
                enforce_project_code_scope(policy, proj_wc, bad_code)


class TestPolicyFailClosedAndConfigValidation:
    def test_empty_keys_in_api_key_mode_fails_closed(self) -> None:
        policy = AuthPolicy.from_settings(_settings(gateway_auth_mode="api_key"))
        for headers in (
            {},
            {"Authorization": "Bearer any-key"},
            {"X-API-Key": "any-key"},
        ):
            with pytest.raises(GatewayAuthError) as exc_info:
                policy.authenticate_headers(headers)
            assert exc_info.value.status_code == 401
            assert exc_info.value.code == "UNAUTHORIZED"

    def test_duplicate_keys_rejected_within_and_across_sources(self, tmp_path: Path) -> None:
        dup_json = json.dumps(
            [{"key": "pk-dup", "caller_id": "a"}, {"key": "pk-dup", "caller_id": "b"}]
        )
        with pytest.raises(ValueError, match="Duplicate API key"):
            AuthPolicy.from_settings(
                _settings(gateway_auth_mode="api_key", gateway_api_keys_json=dup_json)
            )

        keys_file = tmp_path / "keys.json"
        keys_file.write_text(json.dumps([{"key": "pk-shared", "caller_id": "file_user"}]), encoding="utf-8")
        with pytest.raises(ValueError, match="Duplicate API key"):
            AuthPolicy.from_settings(
                _settings(
                    gateway_auth_mode="api_key",
                    gateway_api_keys_json=json.dumps([{"key": "pk-shared", "caller_id": "env_user"}]),
                    gateway_api_keys_file=keys_file,
                )
            )

    def test_malformed_json_and_yaml_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="Malformed GATEWAY_API_KEYS_JSON"):
            AuthPolicy.from_settings(
                _settings(gateway_auth_mode="api_key", gateway_api_keys_json="{not valid json")
            )

        bad_json_file = tmp_path / "bad.json"
        bad_json_file.write_text("[{broken", encoding="utf-8")
        with pytest.raises(ValueError, match="Malformed JSON"):
            AuthPolicy.from_settings(
                _settings(gateway_auth_mode="api_key", gateway_api_keys_file=bad_json_file)
            )

        bad_yaml_file = tmp_path / "bad.yaml"
        bad_yaml_file.write_text("keys:\n  - key: [unterminated\n", encoding="utf-8")
        with pytest.raises(ValueError, match="Malformed YAML"):
            AuthPolicy.from_settings(
                _settings(gateway_auth_mode="api_key", gateway_api_keys_file=bad_yaml_file)
            )

    def test_public_bind_blocks_0_0_0_0_with_auth_none(self) -> None:
        with pytest.raises(ValueError, match="GATEWAY_AUTH_MODE=api_key"):
            validate_public_bind_policy(host="0.0.0.0", auth_mode="none")
        validate_public_bind_policy(host="0.0.0.0", auth_mode="api_key")
        validate_public_bind_policy(host="127.0.0.1", auth_mode="none")


class TestZeroIOHealthzAndMcpInvariants:
    def test_healthz_is_zero_io(self) -> None:
        class _NoIoService:
            def health(self) -> dict[str, str]:
                return {"status": "ok", "service": "polymer-kb"}

        app = create_app(_NoIoService(), enable_mcp_http=False)  # type: ignore[arg-type]
        with (
            patch(
                "polymer_kb.api.middleware.get_settings",
                side_effect=AssertionError("get_settings must not be called for /healthz"),
            ),
            patch(
                "polymer_kb.db.connection.connect",
                side_effect=AssertionError("db.connection.connect must not be called for /healthz"),
            ),
            TestClient(app) as client,
        ):
            resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

    def test_fastmcp_exposes_exact_four_tools(self) -> None:
        server = create_mcp_server(object(), auth_policy=AuthPolicy(mode="none"))  # type: ignore[arg-type]

        async def _list() -> list[str]:
            tools = await server.list_tools()
            return sorted(tool.name for tool in tools)

        assert asyncio.run(_list()) == [
            "get_evidence_source",
            "query_structured_properties",
            "resolve_material_entity",
            "search_literature_evidence",
        ]
