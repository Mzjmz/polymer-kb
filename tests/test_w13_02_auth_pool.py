"""Offline tests for W13-02 Slice 1: async PBKDF2 auth pool, pre-auth flood guard, and salted cache."""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from polymer_kb.api import auth as auth_mod
from polymer_kb.api.auth import (
    AuthPolicy,
    AuthPrincipal,
    GatewayAuthError,
    OIDCConfig,
    _ApiKeyRecord,
    hash_api_key,
)
from polymer_kb.api.metrics import GatewayMetricsRegistry
from polymer_kb.api.middleware import (
    GatewayGovernanceMiddleware,
    TokenBucketRateLimiter,
    install_gateway_middleware,
)
from polymer_kb.config import Settings

_TEST_KEY = "pk-w13-02-valid-secret-key"
_TEST_KEY_2 = "pk-w13-02-second-secret-key"
_TEST_BAD_KEY = "pk-w13-02-wrong-key"
_MIN_PBKDF2_ITERS = 100_000


def _make_pbkdf2_policy(
    key: str = _TEST_KEY,
    *,
    role: str = "reader",
    allowed_scopes: frozenset[str] = frozenset({"public"}),
    expires_at: datetime | None = None,
    revoked: bool = False,
    ttl_s: float = 30.0,
    max_size: int = 512,
) -> AuthPolicy:
    encoded = hash_api_key(key, algorithm="pbkdf2_sha256", iterations=_MIN_PBKDF2_ITERS)
    record = _ApiKeyRecord(
        principal=AuthPrincipal(
            caller_id="alice",
            role=role,  # type: ignore[arg-type]
            allowed_scopes=allowed_scopes,
            authenticated=True,
            key_id="k-w13-02",
            auth_method="api_key",
        ),
        key_hash=encoded,
        expires_at=expires_at,
        revoked=revoked,
    )
    return AuthPolicy(
        mode="api_key",
        key_records=[record],
        verification_cache_ttl_s=ttl_s,
        verification_cache_max_size=max_size,
    )


def _build_app(
    policy: AuthPolicy,
    *,
    auth_fail_rate_limit_rpm: int | None = None,
    auth_concurrency_limit: int | None = None,
    auth_acquire_timeout_s: float | None = None,
    trusted_proxies: list[str] | None = None,
    metrics: GatewayMetricsRegistry | None = None,
) -> FastAPI:
    app = FastAPI()
    install_gateway_middleware(
        app,
        auth_policy=policy,
        auth_fail_rate_limit_rpm=auth_fail_rate_limit_rpm,
        auth_concurrency_limit=auth_concurrency_limit,
        auth_acquire_timeout_s=auth_acquire_timeout_s,
        trusted_proxies=trusted_proxies,
        metrics_registry=metrics,
        audit_log_enabled=False,
    )

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/v1/projects")
    async def list_projects(caller_scope_filter: str = "public") -> dict[str, str]:
        return {"scope": caller_scope_filter}

    return app


def test_config_defaults_and_bounds() -> None:
    cfg = Settings(_env_file=None)
    assert cfg.gateway_auth_fail_rate_limit_rpm == 30
    assert cfg.gateway_auth_concurrency_limit == 8

    assert Settings(_env_file=None, gateway_auth_fail_rate_limit_rpm=0).gateway_auth_fail_rate_limit_rpm == 0
    assert Settings(_env_file=None, gateway_auth_concurrency_limit=256).gateway_auth_concurrency_limit == 256

    with pytest.raises(ValidationError):
        Settings(_env_file=None, gateway_auth_fail_rate_limit_rpm=-1)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, gateway_auth_concurrency_limit=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, gateway_auth_concurrency_limit=257)


