"""Wave 19 Slice 3 tests: non-sensitive browser OIDC PKCE config endpoint."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal, is_auth_exempt_path
from polymer_kb.config import Settings, get_settings

_ROOT = Path(__file__).resolve().parents[1]


def _make_api_key_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-alice": AuthPrincipal(
                caller_id="alice",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
                auth_method="api_key",
            )
        },
    )


def _clear_oidc_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GATEWAY_OIDC_BROWSER_AUTHORIZE_URL",
        "GATEWAY_OIDC_BROWSER_TOKEN_URL",
        "GATEWAY_OIDC_BROWSER_CLIENT_ID",
        "GATEWAY_OIDC_BROWSER_SCOPES",
        "GATEWAY_OIDC_BROWSER_REDIRECT_PATH",
        "GATEWAY_OIDC_HS256_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()


def test_oidc_config_disabled_by_default_and_never_leaks_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_oidc_env(monkeypatch)
    monkeypatch.setenv("GATEWAY_OIDC_HS256_SECRET", "super-secret-hs256-value-at-least-32-bytes!")
    get_settings.cache_clear()
    try:
        app = create_app(SimpleNamespace(), auth_policy=_make_api_key_policy())
        client = TestClient(app)

        resp = client.get("/api/v1/auth/oidc-config")
        assert resp.status_code == 200
        body = resp.json()
        assert body == {
            "enabled": False,
            "authorization_endpoint": None,
            "token_endpoint": None,
            "client_id": None,
            "scopes": [],
            "redirect_path": "/",
            "pkce_method": "S256",
        }
        assert "super-secret" not in resp.text
        assert "client_secret" not in resp.text
    finally:
        get_settings.cache_clear()


def test_oidc_config_valid_https_and_exempt_get_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_oidc_env(monkeypatch)
    monkeypatch.setenv("GATEWAY_OIDC_BROWSER_AUTHORIZE_URL", "https://idp.example.com/oauth2/authorize")
    monkeypatch.setenv("GATEWAY_OIDC_BROWSER_TOKEN_URL", "https://idp.example.com/oauth2/token")
    monkeypatch.setenv("GATEWAY_OIDC_BROWSER_CLIENT_ID", "polymer-kb-web")
    monkeypatch.setenv("GATEWAY_OIDC_BROWSER_SCOPES", "openid profile, email profile")
    monkeypatch.setenv("GATEWAY_OIDC_BROWSER_REDIRECT_PATH", "/explorer")
    monkeypatch.setenv("GATEWAY_OIDC_HS256_SECRET", "do-not-expose-this-hs256-secret-32bytes!!")
    get_settings.cache_clear()
    try:
        assert is_auth_exempt_path("/api/v1/auth/oidc-config", "GET") is True
        assert is_auth_exempt_path("/api/v1/auth/oidc-config", "HEAD") is True
        assert is_auth_exempt_path("/api/v1/auth/oidc-config", "POST") is False

        app = create_app(SimpleNamespace(), auth_policy=_make_api_key_policy())
        client = TestClient(app)

        # Exempt GET works without API key even in api_key mode
        resp = client.get("/api/v1/auth/oidc-config")
        assert resp.status_code == 200
        assert resp.json() == {
            "enabled": True,
            "authorization_endpoint": "https://idp.example.com/oauth2/authorize",
            "token_endpoint": "https://idp.example.com/oauth2/token",
            "client_id": "polymer-kb-web",
            "scopes": ["openid", "profile", "email"],
            "redirect_path": "/explorer",
            "pkce_method": "S256",
        }
        assert "do-not-expose" not in resp.text

        # Non-GET must NOT bypass auth middleware
        post_resp = client.post("/api/v1/auth/oidc-config")
        assert post_resp.status_code == 401
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    "auth_url,token_url",
    [
        ("http://localhost:8080/realms/dev/auth", "http://localhost:8080/realms/dev/token"),
        ("http://127.0.0.1:9000/auth", "http://127.0.0.1:9000/token"),
        ("http://[::1]:9000/auth", "http://[::1]:9000/token"),
    ],
)
def test_oidc_config_allows_loopback_http_for_local_dev(
    monkeypatch: pytest.MonkeyPatch,
    auth_url: str,
    token_url: str,
) -> None:
    _clear_oidc_env(monkeypatch)
    monkeypatch.setenv("GATEWAY_OIDC_BROWSER_AUTHORIZE_URL", auth_url)
    monkeypatch.setenv("GATEWAY_OIDC_BROWSER_TOKEN_URL", token_url)
    monkeypatch.setenv("GATEWAY_OIDC_BROWSER_CLIENT_ID", "local-dev-spa")
    get_settings.cache_clear()
    try:
        app = create_app(SimpleNamespace(), auth_policy=AuthPolicy(mode="none"))
        client = TestClient(app)
        resp = client.get("/api/v1/auth/oidc-config")
        assert resp.status_code == 200
        data = resp.json()
        assert data["enabled"] is True
        assert data["authorization_endpoint"] == auth_url
        assert data["token_endpoint"] == token_url
        assert data["pkce_method"] == "S256"
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    "auth_url,token_url,client_id",
    [
        ("http://idp.example.com/auth", "https://idp.example.com/token", "cid"),
        ("https://idp.example.com/auth", "http://idp.example.com/token", "cid"),
        ("https://user:pass@idp.example.com/auth", "https://idp.example.com/token", "cid"),
        ("https://idp.example.com/auth", "https://user:pass@idp.example.com/token", "cid"),
        ("https://idp.example.com/auth#frag", "https://idp.example.com/token", "cid"),
        ("javascript:alert(1)", "https://idp.example.com/token", "cid"),
        ("https://idp.example.com/auth", "", "cid"),
        ("https://idp.example.com/auth", "https://idp.example.com/token", "   "),
    ],
)
def test_oidc_config_fail_closed_on_unsafe_or_incomplete_endpoints(
    monkeypatch: pytest.MonkeyPatch,
    auth_url: str,
    token_url: str,
    client_id: str,
) -> None:
    _clear_oidc_env(monkeypatch)
    monkeypatch.setenv("GATEWAY_OIDC_BROWSER_AUTHORIZE_URL", auth_url)
    monkeypatch.setenv("GATEWAY_OIDC_BROWSER_TOKEN_URL", token_url)
    monkeypatch.setenv("GATEWAY_OIDC_BROWSER_CLIENT_ID", client_id)
    get_settings.cache_clear()
    try:
        app = create_app(SimpleNamespace(), auth_policy=AuthPolicy(mode="none"))
        client = TestClient(app)
        resp = client.get("/api/v1/auth/oidc-config")
        assert resp.status_code == 200
        data = resp.json()
        assert data["enabled"] is False
        assert data["authorization_endpoint"] is None
        assert data["token_endpoint"] is None
        assert data["client_id"] is None
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    "bad_path",
    [
        "//evil.example.com/cb",
        "https://evil.example.com/cb",
        "http://evil.example.com/cb",
        "relative/path",
        "/bad\\path",
        "/bad\npath",
    ],
)
def test_settings_rejects_open_redirect_paths_and_handler_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    bad_path: str,
) -> None:
    with pytest.raises(ValidationError):
        Settings(gateway_oidc_browser_redirect_path=bad_path)

    # Also verify route handler fails closed even if raw setting bypasses validator
    app_mod = sys.modules["polymer_kb.api.app"]

    fake_settings = {
        "gateway_oidc_browser_authorize_url": "https://idp.example.com/auth",
        "gateway_oidc_browser_token_url": "https://idp.example.com/token",
        "gateway_oidc_browser_client_id": "cid",
        "gateway_oidc_browser_scopes": "openid",
        "gateway_oidc_browser_redirect_path": bad_path,
    }
    monkeypatch.setattr(app_mod, "_safe_get_setting", lambda attr, default: fake_settings.get(attr, default))
    app = create_app(SimpleNamespace(), auth_policy=AuthPolicy(mode="none"))
    client = TestClient(app)
    resp = client.get("/api/v1/auth/oidc-config")
    assert resp.status_code == 200
    assert resp.json()["enabled"] is False


def test_openapi_public_remains_15_and_full_has_oidc_config_37_paths() -> None:
    app = create_app(SimpleNamespace(), auth_policy=AuthPolicy(mode="none"))
    client = TestClient(app)

    pub_spec = client.get("/openapi.json").json()
    assert len(pub_spec["paths"]) == 15
    assert "/api/v1/auth/oidc-config" not in pub_spec["paths"]

    full_spec = client.get("/openapi-full.json").json()
    full_paths = full_spec["paths"]
    assert "/api/v1/auth/oidc-config" in full_paths
    assert len(full_paths) == 37
    op_count = sum(
        1
        for methods in full_paths.values()
        for m in methods
        if m.lower() in {"get", "post", "put", "patch", "delete", "options", "head", "trace"}
    )
    assert op_count == 39


def test_healthz_remains_zero_io_and_no_forbidden_imports() -> None:
    called = False

    def _boom():
        nonlocal called
        called = True
        raise AssertionError("DB should not be touched by /healthz")

    svc = SimpleNamespace(
        health=lambda: {"status": "ok", "service": "polymer-kb"},
        readiness=_boom,
    )
    app = create_app(svc, auth_policy=AuthPolicy(mode="none"))
    client = TestClient(app)
    assert client.get("/healthz").json() == {"status": "ok", "service": "polymer-kb"}
    assert called is False

    for rel in (
        "src/polymer_kb/config.py",
        "src/polymer_kb/api/auth.py",
        "src/polymer_kb/api/schemas.py",
        "src/polymer_kb/api/app.py",
    ):
        src_text = (_ROOT / rel).read_text(encoding="utf-8")
        for forbidden in ("import awr", "from awr", "import scipy", "import sklearn", "import cryptography"):
            assert forbidden not in src_text, f"forbidden import {forbidden!r} in {rel}"
