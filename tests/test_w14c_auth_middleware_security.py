"""Offline security tests for Wave 14-C Slice C2.

Covers:
1. Wave 14-C ``Settings`` defaults and blank-env coercion.
2. PBKDF2 short-TTL salted negative verification cache (O(1) DoS shield, TTL,
   LRU bound, clear_verification_cache, no plaintext storage, revoked/expired).
3. Redis-backed shared ``auth_fail_limiter`` with atomic Lua reserve/refund,
   graceful fallback, and async offloading.
4. Dedicated default ``POST /api/v1/feedback`` rate limiter (active even when
   ``llm_rate_limit_per_min == 0``), server-enforced ``request_id``
   anti-spoofing, and write role policy (production default ``reviewer``,
   local_dev default ``reader``, explicit override).
5. ``/readyz`` probe token / CIDR allowlist & ``/metrics`` admin role /
   dedicated metrics token enforcement (preserving ``is_auth_exempt_path``).
6. ``POST /api/v1/projects/import`` ``dry_run=True`` pre-parse scope gates
   (rejects unauthorized callers BEFORE reading/unzipping Excel).
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import sys
import threading
import time
import types
import zipfile
from datetime import UTC, datetime, timedelta
from typing import Any, Self
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import polymer_kb.api.auth as auth_mod
import polymer_kb.api.workflows as workflows_mod
from polymer_kb.api.auth import (
    AuthPolicy,
    AuthPrincipal,
    GatewayAuthError,
    _ApiKeyRecord,
    enforce_current_scope,
    get_current_principal,
    hash_api_key,
    is_auth_exempt_path,
)
from polymer_kb.api.middleware import (
    _REDIS_TOKEN_BUCKET_LUA,
    _REDIS_TOKEN_BUCKET_PEEK_LUA,
    _REDIS_TOKEN_BUCKET_REFUND_LUA,
    AUDIT_LOGGER_NAME,
    GatewayGovernanceMiddleware,
    RedisTokenBucketRateLimiter,
    install_gateway_middleware,
)
from polymer_kb.api.portal_extras import create_portal_extras_router
from polymer_kb.api.workflows import create_workflows_router
from polymer_kb.config import Settings

_MIN_PBKDF2_ITERS = 100_000


def _make_pbkdf2_policy(
    key: str = "pk-valid-w14c",
    *,
    role: str = "reader",
    allowed_scopes: frozenset[str] = frozenset({"public"}),
    expires_at: datetime | None = None,
    revoked: bool = False,
    negative_cache_ttl_s: float = 15.0,
    negative_cache_max_size: int = 2048,
) -> AuthPolicy:
    encoded = hash_api_key(key, algorithm="pbkdf2_sha256", iterations=_MIN_PBKDF2_ITERS)
    record = _ApiKeyRecord(
        principal=AuthPrincipal(
            caller_id="alice",
            role=role,  # type: ignore[arg-type]
            allowed_scopes=allowed_scopes,
            authenticated=True,
        ),
        key_hash=encoded,
        expires_at=expires_at,
        revoked=revoked,
    )
    return AuthPolicy(
        mode="api_key",
        key_records=[record],
        negative_cache_ttl_s=negative_cache_ttl_s,
        negative_cache_max_size=negative_cache_max_size,
    )


class _SharedFakeRedisBackend:
    """Thread-safe fake Redis supporting both reserve and refund Lua scripts."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hashes: dict[str, dict[str, float]] = {}
        self._ttls_ms: dict[str, int] = {}
        self.fail_with: Exception | None = None
        self.reserve_calls = 0
        self.refund_calls = 0
        self.peek_calls = 0

    def eval(self, script: str, numkeys: int, key: str, *args: str) -> Any:
        assert numkeys == 1
        with self._lock:
            if self.fail_with is not None:
                raise self.fail_with
            if script == _REDIS_TOKEN_BUCKET_LUA:
                self.reserve_calls += 1
                rate = float(args[0])
                capacity = float(args[1])
                now = float(args[2])
                ttl_ms = int(float(args[3]))
                bucket = self._hashes.get(key)
                if bucket is None:
                    tokens = capacity
                    last_ts = now
                else:
                    elapsed = max(0.0, now - bucket["ts"])
                    tokens = min(capacity, bucket["tokens"] + elapsed * rate)
                    last_ts = now
                if tokens >= 1.0:
                    tokens -= 1.0
                    self._hashes[key] = {"tokens": tokens, "ts": last_ts}
                    self._ttls_ms[key] = ttl_ms
                    return [1, 0]
                self._hashes[key] = {"tokens": tokens, "ts": last_ts}
                self._ttls_ms[key] = ttl_ms
                return [0, str((1.0 - tokens) / rate)]
            if script == _REDIS_TOKEN_BUCKET_REFUND_LUA:
                self.refund_calls += 1
                rate = float(args[0])
                capacity = float(args[1])
                now = float(args[2])
                amount = float(args[3])
                ttl_ms = int(float(args[4]))
                bucket = self._hashes.get(key)
                if bucket is None:
                    return 0
                elapsed = max(0.0, now - bucket["ts"])
                tokens = min(capacity, bucket["tokens"] + elapsed * rate + amount)
                if tokens >= capacity:
                    self._hashes.pop(key, None)
                    self._ttls_ms.pop(key, None)
                    return 1
                self._hashes[key] = {"tokens": tokens, "ts": now}
                self._ttls_ms[key] = ttl_ms
                return 1
            if script == _REDIS_TOKEN_BUCKET_PEEK_LUA:
                self.peek_calls += 1
                rate = float(args[0])
                capacity = float(args[1])
                now = float(args[2])
                bucket = self._hashes.get(key)
                if bucket is None:
                    return [0, 0]
                elapsed = max(0.0, now - bucket["ts"])
                tokens = min(capacity, bucket["tokens"] + elapsed * rate)
                if tokens >= 1.0:
                    return [0, 0]
                return [1, str((1.0 - tokens) / rate)]
            raise AssertionError(f"Unexpected Lua script: {script[:40]!r}")


