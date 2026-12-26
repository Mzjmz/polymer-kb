"""W13-03 Slice 2 tests: Redis dependency lock, Compose redis profile, and multi-node limiting."""

from __future__ import annotations

import importlib.metadata
import re
import shutil
import subprocess
import threading
import tomllib
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from polymer_kb.api.auth import AuthPolicy
from polymer_kb.api.middleware import (
    _REDIS_TOKEN_BUCKET_LUA,
    GatewayGovernanceMiddleware,
    RedisTokenBucketRateLimiter,
)

ROOT = Path(__file__).resolve().parents[1]

_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)


class _SharedFakeRedisBackend:
    """Thread-safe in-process fake executing the token-bucket Lua script atomically."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hashes: dict[str, dict[str, float]] = {}
        self._ttls_ms: dict[str, int] = {}
        self.fail_with: Exception | None = None
        self.eval_calls = 0

    def eval(
        self,
        script: str,
        numkeys: int,
        key: str,
        rate_s: str,
        capacity_s: str,
        now_s: str,
        ttl_ms_s: str,
    ) -> list[Any]:
        assert script == _REDIS_TOKEN_BUCKET_LUA
        assert numkeys == 1
        with self._lock:
            self.eval_calls += 1
            if self.fail_with is not None:
                raise self.fail_with

            rate = float(rate_s)
            capacity = float(capacity_s)
            now = float(now_s)
            ttl_ms = int(float(ttl_ms_s))

            bucket = self._hashes.get(key)
            if bucket is None or "tokens" not in bucket or "ts" not in bucket:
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
            retry = (1.0 - tokens) / rate
            return [0, str(retry)]

    def get_ttl_ms(self, key: str) -> int | None:
        with self._lock:
            return self._ttls_ms.get(key)


class _FakeRedisClient:
    """Thin per-node client wrapper pointing at a shared fake backend."""

    def __init__(self, backend: _SharedFakeRedisBackend) -> None:
        self._backend = backend
        self.fail_with: Exception | None = None

    def eval(self, *args: Any) -> list[Any]:
        if self.fail_with is not None:
            raise self.fail_with
        return self._backend.eval(*args)


class _ManualClock:
    def __init__(self, start: float = 0.0) -> None:
        self._now = float(start)

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += float(seconds)


# ---------------------------------------------------------------------------
# 1. Packaging & lockfile verification
# ---------------------------------------------------------------------------


def test_redis_importable_and_locked_in_pyproject_and_lockfile() -> None:
    import redis
    import redis.asyncio

    assert hasattr(redis, "Redis")
    assert hasattr(redis.asyncio, "Redis")

    installed_version = importlib.metadata.version("redis")
    major = int(installed_version.split(".", 1)[0])
    assert major == 5, f"Expected redis 5.x, got {installed_version}"

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = pyproject["project"]["dependencies"]
    assert any(d.lower().startswith("redis>=5.0") for d in deps), (
        f"Expected redis>=5.0 in [project].dependencies, got {deps!r}"
    )
    opt_deps = pyproject["project"]["optional-dependencies"]
    assert "redis" in opt_deps
    assert any(d.lower().startswith("redis>=5.0") for d in opt_deps["redis"])

    lock_lines = [
        line.strip()
        for line in (ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    expected_pin = f"redis=={installed_version}"
    assert expected_pin in lock_lines, f"Missing {expected_pin} in requirements.lock"

    # Verify case-insensitive alphabetical ordering around redis
    redis_idx = lock_lines.index(expected_pin)
    if redis_idx > 0:
        assert lock_lines[redis_idx - 1].split("==", 1)[0].lower() < "redis"
    if redis_idx + 1 < len(lock_lines):
        assert lock_lines[redis_idx + 1].split("==", 1)[0].lower() > "redis"


# ---------------------------------------------------------------------------
# 2. Docker Compose redis profile, cache alignment & .env.example
# ---------------------------------------------------------------------------


def test_compose_redis_profile_cache_dirs_and_env_example() -> None:
    raw_compose = (ROOT / "docker-compose.gateway.yml").read_text(encoding="utf-8")
    for pattern in _SECRET_PATTERNS:
        assert not pattern.search(raw_compose), f"Potential secret in compose: {pattern.pattern}"

    doc = yaml.safe_load(raw_compose)
    services = doc["services"]

    # Gateway environment aligns cache dirs and W13 auth throttling defaults
    gw = services["gateway"]
    gw_env = gw["environment"]
    assert gw_env["LLM_CACHE_DIR"] == "${LLM_CACHE_DIR:-/app/data/llm_cache}"
    assert gw_env["PARSED_CACHE_DIR"] == "${PARSED_CACHE_DIR:-/app/data/parsed_cache}"
    assert gw_env["GATEWAY_AUTH_FAIL_RATE_LIMIT_RPM"] == (
        "${GATEWAY_AUTH_FAIL_RATE_LIMIT_RPM:-30}"
    )
    assert gw_env["GATEWAY_AUTH_CONCURRENCY_LIMIT"] == "${GATEWAY_AUTH_CONCURRENCY_LIMIT:-8}"
    assert gw_env["GATEWAY_REDIS_URL"] == "${GATEWAY_REDIS_URL:-}"

    # Default gateway startup does not hard-require redis
    assert set(gw["depends_on"].keys()) == {"postgres", "milvus-standalone"}

    # Opt-in redis service exists with safe limits and no host-exposed ports
    assert "redis" in services
    redis_svc = services["redis"]
    assert redis_svc["image"] == "redis:7-alpine"
    assert redis_svc["container_name"] == "polymer-kb-redis"
    assert redis_svc["profiles"] == ["redis"]
    assert redis_svc["mem_limit"] == "256m"
    assert redis_svc["restart"] == "unless-stopped"
    assert "ports" not in redis_svc

    cmd_tokens = [str(token) for token in redis_svc["command"]]
    assert cmd_tokens[:3] == ["sh", "-eu", "-c"]
    cmd_script = cmd_tokens[3]
    assert 'pw="$${REDIS_PASSWORD:-}"' in cmd_script
    assert '"$${#trimmed}" -lt 8' in cmd_script
    assert "exit 1" in cmd_script
    assert "exec redis-server" in cmd_script
    assert "--save" in cmd_script and '""' in cmd_script
    assert "--appendonly no" in cmd_script
    assert "--maxmemory 192mb" in cmd_script
    assert "--maxmemory-policy allkeys-lru" in cmd_script
    assert '--requirepass "$$pw"' in cmd_script

    hc_test = " ".join(str(x) for x in redis_svc["healthcheck"]["test"])
    assert "else redis-cli ping" not in hc_test
    assert 'if [ -z "$$REDIS_PASSWORD" ]; then exit 1; fi;' in hc_test
    assert 'REDISCLI_AUTH="$$REDIS_PASSWORD" redis-cli ping' in hc_test

    # .env.example includes safe defaults for W13 env vars
    raw_env = (ROOT / ".env.example").read_text(encoding="utf-8")
    parsed_env: dict[str, str] = {}
    for line in raw_env.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        parsed_env[key.strip()] = value.strip()

    assert parsed_env["GATEWAY_REDIS_URL"] == ""
    assert parsed_env["GATEWAY_AUTH_FAIL_RATE_LIMIT_RPM"] == "30"
    assert parsed_env["GATEWAY_AUTH_CONCURRENCY_LIMIT"] == "8"


def test_docker_compose_config_quiet_default_and_redis_profile() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker binary not available")

    base_cmd = [
        "docker",
        "compose",
        "-f",
        str(ROOT / "docker-compose.yml"),
        "-f",
        str(ROOT / "docker-compose.gateway.yml"),
    ]
    proc_default = subprocess.run(
        [*base_cmd, "config", "--quiet"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_default.returncode == 0, f"default compose config failed:\n{proc_default.stderr}"

    proc_redis_quiet = subprocess.run(
        [*base_cmd, "--profile", "redis", "config", "--quiet"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_redis_quiet.returncode == 0, (
        f"redis profile compose config failed:\n{proc_redis_quiet.stderr}"
    )

    proc_redis_services = subprocess.run(
        [*base_cmd, "--profile", "redis", "config", "--services"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_redis_services.returncode == 0
    assert "redis" in proc_redis_services.stdout.splitlines()


# ---------------------------------------------------------------------------
# 3. Multi-node RedisTokenBucketRateLimiter end-to-end tests
# ---------------------------------------------------------------------------


def test_multinode_shared_quota_and_consistent_retry_after() -> None:
    backend = _SharedFakeRedisBackend()
    client_a = _FakeRedisClient(backend)
    client_b = _FakeRedisClient(backend)

    def _from_url(url: str, **kwargs: Any) -> _FakeRedisClient:
        assert url == "redis://redis:6379/0"
        return client_a if len(created) == 0 else client_b

    created: list[RedisTokenBucketRateLimiter] = []
    with patch("redis.Redis.from_url", side_effect=_from_url):
        node_a = RedisTokenBucketRateLimiter(
            rate_per_min=60,
            burst=4,
            redis_url="redis://redis:6379/0",
        )
        created.append(node_a)
        node_b = RedisTokenBucketRateLimiter(
            rate_per_min=60,
            burst=4,
            redis_url="redis://redis:6379/0",
        )
        created.append(node_b)

    assert node_a.backend == "redis"
    assert node_b.backend == "redis"
    assert not node_a.using_fallback
    assert not node_b.using_fallback

    t0 = 1_000.0
    # 4 shared tokens across Node A and Node B
    assert node_a.allow("tenant-1", now=t0) == (True, 0.0)
    assert node_b.allow("tenant-1", now=t0) == (True, 0.0)
    assert node_a.allow("tenant-1", now=t0) == (True, 0.0)
    assert node_b.allow("tenant-1", now=t0) == (True, 0.0)

    # Both nodes deny the 5th/6th request with consistent retry_after_s
    ok_a, retry_a = node_a.allow("tenant-1", now=t0)
    ok_b, retry_b = node_b.allow("tenant-1", now=t0)
    assert not ok_a
    assert not ok_b
    assert retry_a == pytest.approx(1.0)
    assert retry_b == pytest.approx(retry_a)

    # TTL was set on the prefixed key
    ttl_ms = backend.get_ttl_ms("polymer_kb:rl:tenant-1")
    assert ttl_ms is not None and ttl_ms >= 60_000

    # Different key is independent across nodes
    assert node_b.allow("tenant-2", now=t0) == (True, 0.0)

    # Advancing 1.0s refills 1 shared token: exactly one node can consume it
    t1 = t0 + 1.0
    assert node_b.allow("tenant-1", now=t1) == (True, 0.0)
    ok_a2, retry_a2 = node_a.allow("tenant-1", now=t1)
    assert not ok_a2
    assert retry_a2 == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_multinode_allow_async_shares_global_quota() -> None:
    backend = _SharedFakeRedisBackend()

    with patch("redis.Redis.from_url", side_effect=lambda *a, **kw: _FakeRedisClient(backend)):
        node_a = RedisTokenBucketRateLimiter(
            rate_per_min=60,
            burst=2,
            redis_url="redis://redis:6379/0",
        )
        node_b = RedisTokenBucketRateLimiter(
            rate_per_min=60,
            burst=2,
            redis_url="redis://redis:6379/0",
        )

    t0 = 2_000.0
    assert await node_a.allow_async("async-user", now=t0) == (True, 0.0)
    assert await node_b.allow_async("async-user", now=t0) == (True, 0.0)
    ok_a, retry_a = await node_a.allow_async("async-user", now=t0)
    ok_b, retry_b = await node_b.allow_async("async-user", now=t0)
    assert not ok_a and not ok_b
    assert retry_a == pytest.approx(1.0)
    assert retry_b == pytest.approx(retry_a)


def test_redis_failure_degrades_safely_and_recovers_after_cooldown() -> None:
    backend = _SharedFakeRedisBackend()
    client_a = _FakeRedisClient(backend)
    client_b = _FakeRedisClient(backend)
    clock = _ManualClock(start=100.0)

    clients = iter([client_a, client_b])
    with patch("redis.Redis.from_url", side_effect=lambda *a, **kw: next(clients)):
        node_a = RedisTokenBucketRateLimiter(
            rate_per_min=60,
            burst=3,
            redis_url="redis://redis:6379/0",
            reconnect_cooldown_s=30.0,
            clock=clock,
        )
        node_b = RedisTokenBucketRateLimiter(
            rate_per_min=60,
            burst=3,
            redis_url="redis://redis:6379/0",
            reconnect_cooldown_s=30.0,
            clock=clock,
        )

    t0 = 5_000.0
    assert node_a.allow("shared-k", now=t0) == (True, 0.0)
    assert backend.eval_calls == 1

    # Simulate outage on Node A only
    client_a.fail_with = ConnectionError("redis temporarily unreachable")
    assert node_a.allow("shared-k", now=t0) == (True, 0.0)
    assert node_a.in_cooldown
    assert node_a.using_fallback

    # During cooldown, Node A uses fallback without calling Redis again
    calls_before = backend.eval_calls
    assert node_a.allow("shared-k", now=t0) == (True, 0.0)
    assert backend.eval_calls == calls_before

    # Recover Redis, advance past cooldown, confirm Node A rejoins shared bucket
    client_a.fail_with = None
    # Consume remaining 2 global tokens via Node B (1 was consumed before outage)
    assert node_b.allow("shared-k", now=t0) == (True, 0.0)
    assert node_b.allow("shared-k", now=t0) == (True, 0.0)

    clock.advance(31.0)
    assert not node_a.in_cooldown
    ok_a, retry_a = node_a.allow("shared-k", now=t0)
    assert not ok_a
    assert retry_a == pytest.approx(1.0)
    assert not node_a.using_fallback
    assert not node_a.in_cooldown


def test_gateway_middleware_degrades_gracefully_on_redis_error() -> None:
    backend = _SharedFakeRedisBackend()
    backend.fail_with = ConnectionError("redis down")

    app = FastAPI()

    @app.post("/api/v1/query")
    async def _query() -> dict[str, str]:
        return {"status": "ok"}

    with patch("redis.Redis.from_url", return_value=_FakeRedisClient(backend)):
        app.add_middleware(
            GatewayGovernanceMiddleware,
            auth_policy=AuthPolicy(mode="none"),
            llm_rate_limit_per_min=60,
            llm_rate_limit_burst=5,
            redis_url="redis://redis:6379/0",
            audit_log_enabled=False,
        )
        client = TestClient(app)
        resp = client.post("/api/v1/query", json={"q": "PA66"})

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    assert backend.eval_calls >= 1