def test_requires_async_offload_contract() -> None:
    none_policy = AuthPolicy(mode="none")
    assert none_policy.requires_async_offload({"X-API-Key": "anything"}) is False
    assert none_policy.requires_async_offload() is False

    plaintext_policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            _TEST_KEY: AuthPrincipal(caller_id="plain", role="reader", authenticated=True)
        },
    )
    assert plaintext_policy.requires_async_offload({"X-API-Key": _TEST_KEY}) is False
    assert plaintext_policy.requires_async_offload() is False

    sha256_record = _ApiKeyRecord(
        principal=AuthPrincipal(caller_id="sha", role="reader", authenticated=True),
        key_hash=hash_api_key(_TEST_KEY, algorithm="sha256"),
    )
    sha256_policy = AuthPolicy(mode="api_key", key_records=[sha256_record])
    assert sha256_policy.requires_async_offload({"X-API-Key": _TEST_KEY}) is False

    hs256_policy = AuthPolicy(
        mode="api_key",
        oidc_config=OIDCConfig(
            issuer="https://issuer.example",
            audience="polymer-kb",
            hs256_secret="s" * 32,
        ),
    )
    assert hs256_policy.requires_async_offload({"Authorization": "Bearer a.b.c"}) is False

    pbkdf2_policy = _make_pbkdf2_policy()
    assert pbkdf2_policy.requires_async_offload() is True
    assert pbkdf2_policy.requires_async_offload({}) is False
    assert pbkdf2_policy.requires_async_offload({"X-API-Key": "   "}) is False
    assert pbkdf2_policy.requires_async_offload({"X-API-Key": _TEST_KEY}) is True
    assert pbkdf2_policy.requires_async_offload({"authorization": f"Bearer {_TEST_KEY}"}) is True

    jwks_policy = AuthPolicy(
        mode="api_key",
        oidc_config=OIDCConfig(
            issuer="https://issuer.example",
            audience="polymer-kb",
            jwks_url="https://issuer.example/.well-known/jwks.json",
        ),
    )
    assert jwks_policy.requires_async_offload() is True
    assert jwks_policy.requires_async_offload({"X-API-Key": _TEST_KEY}) is False
    assert jwks_policy.requires_async_offload({"Authorization": "Basic dXNlcjpwYXNz"}) is False
    assert jwks_policy.requires_async_offload({"Authorization": "Bearer not-a-jwt"}) is False
    assert jwks_policy.requires_async_offload({"Authorization": "Bearer a.b"}) is False
    assert jwks_policy.requires_async_offload({"Authorization": "Bearer a.b.c"}) is True


def test_token_bucket_peek_blocked_is_non_consuming_and_bounded() -> None:
    limiter = TokenBucketRateLimiter(rate_per_min=3, burst=3, max_keys=16)
    assert limiter.peek_blocked("authfail:1.2.3.4", now=100.0) == (False, 0.0)
    assert limiter.tracked_keys == 0

    for idx in range(3):
        allowed, _ = limiter.consume("authfail:1.2.3.4", now=100.0 + idx)
        assert allowed is True

    blocked, retry_after_s = limiter.peek_blocked("authfail:1.2.3.4", now=102.0)
    assert blocked is True
    assert retry_after_s > 0.0

    # Unblocking after refill clears stale entry on peek.
    assert limiter.peek_blocked("authfail:1.2.3.4", now=200.0) == (False, 0.0)
    assert limiter.tracked_keys == 0


