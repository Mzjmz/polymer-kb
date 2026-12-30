"""Wave 11.1 Track C (W11-01C) offline unit tests (Pure-RAG M2-B).

Covers:
1. Live `SELECT current_database()` frozen v1 write protection on `POST /api/v1/review/{review_id}/decision`
   and `_helpers._check_conn_frozen_v1_write` / `_current_conn_db_name`, plus admin-only override.
2. Static security & packaging hygiene for `.gitignore`, `docker-compose.yml`,
   `docker-compose.gateway.yml`, `deploy/Caddyfile`, `deploy/nginx.conf`,
   `pyproject.toml`, `requirements.lock`, and `.env.example`.
3. Psycopg 3 IDLE -> INTRANS -> rollback() -> IDLE transaction safety.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import pytest
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import polymer_kb.api._helpers as helpers_mod
import polymer_kb.api.review_api as review_api_mod
from polymer_kb.api.auth import (
    AuthPolicy,
    AuthPrincipal,
    GatewayAuthError,
    LazyAuthPolicy,
    enforce_current_scope,
    get_current_principal,
    get_current_request_id,
)
from polymer_kb.api.middleware import error_envelope, install_gateway_middleware
from polymer_kb.api.review_api import create_review_router
from polymer_kb.ingestion.conflicts import ConflictCheckSummary
from polymer_kb.ingestion.review_cli import ReviewActionResult

ROOT = Path(__file__).resolve().parents[1]


class _FakeTx:
    def __init__(self, conn: _LiveDbFakeConn) -> None:
        self._conn = conn

    def __enter__(self) -> Self:
        self._conn.tx_entered += 1
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class _LiveDbFakeCursor:
    def __init__(self, conn: _LiveDbFakeConn) -> None:
        self._conn = conn
        self._rows: list[Any] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> _LiveDbFakeCursor:
        self._conn.executed.append(sql)
        if "current_database" in sql.lower():
            if self._conn.return_tuple_db:
                self._rows = [(self._conn.live_db_name,)]
            else:
                self._rows = [{"db_name": self._conn.live_db_name}]
            return self
        if self._conn.query_handler is not None:
            self._rows = list(self._conn.query_handler(sql, params or {}))
        else:
            self._rows = []
        return self

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[Any]:
        return list(self._rows)


class _LiveDbFakeConn:
    def __init__(
        self,
        *,
        live_db_name: str = "polymer_kb",
        return_tuple_db: bool = False,
        query_handler: Any | None = None,
    ) -> None:
        self.live_db_name = live_db_name
        self.return_tuple_db = return_tuple_db
        self.query_handler = query_handler
        self.executed: list[str] = []
        self.tx_entered = 0

    def cursor(self, **_kwargs: Any) -> _LiveDbFakeCursor:
        return _LiveDbFakeCursor(self)

    def transaction(self) -> _FakeTx:
        return _FakeTx(self)


class _HiddenDsnFakeService:
    """Simulates a service whose DSN hides the DB name (e.g. pgBouncer / default DB)."""

    def __init__(
        self,
        conn: _LiveDbFakeConn,
        *,
        database_url: str = "postgresql://polymer@127.0.0.1:5432/",
        expose_injected_conn: bool = False,
    ) -> None:
        self._conn = conn if expose_injected_conn else None
        self._pool_conn = conn
        self._database_url = database_url
        self._retriever = None

    @contextmanager
    def _connection(self) -> Iterator[_LiveDbFakeConn]:
        yield self._pool_conn


def _make_auth_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-reviewer": AuthPrincipal(
                caller_id="rev_user",
                role="reviewer",
                allowed_scopes=frozenset({"public", "project:pa66_fr_demo"}),
                authenticated=True,
            ),
            "key-admin": AuthPrincipal(
                caller_id="admin_user",
                role="admin",
                allowed_scopes=frozenset({"*"}),
                authenticated=True,
            ),
        },
    )


def _build_review_app(service: Any, *, auth_policy: AuthPolicy | None = None) -> FastAPI:
    policy = auth_policy or _make_auth_policy()
    policy_provider = LazyAuthPolicy(policy)
    app = FastAPI()

    @app.exception_handler(GatewayAuthError)
    async def _auth_handler(_req: Request, exc: GatewayAuthError) -> JSONResponse:
        return error_envelope(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            request_id=get_current_request_id(),
        )

    def _require_authenticated() -> None:
        current = policy_provider.get()
        if current.mode == "none":
            return
        principal = get_current_principal()
        if principal is None or not principal.authenticated:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Missing authentication context.")

    def _enforce_scope(scope: str) -> str:
        current = policy_provider.get()
        if current.mode == "none":
            return scope
        return enforce_current_scope(current, scope)

    install_gateway_middleware(app, auth_policy=policy_provider, audit_log_enabled=False)
    app.include_router(
        create_review_router(
            service,
            policy_provider=policy_provider,
            require_authenticated=_require_authenticated,
            enforce_scope=_enforce_scope,
        )
    )
    return app


def _hidden_dsn_settings() -> SimpleNamespace:
    return SimpleNamespace(
        pg_database="",
        database_url="postgresql://polymer@127.0.0.1:5432/",
        dashscope_api_key="",
    )


def _assert_live_current_database_checked(conn: _LiveDbFakeConn) -> None:
    assert any("current_database" in sql.lower() for sql in conn.executed), (
        f"Expected SELECT current_database() to run, saw: {conn.executed}"
    )
    assert conn.tx_entered == 0


def test_live_current_database_blocks_review_decision_unless_admin_override() -> None:
    settings = _hidden_dsn_settings()

    def _review_rows(sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        if "FROM review_queue" in sql:
            return [
                {
                    "review_id": 7,
                    "prop_id": "prp_001",
                    "status": "open",
                    "doc_id": "doc_001",
                    "scope_tag": "public",
                    "grade_id": "grd_001",
                    "property_name_std": "tensile_strength",
                }
            ]
        return []

    conn = _LiveDbFakeConn(live_db_name="polymer_kb", query_handler=_review_rows)
    app = _build_review_app(_HiddenDsnFakeService(conn))
    with (
        patch.object(helpers_mod, "get_settings", return_value=settings),
        patch.object(review_api_mod, "get_settings", return_value=settings),
        TestClient(app) as client,
    ):
        r_blk = client.post(
            "/api/v1/review/7/decision",
            headers={"X-API-Key": "key-reviewer"},
            json={"action": "approve", "caller_scope_filter": "public"},
        )
    assert r_blk.status_code == 409
    assert r_blk.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
    _assert_live_current_database_checked(conn)

    conn_adm = _LiveDbFakeConn(live_db_name="polymer_kb", query_handler=_review_rows)
    app_adm = _build_review_app(_HiddenDsnFakeService(conn_adm))
    with (
        patch.object(helpers_mod, "get_settings", return_value=settings),
        patch.object(review_api_mod, "get_settings", return_value=settings),
        TestClient(app_adm) as client,
    ):
        r_adm_blk = client.post(
            "/api/v1/review/7/decision",
            headers={"X-API-Key": "key-admin"},
            json={"action": "approve", "caller_scope_filter": "public"},
        )
    assert r_adm_blk.status_code == 409
    assert r_adm_blk.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
    _assert_live_current_database_checked(conn_adm)

    conn_rev = _LiveDbFakeConn(live_db_name="polymer_kb", query_handler=_review_rows)
    app_rev = _build_review_app(_HiddenDsnFakeService(conn_rev))
    with (
        patch.object(helpers_mod, "get_settings", return_value=settings),
        patch.object(review_api_mod, "get_settings", return_value=settings),
        TestClient(app_rev) as client,
    ):
        r_rev_ovr = client.post(
            "/api/v1/review/7/decision?allow_v1_write=true",
            headers={"X-API-Key": "key-reviewer"},
            json={"action": "approve", "caller_scope_filter": "public"},
        )
    assert r_rev_ovr.status_code == 403
    assert r_rev_ovr.json()["error"]["code"] == "FORBIDDEN_ROLE"

    conn_ok = _LiveDbFakeConn(live_db_name="polymer_kb", query_handler=_review_rows)
    app_ok = _build_review_app(_HiddenDsnFakeService(conn_ok))
    action_res = ReviewActionResult(
        prop_id="prp_001",
        review_status="approved",
        trust_level="expert_verified",
        conflict_group_id=None,
        summary=ConflictCheckSummary(
            partitions=(),
            rechecked_singleton_ids=(),
            restored_auto_approved_ids=(),
            demoted_pending_ids=(),
            secondary_conflict_groups=(),
            touched_cards=(),
        ),
        outbox_seq_ids=(),
    )
    with (
        patch.object(helpers_mod, "get_settings", return_value=settings),
        patch.object(review_api_mod, "get_settings", return_value=settings),
        patch.object(review_api_mod, "approve_property", return_value=action_res),
        TestClient(app_ok) as client,
    ):
        r_ok = client.post(
            "/api/v1/review/7/decision?allow_v1_write=true",
            headers={"X-API-Key": "key-admin"},
            json={"action": "approve", "caller_scope_filter": "public"},
        )
    assert r_ok.status_code == 200
    assert r_ok.json()["review_status"] == "approved"


def test_gitignore_excludes_audit_logs_and_runtime_caches() -> None:
    lines = {
        line.strip()
        for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert "data/logs/" in lines
    assert "data/parsed_cache/" in lines
    assert "data/llm_cache/" in lines
    assert "data/raw_pdfs/" in lines
    assert "volumes/" in lines
    assert ".env" in lines


def test_docker_compose_base_hardening_and_prd_memory_caps() -> None:
    raw = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "seccomp:unconfined" not in raw
    assert "security_opt" not in raw

    doc = yaml.safe_load(raw)
    services = doc["services"]

    assert services["postgres"]["mem_limit"] == "1g"
    assert services["etcd"]["mem_limit"] == "512m"
    assert services["minio"]["mem_limit"] == "1g"
    assert services["milvus-standalone"]["mem_limit"] == "4g"

    for svc_name in ("postgres", "milvus-standalone"):
        ports = services[svc_name]["ports"]
        assert ports
        for mapping in ports:
            assert "127.0.0.1" in str(mapping), f"{svc_name} port not loopback-bound: {mapping}"
            assert "0.0.0.0" not in str(mapping)

    minio_env = services["minio"]["environment"]
    assert minio_env["MINIO_ACCESS_KEY"].startswith("${MINIO_ACCESS_KEY:-")
    assert minio_env["MINIO_SECRET_KEY"].startswith("${MINIO_SECRET_KEY:-")


def test_docker_compose_gateway_mounts_and_env_passthrough() -> None:
    raw = (ROOT / "docker-compose.gateway.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    gw = doc["services"]["gateway"]

    volumes = list(gw["volumes"])
    targets = {mount.split(":", 1)[1] for mount in volumes}
    assert "/app/data/logs" in targets
    assert "/app/data/parsed_cache" in targets
    assert "/app/data/llm_cache" in targets

    env = gw["environment"]
    required_env_keys = (
        "VERIFIER_BASE_URL",
        "VERIFIER_API_KEY",
        "VERIFIER_MODEL",
        "EMBEDDING_MODEL",
        "PG_POOL_ENABLED",
        "PG_POOL_MAX_SIZE",
        "GATEWAY_MCP_STATELESS_HTTP",
        "GATEWAY_LLM_QUEUE_TIMEOUT_S",
        "GATEWAY_AUDIT_LOG_FILE",
        "LLM_CACHE_TENANT_PREFIX",
        "GATEWAY_CIRCUIT_BREAKER_THRESHOLD",
        "GATEWAY_CIRCUIT_BREAKER_RESET_S",
    )
    for key in required_env_keys:
        assert key in env, f"Missing {key} in docker-compose.gateway.yml"
        assert f"${{{key}" in str(env[key]), f"{key} should be parameterized: {env[key]!r}"

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "/app/data/logs" in dockerfile
    assert "/app/data/llm_cache" in dockerfile
    assert "/app/data/parsed_cache" in dockerfile
    assert "chown -R polymer:polymer /app/data" in dockerfile
    assert "/app/web/dist" not in dockerfile


def test_docker_compose_config_exits_zero() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker binary not available")
    proc = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(ROOT / "docker-compose.yml"),
            "-f",
            str(ROOT / "docker-compose.gateway.yml"),
            "config",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"docker compose config failed:\n{proc.stderr}"


def test_caddyfile_and_nginx_stream_answer_unbuffered_and_security_headers() -> None:
    caddy = (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    assert "/api/v1/projects/*/advise/stream" not in caddy
    streaming_match = re.search(r"^[\t ]*@streaming\s+path\s+(.+)$", caddy, re.MULTILINE)
    assert streaming_match is not None
    assert "/api/v1/answer/stream" in streaming_match.group(1)
    assert "flush_interval -1" in caddy
    for hdr in (
        "Content-Security-Policy",
        "Permissions-Policy",
        "Cross-Origin-Opener-Policy",
    ):
        assert hdr in caddy, f"Missing {hdr} in deploy/Caddyfile"
    assert "object-src 'none'" in caddy
    non_docs_match = re.search(r"^[\t ]*@non_docs\s+not\s+path\s+(.+)$", caddy, re.MULTILINE)
    assert non_docs_match is not None, "Missing @non_docs matcher in deploy/Caddyfile"
    for docs_path in ("/docs", "/redoc", "/openapi.json"):
        assert docs_path in non_docs_match.group(1)
    assert re.search(r"header\s+@non_docs\s+Content-Security-Policy\b", caddy) is not None

    nginx = (ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
    assert "/advise/stream" not in nginx
    answer_stream_loc = re.search(
        r"location\s+=\s+/api/v1/answer/stream\s*\{([^}]*)\}",
        nginx,
        re.DOTALL,
    )
    assert answer_stream_loc is not None, (
        "Missing location = /api/v1/answer/stream block in deploy/nginx.conf"
    )
    answer_stream_body = answer_stream_loc.group(1)
    for directive in (
        "proxy_buffering off;",
        "proxy_cache off;",
        "gzip off;",
        "proxy_read_timeout",
        "proxy_send_timeout",
    ):
        assert directive in answer_stream_body, (
            f"Missing {directive!r} inside location = /api/v1/answer/stream block"
        )
    for hdr in (
        "Content-Security-Policy",
        "Permissions-Policy",
        "Cross-Origin-Opener-Policy",
    ):
        assert f"add_header {hdr} " in nginx, f"Missing add_header {hdr} in deploy/nginx.conf"
        assert f"proxy_hide_header {hdr};" in nginx, f"Missing proxy_hide_header {hdr} in deploy/nginx.conf"
    assert "object-src 'none'" in nginx
    docs_loc = re.search(
        r"location\s+~\s+\^/\(docs\(/oauth2-redirect\)\?\|redoc\|openapi\\\.json\)\$\s*\{([^}]*)\}",
        nginx,
        re.DOTALL,
    )
    assert docs_loc is not None, "Missing docs CSP-passthrough location block in deploy/nginx.conf"
    docs_body = docs_loc.group(1)
    assert "Content-Security-Policy" not in docs_body
    assert "add_header Strict-Transport-Security" in docs_body


def test_pyproject_and_requirements_lock_and_env_example_hygiene() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = pyproject["project"]["dependencies"]
    assert any(dep.lower().startswith("defusedxml") for dep in deps), (
        f"defusedxml missing from pyproject.toml dependencies: {deps}"
    )

    lock_path = ROOT / "requirements.lock"
    assert lock_path.is_file(), "requirements.lock must exist"
    lock_raw_bytes = lock_path.read_bytes()
    assert b"\r\n" not in lock_raw_bytes, "requirements.lock must use LF-only line endings"
    assert b"\r" not in lock_raw_bytes, "requirements.lock must not contain CR bytes"

    raw_lines = [
        line.strip()
        for line in lock_raw_bytes.decode("utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert len(raw_lines) >= 20, f"requirements.lock unexpectedly small: {len(raw_lines)} lines"
    pinned_re = re.compile(r"^[A-Za-z0-9_.\-\[\]]+==[A-Za-z0-9_.+\-]+$")
    forbidden_pkgs = {
        "pywin32",
        "pytest",
        "ruff",
        "pandas",
        "reportlab",
        "pyperclip",
        "awr",
        "scipy",
        "sklearn",
        "scikit-learn",
        "polymer-kb",
    }
    for line in raw_lines:
        assert not line.startswith(("-e", "--editable")), f"Editable entry in requirements.lock: {line}"
        assert "@" not in line and "file://" not in line.lower(), f"Direct URL/local path leak: {line}"
        assert ":\\" not in line and "/users/" not in line.lower() and "/home/" not in line.lower(), (
            f"Local path leak in requirements.lock: {line}"
        )
        assert pinned_re.match(line), f"Non-pinned entry in requirements.lock: {line!r}"
        pkg_norm = re.sub(r"[-_.]+", "-", line.split("==", 1)[0]).lower()
        assert pkg_norm not in forbidden_pkgs and not pkg_norm.startswith("pytest"), (
            f"Forbidden non-Linux/dev package in requirements.lock: {line}"
        )
    assert any(line.lower().startswith("defusedxml==") for line in raw_lines)
    assert any(line.lower().startswith("pypdfium2==") for line in raw_lines)
    assert any(line.lower().startswith("pillow==") for line in raw_lines)

    env_text = (ROOT / ".env.example").read_text(encoding="utf-8")
    env_map: dict[str, str] = {}
    for line in env_text.splitlines():
        if line.strip() and not line.strip().startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env_map[k.strip()] = v.strip()
    for required_key in (
        "BIND_HOST",
        "PG_POOL_ENABLED",
        "PG_POOL_MAX_SIZE",
        "MINIO_ACCESS_KEY",
        "MINIO_SECRET_KEY",
        "EMBEDDING_MODEL",
        "VERIFIER_BASE_URL",
        "VERIFIER_API_KEY",
        "VERIFIER_MODEL",
        "LLM_CACHE_TENANT_PREFIX",
        "GATEWAY_MAX_CONCURRENT_LLM",
        "GATEWAY_LLM_QUEUE_TIMEOUT_S",
        "GATEWAY_MCP_STATELESS_HTTP",
        "GATEWAY_CIRCUIT_BREAKER_THRESHOLD",
        "GATEWAY_CIRCUIT_BREAKER_RESET_S",
        "GATEWAY_AUDIT_LOG_FILE",
    ):
        assert required_key in env_map, f"Missing {required_key} in .env.example"
    assert env_map["GATEWAY_MAX_CONCURRENT_LLM"] == "12"
    assert env_map["GATEWAY_CIRCUIT_BREAKER_THRESHOLD"] == "5"
    assert env_map["GATEWAY_CIRCUIT_BREAKER_RESET_S"] == "30.0"


class _PsycopgTxSimConn:
    """Simulates psycopg 3 autocommit=False IDLE -> INTRANS -> rollback() -> IDLE lifecycle."""

    def __init__(
        self,
        *,
        live_db_name: str,
        initial_status: Any = None,
        autocommit: bool = False,
        raise_on_execute: Exception | None = None,
    ) -> None:
        from psycopg.pq import TransactionStatus

        self.live_db_name = live_db_name
        self.autocommit = autocommit
        self.info = SimpleNamespace(
            transaction_status=(
                TransactionStatus.IDLE if initial_status is None else initial_status
            )
        )
        self.raise_on_execute = raise_on_execute
        self.rollback_calls = 0
        self.tx_entry_statuses: list[Any] = []

    def cursor(self, **_kwargs: Any) -> Any:
        from psycopg.pq import TransactionStatus

        conn = self

        class _Cur:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

            def execute(self, sql: str, _params: Any = None) -> Self:
                if not conn.autocommit and conn.info.transaction_status == TransactionStatus.IDLE:
                    conn.info.transaction_status = TransactionStatus.INTRANS
                if conn.raise_on_execute is not None:
                    if not conn.autocommit:
                        conn.info.transaction_status = TransactionStatus.INERROR
                    raise conn.raise_on_execute
                self._rows = [{"db_name": conn.live_db_name}] if "current_database" in sql else []
                return self

            def fetchone(self) -> Any:
                return self._rows[0] if self._rows else None

        return _Cur()

    def rollback(self) -> None:
        from psycopg.pq import TransactionStatus

        self.rollback_calls += 1
        self.info.transaction_status = TransactionStatus.IDLE

    def transaction(self) -> Any:
        conn = self

        class _Tx:
            def __enter__(self) -> Self:
                conn.tx_entry_statuses.append(conn.info.transaction_status)
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

        return _Tx()


def test_live_current_database_rolls_back_idle_connection_on_allow_and_block() -> None:
    from psycopg.pq import TransactionStatus

    settings = _hidden_dsn_settings()

    conn_allowed = _PsycopgTxSimConn(live_db_name="isolated_eval_db")
    blocked_allowed = helpers_mod._check_conn_frozen_v1_write(
        conn_allowed,
        allow_v1_write=False,
        settings=settings,
    )
    assert blocked_allowed is None
    assert conn_allowed.rollback_calls == 1
    assert conn_allowed.info.transaction_status == TransactionStatus.IDLE

    conn_blocked = _PsycopgTxSimConn(live_db_name="polymer_kb")
    blocked_resp = helpers_mod._check_conn_frozen_v1_write(
        conn_blocked,
        allow_v1_write=False,
        settings=settings,
    )
    assert blocked_resp is not None
    assert blocked_resp.status_code == 409
    assert conn_blocked.rollback_calls == 1
    assert conn_blocked.info.transaction_status == TransactionStatus.IDLE

    conn_intrans = _PsycopgTxSimConn(
        live_db_name="isolated_eval_db",
        initial_status=TransactionStatus.INTRANS,
    )
    assert (
        helpers_mod._check_conn_frozen_v1_write(
            conn_intrans,
            allow_v1_write=False,
            settings=settings,
        )
        is None
    )
    assert conn_intrans.rollback_calls == 0
    assert conn_intrans.info.transaction_status == TransactionStatus.INTRANS

    conn_auto = _PsycopgTxSimConn(
        live_db_name="isolated_eval_db",
        autocommit=True,
    )
    assert (
        helpers_mod._check_conn_frozen_v1_write(
            conn_auto,
            allow_v1_write=False,
            settings=settings,
        )
        is None
    )
    assert conn_auto.rollback_calls == 0


def test_current_conn_db_name_propagates_programming_error_on_real_psycopg_conn() -> None:
    from psycopg import ProgrammingError
    from psycopg.pq import TransactionStatus

    class _RealPsycopgConnFake(_PsycopgTxSimConn):
        pass

    _RealPsycopgConnFake.__module__ = "psycopg.connection"

    real_pg_conn = _RealPsycopgConnFake(
        live_db_name="polymer_kb",
        raise_on_execute=ProgrammingError("permission denied for function current_database"),
    )
    with pytest.raises(ProgrammingError, match="permission denied"):
        helpers_mod._current_conn_db_name(real_pg_conn)
    assert real_pg_conn.rollback_calls == 1
    assert real_pg_conn.info.transaction_status == TransactionStatus.IDLE

    non_pg_fake = _PsycopgTxSimConn(
        live_db_name="polymer_kb",
        raise_on_execute=ProgrammingError("fake"),
    )
    assert helpers_mod._current_conn_db_name(non_pg_fake) == ""
    assert non_pg_fake.rollback_calls == 1
    assert non_pg_fake.info.transaction_status == TransactionStatus.IDLE