class _FakeRedisClient:
    def __init__(self, backend: _SharedFakeRedisBackend) -> None:
        self._backend = backend

    def eval(self, script: str, numkeys: int, key: str, *args: str) -> Any:
        return self._backend.eval(script, numkeys, key, *args)


class _FakeFeedbackCursor:
    def __init__(self, conn: _FakeFeedbackConn) -> None:
        self._conn = conn
        self._row: dict[str, Any] | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        lower = sql.lower()
        if "select current_database()" in lower:
            self._row = {"db_name": self._conn.db_name}
            return
        if "insert into answer_feedback" in lower:
            assert params is not None
            fid = len(self._conn.rows) + 1
            row = {
                "feedback_id": fid,
                "created_at": datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC),
                **params,
            }
            self._conn.rows.append(row)
            self._row = {"feedback_id": fid, "created_at": row["created_at"]}
            return
        self._row = None

    def fetchone(self) -> dict[str, Any] | None:
        return self._row


class _FakeFeedbackConn:
    def __init__(self, db_name: str = "polymer_kb_test_w14c") -> None:
        self.db_name = db_name
        self.autocommit = True
        self.rows: list[dict[str, Any]] = []

    def cursor(self, **_kwargs: Any) -> _FakeFeedbackCursor:
        return _FakeFeedbackCursor(self)


class _FakeService:
    def __init__(self, conn: _FakeFeedbackConn | None = None) -> None:
        self._conn = conn


# ---------------------------------------------------------------------------
# 1. Config defaults & blank-string coercion
# ---------------------------------------------------------------------------


def test_w14c_settings_defaults_and_blank_env_coercion() -> None:
    cfg = Settings(_env_file=None)
    assert cfg.gateway_probe_token == ""
    assert cfg.gateway_probe_allow_cidrs == ""
    assert cfg.gateway_metrics_token == ""
    assert cfg.gateway_feedback_rate_limit_per_min == 30
    assert cfg.gateway_feedback_min_role == ""
    assert cfg.gateway_auth_neg_cache_ttl_s == 15.0
    assert cfg.gateway_auth_neg_cache_max_size == 2048
    assert cfg.gateway_upload_reap_interval_s == 60.0
    assert cfg.gateway_upload_shutdown_timeout_s == 15.0
    assert cfg.gateway_outbox_bg_sync_enabled is False
    assert cfg.gateway_outbox_bg_sync_interval_s == 5.0
    assert cfg.gateway_workers == 1
    assert cfg.gateway_limit_concurrency == 0
    assert cfg.gateway_timeout_graceful_shutdown == 30

    blank_cfg = Settings(
        _env_file=None,
        gateway_feedback_min_role="",
        gateway_feedback_rate_limit_per_min="",  # type: ignore[arg-type]
        gateway_auth_neg_cache_ttl_s="",  # type: ignore[arg-type]
        gateway_auth_neg_cache_max_size="",  # type: ignore[arg-type]
        gateway_upload_reap_interval_s="",  # type: ignore[arg-type]
        gateway_upload_shutdown_timeout_s="",  # type: ignore[arg-type]
        gateway_outbox_bg_sync_interval_s="",  # type: ignore[arg-type]
        gateway_workers="",  # type: ignore[arg-type]
        gateway_limit_concurrency="",  # type: ignore[arg-type]
        gateway_timeout_graceful_shutdown="",  # type: ignore[arg-type]
    )
    assert blank_cfg.gateway_feedback_min_role == ""
    assert blank_cfg.gateway_feedback_rate_limit_per_min == 30
    assert blank_cfg.gateway_auth_neg_cache_ttl_s == 15.0
    assert blank_cfg.gateway_auth_neg_cache_max_size == 2048
    assert blank_cfg.gateway_workers == 1
    assert blank_cfg.gateway_timeout_graceful_shutdown == 30


# ---------------------------------------------------------------------------
# 2. PBKDF2 negative cache DoS shield
# ---------------------------------------------------------------------------