def test_token_bucket_try_reserve_and_refund_semantics() -> None:
    limiter = TokenBucketRateLimiter(rate_per_min=3, burst=3, max_keys=16)
    # Refund on missing key is a safe no-op.
    limiter.refund("authfail:missing", now=100.0)
    assert limiter.tracked_keys == 0

    for _ in range(3):
        ok, retry_after_s = limiter.try_reserve("authfail:10.0.0.9", now=100.0)
        assert ok is True
        assert retry_after_s == 0.0

    ok, retry_after_s = limiter.try_reserve("authfail:10.0.0.9", now=100.0)
    assert ok is False
    assert retry_after_s > 0.0

    # Invalid refund amounts are safely ignored.
    limiter.refund("authfail:10.0.0.9", amount=0.0, now=100.0)
    limiter.refund("authfail:10.0.0.9", amount=-1.0, now=100.0)
    limiter.refund("authfail:10.0.0.9", amount=float("nan"), now=100.0)
    limiter.refund("authfail:10.0.0.9", amount=float("inf"), now=100.0)
    assert limiter.peek_blocked("authfail:10.0.0.9", now=100.0)[0] is True

    # Refunding 1 token allows exactly 1 more reserve.
    limiter.refund("authfail:10.0.0.9", amount=1.0, now=100.0)
    assert limiter.try_reserve("authfail:10.0.0.9", now=100.0)[0] is True
    assert limiter.try_reserve("authfail:10.0.0.9", now=100.0)[0] is False

    # Refunding past capacity clamps and cleans up the bucket entry.
    limiter.refund("authfail:10.0.0.9", amount=10.0, now=100.0)
    assert limiter.tracked_keys == 0


def test_auth_acquire_timeout_validation() -> None:
    policy = _make_pbkdf2_policy()
    async def _noop_app(scope, receive, send) -> None:
        return None

    for bad_timeout in (float("nan"), float("inf"), float("-inf"), -0.1, True):
        with pytest.raises(ValueError, match="auth_acquire_timeout_s"):
            GatewayGovernanceMiddleware(
                _noop_app,
                auth_policy=policy,
                auth_acquire_timeout_s=bad_timeout,  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError, match="auth_acquire_timeout_s"):
            _build_app(policy, auth_acquire_timeout_s=bad_timeout)  # type: ignore[arg-type]

    # Non-negative finite values are accepted.
    _build_app(policy, auth_acquire_timeout_s=0)
    _build_app(policy, auth_acquire_timeout_s=0.0)
    _build_app(policy, auth_acquire_timeout_s=1.5)


def test_pbkdf2_offloaded_to_threadpool_without_blocking_event_loop() -> None:
    policy = _make_pbkdf2_policy()
    app = _build_app(policy, auth_fail_rate_limit_rpm=30, auth_concurrency_limit=4)
    real_verify = auth_mod.verify_api_key_hash
    worker_threads: list[int] = []

    def _slow_verify(plaintext: str, encoded_hash: str) -> bool:
        worker_threads.append(threading.get_ident())
        time.sleep(0.18)
        return real_verify(plaintext, encoded_hash)

    async def _run() -> None:
        main_tid = threading.get_ident()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with patch.object(auth_mod, "verify_api_key_hash", side_effect=_slow_verify):
                auth_task = asyncio.create_task(
                    client.get("/api/v1/projects", headers={"X-API-Key": _TEST_KEY})
                )
                await asyncio.sleep(0.03)
                health_started = time.perf_counter()
                health_resp = await client.get("/healthz")
                health_elapsed = time.perf_counter() - health_started
                auth_resp = await auth_task

        assert health_resp.status_code == 200
        assert health_elapsed < 0.12
        assert auth_resp.status_code == 200
        assert worker_threads
        assert all(tid != main_tid for tid in worker_threads)

    asyncio.run(_run())


