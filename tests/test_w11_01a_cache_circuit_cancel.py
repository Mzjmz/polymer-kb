"""Tests for W11-01A: sharded LRU disk cache, GC, circuit breaker, cancellation, CLI."""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from polymer_kb import cli as cli_mod
from polymer_kb.clients import dashscope as dashscope_mod
from polymer_kb.clients.dashscope import (
    DashScopeCancelledError,
    DashScopeCircuitOpenError,
    DashScopeClient,
    DashScopeConfigError,
    DashScopeError,
    DashScopeHTTPError,
    UpstreamCircuitBreaker,
    compute_embedding_cache_key,
    compute_extraction_cache_key,
    compute_rerank_cache_key,
    gc_llm_cache,
)
from polymer_kb.config import Settings
from polymer_kb.runtime import build_runtime, resolve_profile_target

_BASE_URL = "https://dashscope.test/compatible-mode/v1"
_RERANK_URL = "https://dashscope.test/api/v1/services/rerank/text-rerank/text-rerank"
_SECRET = "sk-test-secret-w11-01a"
_MESSAGES = [{"role": "user", "content": "PA66 tensile strength?"}]


def _chat_response(content: str = '{"ok": true}') -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
        },
    )


def _client(cache_dir: Path, handler: Any, **kwargs: Any) -> DashScopeClient:
    return DashScopeClient(
        cache_dir,
        api_key=kwargs.pop("api_key", _SECRET),
        base_url=kwargs.pop("base_url", _BASE_URL),
        rerank_url=kwargs.pop("rerank_url", _RERANK_URL),
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


def _write_flat_extraction(
    cache_dir: Path,
    cache_key: str,
    content: str,
    *,
    model_id: str = "qwen-plus",
    prompt_version: str = "p1",
    schema_version: str = "s1",
) -> Path:
    path = cache_dir / "extraction" / f"{cache_key}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "cache_key": cache_key,
        "cached_at": "2026-01-01T00:00:00+00:00",
        "model_id": model_id,
        "payload": {"content": content, "parsed_json": json.loads(content)},
        "prompt_version": prompt_version,
        "schema_version": schema_version,
        "temperature": 0,
        "usage": None,
    }
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. Config Settings
# ---------------------------------------------------------------------------


def test_w11_01a_config_defaults_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    for env_key in (
        "GATEWAY_MAX_CONCURRENT_LLM",
        "GATEWAY_LLM_QUEUE_TIMEOUT_S",
        "GATEWAY_TRUSTED_PROXIES",
        "GATEWAY_REDIS_URL",
        "GATEWAY_MCP_STATELESS_HTTP",
        "GATEWAY_CIRCUIT_BREAKER_THRESHOLD",
        "GATEWAY_CIRCUIT_BREAKER_RESET_S",
        "LLM_CACHE_MAX_MB",
        "LLM_CACHE_TTL_DAYS",
        "LLM_CACHE_TENANT_PREFIX",
    ):
        monkeypatch.delenv(env_key, raising=False)

    s = Settings(_env_file=None)
    assert s.gateway_max_concurrent_llm == 12
    assert s.gateway_llm_queue_timeout_s == 15.0
    assert s.gateway_trusted_proxies == ""
    assert s.gateway_redis_url == ""
    assert s.gateway_mcp_stateless_http is True
    assert s.gateway_circuit_breaker_threshold == 5
    assert s.gateway_circuit_breaker_reset_s == 30.0
    assert s.llm_cache_max_mb == 500
    assert s.llm_cache_ttl_days == 30
    assert s.llm_cache_tenant_prefix == ""

    with_redis = Settings(_env_file=None, gateway_redis_url="redis://:topsecret@cache:6379/0")
    assert "topsecret" not in repr(with_redis)

    valid = Settings(
        _env_file=None,
        gateway_llm_queue_timeout_s=0.0,
        gateway_circuit_breaker_threshold=1,
        gateway_circuit_breaker_reset_s=1.0,
        llm_cache_max_mb=10,
        llm_cache_ttl_days=1,
        llm_cache_tenant_prefix="tenant_01-prod.eu",
    )
    assert valid.llm_cache_tenant_prefix == "tenant_01-prod.eu"

    for bad_prefix in ("..", ".", "../evil", "a/b", "a\\b", "a..b", "bad prefix", "x" * 49):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, llm_cache_tenant_prefix=bad_prefix)

    with pytest.raises(ValidationError):
        Settings(_env_file=None, gateway_llm_queue_timeout_s=-0.1)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, gateway_circuit_breaker_threshold=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_cache_max_mb=9)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_cache_ttl_days=0)