def test_pbkdf2_negative_cache_blocks_repeat_bad_key_without_rehash() -> None:
    policy = _make_pbkdf2_policy(negative_cache_ttl_s=10.0, negative_cache_max_size=2)
    bad_key = "pk-definitely-wrong-secret"
    real_pbkdf2 = hashlib.pbkdf2_hmac
    pbkdf2_calls = 0

    def _counting_pbkdf2(*args: Any, **kwargs: Any) -> bytes:
        nonlocal pbkdf2_calls
        pbkdf2_calls += 1
        return real_pbkdf2(*args, **kwargs)

    base_mono = time.monotonic()
    with (
        patch.object(hashlib, "pbkdf2_hmac", side_effect=_counting_pbkdf2),
        patch.object(auth_mod.time, "monotonic", return_value=base_mono),
    ):
        # 1st bad attempt computes PBKDF2 and populates salted negative cache.
        with pytest.raises(GatewayAuthError) as exc1:
            policy.authenticate_headers({"X-API-Key": bad_key})
        assert exc1.value.status_code == 401
        assert pbkdf2_calls == 1
        assert len(policy._neg_verification_cache) == 1
        assert len(policy._verification_cache) == 0

        # No plaintext bad key stored anywhere in negative cache.
        for ck in policy._neg_verification_cache:
            assert bad_key.encode("utf-8") not in ck

        # Next 5 identical bad attempts are O(1) rejected with ZERO PBKDF2 calls.
        for _ in range(5):
            with pytest.raises(GatewayAuthError) as exc_rep:
                policy.authenticate_headers({"X-API-Key": bad_key})
            assert exc_rep.value.status_code == 401
        assert pbkdf2_calls == 1

        # LRU eviction: inserting 2 more distinct bad keys evicts the oldest.
        for idx in range(2):
            with pytest.raises(GatewayAuthError):
                policy.authenticate_headers({"X-API-Key": f"pk-bad-{idx}"})
        assert len(policy._neg_verification_cache) == 2
        assert pbkdf2_calls == 3

        # clear_verification_cache clears both positive and negative caches.
        policy.clear_verification_cache()
        assert len(policy._neg_verification_cache) == 0
        assert len(policy._verification_cache) == 0

        with pytest.raises(GatewayAuthError):
            policy.authenticate_headers({"X-API-Key": bad_key})
        assert pbkdf2_calls == 4

    # After TTL expires, PBKDF2 runs again.
    with (
        patch.object(hashlib, "pbkdf2_hmac", side_effect=_counting_pbkdf2),
        patch.object(auth_mod.time, "monotonic", return_value=base_mono + 11.0),
    ):
        with pytest.raises(GatewayAuthError):
            policy.authenticate_headers({"X-API-Key": bad_key})
        assert pbkdf2_calls == 5


def test_pbkdf2_negative_cache_from_settings_and_revoked_expired_unchanged() -> None:
    encoded = hash_api_key("pk-from-cfg", algorithm="pbkdf2_sha256", iterations=_MIN_PBKDF2_ITERS)
    fake_settings = types.SimpleNamespace(
        gateway_auth_mode="api_key",
        gateway_api_keys_json=json.dumps(
            [{"caller_id": "ops", "role": "reader", "key_hash": encoded, "allowed_scopes": ["public"]}]
        ),
        gateway_api_keys_file=None,
        gateway_auth_neg_cache_ttl_s=22.0,
        gateway_auth_neg_cache_max_size=128,
    )
    policy = AuthPolicy.from_settings(fake_settings)
    assert policy._neg_cache_ttl_s == 22.0
    assert policy._neg_cache_max_size == 128

    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    exp_policy = _make_pbkdf2_policy("pk-exp", expires_at=t0 + timedelta(seconds=5))
    # First call while valid succeeds; after expiry fails 401 and is NOT put in negative cache.
    assert exp_policy.authenticate_headers({"X-API-Key": "pk-exp"}, now=t0.timestamp()).caller_id == "alice"
    with pytest.raises(GatewayAuthError) as exc_exp:
        exp_policy.authenticate_headers(
            {"X-API-Key": "pk-exp"}, now=(t0 + timedelta(seconds=10)).timestamp()
        )
    assert exc_exp.value.status_code == 401
    assert len(exp_policy._neg_verification_cache) == 0


# ---------------------------------------------------------------------------
# 3. Redis shared auth_fail_limiter reserve & refund across instances
# ---------------------------------------------------------------------------


def test_redis_auth_fail_limiter_shared_across_nodes_and_refunds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _SharedFakeRedisBackend()
    fake_redis_mod = types.ModuleType("redis")
    fake_redis_mod.Redis = types.SimpleNamespace(  # type: ignore[attr-defined]
        from_url=lambda *_a, **_kw: _FakeRedisClient(backend)
    )
    monkeypatch.setitem(sys.modules, "redis", fake_redis_mod)

    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-good": AuthPrincipal(
                caller_id="alice",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            )
        },
    )

    def _make_node() -> FastAPI:
        app = FastAPI()

        @app.get("/ping")
        def ping() -> dict[str, str]:
            return {"ok": "yes"}

        install_gateway_middleware(
            app,
            auth_policy=policy,
            auth_fail_rate_limit_rpm=2,
            redis_url="redis://127.0.0.1:6379/0",
            audit_log_enabled=False,
        )
        return app

    node_a = _make_node()
    node_b = _make_node()

    with TestClient(node_a) as client_a, TestClient(node_b) as client_b:
        # Verify auth_fail_limiter is Redis-backed on both nodes.
        mw_a = node_a.user_middleware[0]
        assert mw_a.cls is GatewayGovernanceMiddleware

        # Valid plaintext key takes O(1) fast path: zero reserve, zero refund, zero Redis write.
        assert client_a.get("/ping", headers={"X-API-Key": "pk-good"}).status_code == 200
        assert backend.peek_calls == 1
        assert backend.reserve_calls == 0
        assert backend.refund_calls == 0

        # Failure #1 on node A, failure #2 on node B -> shared budget of 2 exhausted!
        assert client_a.get("/ping", headers={"X-API-Key": "pk-wrong"}).status_code == 401
        assert client_b.get("/ping", headers={"X-API-Key": "pk-wrong"}).status_code == 401

        # Failure #3 on node A is blocked 429 by shared Redis state!
        blocked = client_a.get("/ping", headers={"X-API-Key": "pk-wrong"})
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) >= 1

    # Fallback on Redis outage still works without raising.
    limiter = RedisTokenBucketRateLimiter(
        rate_per_min=2,
        burst=2,
        redis_url="redis://127.0.0.1:6379/0",
        key_prefix="polymer_kb:authfail:",
    )
    backend.fail_with = ConnectionError("redis down")
    allowed, _ = asyncio.run(limiter.try_reserve_async("authfail:1.2.3.4", now=10.0))
    assert allowed is True
    assert limiter.in_cooldown is True
    asyncio.run(limiter.refund_async("authfail:1.2.3.4", now=10.0))