def test_preauth_ip_failure_flood_guard_blocks_before_pbkdf2() -> None:
    policy = _make_pbkdf2_policy(allowed_scopes=frozenset({"public"}))
    metrics = GatewayMetricsRegistry()
    app = _build_app(
        policy,
        auth_fail_rate_limit_rpm=3,
        auth_concurrency_limit=4,
        trusted_proxies=["127.0.0.1"],
        metrics=metrics,
    )
    real_verify = auth_mod.verify_api_key_hash
    verify_calls = 0

    def _counting_verify(plaintext: str, encoded_hash: str) -> bool:
        nonlocal verify_calls
        verify_calls += 1
        return real_verify(plaintext, encoded_hash)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with patch.object(auth_mod, "verify_api_key_hash", side_effect=_counting_verify):
                for i in range(3):
                    resp = await client.get(
                        "/api/v1/projects",
                        headers={
                            "X-API-Key": f"{_TEST_BAD_KEY}-{i}",
                            "X-Forwarded-For": "10.0.0.1",
                        },
                    )
                    assert resp.status_code == 401
                assert verify_calls == 3

                # 4th and 5th attempts from blocked IP must return 429 with 0 new PBKDF2 calls.
                for i in range(2):
                    blocked = await client.get(
                        "/api/v1/projects",
                        headers={
                            "X-API-Key": f"{_TEST_BAD_KEY}-blocked-{i}",
                            "X-Forwarded-For": "10.0.0.1",
                        },
                    )
                    assert blocked.status_code == 429
                    assert blocked.json()["error"]["code"] == "TOO_MANY_REQUESTS"
                    assert int(blocked.headers["Retry-After"]) >= 1
                assert verify_calls == 3

                # Exempt /healthz from blocked IP stays 200.
                health = await client.get("/healthz", headers={"X-Forwarded-For": "10.0.0.1"})
                assert health.status_code == 200

                # Another IP with a valid key is unaffected and never consumes auth_fail_limiter.
                for _ in range(5):
                    ok = await client.get(
                        "/api/v1/projects",
                        headers={"X-API-Key": _TEST_KEY, "X-Forwarded-For": "10.0.0.2"},
                    )
                    assert ok.status_code == 200
                # Cached valid key should only invoke verify_api_key_hash once.
                assert verify_calls == 4

                # Authenticated 403 FORBIDDEN_SCOPE must not consume auth_fail_limiter.
                for _ in range(5):
                    forb = await client.get(
                        "/api/v1/projects?caller_scope_filter=project:secret",
                        headers={"X-API-Key": _TEST_KEY, "X-Forwarded-For": "10.0.0.2"},
                    )
                    assert forb.status_code == 403
                still_ok = await client.get(
                    "/api/v1/projects",
                    headers={"X-API-Key": _TEST_KEY, "X-Forwarded-For": "10.0.0.2"},
                )
                assert still_ok.status_code == 200

    asyncio.run(_run())
    rendered = metrics.render_prometheus()
    assert 'polymer_kb_rate_limited_total{path_group="/api/v1/projects"} 2' in rendered
    assert 'polymer_kb_errors_total{code="TOO_MANY_REQUESTS"} 2' in rendered


def test_preauth_ip_failure_flood_guard_can_be_disabled() -> None:
    policy = _make_pbkdf2_policy()
    app = _build_app(policy, auth_fail_rate_limit_rpm=0, auth_concurrency_limit=4)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for _ in range(5):
                resp = await client.get("/api/v1/projects", headers={"X-API-Key": _TEST_BAD_KEY})
                assert resp.status_code == 401

    asyncio.run(_run())