# ---------------------------------------------------------------------------
# 2. 2-Level Sharded Disk Cache, Legacy Fallback, Tenant Isolation, Lock-Free
# ---------------------------------------------------------------------------


def test_sharded_cache_write_and_no_fsync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_fsync(_fd: int) -> None:
        raise AssertionError("os.fsync must not be called on hot-path cache writes")

    monkeypatch.setattr(dashscope_mod.os, "fsync", _forbid_fsync)

    with _client(tmp_path, lambda _req: _chat_response('{"v": 1}')) as client:
        res = client.extract_structured("h-shard", _MESSAGES, "qwen-plus", "p1", "s1")
        key = res.cache_key
        expected = tmp_path / "extraction" / key[:2] / key[2:4] / f"{key}.json"
        assert expected.is_file()
        assert not (tmp_path / "extraction" / f"{key}.json").exists()

        emb_key = compute_embedding_cache_key("hello", "text-embedding-v3", 2)
        emb_client = _client(
            tmp_path,
            lambda _req: httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2]}]}),
        )
        try:
            emb_client.embed_texts(["hello"], model_id="text-embedding-v3", dimensions=2)
        finally:
            emb_client.close()
        assert (tmp_path / "embedding" / emb_key[:2] / emb_key[2:4] / f"{emb_key}.json").is_file()

        rr_key = compute_rerank_cache_key("q", ["a"], "gte-rerank-v2", 1)
        rr_client = _client(
            tmp_path,
            lambda _req: httpx.Response(
                200, json={"output": {"results": [{"index": 0, "relevance_score": 0.9}]}}
            ),
        )
        try:
            rr_client.rerank("q", ["a"], model_id="gte-rerank-v2", top_n=1)
        finally:
            rr_client.close()
        assert (tmp_path / "rerank" / rr_key[:2] / rr_key[2:4] / f"{rr_key}.json").is_file()