# ---------------------------------------------------------------------------
# 4. Feedback independent rate limit, server request_id & write role policy
# ---------------------------------------------------------------------------


def _build_feedback_app(
    policy: AuthPolicy,
    *,
    conn: _FakeFeedbackConn,
    feedback_rate_limit_per_min: int | None = None,
    llm_rate_limit_per_min: int = 0,
) -> FastAPI:
    app = FastAPI()
    svc = _FakeService(conn)

    def _require_auth() -> None:
        if policy.mode == "api_key":
            p = get_current_principal()
            if p is None or not p.authenticated:
                raise GatewayAuthError(401, "UNAUTHORIZED", "Missing auth.")

    def _enforce_scope(scope: str) -> str:
        return enforce_current_scope(policy, scope)

    app.include_router(
        create_portal_extras_router(
            svc,
            policy_provider=policy,
            require_authenticated=_require_auth,
            enforce_scope=_enforce_scope,
        )
    )
    install_gateway_middleware(
        app,
        auth_policy=policy,
        llm_rate_limit_per_min=llm_rate_limit_per_min,
        feedback_rate_limit_per_min=feedback_rate_limit_per_min,
        audit_log_enabled=False,
    )
    return app


def test_feedback_default_rate_limit_and_server_request_id_anti_spoof(
    caplog: pytest.LogCaptureFixture,
) -> None:
    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-reader": AuthPrincipal(
                caller_id="r1",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
            "pk-reviewer": AuthPrincipal(
                caller_id="rev1",
                role="reviewer",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
        },
    )
    conn = _FakeFeedbackConn()
    app = _build_feedback_app(policy, conn=conn, llm_rate_limit_per_min=0, feedback_rate_limit_per_min=5)

    local_settings = types.SimpleNamespace(
        gateway_deployment_profile="local_dev",
        gateway_feedback_min_role="",
        frozen_v1_db_names=("polymer_kb",),
        pg_database="polymer_kb_test_w14c",
        database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_test_w14c",
    )

    with (
        patch("polymer_kb.api.portal_extras.get_settings", return_value=local_settings),
        caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/v1/feedback",
            headers={"X-API-Key": "pk-reader", "X-Request-ID": "srv_trace_123"},
            json={
                "query": "PA66 Tg?",
                "rating": "up",
                "caller_scope_filter": "public",
                "request_id": "forged_client_id_999",
            },
        )
        assert resp.status_code == 201
        data = resp.json()
        # Server generates an unforgeable fb_ request_id; header and body IDs are audit metadata.
        assert data["request_id"].startswith("fb_")
        assert data["request_id"] not in {"srv_trace_123", "forged_client_id_999"}
        assert conn.rows[0]["request_id"] == data["request_id"]
        audit_entries = [
            json.loads(rec.getMessage())
            for rec in caplog.records
            if "answer_feedback_submitted" in rec.getMessage()
        ]
        assert audit_entries
        assert audit_entries[-1]["request_id"] == data["request_id"]
        assert audit_entries[-1]["http_request_id"] == "srv_trace_123"
        assert audit_entries[-1]["client_correlation_id"] == "forged_client_id_999"

        # Dedicated feedback limiter (burst=min(5, max(5, 1))=5) blocks 6th request with 429.
        for _ in range(4):
            ok = client.post(
                "/api/v1/feedback",
                headers={"X-API-Key": "pk-reader"},
                json={"query": "q", "rating": "up"},
            )
            assert ok.status_code == 201
        rl = client.post(
            "/api/v1/feedback",
            headers={"X-API-Key": "pk-reader"},
            json={"query": "q", "rating": "up"},
        )
        assert rl.status_code == 429
        assert int(rl.headers["retry-after"]) >= 1

    # Production profile defaults min role to 'reviewer' (rejects reader with 403).
    prod_settings = types.SimpleNamespace(
        gateway_deployment_profile="production",
        gateway_feedback_min_role="",
        frozen_v1_db_names=("polymer_kb",),
        pg_database="polymer_kb_test_w14c",
        database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_test_w14c",
    )
    prod_app = _build_feedback_app(policy, conn=_FakeFeedbackConn(), feedback_rate_limit_per_min=30)
    with (
        patch("polymer_kb.api.portal_extras.get_settings", return_value=prod_settings),
        TestClient(prod_app) as client,
    ):
        r_reader = client.post(
            "/api/v1/feedback",
            headers={"X-API-Key": "pk-reader"},
            json={"query": "q", "rating": "up"},
        )
        assert r_reader.status_code == 403
        assert r_reader.json()["error"]["code"] == "FORBIDDEN_ROLE"

        r_rev = client.post(
            "/api/v1/feedback",
            headers={"X-API-Key": "pk-reviewer"},
            json={"query": "q", "rating": "down"},
        )
        assert r_rev.status_code == 201

    # Explicit gateway_feedback_min_role="reviewer" also rejects reader in local_dev.
    explicit_settings = types.SimpleNamespace(
        gateway_deployment_profile="local_dev",
        gateway_feedback_min_role="reviewer",
        frozen_v1_db_names=("polymer_kb",),
        pg_database="polymer_kb_test_w14c",
        database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_test_w14c",
    )
    exp_app = _build_feedback_app(policy, conn=_FakeFeedbackConn(), feedback_rate_limit_per_min=30)
    with (
        patch("polymer_kb.api.portal_extras.get_settings", return_value=explicit_settings),
        TestClient(exp_app) as client,
    ):
        assert (
            client.post(
                "/api/v1/feedback",
                headers={"X-API-Key": "pk-reader"},
                json={"query": "q", "rating": "up"},
            ).status_code
            == 403
        )


