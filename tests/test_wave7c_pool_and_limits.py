"""Wave 7C Track 2 tests: PostgreSQL pool, token-bucket rate limiter, and lock-free cache backoff."""

from __future__ import annotations

import concurrent.futures
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import Any, Self

import psycopg
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from psycopg.pq import TransactionStatus

from polymer_kb.api.auth import AuthPolicy, AuthPrincipal
from polymer_kb.api.middleware import (
    TokenBucketRateLimiter,
    install_gateway_middleware,
    is_heavy_llm_path,
)
from polymer_kb.clients import dashscope as dashscope_mod
from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.config import Settings
from polymer_kb.db import connection as conn_mod
from polymer_kb.db.connection import (
    close_all_pools,
    close_pool,
    connect,
    pool_stats,
    resolve_database_url,
    transaction,
)

_FAKE_DSN = "postgresql://fake:fake@127.0.0.1:5432/fake_wave7c_pool"
_KEY = "b" * 64


class _FakeConnInfo:
    def __init__(self, status: TransactionStatus = TransactionStatus.IDLE) -> None:
        self.transaction_status = status


class _FakePGConn:
    """Minimal pool-compatible fake psycopg connection for deterministic tests."""

    def __init__(self, conn_id: int) -> None:
        self.conn_id = conn_id
        self.closed = False
        self.broken = False
        self.autocommit = False
        self.info = _FakeConnInfo(TransactionStatus.IDLE)
        self.executed: list[str] = []
        self.commits = 0
        self.rollbacks = 0
        self.closes = 0
        self.fail_on_select_1 = False
        self.in_tx_block = False

    def execute(self, sql: str) -> SimpleNamespace:
        if self.closed or self.broken:
            raise psycopg.OperationalError("connection closed")
        self.executed.append(sql)
        if self.fail_on_select_1 and sql.strip().upper() == "SELECT 1":
            raise psycopg.OperationalError("server closed the connection unexpectedly")
        if not self.autocommit and not sql.strip().upper().startswith("SET "):
            self.info.transaction_status = TransactionStatus.INTRANS
        return SimpleNamespace(fetchone=lambda: (self.conn_id,))

    def commit(self) -> None:
        self.commits += 1
        self.info.transaction_status = TransactionStatus.IDLE

    def rollback(self) -> None:
        self.rollbacks += 1
        self.info.transaction_status = TransactionStatus.IDLE

    def close(self) -> None:
        self.closes += 1
        self.closed = True

    def transaction(self) -> Any:
        conn = self

        class _Tx:
            def __enter__(self) -> _FakePGConn:
                conn.in_tx_block = True
                conn.info.transaction_status = TransactionStatus.INTRANS
                return conn

            def __exit__(
                self,
                exc_type: type[BaseException] | None,
                _exc: BaseException | None,
                _tb: TracebackType | None,
            ) -> None:
                conn.in_tx_block = False
                if exc_type is None:
                    conn.commit()
                else:
                    conn.rollback()

        return _Tx()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        if exc_type is None:
            if self.info.transaction_status == TransactionStatus.INTRANS:
                self.commit()
        else:
            if not self.closed:
                self.rollback()
        self.close()


class _BareStubConn:
    """Lightweight stub lacking closed/broken/info attributes."""

    def __init__(self) -> None:
        self.executed: list[str] = []
        self.commits = 0
        self.exited = False

    def execute(self, sql: str) -> None:
        self.executed.append(sql)

    def commit(self) -> None:
        self.commits += 1

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        self.exited = True


def _fake_settings(
    *,
    pool_enabled: bool = True,
    max_size: int = 16,
    idle_timeout_s: float = 300.0,
    acquire_timeout_s: float = 10.0,
) -> SimpleNamespace:
    return SimpleNamespace(
        pg_pool_enabled=pool_enabled,
        pg_pool_max_size=max_size,
        pg_pool_idle_timeout_s=idle_timeout_s,
        pg_pool_acquire_timeout_s=acquire_timeout_s,
        database_url=_FAKE_DSN,
    )


@pytest.fixture(autouse=True)
def _cleanup_pools() -> Any:
    close_all_pools()
    yield
    close_all_pools()


def test_settings_defaults_for_wave7c() -> None:
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.pg_pool_enabled is True
    assert s.pg_pool_max_size == 16
    assert s.pg_pool_idle_timeout_s == 300.0
    assert s.pg_pool_acquire_timeout_s == 10.0
    assert s.gateway_llm_rate_limit_per_min == 0
    assert s.gateway_llm_rate_limit_burst == 0