def test_legacy_flat_fallback_and_sharded_precedence(tmp_path: Path) -> None:
    key = compute_extraction_cache_key("h-legacy", "qwen-plus", "p1", "s1")
    _write_flat_extraction(tmp_path, key, '{"source": "flat"}')

    calls = {"n": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _chat_response('{"source": "http"}')

    with _client(tmp_path, handler, offline_replay_only=True) as client:
        hit = client.extract_structured("h-legacy", _MESSAGES, "qwen-plus", "p1", "s1")
        assert hit.from_cache is True
        assert hit.parsed_json == {"source": "flat"}
        assert calls["n"] == 0

        # When sharded entry exists, sharded takes precedence over flat.
        sharded_path = tmp_path / "extraction" / key[:2] / key[2:4] / f"{key}.json"
        sharded_path.parent.mkdir(parents=True, exist_ok=True)
        sharded_record = json.loads(
            (tmp_path / "extraction" / f"{key}.json").read_text(encoding="utf-8")
        )
        sharded_record["payload"] = {"content": '{"source": "sharded"}', "parsed_json": {"source": "sharded"}}
        sharded_path.write_text(json.dumps(sharded_record), encoding="utf-8")

        hit2 = client.extract_structured("h-legacy", _MESSAGES, "qwen-plus", "p1", "s1")
        assert hit2.from_cache is True
        assert hit2.parsed_json == {"source": "sharded"}


def test_tenant_prefix_isolation_and_traversal_rejection(tmp_path: Path) -> None:
    for bad in ("../x", "a/b", "a\\b", "..", ".", "z" * 49):
        with pytest.raises(ValueError):
            _client(tmp_path, lambda _req: _chat_response(), tenant_prefix=bad)

    key = compute_extraction_cache_key("h-iso", "qwen-plus", "p1", "s1")
    _write_flat_extraction(tmp_path, key, '{"source": "flat"}')

    calls_a = {"n": 0}
    calls_b = {"n": 0}

    def handler_a(_req: httpx.Request) -> httpx.Response:
        calls_a["n"] += 1
        return _chat_response('{"tenant": "a"}')

    def handler_b(_req: httpx.Request) -> httpx.Response:
        calls_b["n"] += 1
        return _chat_response('{"tenant": "b"}')

    with _client(tmp_path, handler_a, tenant_prefix="tenant_a") as client_a:
        res_a = client_a.extract_structured("h-iso", _MESSAGES, "qwen-plus", "p1", "s1")
        assert res_a.from_cache is False
        assert res_a.parsed_json == {"tenant": "a"}
        assert calls_a["n"] == 1
        assert (
            tmp_path / "tenant_a" / "extraction" / key[:2] / key[2:4] / f"{key}.json"
        ).is_file()

    # Tenant B must see neither tenant A's record nor the legacy flat record.
    with _client(tmp_path, handler_b, tenant_prefix="tenant_b") as client_b:
        res_b = client_b.extract_structured("h-iso", _MESSAGES, "qwen-plus", "p1", "s1")
        assert res_b.from_cache is False
        assert res_b.parsed_json == {"tenant": "b"}
        assert calls_b["n"] == 1


def test_lock_free_reads_while_cache_io_lock_is_held(tmp_path: Path) -> None:
    with _client(tmp_path, lambda _req: _chat_response('{"lock_free": true}')) as client:
        first = client.extract_structured("h-lock", _MESSAGES, "qwen-plus", "p1", "s1")
        assert first.from_cache is False

        read_results: list[dict[str, Any]] = []
        read_errors: list[BaseException] = []
        lock_acquired = threading.Event()
        release_lock = threading.Event()

        def hold_lock() -> None:
            dashscope_mod._CACHE_IO_LOCK.acquire()
            try:
                lock_acquired.set()
                release_lock.wait(timeout=2.0)
            finally:
                dashscope_mod._CACHE_IO_LOCK.release()

        holder = threading.Thread(target=hold_lock)
        holder.start()
        assert lock_acquired.wait(timeout=1.0)
        try:
            def read_once(_i: int) -> None:
                try:
                    r = client.extract_structured("h-lock", _MESSAGES, "qwen-plus", "p1", "s1")
                    read_results.append({"from_cache": r.from_cache, "parsed": r.parsed_json})
                except BaseException as exc:  # noqa: BLE001
                    read_errors.append(exc)

            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(read_once, range(12)))
        finally:
            release_lock.set()
            holder.join(timeout=2.0)

        assert not read_errors
        assert len(read_results) == 12
        assert all(item == {"from_cache": True, "parsed": {"lock_free": True}} for item in read_results)


# ---------------------------------------------------------------------------
# 3. gc_llm_cache (TTL + LRU + dry_run + symlink safety)
# ---------------------------------------------------------------------------