# ---------------------------------------------------------------------------
# 5. /readyz probe token / CIDR & /metrics admin / metrics token
# ---------------------------------------------------------------------------


def test_readyz_probe_allowlist_and_metrics_admin_token_enforcement() -> None:
    assert is_auth_exempt_path("/readyz", "GET") is False
    assert is_auth_exempt_path("/metrics", "GET") is False
    assert is_auth_exempt_path("/healthz", "GET") is True

    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-reader": AuthPrincipal(
                caller_id="r",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
            "pk-reviewer": AuthPrincipal(
                caller_id="rev",
                role="reviewer",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
            "pk-admin": AuthPrincipal(
                caller_id="adm",
                role="admin",
                allowed_scopes=frozenset({"*"}),
                authenticated=True,
            ),
        },
    )
    app = FastAPI()

    @app.get("/readyz")
    def readyz() -> dict[str, Any]:
        p = get_current_principal()
        return {"status": "ready", "caller": p.caller_id if p else None}

    @app.get("/metrics")
    def metrics() -> dict[str, Any]:
        p = get_current_principal()
        return {"metrics": "ok", "caller": p.caller_id if p else None}

    install_gateway_middleware(
        app,
        auth_policy=policy,
        probe_token="probe-secret-123",
        probe_allow_cidrs="10.20.0.0/16",
        metrics_token="metrics-secret-456",
        auth_fail_rate_limit_rpm=2,
        trusted_proxies="127.0.0.1/32",
        audit_log_enabled=False,
    )

    with TestClient(app, client=("198.51.100.7", 50000)) as client:
        # Reader and reviewer -> 403 FORBIDDEN_ROLE (must refund auth_fail_limiter budget!)
        for key in ("pk-reader", "pk-reviewer"):
            r_forb = client.get("/metrics", headers={"X-API-Key": key})
            assert r_forb.status_code == 403
            assert r_forb.json()["error"]["code"] == "FORBIDDEN_ROLE"
        # Admin -> 200
        assert client.get("/metrics", headers={"X-API-Key": "pk-admin"}).status_code == 200
        # Dedicated metrics token -> 200
        r_mtok = client.get("/metrics", headers={"X-Metrics-Token": "metrics-secret-456"})
        assert r_mtok.status_code == 200
        assert r_mtok.json()["caller"] == "metrics_scraper"

        # Probe token via X-Probe-Token or Bearer -> 200
        r_tok = client.get("/readyz", headers={"X-Probe-Token": "probe-secret-123"})
        assert r_tok.status_code == 200
        assert r_tok.json()["caller"] == "probe"
        r_bearer = client.get("/readyz", headers={"Authorization": "Bearer probe-secret-123"})
        assert r_bearer.status_code == 200
        # Valid API key still works on /readyz
        assert client.get("/readyz", headers={"X-API-Key": "pk-reader"}).status_code == 200

        # Unauthenticated /readyz -> 401 and /metrics -> 401 (consumes exact rpm=2 budget)
        assert client.get("/readyz").status_code == 401
        assert client.get("/metrics").status_code == 401
        # Next unauthenticated call is rate-limited 429
        assert client.get("/metrics").status_code == 429

    # CIDR allowlist allows /readyz without token and without consuming auth_fail_limiter.
    with TestClient(app, client=("10.20.5.9", 50000)) as cidr_client:
        for _ in range(5):
            r_cidr = cidr_client.get("/readyz")
            assert r_cidr.status_code == 200
            assert r_cidr.json()["caller"] == "probe"


# ---------------------------------------------------------------------------
# 6. Import dry_run=True pre-parse scope gates
# ---------------------------------------------------------------------------


def _build_minimal_xlsx_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
    return buf.getvalue()