def test_salted_ttl_verification_cache_security_and_expiry() -> None:
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    policy_a = _make_pbkdf2_policy(_TEST_KEY, expires_at=t0 + timedelta(seconds=10), ttl_s=30.0)
    policy_b = _make_pbkdf2_policy(_TEST_KEY, expires_at=t0 + timedelta(seconds=10), ttl_s=30.0)
    assert policy_a._cache_pepper != policy_b._cache_pepper

    real_pbkdf2 = hashlib.pbkdf2_hmac
    pbkdf2_calls = 0

    def _counting_pbkdf2(*args, **kwargs):
        nonlocal pbkdf2_calls
        pbkdf2_calls += 1
        return real_pbkdf2(*args, **kwargs)

    with patch.object(hashlib, "pbkdf2_hmac", side_effect=_counting_pbkdf2):
        # Failed key must never be cached.
        with pytest.raises(GatewayAuthError) as exc_bad:
            policy_a.authenticate_headers({"X-API-Key": _TEST_BAD_KEY}, now=t0.timestamp())
        assert exc_bad.value.status_code == 401
        assert pbkdf2_calls == 1
        assert len(policy_a._verification_cache) == 0

        # First valid call runs PBKDF2 and populates salted cache.
        principal = policy_a.authenticate_headers({"X-API-Key": _TEST_KEY}, now=t0.timestamp())
        assert principal.caller_id == "alice"
        assert pbkdf2_calls == 1 + 1
        assert len(policy_a._verification_cache) == 1

        # Plaintext API key must never appear in cache keys or values.
        raw_key_bytes = _TEST_KEY.encode("utf-8")
        for ck, cv in policy_a._verification_cache.items():
            assert isinstance(ck, bytes)
            assert raw_key_bytes not in ck
            assert _TEST_KEY not in repr(cv)

        # Second valid call within TTL skips PBKDF2 entirely.
        principal_cached = policy_a.authenticate_headers(
            {"Authorization": f"Bearer {_TEST_KEY}"},
            now=(t0 + timedelta(seconds=5)).timestamp(),
        )
        assert principal_cached.caller_id == "alice"
        assert pbkdf2_calls == 2

        # Different policy instance has isolated pepper and cache.
        assert policy_a._verification_cache_key(raw_key_bytes) != policy_b._verification_cache_key(
            raw_key_bytes
        )

        # Even inside the 30s monotonic TTL, real-time expires_at must reject immediately.
        with pytest.raises(GatewayAuthError) as exc_exp:
            policy_a.authenticate_headers(
                {"X-API-Key": _TEST_KEY},
                now=(t0 + timedelta(seconds=15)).timestamp(),
            )
        assert exc_exp.value.status_code == 401
        assert pbkdf2_calls == 2
        assert len(policy_a._verification_cache) == 0

        # Re-populate and verify clear_verification_cache forces re-hash.
        policy_a.authenticate_headers({"X-API-Key": _TEST_KEY}, now=t0.timestamp())
        assert pbkdf2_calls == 3
        policy_a.clear_verification_cache()
        assert len(policy_a._verification_cache) == 0
        policy_a.authenticate_headers({"X-API-Key": _TEST_KEY}, now=t0.timestamp())
        assert pbkdf2_calls == 4

    # Verify monotonic TTL eviction after 30s.
    base_mono = time.monotonic()
    with patch.object(auth_mod.time, "monotonic", return_value=base_mono):
        policy_a.clear_verification_cache()
        policy_a.authenticate_headers({"X-API-Key": _TEST_KEY}, now=t0.timestamp())
        assert len(policy_a._verification_cache) == 1
    with (
        patch.object(auth_mod.time, "monotonic", return_value=base_mono + 31.0),
        patch.object(hashlib, "pbkdf2_hmac", side_effect=_counting_pbkdf2),
    ):
        policy_a.authenticate_headers({"X-API-Key": _TEST_KEY}, now=t0.timestamp())
        assert pbkdf2_calls == 5


def test_verification_cache_bounded_lru_and_revoked_duplicate_fail_closed() -> None:
    keys = [f"pk-w13-02-lru-{i}" for i in range(3)]
    records = [
        _ApiKeyRecord(
            principal=AuthPrincipal(caller_id=f"u{i}", role="reader", authenticated=True),
            key_hash=hash_api_key(k, algorithm="pbkdf2_sha256", iterations=_MIN_PBKDF2_ITERS),
        )
        for i, k in enumerate(keys)
    ]
    bounded_policy = AuthPolicy(
        mode="api_key",
        key_records=records,
        verification_cache_ttl_s=30.0,
        verification_cache_max_size=2,
    )
    for k in keys:
        bounded_policy.authenticate_headers({"X-API-Key": k})
    assert len(bounded_policy._verification_cache) == 2

    # Duplicate key where second record is revoked must never be cached and always return 401.
    revoked_policy = AuthPolicy(
        mode="api_key",
        key_records=[
            _ApiKeyRecord(
                principal=AuthPrincipal(caller_id="active", role="reader", authenticated=True),
                key_hash=hash_api_key(_TEST_KEY_2, algorithm="pbkdf2_sha256", iterations=_MIN_PBKDF2_ITERS),
            ),
            _ApiKeyRecord(
                principal=AuthPrincipal(caller_id="revoked", role="reader", authenticated=True),
                key_hash=hash_api_key(_TEST_KEY_2, algorithm="pbkdf2_sha256", iterations=_MIN_PBKDF2_ITERS),
                revoked=True,
            ),
        ],
    )
    with pytest.raises(GatewayAuthError) as exc_rev:
        revoked_policy.authenticate_headers({"X-API-Key": _TEST_KEY_2})
    assert exc_rev.value.status_code == 401
    assert len(revoked_policy._verification_cache) == 0


