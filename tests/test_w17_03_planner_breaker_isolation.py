"""Tests for W17-03 query planner / rewriter circuit breaker isolation and cancel."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from polymer_kb.clients.dashscope import (
    DEFAULT_EMBEDDING_DIMENSIONS,
    CacheMissInOfflineModeError,
    CancelableSettlement,
    DashScopeCancelledError,
    DashScopeCircuitOpenError,
    DashScopeClient,
    DashScopeHTTPError,
    NonZeroTemperatureError,
    UpstreamCircuitBreaker,
    get_circuit_breaker_snapshots,
)
from polymer_kb.domain import bilingual as bilingual_mod
from polymer_kb.domain.bilingual import (
    _call_with_timeout,
    build_glossary_fallback_en_query,
    dashscope_bilingual_query_rewriter,
    dashscope_query_planner,
)


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self._now = start
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._now += seconds


def _chat_response(payload: dict[str, Any]) -> httpx.Response:
    content = json.dumps(payload, ensure_ascii=False)
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 12, "total_tokens": 22},
        },
    )


def _embedding_response(count: int, dim: int = DEFAULT_EMBEDDING_DIMENSIONS) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "data": [
                {"index": idx, "embedding": [0.01 * (idx + 1)] * dim}
                for idx in range(count)
            ],
            "usage": {"prompt_tokens": 4, "total_tokens": 4},
        },
    )


def _plan_payload(zh_query: str = "环氧树脂 阻燃机理", en_query: str = "epoxy flame retardant mechanism") -> dict[str, Any]:
    return {
        "query_lang": "zh",
        "intent": "mechanism",
        "standalone_query": zh_query,
        "zh_query": zh_query,
        "en_query": en_query,
        "sub_queries": [],
        "soft_families": ["EPOXY"],
        "soft_entities": [],
        "lexical_synonyms": [],
    }


def _make_client(
    tmp_path: Path,
    handler: Any,
    *,
    core_breaker: UpstreamCircuitBreaker | None = None,
    offline_replay_only: bool = False,
) -> DashScopeClient:
    return DashScopeClient(
        cache_dir=tmp_path / "cache",
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        circuit_breaker=core_breaker,
        max_retries=0,
        retry_backoff_s=0.0,
        offline_replay_only=offline_replay_only,
    )


def test_planner_timeouts_isolate_breaker_and_protect_core_client(tmp_path: Path) -> None:
    clock = _FakeClock()
    core_breaker = UpstreamCircuitBreaker(failure_threshold=5, reset_timeout_s=30.0, clock=clock, name="core")
    planner_breaker = UpstreamCircuitBreaker(failure_threshold=3, reset_timeout_s=30.0, clock=clock, name="planner-test")

    release = threading.Event()
    http_calls: list[str] = []
    lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        with lock:
            http_calls.append(path)
        if path.endswith("/embeddings"):
            return _embedding_response(1)
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        if "core-ok" in user_msg:
            return _chat_response({"ok": True})
        release.wait(timeout=2.0)
        return _chat_response(_plan_payload())

    client = _make_client(tmp_path, handler, core_breaker=core_breaker)
    try:
        planner = dashscope_query_planner(
            client,
            model_id="deepseek-v4.1-flash",
            fallback_model_id="qwen-flash",
            timeout_s=0.12,
            circuit_breaker=planner_breaker,
        )

        # 3 distinct uncached queries time out -> planner_breaker trips open (threshold=3).
        for idx in range(3):
            plan = planner(f"环氧树脂阻燃机理查询{idx}")
            assert plan.used_fallback is True
            assert plan.model_id is None

        assert planner_breaker.state == "open"
        assert planner_breaker.consecutive_failures == 3
        assert core_breaker.state == "closed"
        assert core_breaker.consecutive_failures == 0

        # Core embed_texts() and extract_structured() remain completely healthy.
        emb = client.embed_texts(["epoxy flame retardancy"])
        assert len(emb.vectors) == 1
        assert len(emb.vectors[0]) == DEFAULT_EMBEDDING_DIMENSIONS

        ext = client.extract_structured(
            "core-hash-1",
            [{"role": "system", "content": "json"}, {"role": "user", "content": "core-ok"}],
            "qwen-plus",
            "v1",
            "v1",
        )
        assert ext.parsed_json == {"ok": True}
        assert core_breaker.state == "closed"
        assert core_breaker.consecutive_failures == 0
    finally:
        release.set()
        client.close()


def test_open_planner_breaker_fast_fallbacks_uncached_and_serves_disk_cache(tmp_path: Path) -> None:
    clock = _FakeClock()
    core_breaker = UpstreamCircuitBreaker(failure_threshold=5, reset_timeout_s=30.0, clock=clock, name="core-cache")
    planner_breaker = UpstreamCircuitBreaker(failure_threshold=3, reset_timeout_s=30.0, clock=clock, name="planner-cache")

    chat_calls: list[str] = []
    lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        with lock:
            chat_calls.append(body["model"])
        return _chat_response(_plan_payload("聚碳酸酯 阻燃", "polycarbonate flame retardant"))

    client = _make_client(tmp_path, handler, core_breaker=core_breaker)
    try:
        # Warm disk cache via planner A while breaker is closed.
        planner_warm = dashscope_query_planner(
            client,
            model_id="deepseek-v4.1-flash",
            fallback_model_id="qwen-flash",
            timeout_s=2.0,
            circuit_breaker=planner_breaker,
        )
        warm_query = "聚碳酸酯阻燃机理"
        warm_plan = planner_warm(warm_query)
        assert warm_plan.used_fallback is False
        assert len(chat_calls) == 1

        # Trip planner_breaker open manually via 3 failures.
        for _ in range(3):
            planner_breaker.record_failure()
        assert planner_breaker.state == "open"
        assert core_breaker.state == "closed"

        # New planner instance has empty RAM LRU, forcing disk cache lookup on warm_query
        # and _post_json breaker rejection on uncached queries.
        planner_cold_lru = dashscope_query_planner(
            client,
            model_id="deepseek-v4.1-flash",
            fallback_model_id="qwen-flash",
            timeout_s=2.0,
            circuit_breaker=planner_breaker,
        )

        # Disk cache hit still succeeds with zero new HTTP calls even while breaker is open.
        cached_plan = planner_cold_lru(warm_query)
        assert cached_plan.used_fallback is False
        assert cached_plan.en_query == "polycarbonate flame retardant"
        assert len(chat_calls) == 1

        # Uncached query fails fast (<50ms) with 0 HTTP calls and skips fallback model too.
        start = time.monotonic()
        fallback_plan = planner_cold_lru("聚酰胺66在高温下的热稳定性")
        elapsed = time.monotonic() - start
        assert elapsed < 0.05
        assert fallback_plan.used_fallback is True
        assert fallback_plan.model_id is None
        assert len(chat_calls) == 1
    finally:
        client.close()


def test_timeout_triggers_cancel_event_and_prevents_zombie_threads(tmp_path: Path) -> None:
    events_seen: list[threading.Event] = []
    worker_exited = threading.Event()
    lock = threading.Lock()

    class _CooperativeFakeClient:
        def extract_structured(
            self,
            content_hash: str,
            messages: Sequence[dict[str, Any]],
            model_id: str,
            prompt_version: str,
            schema_version: str,
            *,
            temperature: float = 0.0,
            response_format: dict[str, Any] | None = None,
            max_tokens: int | None = None,
            enable_thinking: bool | None = None,
            timeout: float | None = None,
            max_retries: int | None = None,
            cancel_event: threading.Event | None = None,
            circuit_breaker: UpstreamCircuitBreaker | None = None,
        ) -> Any:
            assert cancel_event is not None
            assert isinstance(circuit_breaker, UpstreamCircuitBreaker)
            with lock:
                events_seen.append(cancel_event)
            # Simulate cooperative cancellation check.
            cancel_event.wait(timeout=5.0)
            worker_exited.set()
            raise RuntimeError("cancelled")

    breaker = UpstreamCircuitBreaker(failure_threshold=3, reset_timeout_s=30.0, name="coop-cancel")
    planner = dashscope_query_planner(
        _CooperativeFakeClient(),  # type: ignore[arg-type]
        model_id="deepseek-v4.1-flash",
        fallback_model_id=None,
        timeout_s=0.10,
        circuit_breaker=breaker,
    )

    plan = planner("环氧树脂阻燃机理")
    assert plan.used_fallback is True
    assert len(events_seen) == 1
    assert events_seen[0].is_set() is True
    assert worker_exited.wait(timeout=1.0), "cooperative worker did not exit after cancel_event.set()"
    assert breaker.consecutive_failures == 1
    assert breaker.state == "closed"

    # Also verify _call_with_timeout invokes on_timeout and swallows callback exceptions.
    callback_called = threading.Event()

    def _bad_on_timeout() -> None:
        callback_called.set()
        raise RuntimeError("cleanup boom")

    gate = threading.Event()
    try:
        with pytest.raises(TimeoutError):
            _call_with_timeout(lambda: gate.wait(timeout=2.0), 0.05, on_timeout=_bad_on_timeout)
        assert callback_called.is_set() is True
    finally:
        gate.set()


def test_bilingual_rewriter_isolation_fast_fallback_and_cache_hit(tmp_path: Path) -> None:
    clock = _FakeClock()
    core_breaker = UpstreamCircuitBreaker(failure_threshold=5, reset_timeout_s=30.0, clock=clock, name="core-rw")
    rewriter_breaker = UpstreamCircuitBreaker(failure_threshold=3, reset_timeout_s=30.0, clock=clock, name="rw-test")

    release = threading.Event()
    calls: list[str] = []
    lock = threading.Lock()
    mode = {"hang": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/embeddings"):
            return _embedding_response(1)
        body = json.loads(request.content.decode("utf-8"))
        with lock:
            calls.append(body["model"])
        if mode["hang"]:
            release.wait(timeout=2.0)
        return _chat_response({"en_query": "polycarbonate flame retardant mechanism"})

    client = _make_client(tmp_path, handler, core_breaker=core_breaker)
    try:
        # Warm cache for one query first.
        rw_warm = dashscope_bilingual_query_rewriter(
            client,
            model_id="qwen-flash",
            fallback_model_id="qwen-plus",
            timeout_s=2.0,
            circuit_breaker=rewriter_breaker,
        )
        warm_q = "聚碳酸酯阻燃机理"
        assert rw_warm(warm_q) == "polycarbonate flame retardant mechanism"
        assert len(calls) == 1

        # Now hang and trip rewriter_breaker across 3 uncached queries.
        mode["hang"] = True
        rw_hang = dashscope_bilingual_query_rewriter(
            client,
            model_id="qwen-flash",
            fallback_model_id=None,
            timeout_s=0.10,
            circuit_breaker=rewriter_breaker,
        )
        for idx in range(3):
            q = f"环氧树脂阻燃性能测试{idx}"
            assert rw_hang(q) == build_glossary_fallback_en_query(q)

        assert rewriter_breaker.state == "open"
        assert rewriter_breaker.consecutive_failures == 3
        assert core_breaker.state == "closed"
        assert core_breaker.consecutive_failures == 0

        calls_before_open = len(calls)
        rw_open = dashscope_bilingual_query_rewriter(
            client,
            model_id="qwen-flash",
            fallback_model_id="qwen-plus",
            timeout_s=2.0,
            circuit_breaker=rewriter_breaker,
        )

        # Disk cache hit still succeeds while rewriter_breaker is open.
        assert rw_open(warm_q) == "polycarbonate flame retardant mechanism"
        assert len(calls) == calls_before_open

        # Uncached query degrades immediately with 0 HTTP calls.
        uncached_q = "聚酰胺66在高温下的热稳定性"
        start = time.monotonic()
        res = rw_open(uncached_q)
        elapsed = time.monotonic() - start
        assert elapsed < 0.05
        assert res == build_glossary_fallback_en_query(uncached_q)
        assert len(calls) == calls_before_open

        # Core embed_texts() unaffected.
        assert len(client.embed_texts(["ok"]).vectors) == 1
    finally:
        release.set()
        client.close()


def test_circuit_breaker_type_validation_and_default_compatibility(tmp_path: Path) -> None:
    core_breaker = UpstreamCircuitBreaker(failure_threshold=2, reset_timeout_s=30.0, name="core-type")
    alt_breaker = UpstreamCircuitBreaker(failure_threshold=2, reset_timeout_s=30.0, name="alt-type")
    fail_mode = {"fail": True}

    def handler(_request: httpx.Request) -> httpx.Response:
        if fail_mode["fail"]:
            return httpx.Response(500, json={"error": {"message": "boom"}})
        return _chat_response({"ok": True})

    client = _make_client(tmp_path, handler, core_breaker=core_breaker)
    try:
        # Invalid types raise TypeError immediately.
        with pytest.raises(TypeError, match="UpstreamCircuitBreaker or None"):
            client.extract_structured(
                "bad-type-1",
                [{"role": "user", "content": "hi"}],
                "qwen-flash",
                "v1",
                "v1",
                circuit_breaker="not-a-breaker",  # type: ignore[arg-type]
            )
        with pytest.raises(TypeError, match="UpstreamCircuitBreaker or None"):
            client._post_json(
                client._url("chat/completions"),
                {"model": "qwen-flash", "messages": []},
                circuit_breaker=123,  # type: ignore[arg-type]
            )
        with pytest.raises(TypeError, match="UpstreamCircuitBreaker or None"):
            dashscope_query_planner(client, circuit_breaker="bad")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="UpstreamCircuitBreaker or None"):
            dashscope_bilingual_query_rewriter(client, circuit_breaker=object())  # type: ignore[arg-type]

        # Passing an isolated circuit_breaker keeps self._circuit_breaker untouched.
        for idx in range(2):
            with pytest.raises(DashScopeHTTPError):
                client.extract_structured(
                    f"alt-fail-{idx}",
                    [{"role": "user", "content": "hi"}],
                    "qwen-flash",
                    "v1",
                    "v1",
                    circuit_breaker=alt_breaker,
                )
        assert alt_breaker.state == "open"
        assert core_breaker.state == "closed"
        assert core_breaker.consecutive_failures == 0

        with pytest.raises(DashScopeCircuitOpenError):
            client.extract_structured(
                "alt-fail-2",
                [{"role": "user", "content": "hi"}],
                "qwen-flash",
                "v1",
                "v1",
                circuit_breaker=alt_breaker,
            )

        # Default circuit_breaker=None still uses client._circuit_breaker.
        with pytest.raises(DashScopeHTTPError):
            client.extract_structured(
                "core-fail-1",
                [{"role": "user", "content": "hi"}],
                "qwen-flash",
                "v1",
                "v1",
            )
        assert core_breaker.consecutive_failures == 1

        fail_mode["fail"] = False
        ok = client.extract_structured(
            "core-ok-1",
            [{"role": "user", "content": "hi"}],
            "qwen-flash",
            "v1",
            "v1",
        )
        assert ok.parsed_json == {"ok": True}
        assert core_breaker.consecutive_failures == 0
        assert alt_breaker.state == "open"
    finally:
        client.close()


def test_half_open_recovery_closes_planner_breaker_and_preserves_offline_errors(
    tmp_path: Path,
) -> None:
    clock = _FakeClock(start=50.0)
    core_breaker = UpstreamCircuitBreaker(failure_threshold=5, reset_timeout_s=30.0, clock=clock, name="core-ho")
    planner_breaker = UpstreamCircuitBreaker(failure_threshold=3, reset_timeout_s=30.0, clock=clock, name="planner-ho")

    state = {"http_status": 500}

    def handler(_request: httpx.Request) -> httpx.Response:
        if state["http_status"] >= 400:
            return httpx.Response(state["http_status"], json={"error": {"message": "server down"}})
        return _chat_response(_plan_payload("聚醚醚酮 耐热性", "PEEK thermal stability"))

    client = _make_client(tmp_path, handler, core_breaker=core_breaker)
    try:
        planner = dashscope_query_planner(
            client,
            model_id="deepseek-v4.1-flash",
            fallback_model_id=None,
            timeout_s=2.0,
            circuit_breaker=planner_breaker,
        )

        # 3 HTTP 500s -> exactly 3 failures (no double count) -> planner_breaker opens.
        for idx in range(3):
            plan = planner(f"聚醚醚酮性能测试{idx}")
            assert plan.used_fallback is True
        assert planner_breaker.state == "open"
        assert planner_breaker.consecutive_failures == 3
        assert core_breaker.consecutive_failures == 0

        # Before reset_timeout_s, stays open.
        clock.advance(29.0)
        assert planner("未到恢复时间").used_fallback is True
        assert planner_breaker.state == "open"

        # After reset_timeout_s, half-open probe fails -> re-opens cleanly.
        clock.advance(2.0)
        assert planner("半开探测失败").used_fallback is True
        assert planner_breaker.state == "open"

        # Advance again and succeed -> closes planner_breaker.
        clock.advance(31.0)
        state["http_status"] = 200
        recovered = planner("聚醚醚酮耐热机理")
        assert recovered.used_fallback is False
        assert recovered.en_query == "PEEK thermal stability"
        assert planner_breaker.state == "closed"
        assert planner_breaker.consecutive_failures == 0
    finally:
        client.close()

    # Offline miss and NonZeroTemperatureError must still propagate without tripping breaker.
    offline_breaker = UpstreamCircuitBreaker(failure_threshold=1, reset_timeout_s=30.0, name="offline-ho")
    offline_client = _make_client(tmp_path / "off", handler, offline_replay_only=True)
    try:
        offline_planner = dashscope_query_planner(
            offline_client,
            timeout_s=1.0,
            circuit_breaker=offline_breaker,
        )
        with pytest.raises(CacheMissInOfflineModeError):
            offline_planner("环氧树脂阻燃机理")
        assert offline_breaker.state == "closed"
        assert offline_breaker.consecutive_failures == 0
    finally:
        offline_client.close()

    class _TempErrClient:
        def extract_structured(
            self,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            raise NonZeroTemperatureError("bad temp")

    temp_breaker = UpstreamCircuitBreaker(failure_threshold=1, reset_timeout_s=30.0, name="temp-ho")
    temp_planner = dashscope_query_planner(
        _TempErrClient(),  # type: ignore[arg-type]
        circuit_breaker=temp_breaker,
    )
    with pytest.raises(NonZeroTemperatureError):
        temp_planner("环氧树脂阻燃机理")
    assert temp_breaker.state == "closed"
    assert temp_breaker.consecutive_failures == 0


def test_default_planner_and_rewriter_create_named_isolated_breakers(tmp_path: Path) -> None:
    client = _make_client(
        tmp_path,
        lambda _req: _chat_response(_plan_payload()),
    )
    try:
        _p = dashscope_query_planner(client)
        _r = dashscope_bilingual_query_rewriter(client)
        names = {item["name"] for item in get_circuit_breaker_snapshots()}
        assert "query-planner" in names
        assert "bilingual-rewriter" in names
        assert _p is not None and _r is not None
    finally:
        client.close()


def test_settlement_atomic_races_and_validation(tmp_path: Path) -> None:
    clock = _FakeClock()

    # Type & conflict validation.
    with pytest.raises(TypeError, match="threading.Event or None"):
        CancelableSettlement(cancel_event="bad")  # type: ignore[arg-type]

    client = _make_client(tmp_path, lambda _req: _chat_response({"ok": True}))
    try:
        with pytest.raises(TypeError, match="CancelableSettlement or None"):
            client.extract_structured(
                "s-bad-1",
                [{"role": "user", "content": "hi"}],
                "qwen-flash",
                "v1",
                "v1",
                settlement="not-a-settlement",  # type: ignore[arg-type]
            )
        with pytest.raises(TypeError, match="CancelableSettlement or None"):
            client._post_json(
                client._url("chat/completions"),
                {"model": "qwen-flash", "messages": []},
                settlement=123,  # type: ignore[arg-type]
            )
        s_valid = CancelableSettlement()
        other_ev = threading.Event()
        with pytest.raises(ValueError, match="cancel_event must match settlement.cancel_event"):
            client.extract_structured(
                "s-conflict-1",
                [{"role": "user", "content": "hi"}],
                "qwen-flash",
                "v1",
                "v1",
                cancel_event=other_ev,
                settlement=s_valid,
            )
        with pytest.raises(ValueError, match="cancel_event must match settlement.cancel_event"):
            client._post_json(
                client._url("chat/completions"),
                {"model": "qwen-flash", "messages": []},
                cancel_event=other_ev,
                settlement=s_valid,
            )
    finally:
        client.close()

    # (a) Timeout opens breaker; late HTTP 200 settle_success must NOT reset open -> closed.
    br_a = UpstreamCircuitBreaker(failure_threshold=1, reset_timeout_s=30.0, clock=clock, name="race-a")
    assert br_a.allow_request() is True
    s_a = CancelableSettlement()
    assert s_a.settle_timeout(br_a) is True
    assert br_a.state == "open"
    assert br_a.consecutive_failures == 1
    assert s_a.settle_success(br_a) is False
    assert br_a.state == "open"
    assert br_a.consecutive_failures == 1

    # End-to-end via DashScopeClient._post_json: late HTTP 200 after settle_timeout raises cancelled.
    br_a_http = UpstreamCircuitBreaker(failure_threshold=1, reset_timeout_s=30.0, clock=clock, name="race-a-http")
    s_a_http = CancelableSettlement()
    entered_transport = threading.Event()
    release_transport = threading.Event()

    def slow_ok(_req: httpx.Request) -> httpx.Response:
        entered_transport.set()
        release_transport.wait(timeout=2.0)
        return _chat_response({"ok": True})

    client_a = _make_client(tmp_path / "a", slow_ok, core_breaker=UpstreamCircuitBreaker(name="core-a"))
    worker_err: list[BaseException] = []
    try:
        def _run_a() -> None:
            try:
                client_a.extract_structured(
                    "race-a-hash",
                    [{"role": "user", "content": "hi"}],
                    "qwen-flash",
                    "v1",
                    "v1",
                    circuit_breaker=br_a_http,
                    settlement=s_a_http,
                )
            except BaseException as exc:  # noqa: BLE001
                worker_err.append(exc)

        t = threading.Thread(target=_run_a)
        t.start()
        assert entered_transport.wait(timeout=1.0)
        assert s_a_http.settle_timeout(br_a_http) is True
        assert br_a_http.state == "open"
        release_transport.set()
        t.join(timeout=2.0)
        assert not t.is_alive()
        assert len(worker_err) == 1
        assert isinstance(worker_err[0], DashScopeCancelledError)
        assert br_a_http.state == "open"
        assert br_a_http.consecutive_failures == 1
    finally:
        release_transport.set()
        client_a.close()

    # (b) Timeout fires; late HTTP 500 settle_failure must NOT double-count failures.
    br_b = UpstreamCircuitBreaker(failure_threshold=5, reset_timeout_s=30.0, clock=clock, name="race-b")
    s_b = CancelableSettlement()
    assert s_b.settle_timeout(br_b) is True
    assert s_b.settle_failure(br_b) is False
    assert br_b.consecutive_failures == 1

    # Symmetric: worker settles success first -> late settle_timeout must NOT record failure.
    br_sym = UpstreamCircuitBreaker(failure_threshold=1, reset_timeout_s=30.0, clock=clock, name="race-sym")
    s_sym = CancelableSettlement()
    assert s_sym.settle_success(br_sym) is True
    assert s_sym.settle_timeout(br_sym) is False
    assert br_sym.state == "closed"
    assert br_sym.consecutive_failures == 0

    # Concurrent Barrier stress test: exactly one winner among timeout/success/failure.
    for _ in range(25):
        br_stress = UpstreamCircuitBreaker(failure_threshold=5, reset_timeout_s=30.0, clock=clock, name="race-stress")
        s_stress = CancelableSettlement()
        barrier = threading.Barrier(3)
        wins: list[str] = []
        win_lock = threading.Lock()

        def _contest(kind: str, _b: threading.Barrier = barrier, _s: CancelableSettlement = s_stress, _br: UpstreamCircuitBreaker = br_stress, _w: list[str] = wins, _wl: threading.Lock = win_lock) -> None:
            _b.wait()
            if kind == "timeout":
                won = _s.settle_timeout(_br)
            elif kind == "success":
                won = _s.settle_success(_br)
            else:
                won = _s.settle_failure(_br)
            if won:
                with _wl:
                    _w.append(kind)

        threads = [threading.Thread(target=_contest, args=(k,)) for k in ("timeout", "success", "failure")]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=2.0)
        assert len(wins) == 1
        assert br_stress.consecutive_failures in (0, 1)


def test_rewriter_offline_and_temp_errors_release_probe_without_failure() -> None:
    clock = _FakeClock()

    for err in (CacheMissInOfflineModeError("offline miss"), NonZeroTemperatureError("bad temp")):
        br = UpstreamCircuitBreaker(failure_threshold=1, reset_timeout_s=30.0, clock=clock, name="rw-legacy-err")
        br.record_failure()
        assert br.state == "open"
        clock.advance(31.0)

        class _LegacyErrClient:
            def __init__(self, exc: Exception) -> None:
                self._exc = exc

            def extract_structured(
                self,
                content_hash: str,
                messages: Sequence[dict[str, Any]],
                model_id: str,
                prompt_version: str,
                schema_version: str,
                *,
                temperature: float = 0.0,
                response_format: dict[str, Any] | None = None,
                max_tokens: int | None = None,
            ) -> Any:
                raise self._exc

        rewriter = dashscope_bilingual_query_rewriter(
            _LegacyErrClient(err),  # type: ignore[arg-type]
            fallback_model_id=None,
            circuit_breaker=br,
        )
        q = "环氧树脂阻燃机理"
        res = rewriter(q)
        assert res == build_glossary_fallback_en_query(q)
        # Must remain half_open with probe released (NOT re-opened) and failures unchanged.
        assert br.state == "half_open"
        assert br.consecutive_failures == 1
        assert br.allow_request() is True
        br.release_probe()


def test_legacy_non_json_does_not_close_half_open_breaker() -> None:
    clock = _FakeClock()

    class _Resp:
        def __init__(self, content: str, parsed_json: Any = None) -> None:
            self.content = content
            self.parsed_json = parsed_json

    class _LegacyClient:
        def __init__(self) -> None:
            self.responses: list[_Resp] = []

        def extract_structured(
            self,
            content_hash: str,
            messages: Sequence[dict[str, Any]],
            model_id: str,
            prompt_version: str,
            schema_version: str,
            *,
            temperature: float = 0.0,
            response_format: dict[str, Any] | None = None,
            max_tokens: int | None = None,
        ) -> _Resp:
            return self.responses.pop(0)

    # Planner: non-JSON leaves half_open open for a real valid probe; valid JSON closes it.
    br_p = UpstreamCircuitBreaker(failure_threshold=1, reset_timeout_s=30.0, clock=clock, name="legacy-nonjson-p")
    br_p.record_failure()
    clock.advance(31.0)
    cli_p = _LegacyClient()
    cli_p.responses = [
        _Resp("not json"),
        _Resp(json.dumps(_plan_payload()), _plan_payload()),
    ]
    planner = dashscope_query_planner(cli_p, fallback_model_id=None, circuit_breaker=br_p)  # type: ignore[arg-type]
    assert planner("环氧树脂阻燃机理").used_fallback is True
    assert br_p.state == "half_open"
    assert planner("聚碳酸酯阻燃机理").used_fallback is False
    assert br_p.state == "closed"
    assert br_p.consecutive_failures == 0

    # Rewriter: invalid output leaves half_open; valid output closes it.
    br_r = UpstreamCircuitBreaker(failure_threshold=1, reset_timeout_s=30.0, clock=clock, name="legacy-nonjson-r")
    br_r.record_failure()
    clock.advance(31.0)
    cli_r = _LegacyClient()
    cli_r.responses = [
        _Resp("not json"),
        _Resp('{"en_query": "epoxy flame retardant"}', {"en_query": "epoxy flame retardant"}),
    ]
    rewriter = dashscope_bilingual_query_rewriter(cli_r, fallback_model_id=None, circuit_breaker=br_r)  # type: ignore[arg-type]
    assert rewriter("环氧树脂阻燃机理") == build_glossary_fallback_en_query("环氧树脂阻燃机理")
    assert br_r.state == "half_open"
    assert rewriter("聚碳酸酯阻燃机理") == "epoxy flame retardant"
    assert br_r.state == "closed"
    assert br_r.consecutive_failures == 0


def test_native_timeout_error_records_failure_while_budget_exhaustion_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _NativeTimeoutClient:
        def extract_structured(
            self,
            content_hash: str,
            messages: Sequence[dict[str, Any]],
            model_id: str,
            prompt_version: str,
            schema_version: str,
            *,
            temperature: float = 0.0,
            response_format: dict[str, Any] | None = None,
            max_tokens: int | None = None,
            cancel_event: threading.Event | None = None,
            circuit_breaker: UpstreamCircuitBreaker | None = None,
            settlement: CancelableSettlement | None = None,
        ) -> Any:
            raise TimeoutError("upstream socket timed out")

    br_timeout = UpstreamCircuitBreaker(failure_threshold=3, reset_timeout_s=30.0, name="native-to")
    planner = dashscope_query_planner(
        _NativeTimeoutClient(),  # type: ignore[arg-type]
        fallback_model_id=None,
        circuit_breaker=br_timeout,
    )
    assert planner("环氧树脂阻燃机理").used_fallback is True
    assert br_timeout.consecutive_failures == 1

    br_rw_timeout = UpstreamCircuitBreaker(failure_threshold=3, reset_timeout_s=30.0, name="native-to-rw")
    rewriter = dashscope_bilingual_query_rewriter(
        _NativeTimeoutClient(),  # type: ignore[arg-type]
        fallback_model_id=None,
        circuit_breaker=br_rw_timeout,
    )
    assert rewriter("环氧树脂阻燃机理") == build_glossary_fallback_en_query("环氧树脂阻燃机理")
    assert br_rw_timeout.consecutive_failures == 1

    # Local semaphore exhaustion must NOT increment breaker failures.
    br_sem = UpstreamCircuitBreaker(failure_threshold=1, reset_timeout_s=30.0, name="sem-full")
    full_sem = threading.BoundedSemaphore(1)
    assert full_sem.acquire(blocking=False)
    monkeypatch.setattr(bilingual_mod, "_LLM_SEMAPHORE", full_sem)

    planner_sem = dashscope_query_planner(
        _NativeTimeoutClient(),  # type: ignore[arg-type]
        fallback_model_id=None,
        circuit_breaker=br_sem,
    )
    assert planner_sem("环氧树脂阻燃机理").used_fallback is True
    assert br_sem.state == "closed"
    assert br_sem.consecutive_failures == 0

    rewriter_sem = dashscope_bilingual_query_rewriter(
        _NativeTimeoutClient(),  # type: ignore[arg-type]
        fallback_model_id=None,
        circuit_breaker=br_sem,
    )
    assert rewriter_sem("环氧树脂阻燃机理") == build_glossary_fallback_en_query("环氧树脂阻燃机理")
    assert br_sem.state == "closed"
    assert br_sem.consecutive_failures == 0
