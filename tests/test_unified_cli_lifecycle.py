"""Offline tests for the unified polymer-kb full-lifecycle CLI and MCP server.

No live PostgreSQL, Milvus, or DashScope calls are made.
"""

from __future__ import annotations

import inspect
import json
from typing import Any

import pytest
from fastmcp import FastMCP

import polymer_kb.cli as cli_mod
import polymer_kb.mcp.server as mcp_server_mod
import polymer_kb.runtime as runtime_mod
from polymer_kb.api.schemas import ReadinessResponse


class _FakeReadinessService:
    def __init__(self, status: str = "ready", detail: str | None = None) -> None:
        self._status = status
        self._detail = detail
        self.calls = 0

    def readiness(self) -> ReadinessResponse:
        self.calls += 1
        return ReadinessResponse(
            status=self._status,  # type: ignore[arg-type]
            postgres_ok=self._status == "ready",
            index_ok=self._status == "ready",
            retrieval_backend="pg_local_fallback",
            documents_ready=3,
            active_blocks=12,
            searchable_properties=8,
            outbox_pending=0,
            detail=self._detail,
        )


class _FakeHandle:
    def __init__(self, service: Any) -> None:
        self.service = service
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


def _patch_cli_builder(monkeypatch: pytest.MonkeyPatch, service: Any) -> dict[str, Any]:
    seen: dict[str, Any] = {"closed": 0}

    def build(target: Any, *, direct: bool = False, enable_verification: bool = True) -> tuple:
        seen["target"] = target
        seen["direct"] = direct
        seen["enable_verification"] = enable_verification

        def close_all() -> None:
            seen["closed"] += 1

        return service, close_all

    monkeypatch.setattr("polymer_kb.cli.build_cli_service", build)
    return seen


def test_legacy_ui_hack_removed_and_bind_shim_callable() -> None:
    assert not hasattr(cli_mod, "_load_api_without_ui")
    assert callable(cli_mod._bind_api_classes)
    assert cli_mod._bind_api_classes() is None
    assert cli_mod.AnswerRequest is not None
    assert cli_mod.AnswerResponse is not None
    assert cli_mod.EvidenceSourceResponse is not None
    assert cli_mod.PolymerKBService is not None


def test_status_ready_and_degraded_and_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    ready_svc = _FakeReadinessService(status="ready")
    seen = _patch_cli_builder(monkeypatch, ready_svc)
    code = cli_mod.main(["status", "--profile", "stress100", "--direct"])
    captured = capsys.readouterr()

    assert code == 0
    assert seen["closed"] == 1
    assert seen["direct"] is True
    assert seen["target"].profile == "stress100"
    assert seen["target"].db_name == "polymer_kb_stress100"
    assert "status=ready" in captured.out
    assert "retrieval_backend=pg_local_fallback" in captured.out

    degraded_svc = _FakeReadinessService(status="degraded", detail="index offline")
    seen_deg = _patch_cli_builder(monkeypatch, degraded_svc)
    code_deg = cli_mod.main(["status", "--json"])
    captured_deg = capsys.readouterr()

    assert code_deg == 1
    assert seen_deg["closed"] == 1
    payload = json.loads(captured_deg.out)
    assert payload["status"] == "degraded"
    assert payload["detail"] == "index offline"
    assert payload["postgres_ok"] is False


def test_cli_mcp_stdio_and_http_and_closes_on_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    service = _FakeReadinessService()
    seen = _patch_cli_builder(monkeypatch, service)
    calls: list[dict[str, Any]] = []

    class _FakeMCP:
        def __init__(self, bound_service: Any) -> None:
            calls.append({"service": bound_service})

        def run(self, **kwargs: Any) -> None:
            if kwargs.get("transport") == "streamable-http":
                inspect.signature(FastMCP.run_http_async).bind(None, **kwargs)
            calls[-1]["run_kwargs"] = kwargs

    monkeypatch.setattr("polymer_kb.cli.create_mcp_server", lambda svc: _FakeMCP(svc))

    assert cli_mod.main(["mcp", "--transport", "stdio"]) == 0
    assert seen["closed"] == 1
    assert seen["enable_verification"] is True
    assert calls[-1]["service"] is service
    assert calls[-1]["run_kwargs"] == {"transport": "stdio"}

    seen_http = _patch_cli_builder(monkeypatch, service)
    code_http = cli_mod.main(
        [
            "mcp",
            "--transport",
            "http",
            "--host",
            "0.0.0.0",
            "--allow-insecure-public",
            "--port",
            "8009",
            "--path",
            "/mcp",
            "--profile",
            "stress100",
            "--direct",
            "--no-verify",
        ]
    )
    assert code_http == 0
    assert seen_http["closed"] == 1
    assert seen_http["direct"] is True
    assert seen_http["enable_verification"] is False
    assert seen_http["target"].profile == "stress100"
    assert calls[-1]["service"] is service
    assert calls[-1]["run_kwargs"] == {
        "transport": "streamable-http",
        "host": "0.0.0.0",
        "port": 8009,
        "path": "/mcp",
        "stateless_http": True,
    }

    class _BoomMCP:
        def run(self, **_kwargs: Any) -> None:
            raise RuntimeError("mcp boom")

    seen_err = _patch_cli_builder(monkeypatch, service)
    monkeypatch.setattr("polymer_kb.cli.create_mcp_server", lambda _svc: _BoomMCP())
    code_err = cli_mod.main(["mcp", "--transport", "http"])
    captured = capsys.readouterr()

    assert code_err == 1
    assert seen_err["closed"] == 1
    assert "mcp boom" in captured.err