def test_auth_concurrency_semaphore_limits_and_releases_cleanly() -> None:
    policy = _make_pbkdf2_policy()
    metrics = GatewayMetricsRegistry()
    app = _build_app(
        policy,
        auth_fail_rate_limit_rpm=30,
        auth_concurrency_limit=2,
        auth_acquire_timeout_s=0.05,
        trusted_proxies=["127.0.0.1"],
        metrics=metrics,
    )
    real_verify = auth_mod.verify_api_key_hash
    state_lock = threading.Lock()
    active = 0
    peak_active = 0

    def _slow_verify(plaintext: str, encoded_hash: str) -> bool:
        nonlocal active, peak_active
        with state_lock:
            active += 1
            peak_active = max(peak_active, active)
        try:
            time.sleep(0.2)
            return real_verify(plaintext, encoded_hash)
        finally:
            with state_lock:
                active -= 1

    async def _run() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50001))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with patch.object(auth_mod, "verify_api_key_hash", side_effect=_slow_verify):
                tasks = [
                    client.get(
                        "/api/v1/projects",
                        headers={
                            "X-API-Key": f"bad-key-{i}",
                            "X-Forwarded-For": f"10.1.0.{i + 1}",
                        },
                    )
                    for i in range(6)
                ]
                responses = list(await asyncio.gather(*tasks))
            # Verify semaphore slots were completely released after burst.
            ok_resp = await client.get(
                "/api/v1/projects",
                headers={"X-API-Key": _TEST_KEY, "X-Forwarded-For": "10.1.0.99"},
            )
            assert ok_resp.status_code == 200
            return responses

    responses = asyncio.run(_run())
    statuses = [r.status_code for r in responses]
    assert peak_active <= 2
    assert 429 in statuses
    for resp in responses:
        if resp.status_code == 429:
            assert resp.json()["error"]["code"] == "TOO_MANY_REQUESTS"
            assert resp.headers["Retry-After"] == "1"
    rendered = metrics.render_prometheus()
    expected_429 = statuses.count(429)
    assert f'polymer_kb_rate_limited_total{{path_group="/api/v1/projects"}} {expected_429}' in rendered
    assert f'polymer_kb_errors_total{{code="TOO_MANY_REQUESTS"}} {expected_429}' in rendered