def test_import_dry_run_rejects_unauthorized_scope_before_zip_parse() -> None:
    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-pub-only": AuthPrincipal(
                caller_id="pub_user",
                role="reviewer",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
            "pk-alpha": AuthPrincipal(
                caller_id="alpha_user",
                role="reviewer",
                allowed_scopes=frozenset({"project:alpha"}),
                authenticated=True,
            ),
        },
    )
    app = FastAPI()

    def _require_auth() -> None:
        p = get_current_principal()
        if p is None or not p.authenticated:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Missing auth.")

    def _enforce_scope(scope: str) -> str:
        return enforce_current_scope(policy, scope)

    app.include_router(
        create_workflows_router(
            _FakeService(),
            policy_provider=policy,
            require_authenticated=_require_auth,
            enforce_scope=_enforce_scope,
        )
    )
    install_gateway_middleware(app, auth_policy=policy, audit_log_enabled=False)

    xlsx_bytes = _build_minimal_xlsx_bytes()
    zip_called = False

    def _boom_zip(*_args: Any, **_kwargs: Any) -> None:
        nonlocal zip_called
        zip_called = True
        raise AssertionError("_validate_xlsx_zip_safety MUST NOT be called before scope check!")

    with (
        patch.object(workflows_mod, "_validate_xlsx_zip_safety", side_effect=_boom_zip),
        TestClient(app) as client,
    ):
        # 1) Public-only caller rejected before zip validation on dry_run=True
        r1 = client.post(
            "/api/v1/projects/import",
            headers={"X-API-Key": "pk-pub-only"},
            data={"dry_run": "true"},
            files={"file": ("proj.xlsx", xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert r1.status_code == 403
        assert r1.json()["error"]["code"] == "FORBIDDEN_SCOPE"
        assert zip_called is False

        # 2) project:alpha caller declaring project_code=beta rejected before zip validation
        r2 = client.post(
            "/api/v1/projects/import",
            headers={"X-API-Key": "pk-alpha"},
            data={"dry_run": "true", "project_code": "beta"},
            files={"file": ("proj.xlsx", xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert r2.status_code == 403
        assert r2.json()["error"]["code"] == "FORBIDDEN_SCOPE"
        assert zip_called is False

        # 3) project:alpha caller declaring caller_scope_filter=project:beta rejected before zip validation
        r3 = client.post(
            "/api/v1/projects/import",
            headers={"X-API-Key": "pk-alpha"},
            data={"dry_run": "true", "caller_scope_filter": "project:beta"},
            files={"file": ("proj.xlsx", xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert r3.status_code == 403
        assert r3.json()["error"]["code"] == "FORBIDDEN_SCOPE"
        assert zip_called is False


# ---------------------------------------------------------------------------
# 7. Concurrent valid burst zero false-429 & peek_blocked regression
# ---------------------------------------------------------------------------


def test_concurrent_valid_burst_zero_false_429_and_bad_key_strict_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _SharedFakeRedisBackend()
    fake_redis_mod = types.ModuleType("redis")
    fake_redis_mod.Redis = types.SimpleNamespace(  # type: ignore[attr-defined]
        from_url=lambda *_a, **_kw: _FakeRedisClient(backend)
    )
    monkeypatch.setitem(sys.modules, "redis", fake_redis_mod)

    # A) Pure plaintext key policy: 30 concurrent valid keys under rpm=5 -> 30/30 200, 0 writes.
    plaintext_policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-plain-valid": AuthPrincipal(
                caller_id="alice",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            )
        },
    )
    plain_app = FastAPI()

    @plain_app.get("/ping")
    def plain_ping() -> dict[str, str]:
        return {"ok": "yes"}

    install_gateway_middleware(
        plain_app,
        auth_policy=plaintext_policy,
        auth_fail_rate_limit_rpm=5,
        trusted_proxies="127.0.0.1/32",
        redis_url="redis://127.0.0.1:6379/0",
        audit_log_enabled=False,
    )

    async def _run_plain() -> tuple[list[int], list[int], int]:
        transport = httpx.ASGITransport(app=plain_app, client=("127.0.0.1", 50001))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            valid_tasks = [
                client.get(
                    "/ping",
                    headers={"X-API-Key": "pk-plain-valid", "X-Forwarded-For": "10.1.1.1"},
                )
                for _ in range(30)
            ]
            valid_statuses = [r.status_code for r in await asyncio.gather(*valid_tasks)]
            assert backend.reserve_calls == 0
            assert backend.refund_calls == 0

            bad_tasks = [
                client.get(
                    "/ping",
                    headers={"X-API-Key": f"pk-bad-{i}", "X-Forwarded-For": "10.1.1.2"},
                )
                for i in range(20)
            ]
            bad_statuses = [r.status_code for r in await asyncio.gather(*bad_tasks)]

            # Blocked IP (10.1.1.2) is rejected by peek_blocked even with a valid key.
            blocked_valid = await client.get(
                "/ping",
                headers={"X-API-Key": "pk-plain-valid", "X-Forwarded-For": "10.1.1.2"},
            )
            return valid_statuses, bad_statuses, blocked_valid.status_code

    plain_valid, plain_bad, blocked_valid_status = asyncio.run(_run_plain())
    assert plain_valid == [200] * 30
    assert plain_bad.count(401) == 5
    assert plain_bad.count(429) == 15
    assert blocked_valid_status == 429

    # B) Cached PBKDF2 key policy: 30 concurrent valid keys under rpm=5 -> 30/30 200.
    pbkdf2_policy = _make_pbkdf2_policy("pk-pbkdf2-burst")
    # Warm positive cache with one valid call.
    assert pbkdf2_policy.authenticate_headers({"X-API-Key": "pk-pbkdf2-burst"}).caller_id == "alice"

    pbkdf2_backend = _SharedFakeRedisBackend()
    fake_redis_mod.Redis = types.SimpleNamespace(  # type: ignore[attr-defined]
        from_url=lambda *_a, **_kw: _FakeRedisClient(pbkdf2_backend)
    )
    pbkdf2_app = FastAPI()

    @pbkdf2_app.get("/ping")
    def pbkdf2_ping() -> dict[str, str]:
        return {"ok": "yes"}

    install_gateway_middleware(
        pbkdf2_app,
        auth_policy=pbkdf2_policy,
        auth_fail_rate_limit_rpm=5,
        trusted_proxies="127.0.0.1/32",
        redis_url="redis://127.0.0.1:6379/0",
        audit_log_enabled=False,
    )

    real_pbkdf2 = hashlib.pbkdf2_hmac
    pbkdf2_calls = 0

    def _counting_pbkdf2(*args: Any, **kwargs: Any) -> bytes:
        nonlocal pbkdf2_calls
        pbkdf2_calls += 1
        return real_pbkdf2(*args, **kwargs)

    async def _run_pbkdf2() -> tuple[list[int], list[int], int]:
        transport = httpx.ASGITransport(app=pbkdf2_app, client=("127.0.0.1", 50002))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with patch.object(hashlib, "pbkdf2_hmac", side_effect=_counting_pbkdf2):
                valid_tasks = [
                    client.get(
                        "/ping",
                        headers={"X-API-Key": "pk-pbkdf2-burst", "X-Forwarded-For": "10.2.2.1"},
                    )
                    for _ in range(30)
                ]
                valid_statuses = [r.status_code for r in await asyncio.gather(*valid_tasks)]
                assert pbkdf2_calls == 0
                assert pbkdf2_backend.reserve_calls == 0
                assert pbkdf2_backend.refund_calls == 0

            bad_tasks = [
                client.get(
                    "/ping",
                    headers={"X-API-Key": f"pk-pbkdf2-bad-{i}", "X-Forwarded-For": "10.2.2.2"},
                )
                for i in range(20)
            ]
            bad_statuses = [r.status_code for r in await asyncio.gather(*bad_tasks)]
            blocked_valid = await client.get(
                "/ping",
                headers={"X-API-Key": "pk-pbkdf2-burst", "X-Forwarded-For": "10.2.2.2"},
            )
            return valid_statuses, bad_statuses, blocked_valid.status_code

    p_valid, p_bad, p_blocked_valid = asyncio.run(_run_pbkdf2())
    assert p_valid == [200] * 30
    assert p_bad.count(401) == 5
    assert p_bad.count(429) == 15
    assert p_blocked_valid == 429

    # C) Fast path strictly returns None for revoked/expired cached PBKDF2 key and evicts cache.
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    exp_policy = _make_pbkdf2_policy("pk-fast-exp", expires_at=t0 + timedelta(seconds=5))
    assert exp_policy.authenticate_headers({"X-API-Key": "pk-fast-exp"}, now=t0.timestamp()).caller_id == "alice"
    assert len(exp_policy._verification_cache) == 1
    assert (
        exp_policy.try_authenticate_fast_path(
            {"X-API-Key": "pk-fast-exp"},
            now=(t0 + timedelta(seconds=10)).timestamp(),
        )
        is None
    )
    assert len(exp_policy._verification_cache) == 0


# ---------------------------------------------------------------------------
# 8. DEV-FIX regressions: M3 feedback limit stacking, m3 mixed cache, m6 SSE
# ---------------------------------------------------------------------------


def test_feedback_rate_limiter_not_bypassed_by_global_llm_limiter() -> None:
    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-reader": AuthPrincipal(
                caller_id="r1",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            )
        },
    )
    conn = _FakeFeedbackConn()
    app = FastAPI()
    svc = _FakeService(conn)

    def _require_auth() -> None:
        p = get_current_principal()
        if p is None or not p.authenticated:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Missing auth.")

    def _enforce_scope(scope: str) -> str:
        return enforce_current_scope(policy, scope)

    app.include_router(
        create_portal_extras_router(
            svc,
            policy_provider=policy,
            require_authenticated=_require_auth,
            enforce_scope=_enforce_scope,
        )
    )

    @app.post("/api/v1/query")
    def query_stub() -> dict[str, str]:
        return {"ok": "yes"}

    install_gateway_middleware(
        app,
        auth_policy=policy,
        llm_rate_limit_per_min=600,
        llm_rate_limit_burst=100,
        feedback_rate_limit_per_min=6,  # burst = min(6, max(5, 2)) = 5
        audit_log_enabled=False,
    )
    local_settings = types.SimpleNamespace(
        gateway_deployment_profile="local_dev",
        gateway_feedback_min_role="",
        frozen_v1_db_names=("polymer_kb",),
        pg_database="polymer_kb_test_w14c",
        database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_test_w14c",
    )

    with (
        patch("polymer_kb.api.portal_extras.get_settings", return_value=local_settings),
        TestClient(app) as client,
    ):
        for _ in range(5):
            resp = client.post(
                "/api/v1/feedback",
                headers={"X-API-Key": "pk-reader"},
                json={"query": "PA66 Tg?", "rating": "up"},
            )
            assert resp.status_code == 201
        blocked = client.post(
            "/api/v1/feedback",
            headers={"X-API-Key": "pk-reader"},
            json={"query": "PA66 Tg?", "rating": "up"},
        )
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) >= 1

        # Other rate-limited routes still use the relaxed global limiter unaffected.
        other = client.post(
            "/api/v1/query",
            headers={"X-API-Key": "pk-reader"},
            json={"caller_scope_filter": "public"},
        )
        assert other.status_code == 200


def test_mixed_plaintext_and_pbkdf2_caches_plaintext_key_no_false_429() -> None:
    pbkdf2_hash = hash_api_key("pk-pbkdf2-other", algorithm="pbkdf2_sha256", iterations=_MIN_PBKDF2_ITERS)
    mixed_policy = AuthPolicy(
        mode="api_key",
        key_records=[
            _ApiKeyRecord(
                principal=AuthPrincipal(
                    caller_id="plain_user",
                    role="reader",
                    allowed_scopes=frozenset({"public"}),
                    authenticated=True,
                ),
                key_plaintext="pk-mixed-plain",
            ),
            _ApiKeyRecord(
                principal=AuthPrincipal(
                    caller_id="pbkdf2_user",
                    role="reader",
                    allowed_scopes=frozenset({"public"}),
                    authenticated=True,
                ),
                key_hash=pbkdf2_hash,
            ),
        ],
    )
    app = FastAPI()

    @app.get("/ping")
    def ping() -> dict[str, str]:
        return {"ok": "yes"}

    install_gateway_middleware(
        app,
        auth_policy=mixed_policy,
        auth_fail_rate_limit_rpm=5,
        trusted_proxies="127.0.0.1/32",
        audit_log_enabled=False,
    )

    real_verify = auth_mod.verify_api_key_hash
    verify_calls = 0

    def _counting_verify(plaintext: str, encoded_hash: str) -> bool:
        nonlocal verify_calls
        verify_calls += 1
        return real_verify(plaintext, encoded_hash)

    async def _run() -> list[int]:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50005))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with patch.object(auth_mod, "verify_api_key_hash", side_effect=_counting_verify):
                # 1st call populates positive cache even though matched record is plaintext.
                first = await client.get(
                    "/ping",
                    headers={"X-API-Key": "pk-mixed-plain", "X-Forwarded-For": "10.3.3.1"},
                )
                assert first.status_code == 200
                assert verify_calls == 1

                # 20 concurrent follow-ups hit fast path cache: 0 extra PBKDF2, 0 false 429.
                tasks = [
                    client.get(
                        "/ping",
                        headers={"X-API-Key": "pk-mixed-plain", "X-Forwarded-For": "10.3.3.1"},
                    )
                    for _ in range(20)
                ]
                return [r.status_code for r in await asyncio.gather(*tasks)]

    statuses = asyncio.run(_run())
    assert statuses == [200] * 20
    assert verify_calls == 1