def test_mcp_server_main_default_stdio_vs_custom_http(monkeypatch: pytest.MonkeyPatch) -> None:
    default_runs: list[dict[str, Any]] = []
    monkeypatch.setattr(
        mcp_server_mod.mcp,
        "run",
        lambda **kwargs: default_runs.append(kwargs),
    )

    def _should_not_build(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("default stdio should not call build_runtime")

    monkeypatch.setattr(mcp_server_mod, "build_runtime", _should_not_build)
    assert mcp_server_mod.main([]) == 0
    assert default_runs == [{"transport": "stdio"}]

    fake_service = object()
    fake_handle = _FakeHandle(fake_service)
    seen: dict[str, Any] = {}

    def _fake_build(target: Any, *, direct: bool = False, enable_verification: bool = True) -> Any:
        seen["target"] = target
        seen["direct"] = direct
        seen["enable_verification"] = enable_verification
        return fake_handle

    class _FakeServer:
        def __init__(self, svc: Any) -> None:
            seen["service"] = svc

        def run(self, **kwargs: Any) -> None:
            if kwargs.get("transport") == "streamable-http":
                inspect.signature(FastMCP.run_http_async).bind(None, **kwargs)
            seen["run_kwargs"] = kwargs

    monkeypatch.setattr(mcp_server_mod, "build_runtime", _fake_build)
    monkeypatch.setattr(mcp_server_mod, "create_mcp_server", lambda svc: _FakeServer(svc))

    code = mcp_server_mod.main(
        ["--profile", "stress100", "--transport", "http", "--port", "8012", "--direct"]
    )
    assert code == 0
    assert seen["target"].profile == "stress100"
    assert seen["target"].db_name == "polymer_kb_stress100"
    assert seen["direct"] is True
    assert seen["enable_verification"] is True
    assert seen["service"] is fake_service
    assert seen["run_kwargs"] == {
        "transport": "streamable-http",
        "host": "127.0.0.1",
        "port": 8012,
        "path": "/mcp",
        "stateless_http": True,
    }
    assert fake_handle.closed == 1


def test_db_migrate_resolves_profile_and_respects_explicit_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr("polymer_kb.db.migrate.main", lambda argv: calls.append(list(argv)) or 0)

    stress_url = cli_mod.resolve_profile_target(profile="stress100").database_url
    assert cli_mod.main(["db", "migrate", "--profile", "stress100"]) == 0
    assert calls[-1] == ["--database-url", stress_url]

    explicit = "postgresql://user:pass@localhost:5432/explicit_db"
    assert (
        cli_mod.main(["db", "migrate", "--profile", "stress100", "--database-url", explicit]) == 0
    )
    assert calls[-1] == ["--database-url", explicit]


def test_ingest_forwards_flags_and_preserves_explicit_database_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "polymer_kb.ingestion.pipeline.main",
        lambda argv: calls.append(list(argv)) or 0,
    )

    stress_url = cli_mod.resolve_profile_target(profile="stress100").database_url
    assert (
        cli_mod.main(["ingest", "sample.pdf", "--profile", "stress100", "--doc-type", "TDS", "--json"])
        == 0
    )
    assert calls[-1] == [
        "ingest",
        "sample.pdf",
        "--doc-type",
        "TDS",
        "--json",
        "--database-url",
        stress_url,
    ]

    explicit = "postgresql://user:pass@localhost:5432/other_db"
    assert (
        cli_mod.main(
            [
                "ingest",
                "--profile",
                "stress100",
                "sample.pdf",
                "--database-url",
                explicit,
            ]
        )
        == 0
    )
    assert calls[-1] == ["ingest", "sample.pdf", "--database-url", explicit]