def test_pool_lifo_reuse_and_stats(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[_FakePGConn] = []

    def fake_connect(dsn: str, connect_timeout: int = 10) -> _FakePGConn:
        assert dsn == _FAKE_DSN
        assert connect_timeout == 10
        conn = _FakePGConn(len(created) + 1)
        created.append(conn)
        return conn

    monkeypatch.setattr(conn_mod, "get_settings", lambda: _fake_settings(max_size=4))
    monkeypatch.setattr(psycopg, "connect", fake_connect)

    # Check out two concurrently, return 1 then 2 -> next checkout must get 2 (LIFO), then 1
    with connect(_FAKE_DSN) as c1:
        assert isinstance(c1, _FakePGConn)
        with connect(_FAKE_DSN) as c2:
            assert isinstance(c2, _FakePGConn)
            assert c1.conn_id == 1
            assert c2.conn_id == 2
            st = pool_stats(_FAKE_DSN)
            assert st["active"] == 2
            assert st["idle"] == 0
            assert st["created"] == 2

    # c2 exited first (inner with), then c1 exited outer with -> LIFO returns c1 first
    with connect(_FAKE_DSN) as c_first:
        assert c_first.conn_id == 1

    with connect(_FAKE_DSN) as c_a, connect(_FAKE_DSN) as c_b:
        assert {c_a.conn_id, c_b.conn_id} == {1, 2}

    st = pool_stats(_FAKE_DSN)
    assert st["created"] == 2
    assert st["reused"] == 3
    assert st["active"] == 0
    assert st["idle"] == 2
    assert st["discarded"] == 0
    assert st["max_size"] == 4
    assert st["pool_enabled"] is True

    # transaction() reuses pooled connection
    with transaction(_FAKE_DSN) as tx_conn:
        assert tx_conn.conn_id in {1, 2}
    assert pool_stats(_FAKE_DSN)["reused"] == 4

    close_pool(_FAKE_DSN)
    assert all(c.closed for c in created)
    st_after = pool_stats(_FAKE_DSN)
    assert st_after["created"] == 0
    assert st_after["idle"] == 0


def test_pool_16_thread_concurrent_burst_zero_leaks(monkeypatch: pytest.MonkeyPatch) -> None:
    lock = threading.Lock()
    counter = 0

    def fake_connect(_dsn: str, connect_timeout: int = 10) -> _FakePGConn:
        nonlocal counter
        with lock:
            counter += 1
            cid = counter
        time.sleep(0.002)
        return _FakePGConn(cid)

    monkeypatch.setattr(conn_mod, "get_settings", lambda: _fake_settings(max_size=6))
    monkeypatch.setattr(psycopg, "connect", fake_connect)

    def worker(_idx: int) -> None:
        for _ in range(5):
            with connect(_FAKE_DSN) as conn:
                conn.execute("SELECT 42")
                conn.commit()
                time.sleep(0.001)

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(worker, range(16)))

    st = pool_stats(_FAKE_DSN)
    assert st["active"] == 0
    assert st["created"] <= 6
    assert st["idle"] == st["created"]
    assert st["reused"] >= 70
    assert st["discarded"] == 0


def test_pool_max_size_timeout_and_connect_error_releases_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[_FakePGConn] = []
    fail_next = {"flag": True}

    def fake_connect(_dsn: str, connect_timeout: int = 10) -> _FakePGConn:
        if fail_next["flag"]:
            fail_next["flag"] = False
            raise psycopg.OperationalError("transient dial failure")
        conn = _FakePGConn(len(created) + 1)
        created.append(conn)
        return conn

    monkeypatch.setattr(
        conn_mod,
        "get_settings",
        lambda: _fake_settings(max_size=1, acquire_timeout_s=0.15),
    )
    monkeypatch.setattr(psycopg, "connect", fake_connect)

    with (
        pytest.raises(psycopg.OperationalError, match="transient dial failure"),
        connect(_FAKE_DSN),
    ):
        pass

    # Slot must have been returned after failed connect
    assert pool_stats(_FAKE_DSN)["active"] == 0

    with connect(_FAKE_DSN) as held:
        assert held.conn_id == 1
        with pytest.raises(TimeoutError, match="exhausted"), connect(_FAKE_DSN):
            pass

    assert pool_stats(_FAKE_DSN)["active"] == 0
    assert pool_stats(_FAKE_DSN)["idle"] == 1