def test_gc_llm_cache_ttl_lru_dry_run_and_empty_dir_cleanup(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    now = time.time()
    mb = 1024 * 1024

    def make_file(rel: str, size: int, age_days: float) -> Path:
        p = cache_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * size)
        mtime = now - age_days * 86400.0
        os.utime(p, (mtime, mtime))
        return p

    old_expired = make_file("extraction/aa/bb/expired.json", 128, age_days=45)
    evict_oldest = make_file("extraction/cc/dd/oldest.json", int(0.6 * mb), age_days=10)
    keep_mid = make_file("extraction/ee/ff/mid.json", int(0.5 * mb), age_days=5)
    keep_newest = make_file("extraction/11/22/newest.json", int(0.4 * mb), age_days=1)

    dry = gc_llm_cache(cache_dir, max_mb=1, ttl_days=30, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["scanned_files"] == 4
    assert dry["expired_files"] == 1
    assert dry["evicted_files"] == 1
    assert dry["deleted_files"] == 2
    assert dry["remaining_files"] == 2
    assert old_expired.exists() and evict_oldest.exists()

    applied = gc_llm_cache(cache_dir, max_mb=1, ttl_days=30, dry_run=False)
    assert applied["dry_run"] is False
    assert applied["expired_files"] == 1
    assert applied["evicted_files"] == 1
    assert applied["deleted_files"] == 2
    assert applied["remaining_files"] == 2
    assert not old_expired.exists()
    assert not evict_oldest.exists()
    assert keep_mid.exists()
    assert keep_newest.exists()
    assert not (cache_dir / "extraction" / "aa" / "bb").exists()
    assert cache_dir.is_dir()

    missing = gc_llm_cache(tmp_path / "does_not_exist", max_mb=1, ttl_days=30)
    assert missing["scanned_files"] == 0
    assert missing["deleted_files"] == 0


def test_gc_llm_cache_skips_escaping_symlinks(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    outside_dir = tmp_path / "outside"
    cache_dir.mkdir()
    outside_dir.mkdir()
    outside_file = outside_dir / "secret.json"
    outside_file.write_text('{"keep": true}', encoding="utf-8")
    old_mtime = time.time() - 90 * 86400.0
    os.utime(outside_file, (old_mtime, old_mtime))

    link_file = cache_dir / "escape.json"
    link_dir = cache_dir / "escape_dir"
    created_symlink = False
    try:
        link_file.symlink_to(outside_file)
        link_dir.symlink_to(outside_dir, target_is_directory=True)
        created_symlink = True
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted in this Windows environment")

    assert created_symlink
    summary = gc_llm_cache(cache_dir, max_mb=0, ttl_days=1, dry_run=False)
    assert summary["scanned_files"] == 0
    assert summary["deleted_files"] == 0
    assert outside_file.exists()


# ---------------------------------------------------------------------------
# 4. UpstreamCircuitBreaker
# ---------------------------------------------------------------------------


def test_circuit_breaker_state_transitions() -> None:
    now = {"t": 100.0}
    cb = UpstreamCircuitBreaker(failure_threshold=5, reset_timeout_s=30.0, clock=lambda: now["t"])
    assert cb.state == "closed"
    for i in range(4):
        assert cb.allow_request() is True
        cb.record_failure()
        assert cb.state == "closed"
        assert cb.consecutive_failures == i + 1

    assert cb.allow_request() is True
    cb.record_failure()
    assert cb.state == "open"
    assert cb.allow_request() is False

    now["t"] += 29.9
    assert cb.allow_request() is False

    now["t"] += 0.2
    assert cb.allow_request() is True
    assert cb.state == "half_open"
    # Only one probe allowed while half-open.
    assert cb.allow_request() is False

    # Probe failure re-opens immediately.
    cb.record_failure()
    assert cb.state == "open"
    assert cb.allow_request() is False

    # Advance again and succeed -> closed.
    now["t"] += 30.0
    assert cb.allow_request() is True
    assert cb.state == "half_open"
    cb.record_success()
    assert cb.state == "closed"
    assert cb.consecutive_failures == 0


def test_client_circuit_breaker_5xx_trips_4xx_does_not_and_cache_still_serves(
    tmp_path: Path,
) -> None:
    now = {"t": 0.0}
    cb = UpstreamCircuitBreaker(failure_threshold=5, reset_timeout_s=30.0, clock=lambda: now["t"])
    mode = {"status": 500, "calls": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
        mode["calls"] += 1
        if mode["status"] == 200:
            return _chat_response('{"recovered": true}')
        return httpx.Response(mode["status"], text="boom")

    with _client(tmp_path, handler, max_retries=0, circuit_breaker=cb) as client:
        # 4xx errors must never trip the breaker.
        mode["status"] = 400
        for i in range(8):
            with pytest.raises(DashScopeHTTPError) as exc:
                client.extract_structured(f"h4xx-{i}", _MESSAGES, "qwen-plus", "p1", "s1")
            assert exc.value.status_code == 400
        assert cb.state == "closed"
        assert cb.consecutive_failures == 0

        # 5x 5xx opens the breaker.
        mode["status"] = 500
        for i in range(5):
            with pytest.raises(DashScopeHTTPError) as exc:
                client.extract_structured(f"h5xx-{i}", _MESSAGES, "qwen-plus", "p1", "s1")
            assert exc.value.status_code == 500
        assert cb.state == "open"
        calls_when_opened = mode["calls"]

        # 6th call fails fast with zero HTTP.
        with pytest.raises(DashScopeCircuitOpenError):
            client.extract_structured("h-fastfail", _MESSAGES, "qwen-plus", "p1", "s1")
        assert mode["calls"] == calls_when_opened

        # Offline miss / config error do not alter breaker.
        with (
            _client(tmp_path, handler, offline_replay_only=True, circuit_breaker=cb) as off_client,
            pytest.raises(dashscope_mod.CacheMissInOfflineModeError),
        ):
            off_client.extract_structured("h-off", _MESSAGES, "qwen-plus", "p1", "s1")
        with (
            _client(tmp_path, handler, api_key="", circuit_breaker=cb) as nokey_client,
            pytest.raises(DashScopeConfigError),
        ):
            nokey_client.extract_structured("h-nokey", _MESSAGES, "qwen-plus", "p1", "s1")
        assert cb.consecutive_failures == 5

        # Cached entries remain readable even while breaker is open.
        cached_key = compute_extraction_cache_key("h-warm", "qwen-plus", "p1", "s1")
        _write_flat_extraction(tmp_path, cached_key, '{"warm": true}')
        warm = client.extract_structured("h-warm", _MESSAGES, "qwen-plus", "p1", "s1")
        assert warm.from_cache is True
        assert warm.parsed_json == {"warm": True}

        # After reset_timeout_s, half-open probe succeeds and closes breaker.
        now["t"] += 31.0
        mode["status"] = 200
        recovered = client.extract_structured("h-recover", _MESSAGES, "qwen-plus", "p1", "s1")
        assert recovered.parsed_json == {"recovered": True}
        assert cb.state == "closed"
        assert cb.consecutive_failures == 0


def test_stream_chat_trips_circuit_breaker_on_5xx(tmp_path: Path) -> None:
    cb = UpstreamCircuitBreaker(failure_threshold=2, reset_timeout_s=30.0)
    calls = {"n": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, text="unavailable")

    with _client(tmp_path, handler, max_retries=0, circuit_breaker=cb) as client:
        for i in range(2):
            with pytest.raises(DashScopeHTTPError):
                client.stream_chat(f"hs-{i}", _MESSAGES, "qwen-plus", "p1", "s1")
        assert cb.state == "open"
        with pytest.raises(DashScopeCircuitOpenError):
            client.stream_chat("hs-open", _MESSAGES, "qwen-plus", "p1", "s1")
        assert calls["n"] == 2


# ---------------------------------------------------------------------------
# 5. Real HTTP Cancellation (cancel_event)
# ---------------------------------------------------------------------------


def test_post_json_cancels_slow_request_and_retry_backoff(tmp_path: Path) -> None:
    cb = UpstreamCircuitBreaker(failure_threshold=2, reset_timeout_s=30.0)

    def slow_handler(_req: httpx.Request) -> httpx.Response:
        time.sleep(5.0)
        return _chat_response('{"late": true}')

    cancel = threading.Event()
    timer = threading.Timer(0.1, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        with (
            _client(tmp_path, slow_handler, max_retries=0, circuit_breaker=cb) as client,
            pytest.raises(DashScopeCancelledError),
        ):
            client.extract_structured(
                "h-slow-post",
                _MESSAGES,
                "qwen-plus",
                "p1",
                "s1",
                cancel_event=cancel,
            )
    finally:
        timer.cancel()
    elapsed = time.monotonic() - started
    assert elapsed < 0.5
    assert cb.consecutive_failures == 0
    assert cb.state == "closed"

    # Retry backoff cancellation aborts promptly.
    cancel_retry = threading.Event()
    attempts = {"n": 0}

    def retry_handler(_req: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(503, text="busy")

    timer2 = threading.Timer(0.1, cancel_retry.set)
    timer2.start()
    started2 = time.monotonic()
    try:
        with (
            _client(
                tmp_path,
                retry_handler,
                max_retries=3,
                retry_backoff_s=10.0,
                circuit_breaker=cb,
            ) as client,
            pytest.raises(DashScopeCancelledError),
        ):
            client.extract_structured(
                "h-slow-retry",
                _MESSAGES,
                "qwen-plus",
                "p1",
                "s1",
                cancel_event=cancel_retry,
            )
    finally:
        timer2.cancel()
    elapsed2 = time.monotonic() - started2
    assert elapsed2 < 0.5
    assert attempts["n"] == 1
    assert cb.consecutive_failures == 0


def test_stream_chat_cancels_slow_ttfb_and_mid_stream(tmp_path: Path) -> None:
    cb = UpstreamCircuitBreaker(failure_threshold=2, reset_timeout_s=30.0)

    def slow_ttfb_handler(_req: httpx.Request) -> httpx.Response:
        time.sleep(5.0)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"")

    cancel = threading.Event()
    timer = threading.Timer(0.1, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        with _client(tmp_path, slow_ttfb_handler, max_retries=0, circuit_breaker=cb) as client:
            res = client.stream_chat(
                "h-slow-ttfb",
                _MESSAGES,
                "qwen-plus",
                "p1",
                "s1",
                cancel_event=cancel,
            )
    finally:
        timer.cancel()
    assert (time.monotonic() - started) < 0.5
    assert res.content == ""
    assert res.from_cache is False
    assert cb.consecutive_failures == 0
    key = compute_extraction_cache_key("h-slow-ttfb", "qwen-plus", "p1", "s1")
    assert not (tmp_path / "extraction" / key[:2] / key[2:4] / f"{key}.json").exists()

    class _SlowBodyStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"content":"Hi "}}]}\n\n'
            time.sleep(5.0)
            yield b'data: {"choices":[{"delta":{"content":"late"}}]}\n\n'
            yield b"data: [DONE]\n\n"

    def slow_stream_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_SlowBodyStream(),
        )

    cancel2 = threading.Event()
    tokens: list[str] = []

    def on_token(piece: str) -> None:
        tokens.append(piece)

    timer2 = threading.Timer(0.15, cancel2.set)
    timer2.start()
    started2 = time.monotonic()
    try:
        with _client(tmp_path, slow_stream_handler, max_retries=0, circuit_breaker=cb) as client:
            res2 = client.stream_chat(
                "h-slow-mid",
                _MESSAGES,
                "qwen-plus",
                "p1",
                "s1",
                on_token=on_token,
                cancel_event=cancel2,
            )
    finally:
        timer2.cancel()
    assert (time.monotonic() - started2) < 0.5
    assert tokens == ["Hi "]
    assert res2.content == "Hi "
    assert cb.consecutive_failures == 0