def test_review_forwards_with_injected_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "polymer_kb.ingestion.review_cli.main",
        lambda argv: calls.append(list(argv)) or 0,
    )

    stress_url = cli_mod.resolve_profile_target(profile="stress100").database_url
    assert cli_mod.main(["review", "list", "--profile", "stress100", "--json"]) == 0
    assert calls[-1] == ["list", "--json", "--database-url", stress_url]

    assert cli_mod.main(["review", "--profile=stress100", "list", "--status", "open"]) == 0
    assert calls[-1] == ["list", "--status", "open", "--database-url", stress_url]


def test_sync_worker_and_reconcile_harmonize_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    worker_calls: list[list[str]] = []
    reconcile_calls: list[list[str]] = []
    monkeypatch.setattr(
        "polymer_kb.sync.worker.main",
        lambda argv: worker_calls.append(list(argv)) or 0,
    )
    monkeypatch.setattr(
        "polymer_kb.sync.reconcile.main",
        lambda argv: reconcile_calls.append(list(argv)) or 0,
    )

    stress_target = cli_mod.resolve_profile_target(profile="stress100")
    assert cli_mod.main(["sync", "worker", "--profile", "stress100", "--drain"]) == 0
    assert worker_calls[-1] == [
        "--drain",
        "--database-url",
        stress_target.database_url,
        "--collection-name",
        stress_target.collection_name,
    ]

    assert (
        cli_mod.main(
            [
                "sync",
                "reconcile",
                "--profile",
                "stress100",
                "--collection",
                "custom_col",
                "--check",
            ]
        )
        == 0
    )
    assert reconcile_calls[-1] == [
        "--check",
        "--database-url",
        stress_target.database_url,
        "--collection-name",
        "custom_col",
    ]


def test_forwarded_help_and_invalid_profile(capsys: Any) -> None:
    code = cli_mod.main(["ingest", "--help"])
    captured = capsys.readouterr()
    assert code == 0
    assert "pdf_path" in captured.out

    code_sync = cli_mod.main(["sync", "--help"])
    captured_sync = capsys.readouterr()
    assert code_sync == 0
    assert "worker" in captured_sync.out
    assert "reconcile" in captured_sync.out

    code_bad = cli_mod.main(["ingest", "--profile", "unknown", "sample.pdf"])
    captured_bad = capsys.readouterr()
    assert code_bad == 2
    assert "unknown profile" in captured_bad.err


def test_cli_redact_secrets_does_not_call_runtime_get_settings_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom_settings() -> Any:
        raise RuntimeError("settings unavailable")

    runtime_calls = 0

    def _spy_runtime_get_settings() -> Any:
        nonlocal runtime_calls
        runtime_calls += 1
        raise AssertionError("runtime.get_settings must not be called when cli.get_settings fails")

    monkeypatch.setattr(cli_mod, "get_settings", _boom_settings)
    monkeypatch.setattr(runtime_mod, "get_settings", _spy_runtime_get_settings)

    text = (
        "Authorization: Bearer tok-secret-999 "
        "X-API-Key: api-key-secret-888 "
        "postgresql://user:pw-secret-777@127.0.0.1:5432/db"
    )
    redacted = cli_mod.redact_secrets(text)

    assert runtime_calls == 0
    assert "tok-secret-999" not in redacted
    assert "api-key-secret-888" not in redacted
    assert "pw-secret-777" not in redacted
    assert "Bearer [REDACTED]" in redacted
    assert "X-API-Key: [REDACTED]" in redacted
    assert "://[REDACTED]@" in redacted


def test_mcp_server_main_default_stdio_redacts_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    def _boom_run(**_kwargs: Any) -> None:
        raise RuntimeError("Authorization: Bearer stdio-leak-123 X-API-Key: stdio-key-456")

    monkeypatch.setattr(mcp_server_mod.mcp, "run", _boom_run)

    code = mcp_server_mod.main([])
    captured = capsys.readouterr()

    assert code == 1
    assert "stdio-leak-123" not in captured.err
    assert "stdio-key-456" not in captured.err
    assert "Bearer [REDACTED]" in captured.err
    assert "X-API-Key: [REDACTED]" in captured.err