def test_pool_exit_semantics_and_eviction(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[_FakePGConn] = []

    def fake_connect(_dsn: str, connect_timeout: int = 10) -> _FakePGConn:
        conn = _FakePGConn(len(created) + 1)
        created.append(conn)
        return conn

    monkeypatch.setattr(conn_mod, "get_settings", lambda: _fake_settings(max_size=4))
    monkeypatch.setattr(psycopg, "connect", fake_connect)

    # Normal exit with INTRANS commits, then resets search_path in a cleanup commit
    with connect(_FAKE_DSN) as c1:
        c1.execute("INSERT INTO t VALUES (1)")
        assert c1.info.transaction_status == TransactionStatus.INTRANS
        commits_before = c1.commits
    assert c1.commits == commits_before + 2
    assert c1.executed[-1] == "SET search_path TO public"
    assert c1.info.transaction_status == TransactionStatus.IDLE

    # Exception exit rolls back INTRANS and returns healthy conn
    with pytest.raises(RuntimeError, match="boom"), connect(_FAKE_DSN) as c2:
        assert c2 is c1
        c2.execute("INSERT INTO t VALUES (2)")
        rb_before = c2.rollbacks
        raise RuntimeError("boom")
    assert c1.rollbacks == rb_before + 1
    assert pool_stats(_FAKE_DSN)["idle"] == 1

    # Normal exit with INERROR rolls back
    with connect(_FAKE_DSN) as c3:
        assert c3 is c1
        c3.info.transaction_status = TransactionStatus.INERROR
        rb_before = c3.rollbacks
    assert c1.rollbacks == rb_before + 1

    # OperationalError evicts and closes
    with pytest.raises(psycopg.OperationalError, match="drop"), connect(_FAKE_DSN) as c4:
        assert c4 is c1
        raise psycopg.OperationalError("drop")
    assert c1.closed is True
    assert pool_stats(_FAKE_DSN)["idle"] == 0
    assert pool_stats(_FAKE_DSN)["discarded"] == 1

    # Explicit close inside with block discards
    with connect(_FAKE_DSN) as c5:
        c5.close()
    assert pool_stats(_FAKE_DSN)["idle"] == 0
    assert pool_stats(_FAKE_DSN)["discarded"] == 2

    # Broken flag discards
    with connect(_FAKE_DSN) as c6:
        c6.broken = True
    assert c6.closed is True
    assert pool_stats(_FAKE_DSN)["idle"] == 0
    assert pool_stats(_FAKE_DSN)["discarded"] == 3


def test_pool_idle_timeout_and_liveness_check(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[_FakePGConn] = []
    clock = {"now": 1000.0}

    def fake_connect(_dsn: str, connect_timeout: int = 10) -> _FakePGConn:
        conn = _FakePGConn(len(created) + 1)
        created.append(conn)
        return conn

    monkeypatch.setattr(conn_mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(
        conn_mod,
        "get_settings",
        lambda: _fake_settings(max_size=2, idle_timeout_s=100.0),
    )
    monkeypatch.setattr(psycopg, "connect", fake_connect)

    # Idle 40s (> 30s, <= 100s) triggers SELECT 1 and reuses healthy conn
    with connect(_FAKE_DSN) as c1:
        assert c1.conn_id == 1
    clock["now"] += 40.0
    with connect(_FAKE_DSN) as c2:
        assert c2 is c1
        assert "SELECT 1" in c2.executed

    # Idle 40s where SELECT 1 fails -> discarded and replaced with fresh conn
    c1.fail_on_select_1 = True
    clock["now"] += 40.0
    with connect(_FAKE_DSN) as c3:
        assert c3.conn_id == 2
        assert c1.closed is True
        assert pool_stats(_FAKE_DSN)["discarded"] == 1

    # Idle 120s (> idle_timeout_s=100s) -> evicted without SELECT 1
    clock["now"] += 120.0
    with connect(_FAKE_DSN) as c4:
        assert c4.conn_id == 3
        assert c3.closed is True
        assert pool_stats(_FAKE_DSN)["discarded"] == 2


def test_pool_bypass_disabled_and_bare_stub_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    # Unpoolable bare stub falls back to unpooled `with conn:`
    stubs: list[_BareStubConn] = []

    def stub_connect(_dsn: str, connect_timeout: int = 10) -> _BareStubConn:
        s = _BareStubConn()
        stubs.append(s)
        return s

    monkeypatch.setattr(conn_mod, "get_settings", lambda: _fake_settings(pool_enabled=True))
    monkeypatch.setattr(psycopg, "connect", stub_connect)

    with connect(_FAKE_DSN) as s1:
        assert s1 is stubs[0]
        assert s1.executed == ["SET search_path TO public"]
    assert s1.exited is True
    assert pool_stats(_FAKE_DSN)["created"] == 0
    assert pool_stats(_FAKE_DSN)["active"] == 0

    # PG_POOL_ENABLED=false bypasses pool completely
    fakes: list[_FakePGConn] = []

    def fake_connect(_dsn: str, connect_timeout: int = 10) -> _FakePGConn:
        c = _FakePGConn(len(fakes) + 1)
        fakes.append(c)
        return c

    monkeypatch.setattr(conn_mod, "get_settings", lambda: _fake_settings(pool_enabled=False))
    monkeypatch.setattr(psycopg, "connect", fake_connect)

    with connect(_FAKE_DSN):
        pass
    with connect(_FAKE_DSN):
        pass
    assert len(fakes) == 2
    assert all(c.closed for c in fakes)
    assert pool_stats(_FAKE_DSN)["pool_enabled"] is False
    assert pool_stats(_FAKE_DSN)["created"] == 0


def test_pool_does_not_hold_lock_during_psycopg_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    dial_started = threading.Event()
    allow_dial_finish = threading.Event()
    created: list[_FakePGConn] = []

    def slow_connect(_dsn: str, connect_timeout: int = 10) -> _FakePGConn:
        dial_started.set()
        allow_dial_finish.wait(timeout=2.0)
        c = _FakePGConn(len(created) + 1)
        created.append(c)
        return c

    monkeypatch.setattr(conn_mod, "get_settings", lambda: _fake_settings(max_size=2))
    monkeypatch.setattr(psycopg, "connect", slow_connect)

    def dialer() -> None:
        with connect(_FAKE_DSN):
            pass

    t = threading.Thread(target=dialer)
    t.start()
    assert dial_started.wait(timeout=2.0)

    # Reading pool_stats while slow_connect is blocked must NOT deadlock
    st = pool_stats(_FAKE_DSN)
    assert st["active"] == 1

    allow_dial_finish.set()
    t.join(timeout=2.0)
    assert pool_stats(_FAKE_DSN)["active"] == 0
    assert pool_stats(_FAKE_DSN)["idle"] == 1


def test_live_pg_pool_reuses_backend_pid() -> None:
    dsn = resolve_database_url()
    close_pool(dsn)
    try:
        with connect(dsn) as conn:
            pid1 = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
            conn.commit()
    except psycopg.OperationalError:
        pytest.skip("Local PostgreSQL is not reachable")

    with connect(dsn) as conn:
        pid2 = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
        conn.commit()

    st = pool_stats(dsn)
    assert pid1 == pid2
    assert st["reused"] >= 1
    assert st["active"] == 0
    close_pool(dsn)


def test_token_bucket_rate_limiter_unit() -> None:
    limiter = TokenBucketRateLimiter(rate_per_min=60, burst=2, max_keys=4)
    assert limiter.capacity == 2.0

    # Burst allows 2 immediately
    assert limiter.allow("caller:a", now=10.0) == (True, 0.0)
    assert limiter.allow("caller:a", now=10.0) == (True, 0.0)
    allowed, retry_after = limiter.allow("caller:a", now=10.0)
    assert allowed is False
    assert retry_after == pytest.approx(1.0)

    # Per-caller isolation
    assert limiter.allow("caller:b", now=10.0) == (True, 0.0)

    # Token refill after 1 second at 60/min (1 token/s)
    assert limiter.allow("caller:a", now=11.0) == (True, 0.0)
    assert limiter.allow("caller:a", now=11.0)[0] is False

    # Memory-cap eviction keeps tracked_keys <= max_keys
    for i in range(10):
        limiter.allow(f"ip:10.0.0.{i}", now=100.0 + i)
    assert limiter.tracked_keys <= 4

    # Auto-derived burst when burst=0
    auto = TokenBucketRateLimiter(rate_per_min=60, burst=0)
    assert auto.capacity == 10.0


def _make_middleware_app(
    *,
    auth_policy: AuthPolicy,
    cors_origins: list[str] | None = None,
    max_concurrent_llm: int = 4,
    llm_rate_limit_per_min: int = 0,
    llm_rate_limit_burst: int = 0,
) -> FastAPI:
    app = FastAPI()
    install_gateway_middleware(
        app,
        auth_policy=auth_policy,
        cors_origins=cors_origins or ["https://ui.example.com"],
        max_concurrent_llm=max_concurrent_llm,
        llm_rate_limit_per_min=llm_rate_limit_per_min,
        llm_rate_limit_burst=llm_rate_limit_burst,
        audit_log_enabled=False,
    )

    @app.get("/api/v1/projects")
    async def list_projects(discover: bool = False) -> dict[str, Any]:
        return {"projects": ["alpha"], "discover": discover}

    @app.post("/api/v1/answer")
    async def answer(request: Request) -> dict[str, Any]:
        return {"ok": True, "body": await request.json()}

    @app.post("/api/v1/answer/stream")
    async def answer_stream(request: Request) -> dict[str, Any]:
        return {"ok": True, "stream": True, "body": await request.json()}

    @app.post("/api/v1/projects/{code}/advise")
    async def advise(code: str, request: Request) -> dict[str, Any]:
        return {"ok": True, "code": code, "body": await request.json()}

    return app


def _make_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-proj-only": AuthPrincipal(
                caller_id="proj-user",
                role="reader",
                allowed_scopes=frozenset({"project:alpha"}),
                authenticated=True,
            ),
            "pk-public": AuthPrincipal(
                caller_id="pub-user",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
        },
    )


def test_middleware_rate_limit_enforcement_isolation_and_routes() -> None:
    assert is_heavy_llm_path("/api/v1/answer/stream", "POST") is True
    assert is_heavy_llm_path("/api/v1/projects/alpha/advise", "POST") is True

    app = _make_middleware_app(
        auth_policy=_make_policy(),
        llm_rate_limit_per_min=6,
        llm_rate_limit_burst=2,
    )
    with TestClient(app) as client:
        # Caller pub-user gets burst of 2 across heavy routes, 3rd returns 429 + Retry-After
        r1 = client.post(
            "/api/v1/answer/stream",
            headers={"X-API-Key": "pk-public"},
            json={"query": "q1"},
        )
        r2 = client.post(
            "/api/v1/projects/alpha/advise",
            headers={"X-API-Key": "pk-public"},
            json={"query": "q2"},
        )
        r3 = client.post(
            "/api/v1/answer",
            headers={"X-API-Key": "pk-public"},
            json={"query": "q3"},
        )
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r3.status_code == 429
        assert r3.json()["error"]["code"] == "TOO_MANY_REQUESTS"
        assert "Retry-After" in r3.headers
        assert int(r3.headers["Retry-After"]) >= 1

        # Separate caller proj-user is NOT blocked by pub-user's bucket
        r_proj = client.post(
            "/api/v1/answer/stream",
            headers={"X-API-Key": "pk-proj-only"},
            json={"query": "q4", "caller_scope_filter": "project:alpha"},
        )
        assert r_proj.status_code == 200

        # /api/v1/answer/stream still enforces default "public" scope for project-only key
        r_scope = client.post(
            "/api/v1/answer/stream",
            headers={"X-API-Key": "pk-proj-only"},
            json={"query": "q5"},
        )
        assert r_scope.status_code == 403
        assert r_scope.json()["error"]["code"] == "FORBIDDEN_SCOPE"

        # CORS preflight works normally
        pre = client.options(
            "/api/v1/answer/stream",
            headers={
                "Origin": "https://ui.example.com",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert pre.status_code == 204
        assert pre.headers["Access-Control-Allow-Origin"] == "https://ui.example.com"


def test_middleware_rate_limit_disabled_when_zero() -> None:
    app = _make_middleware_app(
        auth_policy=AuthPolicy(mode="none"),
        llm_rate_limit_per_min=0,
    )
    with TestClient(app) as client:
        statuses = [
            client.post("/api/v1/answer", json={"query": f"q{i}"}).status_code
            for i in range(10)
        ]
    assert statuses == [200] * 10


def test_middleware_rate_limit_precedes_concurrency_semaphore_and_uses_ip_when_anonymous() -> None:
    import asyncio

    app = _make_middleware_app(
        auth_policy=AuthPolicy(mode="none"),
        max_concurrent_llm=1,
        llm_rate_limit_per_min=6,
        llm_rate_limit_burst=1,
    )

    async def _run() -> list[tuple[int, dict[str, Any], dict[str, str]]]:
        results: list[tuple[int, dict[str, Any], dict[str, str]]] = []

        async def call_once(client_host: str) -> None:
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/v1/answer",
                "raw_path": b"/api/v1/answer",
                "query_string": b"",
                "headers": [(b"content-type", b"application/json")],
                "client": (client_host, 12345),
                "server": ("testserver", 80),
            }
            sent_body = False

            async def receive() -> dict[str, Any]:
                nonlocal sent_body
                if not sent_body:
                    sent_body = True
                    return {"type": "http.request", "body": b'{"query":"hi"}', "more_body": False}
                return {"type": "http.disconnect"}

            status = 0
            headers: dict[str, str] = {}
            chunks: list[bytes] = []

            async def send(msg: dict[str, Any]) -> None:
                nonlocal status
                if msg["type"] == "http.response.start":
                    status = msg["status"]
                    headers.update(
                        {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in msg["headers"]}
                    )
                elif msg["type"] == "http.response.body":
                    chunks.append(msg.get("body", b""))

            await app(scope, receive, send)
            results.append((status, json.loads(b"".join(chunks)), headers))

        await call_once("10.0.0.1")
        await call_once("10.0.0.1")
        await call_once("10.0.0.2")
        return results

    out = asyncio.run(_run())
    assert out[0][0] == 200
    assert out[1][0] == 429
    assert "Rate limit exceeded" in out[1][1]["error"]["message"]
    assert int(out[1][2]["retry-after"]) >= 1
    assert out[2][0] == 200


def test_middleware_projects_discover_query_param() -> None:
    app = _make_middleware_app(auth_policy=_make_policy())
    with TestClient(app) as client:
        # Without discover -> 403 FORBIDDEN_SCOPE for project-only key
        r_default = client.get("/api/v1/projects", headers={"X-API-Key": "pk-proj-only"})
        assert r_default.status_code == 403
        assert r_default.json()["error"]["code"] == "FORBIDDEN_SCOPE"

        # With discover=false -> still 403 FORBIDDEN_SCOPE
        r_false = client.get(
            "/api/v1/projects?discover=false", headers={"X-API-Key": "pk-proj-only"}
        )
        assert r_false.status_code == 403

        # With discover=true / 1 / yes / on -> 200 (still authenticated)
        for val in ("true", "1", "yes", "on"):
            r_ok = client.get(
                f"/api/v1/projects?discover={val}", headers={"X-API-Key": "pk-proj-only"}
            )
            assert r_ok.status_code == 200, val

        # Last query param wins, matching FastAPI bool binding
        r_override_false = client.get(
            "/api/v1/projects?discover=true&discover=false",
            headers={"X-API-Key": "pk-proj-only"},
        )
        assert r_override_false.status_code == 403
        assert r_override_false.json()["error"]["code"] == "FORBIDDEN_SCOPE"

        r_override_true = client.get(
            "/api/v1/projects?discover=false&discover=on",
            headers={"X-API-Key": "pk-proj-only"},
        )
        assert r_override_true.status_code == 200

        # Unauthenticated discover=true -> still 401
        r_unauth = client.get("/api/v1/projects?discover=true")
        assert r_unauth.status_code == 401


def _assert_cache_lock_free_from_other_thread() -> bool:
    result: list[bool] = []

    def probe() -> None:
        acquired = dashscope_mod._CACHE_IO_LOCK.acquire(blocking=False)
        if acquired:
            dashscope_mod._CACHE_IO_LOCK.release()
        result.append(acquired)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join(timeout=2.0)
    return bool(result and result[0])


def test_dashscope_atomic_write_releases_lock_during_sleep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "extraction" / f"{_KEY}.json"
    real_replace = os.replace
    attempts = {"n": 0}
    lock_free_checks: list[bool] = []

    def flaky_replace(src: Any, dst: Any) -> None:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise PermissionError("sharing violation")
        real_replace(src, dst)

    def checking_sleep(_delay: float) -> None:
        lock_free_checks.append(_assert_cache_lock_free_from_other_thread())

    monkeypatch.setattr(dashscope_mod.os, "replace", flaky_replace)
    monkeypatch.setattr(dashscope_mod.time, "sleep", checking_sleep)

    dashscope_mod._atomic_write_text(target, '{"ok":true}\n')
    assert attempts["n"] == 2
    assert lock_free_checks == [True]
    assert target.read_text(encoding="utf-8") == '{"ok":true}\n'


def test_dashscope_load_releases_lock_during_sleep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = DashScopeClient(tmp_path, offline_replay_only=True)
    record = {
        "cache_key": _KEY,
        "model_id": "qwen-plus",
        "prompt_version": "p1",
        "schema_version": "s1",
        "temperature": 0,
        "payload": {"content": '{"ok":true}', "parsed_json": {"ok": True}},
        "usage": None,
        "cached_at": "2026-12-22T00:00:00+00:00",
    }
    stored = client._store("extraction", record)
    cache_path = client._cache_path("extraction", _KEY)
    real_read_text = Path.read_text
    attempts = {"n": 0}
    lock_free_checks: list[bool] = []

    def flaky_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == cache_path:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise PermissionError("locked")
        return real_read_text(self, *args, **kwargs)

    def checking_sleep(_delay: float) -> None:
        lock_free_checks.append(_assert_cache_lock_free_from_other_thread())

    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    monkeypatch.setattr(dashscope_mod.time, "sleep", checking_sleep)

    try:
        loaded = client._load("extraction", _KEY)
        assert loaded == stored
        assert attempts["n"] == 2
        assert lock_free_checks == [True]
    finally:
        client.close()
        assert json.loads(cache_path.read_text(encoding="utf-8"))["cache_key"] == _KEY


def test_streaming_disconnect_holds_llm_semaphore_until_worker_finishes() -> None:
    import asyncio

    from polymer_kb.api.streaming import create_streaming_router

    first_started = threading.Event()
    allow_first_finish = threading.Event()
    first_finished = threading.Event()
    call_count = 0

    class _SlowService:
        def answer_query(self, body: Any, on_stage: Any = None) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                first_started.set()
                allow_first_finish.wait(timeout=5.0)
                first_finished.set()
            return {"query": body.query, "call": call_count}

    app = FastAPI()
    install_gateway_middleware(
        app,
        auth_policy=AuthPolicy(mode="none"),
        max_concurrent_llm=1,
        acquire_timeout_s=0.05,
        audit_log_enabled=False,
    )
    app.include_router(create_streaming_router(_SlowService(), enforce_scope=lambda s: s))

    async def _call_stream(
        *,
        body_bytes: bytes,
        disconnect_after_first_chunk: bool = False,
    ) -> tuple[int, list[bytes]]:
        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/v1/answer/stream",
            "raw_path": b"/api/v1/answer/stream",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
        }
        sent_body = False
        disconnect_event = asyncio.Event()

        async def receive() -> dict[str, Any]:
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body_bytes, "more_body": False}
            await disconnect_event.wait()
            return {"type": "http.disconnect"}

        status = 0
        chunks: list[bytes] = []
        first_chunk_seen = asyncio.Event()

        async def send(msg: dict[str, Any]) -> None:
            nonlocal status
            if msg["type"] == "http.response.start":
                status = msg["status"]
            elif msg["type"] == "http.response.body":
                chunk = msg.get("body", b"")
                if chunk:
                    chunks.append(chunk)
                    first_chunk_seen.set()

        task = asyncio.create_task(app(scope, receive, send))
        if disconnect_after_first_chunk:
            await asyncio.wait_for(first_chunk_seen.wait(), timeout=2.0)
            assert await asyncio.to_thread(first_started.wait, 2.0)
            disconnect_event.set()
            await asyncio.wait_for(task, timeout=2.0)
        else:
            await asyncio.wait_for(task, timeout=2.0)
        return status, chunks

    async def _scenario() -> None:
        s1, c1 = await _call_stream(
            body_bytes=b'{"query":"slow"}',
            disconnect_after_first_chunk=True,
        )
        assert s1 == 200
        assert b"routing" in b"".join(c1)

        # Worker 1 is still running after disconnect -> slot MUST remain held (429)
        s2, c2 = await _call_stream(body_bytes=b'{"query":"blocked"}')
        assert s2 == 429
        assert json.loads(b"".join(c2))["error"]["code"] == "TOO_MANY_REQUESTS"

        # Let worker 1 finish and allow call_soon_threadsafe release callback to run
        allow_first_finish.set()
        assert await asyncio.to_thread(first_finished.wait, 2.0)
        await asyncio.sleep(0.05)

        # Slot is now released -> third request succeeds
        s3, c3 = await _call_stream(body_bytes=b'{"query":"after"}')
        assert s3 == 200
        assert b'"call":2' in b"".join(c3)

    asyncio.run(_scenario())