def test_middleware_forwards_sse_flag_for_chat_completions_stream() -> None:
    from fastapi.responses import StreamingResponse

    from polymer_kb.api.metrics import GatewayMetricsRegistry

    class _SseAwareMetrics(GatewayMetricsRegistry):
        def __init__(self) -> None:
            super().__init__()
            self.recorded: list[tuple[str, str, int, bool]] = []

        def record_http_request(
            self,
            method: str,
            path: str,
            status_code: int,
            duration_s: float,
            *,
            is_sse: bool = False,
        ) -> None:
            self.recorded.append((method, path, status_code, is_sse))
            if is_sse:
                with self._lock:
                    self._http_requests_total[("POST", "/v1/chat/completions", "2xx")] += 1
                    hist = self._sse_stream_duration_by_route.setdefault(
                        ("POST", "/v1/chat/completions"),
                        type(self)._make_hist(self._buckets),
                    )
                    hist.observe(duration_s)
            else:
                super().record_http_request(method, path, status_code, duration_s)

        @staticmethod
        def _make_hist(buckets: tuple[float, ...]) -> Any:
            from polymer_kb.api.metrics import _HistogramState

            return _HistogramState(buckets)

    metrics = _SseAwareMetrics()
    policy = AuthPolicy(mode="none")
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def chat_completions() -> Any:
        async def _gen() -> Any:
            yield b"data: {\"choices\":[]}\n\n"
            yield b"data: [DONE]\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream; charset=utf-8")

    install_gateway_middleware(
        app,
        auth_policy=policy,
        metrics_registry=metrics,
        audit_log_enabled=False,
    )

    with TestClient(app) as client:
        resp = client.post(
            "/v1/chat/completions",
            json={"stream": True, "messages": []},
        )
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]

    assert metrics.recorded == [("POST", "/v1/chat/completions", 200, True)]
    prom = metrics.render_prometheus()
    assert 'polymer_kb_http_request_duration_seconds_count{method="POST",path_group="/v1/chat/completions"}' not in prom
    assert 'polymer_kb_sse_stream_duration_seconds_count{method="POST",path_group="/v1/chat/completions"} 1' in prom