def test_mcp_server_main_custom_stdio_and_closes_on_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    fake_service = object()
    fake_handle = _FakeHandle(fake_service)
    seen: dict[str, Any] = {}

    def _fake_build(target: Any, *, direct: bool = False, enable_verification: bool = True) -> Any:
        seen["target"] = target
        seen["direct"] = direct
        seen["enable_verification"] = enable_verification
        return fake_handle

    class _StdioServer:
        def __init__(self, svc: Any) -> None:
            seen["service"] = svc

        def run(self, **kwargs: Any) -> None:
            seen["run_kwargs"] = kwargs

    monkeypatch.setattr(mcp_server_mod, "build_runtime", _fake_build)
    monkeypatch.setattr(mcp_server_mod, "create_mcp_server", lambda svc: _StdioServer(svc))

    assert mcp_server_mod.main(["--transport", "stdio", "--profile", "stress100"]) == 0
    assert seen["target"].profile == "stress100"
    assert seen["service"] is fake_service
    assert seen["run_kwargs"] == {"transport": "stdio"}
    assert fake_handle.closed == 1

    err_handle = _FakeHandle(fake_service)
    monkeypatch.setattr(mcp_server_mod, "build_runtime", lambda *_a, **_kw: err_handle)

    class _BoomServer:
        def run(self, **_kwargs: Any) -> None:
            raise RuntimeError("boom X-API-Key: secret-close-999")

    monkeypatch.setattr(mcp_server_mod, "create_mcp_server", lambda _svc: _BoomServer())
    code_err = mcp_server_mod.main(["--transport", "http", "--profile", "stress100"])
    captured = capsys.readouterr()

    assert code_err == 1
    assert err_handle.closed == 1
    assert "secret-close-999" not in captured.err
    assert "X-API-Key: [REDACTED]" in captured.err


def test_cli_edge_cases_and_equals_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    assert cli_mod.main([]) == 2
    assert "usage: polymer-kb" in capsys.readouterr().err

    assert cli_mod.main(["db"]) == 2
    assert "usage: polymer-kb db" in capsys.readouterr().err

    assert cli_mod.main(["sync"]) == 2
    assert "usage: polymer-kb sync" in capsys.readouterr().err

    assert cli_mod.main(["sync", "bogus"]) == 2
    assert "unknown sync subcommand" in capsys.readouterr().err

    assert cli_mod.main(["ask", "hello", "--profile"]) == 2
    capsys.readouterr()

    assert cli_mod.main(["ingest", "--profile"]) == 2
    assert "--profile requires a value" in capsys.readouterr().err

    assert cli_mod.main(["review", "list", "--db-name"]) == 2
    assert "--db-name requires a value" in capsys.readouterr().err

    assert cli_mod.main(["sync", "worker", "--drain", "--collection"]) == 2
    assert "--collection requires a value" in capsys.readouterr().err

    ingest_calls: list[list[str]] = []
    monkeypatch.setattr(
        "polymer_kb.ingestion.pipeline.main",
        lambda argv: ingest_calls.append(list(argv)) or 0,
    )
    explicit_url = "postgresql://u:p@localhost:5432/custom"
    assert (
        cli_mod.main(
            [
                "ingest",
                "--profile=stress100",
                "doc.pdf",
                f"--database-url={explicit_url}",
            ]
        )
        == 0
    )
    assert ingest_calls[-1] == ["ingest", "doc.pdf", f"--database-url={explicit_url}"]

    worker_calls: list[list[str]] = []
    monkeypatch.setattr(
        "polymer_kb.sync.worker.main",
        lambda argv: worker_calls.append(list(argv)) or 0,
    )
    assert (
        cli_mod.main(
            [
                "sync",
                "worker",
                "--profile=stress100",
                f"--database-url={explicit_url}",
                "--collection-name=my_explicit_col",
                "--drain",
            ]
        )
        == 0
    )
    assert worker_calls[-1] == [
        f"--database-url={explicit_url}",
        "--collection-name=my_explicit_col",
        "--drain",
    ]