def test_embed_and_rerank_respect_pre_cancelled_event(tmp_path: Path) -> None:
    calls = {"n": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _chat_response()

    pre = threading.Event()
    pre.set()
    with _client(tmp_path, handler) as client:
        with pytest.raises(DashScopeCancelledError):
            client.embed_texts(["a"], dimensions=2, cancel_event=pre)
        with pytest.raises(DashScopeCancelledError):
            client.rerank("q", ["a"], cancel_event=pre)
    assert calls["n"] == 0


# ---------------------------------------------------------------------------
# 6. CLI cache-gc & serve / mcp forwarding
# ---------------------------------------------------------------------------


def test_cli_cache_gc_dry_run_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cache_dir = tmp_path / "llm_cache"
    old_file = cache_dir / "extraction" / "aa" / "bb" / "old.json"
    old_file.parent.mkdir(parents=True, exist_ok=True)
    old_file.write_text('{"a": 1}', encoding="utf-8")
    old_ts = time.time() - 40 * 86400.0
    os.utime(old_file, (old_ts, old_ts))

    rc = cli_mod.main(
        [
            "cache-gc",
            "--cache-dir",
            str(cache_dir),
            "--max-mb",
            "1",
            "--ttl-days",
            "7",
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["scanned_files"] == 1
    assert payload["expired_files"] == 1
    assert payload["deleted_files"] == 1
    assert old_file.exists()

    rc2 = cli_mod.main(
        [
            "cache-gc",
            "--cache-dir",
            str(cache_dir),
            "--max-mb",
            "1",
            "--ttl-days",
            "7",
        ]
    )
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert "cache-gc (applied):" in out2
    assert not old_file.exists()


def test_cli_serve_forwards_mcp_stateless_http(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _FakeSettings:
        gateway_auth_mode = "none"
        gateway_allow_insecure_public_bind = False
        gateway_enable_mcp_http = True
        gateway_mcp_stateless_http = True
        gateway_enable_openai_compat = False
        cors_origins_list: tuple[str, ...] = ()
        gateway_max_concurrent_llm = 12
        gateway_llm_rate_limit_per_min = 60
        gateway_llm_rate_limit_burst = 10
        gateway_audit_log_enabled = True
        gateway_web_dist_dir = Path("web/dist")

    class _FakeTarget:
        profile = "v1"
        db_name = "polymer_kb"
        collection_name = "polymer_knowledge_chunks"
        database_url = "postgresql://u:p@127.0.0.1:5432/polymer_kb"

    def fake_create_app(_svc: Any, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr("polymer_kb.cli.resolve_profile_target", lambda **_k: _FakeTarget())
    monkeypatch.setattr("polymer_kb.cli.get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(
        "polymer_kb.cli.build_cli_service",
        lambda *_a, **_k: (object(), lambda: None),
    )
    monkeypatch.setattr("polymer_kb.cli.create_app", fake_create_app)
    monkeypatch.setattr("polymer_kb.cli.uvicorn.run", lambda *_a, **_k: None)

    args = cli_mod._build_parser().parse_args(["serve"])
    rc = cli_mod._cmd_serve(args)
    assert rc == 0
    assert captured["mcp_stateless_http"] is True
    assert captured["max_concurrent_llm"] == 12


def test_cli_mcp_http_forwards_rate_limit_queue_timeout_and_stateless(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class _FakeSettings:
        gateway_auth_mode = "api_key"
        gateway_api_keys_json = '[{"name":"ci","key":"pk-w11-01a-secret"}]'
        gateway_api_keys_file = None
        gateway_allow_insecure_public_bind = False
        gateway_mcp_stateless_http = True
        cors_origins_list: tuple[str, ...] = ("https://example.test",)
        gateway_max_concurrent_llm = 12
        gateway_llm_rate_limit_per_min = 90
        gateway_llm_rate_limit_burst = 15
        gateway_llm_queue_timeout_s = 7.5
        gateway_audit_log_enabled = False

    class _FakeTarget:
        profile = "v1"
        db_name = "polymer_kb"
        collection_name = "polymer_knowledge_chunks"
        database_url = "postgresql://u:p@127.0.0.1:5432/polymer_kb"

    class _FakeHTTPApp:
        def add_middleware(self, mw_cls: Any, **kwargs: Any) -> None:
            captured["mw_cls"] = mw_cls
            captured["mw_kwargs"] = kwargs

    class _FakeServer:
        def http_app(
            self,
            *,
            path: str = "/mcp",
            transport: str = "streamable-http",
            stateless_http: bool = False,
        ) -> _FakeHTTPApp:
            captured["http_app_kwargs"] = {
                "path": path,
                "transport": transport,
                "stateless_http": stateless_http,
            }
            return _FakeHTTPApp()

    monkeypatch.setattr("polymer_kb.cli.resolve_profile_target", lambda **_k: _FakeTarget())
    monkeypatch.setattr("polymer_kb.cli.get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(
        "polymer_kb.cli.build_cli_service",
        lambda *_a, **_k: (object(), lambda: None),
    )
    monkeypatch.setattr("polymer_kb.cli.create_mcp_server", lambda *_a, **_k: _FakeServer())
    monkeypatch.setattr("polymer_kb.cli.uvicorn.run", lambda *_a, **_k: None)

    args = cli_mod._build_parser().parse_args(["mcp", "--transport", "http"])
    rc = cli_mod._cmd_mcp(args)
    assert rc == 0
    assert captured["http_app_kwargs"]["stateless_http"] is True
    assert captured["mw_kwargs"]["max_concurrent_llm"] == 12
    assert captured["mw_kwargs"]["llm_rate_limit_per_min"] == 90
    assert captured["mw_kwargs"]["llm_rate_limit_burst"] == 15
    assert captured["mw_kwargs"]["audit_log_enabled"] is False


# ---------------------------------------------------------------------------
# 7. P0-1 Half-Open Probe RAII Guard & P1-3 Runtime Settings Wiring
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_cancel", [False, True])
@pytest.mark.parametrize("mode", ["post_json", "stream_chat"])
@pytest.mark.parametrize("fault", ["missing_choices", "invalid_utf8", "runtime_error"])
def test_half_open_probe_never_deadlocks_on_malformed_or_unexpected_errors(
    tmp_path: Path,
    mode: str,
    fault: str,
    use_cancel: bool,
) -> None:
    now = {"t": 100.0}
    cb = UpstreamCircuitBreaker(
        failure_threshold=1,
        reset_timeout_s=10.0,
        clock=lambda: now["t"],
    )
    phase = {"step": "trip"}

    def handler(_req: httpx.Request) -> httpx.Response:
        step = phase["step"]
        if step == "trip":
            return httpx.Response(503, text="upstream down")
        if step == "fault":
            if fault == "missing_choices":
                return httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json={"unexpected": True},
                )
            if fault == "invalid_utf8":
                return httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    content=b"\xff\xfe\xfd",
                )
            raise RuntimeError("unexpected transport crash")
        return _chat_response('{"recovered": true}')

    def invoke(client: DashScopeClient, tag: str) -> Any:
        cancel = threading.Event() if use_cancel else None
        if mode == "post_json":
            return client.extract_structured(
                tag, _MESSAGES, "qwen-plus", "p1", "s1", cancel_event=cancel
            )
        return client.stream_chat(
            tag, _MESSAGES, "qwen-plus", "p1", "s1", cancel_event=cancel
        )

    with _client(tmp_path, handler, max_retries=0, circuit_breaker=cb) as client:
        # 1. Trip breaker to open.
        with pytest.raises(DashScopeHTTPError):
            invoke(client, f"trip-{mode}-{fault}-{use_cancel}")
        assert cb.state == "open"

        # 2. Advance past reset timeout so the next request acquires half-open probe.
        now["t"] += 11.0
        phase["step"] = "fault"
        expected_exc: type[BaseException] = (
            RuntimeError if fault == "runtime_error" else DashScopeError
        )
        with pytest.raises(expected_exc):
            invoke(client, f"fault-{mode}-{fault}-{use_cancel}")

        # Half-open probe MUST NOT remain stuck in flight.
        assert cb._half_open_probe_in_flight is False
        if fault == "invalid_utf8":
            # Invalid UTF-8 on response.json() records failure -> open, recovers after reset.
            assert cb.state == "open"
            now["t"] += 11.0
        elif fault == "runtime_error":
            # Unexpected RuntimeError releases probe -> immediately allows next probe.
            assert cb.state == "half_open"

        # 3. Subsequent probe MUST succeed and close the circuit breaker.
        phase["step"] = "recover"
        recovered = invoke(client, f"recover-{mode}-{fault}-{use_cancel}")
        assert recovered.parsed_json == {"recovered": True}
        assert cb.state == "closed"
        assert cb.consecutive_failures == 0
        assert cb._half_open_probe_in_flight is False


def test_stream_chat_cancellable_worker_propagates_base_exception_without_hang(
    tmp_path: Path,
) -> None:
    class _WorkerBaseError(BaseException):
        pass

    now = {"t": 50.0}
    cb = UpstreamCircuitBreaker(
        failure_threshold=1,
        reset_timeout_s=10.0,
        clock=lambda: now["t"],
    )
    phase = {"step": "trip"}

    def handler(_req: httpx.Request) -> httpx.Response:
        if phase["step"] == "trip":
            return httpx.Response(503, text="down")
        if phase["step"] == "base_exc":
            raise _WorkerBaseError("non-Exception worker abort")
        return _chat_response('{"ok": true}')

    with _client(tmp_path, handler, max_retries=0, circuit_breaker=cb) as client:
        with pytest.raises(DashScopeHTTPError):
            client.stream_chat(
                "base-trip", _MESSAGES, "qwen-plus", "p1", "s1", cancel_event=threading.Event()
            )
        assert cb.state == "open"

        now["t"] += 11.0
        phase["step"] = "base_exc"
        started = time.monotonic()
        with pytest.raises(_WorkerBaseError, match="non-Exception worker abort"):
            client.stream_chat(
                "base-fault", _MESSAGES, "qwen-plus", "p1", "s1", cancel_event=threading.Event()
            )
        assert (time.monotonic() - started) < 1.0
        assert cb.state == "half_open"
        assert cb._half_open_probe_in_flight is False

        phase["step"] = "recover"
        recovered = client.stream_chat(
            "base-recover", _MESSAGES, "qwen-plus", "p1", "s1", cancel_event=threading.Event()
        )
        assert recovered.parsed_json == {"ok": True}
        assert cb.state == "closed"


def test_build_runtime_wires_tenant_prefix_and_circuit_breaker_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_CACHE_TENANT_PREFIX", "tenant_w11_prod")
    monkeypatch.setenv("GATEWAY_CIRCUIT_BREAKER_THRESHOLD", "3")
    monkeypatch.setenv("GATEWAY_CIRCUIT_BREAKER_RESET_S", "12.5")

    class _DummyIndexStore:
        def __init__(self, _uri: str, **_kwargs: Any) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    settings = Settings(
        _env_file=None,
        project_root=tmp_path,
        dashscope_api_key="sk-w11-wiring-test",
    )
    target = resolve_profile_target(profile="v1", settings=settings)

    with build_runtime(
        target,
        settings=settings,
        index_store_cls=_DummyIndexStore,
    ) as handle:
        assert isinstance(handle.client, DashScopeClient)
        assert handle.client._tenant_prefix == "tenant_w11_prod"
        assert handle.client.circuit_breaker.failure_threshold == 3
        assert handle.client.circuit_breaker.reset_timeout_s == 12.5