def test_streaming_error_is_generic_and_logs_redacted_detail(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from polymer_kb.api.streaming import create_streaming_router

    class _BoomService:
        def answer_query(self, _body: Any, on_stage: Any = None) -> dict[str, Any]:
            if on_stage is not None:
                on_stage("retrieving", {"k": 5})
            raise RuntimeError("secret Bearer sk-1234567890abcdef at C:\\internal\\secret.py")

    app = FastAPI()
    app.include_router(create_streaming_router(_BoomService(), enforce_scope=lambda s: s))

    with caplog.at_level(logging.ERROR, logger="polymer_kb.gateway.audit"), TestClient(app) as c:
        resp = c.post("/api/v1/answer/stream", json={"query": "boom"})
    assert resp.status_code == 200
    body = resp.text
    assert "sk-1234567890abcdef" not in body
    assert "secret.py" not in body
    assert "RuntimeError" not in body

    frames: list[tuple[str, dict[str, Any]]] = []
    for block in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" in lines and "data" in lines:
            frames.append((lines["event"], json.loads(lines["data"])))

    stage_frames = [payload for ev, payload in frames if ev == "stage"]
    assert len(stage_frames) >= 2
    for payload in stage_frames:
        assert isinstance(payload["elapsed_ms"], (int, float))
        assert payload["elapsed_ms"] >= 0.0

    error_frames = [payload for ev, payload in frames if ev == "error"]
    assert error_frames == [{"code": "INTERNAL_ERROR", "message": "Internal server error."}]
    assert any("Unhandled streaming error" in rec.message for rec in caplog.records)
    assert all("sk-1234567890abcdef" not in rec.message for rec in caplog.records)


def test_pool_resets_search_path_even_with_autocommit_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[_FakePGConn] = []

    def fake_connect(_dsn: str, connect_timeout: int = 10) -> _FakePGConn:
        conn = _FakePGConn(len(created) + 1)
        created.append(conn)
        return conn

    monkeypatch.setattr(conn_mod, "get_settings", lambda: _fake_settings(max_size=2))
    monkeypatch.setattr(psycopg, "connect", fake_connect)

    with connect(_FAKE_DSN) as c1:
        assert c1.autocommit is False
        c1.execute("SET search_path TO evil_schema")
        c1.commit()
    assert c1.executed[-1] == "SET search_path TO public"

    with connect(_FAKE_DSN) as c2:
        assert c2 is c1
    assert c2.executed[-1] == "SET search_path TO public"

    # Also reset when exiting with an exception
    with pytest.raises(ValueError, match="abort"), connect(_FAKE_DSN) as c3:
        c3.execute("SET search_path TO evil_schema_2")
        raise ValueError("abort")
    assert c3.executed[-1] == "SET search_path TO public"


def test_live_pg_pool_resets_search_path_to_public() -> None:
    dsn = resolve_database_url()
    close_pool(dsn)
    try:
        with connect(dsn) as conn:
            conn.execute("SET search_path TO pg_catalog")
            conn.commit()
    except psycopg.OperationalError:
        pytest.skip("Local PostgreSQL is not reachable")

    with connect(dsn) as conn:
        row = conn.execute("SHOW search_path").fetchone()
        conn.commit()
    assert row is not None
    assert str(row[0]).strip() == "public"
    close_pool(dsn)


def test_pool_close_during_connect_and_validation_releases_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Case 1: close() called while psycopg.connect() is in-flight
    dial_started = threading.Event()
    allow_dial_finish = threading.Event()
    created: list[_FakePGConn] = []

    def slow_connect(_dsn: str, connect_timeout: int = 10) -> _FakePGConn:
        dial_started.set()
        allow_dial_finish.wait(timeout=2.0)
        c = _FakePGConn(len(created) + 1)
        created.append(c)
        return c

    monkeypatch.setattr(conn_mod, "get_settings", lambda: _fake_settings(max_size=2))
    monkeypatch.setattr(psycopg, "connect", slow_connect)

    errors: list[BaseException] = []

    def dialer() -> None:
        try:
            with connect(_FAKE_DSN):
                pass
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=dialer)
    t.start()
    assert dial_started.wait(timeout=2.0)
    pool_ref = conn_mod._POOLS[_FAKE_DSN]
    close_pool(_FAKE_DSN)
    allow_dial_finish.set()
    t.join(timeout=2.0)

    assert len(errors) == 1
    assert isinstance(errors[0], RuntimeError)
    assert "closed" in str(errors[0])
    assert created[0].closed is True
    assert pool_ref.stats(pool_enabled=True)["active"] == 0

    # Case 2: close() called while _validate_reused_conn() is in-flight
    created2: list[_FakePGConn] = []

    def fast_connect(_dsn: str, connect_timeout: int = 10) -> _FakePGConn:
        c = _FakePGConn(len(created2) + 1)
        created2.append(c)
        return c

    val_started = threading.Event()
    allow_val_finish = threading.Event()
    real_validate = conn_mod._validate_reused_conn

    def slow_validate(conn: Any, *, idle_for: float) -> bool:
        val_started.set()
        allow_val_finish.wait(timeout=2.0)
        return real_validate(conn, idle_for=idle_for)

    monkeypatch.setattr(psycopg, "connect", fast_connect)
    with connect(_FAKE_DSN):
        pass

    monkeypatch.setattr(conn_mod, "_validate_reused_conn", slow_validate)
    errors2: list[BaseException] = []

    def reuser() -> None:
        try:
            with connect(_FAKE_DSN):
                pass
        except BaseException as exc:  # noqa: BLE001
            errors2.append(exc)

    t2 = threading.Thread(target=reuser)
    t2.start()
    assert val_started.wait(timeout=2.0)
    pool_ref2 = conn_mod._POOLS[_FAKE_DSN]
    close_pool(_FAKE_DSN)
    allow_val_finish.set()
    t2.join(timeout=2.0)

    assert len(errors2) == 1
    assert isinstance(errors2[0], RuntimeError)
    assert "closed" in str(errors2[0])
    assert created2[0].closed is True
    assert pool_ref2.stats(pool_enabled=True)["active"] == 0


def test_token_bucket_rate_limiter_rejects_negative_burst() -> None:
    with pytest.raises(ValueError, match="burst"):
        TokenBucketRateLimiter(rate_per_min=60, burst=-5)


def test_dashscope_atomic_write_cleans_tmp_on_keyboard_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "extraction" / f"{_KEY}.json"

    def interrupt_replace(_src: Any, _dst: Any) -> None:
        raise KeyboardInterrupt("simulated ctrl-c")

    monkeypatch.setattr(dashscope_mod.os, "replace", interrupt_replace)

    with pytest.raises(KeyboardInterrupt, match="simulated ctrl-c"):
        dashscope_mod._atomic_write_text(target, '{"ok":true}\n')

    assert not target.exists()
    assert list(target.parent.glob("*.tmp")) == []