def test_concurrent_single_ip_bad_key_flood_no_toctou() -> None:
    policy = _make_pbkdf2_policy()
    metrics = GatewayMetricsRegistry()
    app = _build_app(
        policy,
        auth_fail_rate_limit_rpm=3,
        auth_concurrency_limit=8,
        auth_acquire_timeout_s=2.0,
        trusted_proxies=["127.0.0.1"],
        metrics=metrics,
    )
    real_verify = auth_mod.verify_api_key_hash
    lock = threading.Lock()
    bad_pbkdf2_calls = 0

    def _slow_counting_verify(plaintext: str, encoded_hash: str) -> bool:
        nonlocal bad_pbkdf2_calls
        if plaintext != _TEST_KEY:
            with lock:
                bad_pbkdf2_calls += 1
            time.sleep(0.15)
        return real_verify(plaintext, encoded_hash)

    async def _run() -> tuple[list[httpx.Response], httpx.Response]:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50002))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with patch.object(auth_mod, "verify_api_key_hash", side_effect=_slow_counting_verify):
                attack_tasks = [
                    asyncio.create_task(
                        client.get(
                            "/api/v1/projects",
                            headers={
                                "X-API-Key": f"flood-bad-{i}",
                                "X-Forwarded-For": "10.9.9.1",
                            },
                        )
                    )
                    for i in range(40)
                ]
                legit_task = asyncio.create_task(
                    client.get(
                        "/api/v1/projects",
                        headers={
                            "X-API-Key": _TEST_KEY,
                            "X-Forwarded-For": "10.9.9.2",
                        },
                    )
                )
                attack_responses = list(await asyncio.gather(*attack_tasks))
                legit_response = await legit_task
                return attack_responses, legit_response

    attack_responses, legit_response = asyncio.run(_run())
    statuses = [r.status_code for r in attack_responses]
    assert bad_pbkdf2_calls <= 3
    assert statuses.count(401) == 3
    assert statuses.count(429) == 37
    for resp in attack_responses:
        if resp.status_code == 429:
            assert resp.json()["error"]["code"] == "TOO_MANY_REQUESTS"
            assert int(resp.headers["Retry-After"]) >= 1
    assert legit_response.status_code == 200


def test_concurrent_valid_and_busy_refund_auth_fail_budget() -> None:
    policy = _make_pbkdf2_policy()
    app = _build_app(
        policy,
        auth_fail_rate_limit_rpm=30,
        auth_concurrency_limit=8,
        auth_acquire_timeout_s=2.0,
        trusted_proxies=["127.0.0.1"],
    )

    async def _run_valid_burst() -> list[int]:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50003))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            tasks = [
                client.get(
                    "/api/v1/projects",
                    headers={"X-API-Key": _TEST_KEY, "X-Forwarded-For": "10.8.8.1"},
                )
                for _ in range(10)
            ]
            return [r.status_code for r in await asyncio.gather(*tasks)]

    assert asyncio.run(_run_valid_burst()) == [200] * 10

    # Server-busy 429 from auth concurrency timeout must refund the reserved failure token.
    busy_policy = _make_pbkdf2_policy()
    busy_app = _build_app(
        busy_policy,
        auth_fail_rate_limit_rpm=1,
        auth_concurrency_limit=1,
        auth_acquire_timeout_s=0.02,
        trusted_proxies=["127.0.0.1"],
    )
    real_verify = auth_mod.verify_api_key_hash

    def _slow_verify(plaintext: str, encoded_hash: str) -> bool:
        time.sleep(0.18)
        return real_verify(plaintext, encoded_hash)

    async def _run_busy_refund() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        transport = httpx.ASGITransport(app=busy_app, client=("127.0.0.1", 50004))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with patch.object(auth_mod, "verify_api_key_hash", side_effect=_slow_verify):
                holder = asyncio.create_task(
                    client.get(
                        "/api/v1/projects",
                        headers={"X-API-Key": _TEST_BAD_KEY, "X-Forwarded-For": "10.7.7.1"},
                    )
                )
                await asyncio.sleep(0.02)
                busy_resp = await client.get(
                    "/api/v1/projects",
                    headers={"X-API-Key": _TEST_BAD_KEY, "X-Forwarded-For": "10.7.7.2"},
                )
                holder_resp = await holder
            # Because 10.7.7.2 got server-busy 429, its token was refunded -> next call reaches auth.
            retry_resp = await client.get(
                "/api/v1/projects",
                headers={"X-API-Key": _TEST_KEY, "X-Forwarded-For": "10.7.7.2"},
            )
            return holder_resp, busy_resp, retry_resp

    holder_resp, busy_resp, retry_resp = asyncio.run(_run_busy_refund())
    assert holder_resp.status_code == 401
    assert busy_resp.status_code == 429
    assert retry_resp.status_code == 200