@pytest.mark.parametrize("auth_mode", ["none", "api_key"])
def test_standalone_mcp_http_wraps_governance_middleware_unconditionally(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
) -> None:
    from polymer_kb.api.middleware import GatewayGovernanceMiddleware

    class _FakeSettings:
        gateway_auth_mode = auth_mode
        gateway_api_keys_json = (
            '[{"key":"pk-standalone-test","caller_id":"bot","role":"reader","allowed_scopes":["public"]}]'
            if auth_mode == "api_key"
            else ""
        )
        gateway_api_keys_file = None
        gateway_allow_insecure_public_bind = False
        gateway_mcp_stateless_http = True
        cors_origins_list: tuple[str, ...] = ("https://ui.example.test",)
        gateway_max_concurrent_llm = 8
        gateway_llm_queue_timeout_s = 12.5
        gateway_llm_rate_limit_per_min = 45
        gateway_llm_rate_limit_burst = 9
        gateway_trusted_proxies = "10.0.0.0/8"
        gateway_redis_url = "redis://127.0.0.1:6379/2"
        gateway_audit_log_enabled = True

    cli_captured: dict[str, Any] = {}
    mod_captured: dict[str, Any] = {}

    def _make_fake_server(bucket: dict[str, Any]) -> Any:
        class _FakeHTTPApp:
            def add_middleware(self, mw_cls: Any, **kwargs: Any) -> None:
                bucket["mw_cls"] = mw_cls
                bucket["mw_kwargs"] = kwargs

        class _FakeHTTPServer:
            def http_app(
                self,
                *,
                path: str = "/mcp",
                transport: str = "streamable-http",
                stateless_http: bool = False,
            ) -> _FakeHTTPApp:
                bucket["http_app_kwargs"] = {
                    "path": path,
                    "transport": transport,
                    "stateless_http": stateless_http,
                }
                return _FakeHTTPApp()

        return _FakeHTTPServer()

    # 1) polymer-kb mcp --transport http
    service = _FakeReadinessService()
    seen_cli = _patch_cli_builder(monkeypatch, service)
    resolved_target = cli_mod.resolve_profile_target(profile="v1")
    monkeypatch.setattr(cli_mod, "resolve_profile_target", lambda **_kw: resolved_target)
    monkeypatch.setattr(cli_mod, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(
        cli_mod,
        "create_mcp_server",
        lambda _svc, **_kw: _make_fake_server(cli_captured),
    )
    monkeypatch.setattr(
        cli_mod.uvicorn,
        "run",
        lambda app, **kw: cli_captured.update({"uvicorn_app": app, "uvicorn_kwargs": kw}),
    )

    assert cli_mod.main(["mcp", "--transport", "http", "--port", "8011", "--path", "/mcp"]) == 0
    assert seen_cli["closed"] == 1
    assert cli_captured["http_app_kwargs"] == {
        "path": "/mcp",
        "transport": "streamable-http",
        "stateless_http": True,
    }
    assert cli_captured["mw_cls"] is GatewayGovernanceMiddleware
    assert cli_captured["mw_kwargs"]["auth_policy"].mode == auth_mode
    assert cli_captured["mw_kwargs"]["max_concurrent_llm"] == 8
    assert cli_captured["mw_kwargs"]["llm_queue_timeout_s"] == 12.5
    assert cli_captured["mw_kwargs"]["llm_rate_limit_per_min"] == 45
    assert cli_captured["mw_kwargs"]["llm_rate_limit_burst"] == 9
    assert cli_captured["mw_kwargs"]["trusted_proxies"] == "10.0.0.0/8"
    assert cli_captured["mw_kwargs"]["redis_url"] == "redis://127.0.0.1:6379/2"
    assert cli_captured["mw_kwargs"]["audit_log_enabled"] is True

    # 2) python -m polymer_kb.mcp.server --transport http
    fake_handle = _FakeHandle(service)
    monkeypatch.setattr(mcp_server_mod, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(mcp_server_mod, "build_runtime", lambda *_a, **_kw: fake_handle)
    monkeypatch.setattr(
        mcp_server_mod,
        "create_mcp_server",
        lambda _svc, **_kw: _make_fake_server(mod_captured),
    )
    monkeypatch.setattr(
        mcp_server_mod.uvicorn,
        "run",
        lambda app, **kw: mod_captured.update({"uvicorn_app": app, "uvicorn_kwargs": kw}),
    )

    assert (
        mcp_server_mod.main(["--transport", "http", "--port", "8013", "--path", "/mcp"]) == 0
    )
    assert fake_handle.closed == 1
    assert mod_captured["http_app_kwargs"] == {
        "path": "/mcp",
        "transport": "streamable-http",
        "stateless_http": True,
    }
    assert mod_captured["mw_cls"] is GatewayGovernanceMiddleware
    assert mod_captured["mw_kwargs"]["auth_policy"].mode == auth_mode
    assert mod_captured["mw_kwargs"]["max_concurrent_llm"] == 8
    assert mod_captured["mw_kwargs"]["llm_queue_timeout_s"] == 12.5
    assert mod_captured["mw_kwargs"]["llm_rate_limit_per_min"] == 45
    assert mod_captured["mw_kwargs"]["llm_rate_limit_burst"] == 9
    assert mod_captured["mw_kwargs"]["trusted_proxies"] == "10.0.0.0/8"
    assert mod_captured["mw_kwargs"]["redis_url"] == "redis://127.0.0.1:6379/2"
    assert mod_captured["mw_kwargs"]["audit_log_enabled"] is True
