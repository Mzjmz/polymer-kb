"""Offline unit tests for gateway settings, runtime container, and service locks."""

from __future__ import annotations

import concurrent.futures
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, quote_plus

import pytest
from pydantic import ValidationError

from polymer_kb.api import service as service_mod
from polymer_kb.api.service import PolymerKBService, _redact_detail
from polymer_kb.config import Settings, get_settings
from polymer_kb.query.retriever import HybridRetriever
from polymer_kb.runtime import (
    PROFILES,
    STRESS_COLLECTION,
    STRESS_DB,
    V1_COLLECTION,
    ProfileTarget,
    RuntimeHandle,
    build_runtime,
    collect_configured_secrets,
    redact_secrets,
    resolve_profile_target,
)
from polymer_kb.sync.pg_fallback import PgLocalFallbackStore

_GATEWAY_ENV_KEYS = (
    "GATEWAY_AUTH_MODE",
    "GATEWAY_API_KEYS_JSON",
    "GATEWAY_API_KEYS_FILE",
    "GATEWAY_ALLOW_INSECURE_PUBLIC_BIND",
    "GATEWAY_CORS_ORIGINS",
    "GATEWAY_MAX_CONCURRENT_LLM",
    "GATEWAY_ENABLE_MCP_HTTP",
    "GATEWAY_ENABLE_OPENAI_COMPAT",
    "GATEWAY_AUDIT_LOG_ENABLED",
    "GATEWAY_WEB_DIST_DIR",
    "RETRIEVAL_BACKEND",
)


@pytest.fixture
def clean_gateway_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    for key in _GATEWAY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_runtime_import_is_zero_io_and_avoids_service_import() -> None:
    code = (
        "import sys; "
        "import polymer_kb.runtime as r; "
        "assert 'polymer_kb.api.service' not in sys.modules; "
        "assert 'pymilvus' not in sys.modules; "
        "assert 'psycopg' not in sys.modules; "
        "assert r.PROFILES == ('v1', 'stress100')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_settings_gateway_defaults_paths_cors_and_repr(
    clean_gateway_env: None,
    tmp_path: Path,
) -> None:
    defaults = Settings(_env_file=None)
    assert defaults.gateway_auth_mode == "none"
    assert defaults.gateway_api_keys_json == ""
    assert defaults.gateway_api_keys_file is None
    assert defaults.gateway_allow_insecure_public_bind is False
    assert defaults.gateway_cors_origins == ""
    assert defaults.cors_origins_list == ()
    assert defaults.gateway_max_concurrent_llm == 12
    assert defaults.gateway_enable_mcp_http is True
    assert defaults.gateway_enable_openai_compat is False
    assert defaults.gateway_audit_log_enabled is True
    assert defaults.gateway_web_dist_dir == defaults.project_root / "web" / "dist"

    secret_json = '[{"name":"ci","key":"pk-super-secret-value"}]'
    custom = Settings(
        _env_file=None,
        project_root=tmp_path,
        gateway_auth_mode="api_key",
        gateway_api_keys_json=secret_json,
        gateway_api_keys_file=Path("secrets/keys.yaml"),
        gateway_web_dist_dir=Path("custom/dist"),
        gateway_cors_origins=" https://a.test , , http://localhost:5173,  ",
        gateway_max_concurrent_llm=0,
    )
    assert custom.gateway_web_dist_dir == tmp_path / "custom" / "dist"
    assert custom.gateway_api_keys_file == tmp_path / "secrets" / "keys.yaml"
    assert custom.cors_origins_list == ("https://a.test", "http://localhost:5173")
    assert "pk-super-secret-value" not in repr(custom)

    with pytest.raises(ValidationError):
        Settings(_env_file=None, gateway_max_concurrent_llm=-1)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, gateway_auth_mode="oauth")  # type: ignore[arg-type]


def test_settings_blank_api_keys_file_and_repr_hides_pg_password(
    clean_gateway_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GATEWAY_API_KEYS_FILE", "")
    env_blank = Settings(_env_file=None)
    assert env_blank.gateway_api_keys_file is None

    monkeypatch.setenv("GATEWAY_API_KEYS_FILE", "   ")
    assert Settings(_env_file=None).gateway_api_keys_file is None

    assert Settings(_env_file=None, gateway_api_keys_file=Path("")).gateway_api_keys_file is None

    pw_settings = Settings(_env_file=None, pg_password="PW_SECRET_999")
    assert "PW_SECRET_999" not in repr(pw_settings)


def test_resolve_profile_target_variants() -> None:
    assert PROFILES == ("v1", "stress100")
    dummy_settings = SimpleNamespace(
        pg_host="db.local",
        pg_port=5439,
        pg_database="main_kb",
        pg_user="poly user",
        pg_password="p@ss/word",
    )
    v1 = resolve_profile_target(settings=dummy_settings)
    assert v1 == ProfileTarget(
        profile="v1",
        db_name="main_kb",
        collection_name=V1_COLLECTION,
        database_url="postgresql://poly+user:p%40ss%2Fword@db.local:5439/main_kb",
    )

    stress = resolve_profile_target(profile="stress100", settings=dummy_settings)
    assert stress.profile == "stress100"
    assert stress.db_name == STRESS_DB
    assert stress.collection_name == STRESS_COLLECTION
    assert stress.database_url.endswith(f"/{STRESS_DB}")

    custom = resolve_profile_target(
        profile="v1",
        db_name="custom_db",
        collection="custom_col",
        settings=dummy_settings,
    )
    assert custom.db_name == "custom_db"
    assert custom.collection_name == "custom_col"
    assert custom.database_url.endswith("/custom_db")

    ws = resolve_profile_target(
        profile="stress100",
        db_name="   ",
        collection="  \t ",
        database_url="   ",
        settings=dummy_settings,
    )
    assert ws == stress

    explicit_url = "postgresql://alt:pw@10.0.0.5:5555/override_db"
    from_url = resolve_profile_target(
        profile="v1",
        database_url=f"  {explicit_url}  ",
        settings=dummy_settings,
    )
    assert from_url.database_url == explicit_url
    assert from_url.db_name == "override_db"

    from_url_trailing = resolve_profile_target(
        profile="v1",
        database_url="postgresql://alt:pw@10.0.0.5:5555/override_db/",
        settings=dummy_settings,
    )
    assert from_url_trailing.db_name == "override_db"

    from_url_override = resolve_profile_target(
        profile="v1",
        db_name="label_db",
        database_url=explicit_url,
        settings=dummy_settings,
    )
    assert from_url_override.database_url == explicit_url
    assert from_url_override.db_name == "label_db"

    with pytest.raises(ValueError, match="unknown profile"):
        resolve_profile_target(profile="invalid", settings=dummy_settings)


def test_collect_and_redact_secrets_full_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pg_pw = "pg@ss/word+1"
    ds_key = "sk-dash-secret"
    ds_key_long = "sk-dash-secret-longer"
    mu_key = "mu-secret-99"
    inline_key = "pk-inline-json-key"
    wrapper_key = "pk-wrapper-key"
    yaml_key = "pk-yaml-file-key"
    json_file_key = "pk-json-file-key"

    yaml_file = tmp_path / "keys.yaml"
    yaml_file.write_text(
        f"- name: reader\n  key: {yaml_key}\n  scope: public\n",
        encoding="utf-8",
    )
    json_file = tmp_path / "keys.json"
    json_file.write_text(
        json.dumps({"team_a": {"key": json_file_key, "role": "viewer"}}),
        encoding="utf-8",
    )

    settings = SimpleNamespace(
        pg_password=pg_pw,
        dashscope_api_key=ds_key_long,
        mineru_api_key=mu_key,
        gateway_api_keys_json=json.dumps(
            [
                {"name": "public_name", "key": inline_key},
                {"name": "short_ds", "key": ds_key},
            ]
        ),
        gateway_api_keys_file=yaml_file,
    )
    collected = collect_configured_secrets(settings)
    lengths = [len(item) for item in collected]
    assert lengths == sorted(lengths, reverse=True)
    assert len(collected) == len(set(collected))
    assert pg_pw in collected
    assert ds_key_long in collected
    assert ds_key in collected
    assert mu_key in collected
    assert inline_key in collected
    assert yaml_key in collected
    assert "public_name" not in collected
    assert "public" not in collected

    raw_text = (
        f"pw={pg_pw} q={quote(pg_pw, safe='')} qp={quote_plus(pg_pw)} "
        f"ds={ds_key_long} short={ds_key} mu={mu_key} "
        f"inline={inline_key} yaml={yaml_key} "
        "auth=Bearer tok-abc-123 "
        "url=postgresql://myuser:mypass@db.host:5432/kb "
        "hdr='X-API-Key: pk-hdr-1' param=x-api-key=pk-hdr-2 "
        "quoted='X-API-Key: \"pk-hdr-3\"' "
        f"extra=ext-secret-77 public_name"
    )
    scrubbed = redact_secrets(raw_text, settings=settings, extra_secrets=["ext-secret-77"])
    for forbidden in (
        pg_pw,
        quote(pg_pw, safe=""),
        quote_plus(pg_pw),
        ds_key_long,
        ds_key,
        mu_key,
        inline_key,
        yaml_key,
        "tok-abc-123",
        "myuser:mypass@",
        "myuser",
        "mypass",
        "pk-hdr-1",
        "pk-hdr-2",
        "pk-hdr-3",
        "ext-secret-77",
    ):
        assert forbidden not in scrubbed
    assert "Bearer [REDACTED]" in scrubbed
    assert "://[REDACTED]@db.host:5432/kb" in scrubbed
    assert "X-API-Key: [REDACTED]" in scrubbed
    assert "x-api-key=[REDACTED]" in scrubbed
    assert 'X-API-Key: "[REDACTED]"' in scrubbed
    assert "public_name" in scrubbed

    # Python dict repr and JSON header logs are scrubbed.
    dict_log = redact_secrets("headers={'X-API-Key': 'pk-dict-1', 'x-api-key': \"pk-json-2\"}")
    assert "pk-dict-1" not in dict_log
    assert "pk-json-2" not in dict_log
    assert "'X-API-Key': '[REDACTED]'" in dict_log
    assert '\'x-api-key\': "[REDACTED]"' in dict_log

    # Keyed-dict and api_key-field schemas redact keys without redacting metadata.
    keyed_settings = SimpleNamespace(
        gateway_api_keys_json=json.dumps(
            {"pk-secret-999": {"caller_id": "reader", "allowed_scopes": ["public"]}}
        )
    )
    keyed_secrets = collect_configured_secrets(keyed_settings)
    assert "pk-secret-999" in keyed_secrets
    assert "reader" not in keyed_secrets
    assert "public" not in keyed_secrets
    keyed_scrubbed = redact_secrets(
        "caller=reader scope=public key=pk-secret-999",
        settings=keyed_settings,
    )
    assert "pk-secret-999" not in keyed_scrubbed
    assert "reader" in keyed_scrubbed
    assert "public" in keyed_scrubbed

    # Named outer dict whose inner entry already defines a known secret field
    # must NOT over-redact the outer label (e.g., "public" / "team_a").
    labeled_settings = SimpleNamespace(
        gateway_api_keys_json=json.dumps(
            {"public": {"key": "pk-labeled-secret", "role": "viewer"}}
        )
    )
    labeled_secrets = collect_configured_secrets(labeled_settings)
    assert labeled_secrets == ("pk-labeled-secret",)
    assert "public" not in labeled_secrets

    api_key_list_settings = SimpleNamespace(
        gateway_api_keys_json=json.dumps(
            [{"caller_id": "reader", "api_key": "pk-api-888", "allowed_scopes": ["public"]}]
        )
    )
    api_key_secrets = collect_configured_secrets(api_key_list_settings)
    assert api_key_secrets == ("pk-api-888",)
    assert "reader" not in api_key_secrets
    assert "public" not in api_key_secrets

    wrapper_settings = SimpleNamespace(
        gateway_api_keys_json=json.dumps({"keys": [{"key": wrapper_key}]}),
        gateway_api_keys_file=json_file,
    )
    wrapper_secrets = collect_configured_secrets(wrapper_settings)
    assert wrapper_key in wrapper_secrets
    assert json_file_key in wrapper_secrets

    # Malformed inline JSON and malformed file degrade cleanly.
    broken_file = tmp_path / "bad.yaml"
    broken_file.write_text(":\n  - [unclosed", encoding="utf-8")
    broken_settings = SimpleNamespace(
        pg_password="safe-pw-fallback",
        gateway_api_keys_json="{not-json",
        gateway_api_keys_file=broken_file,
    )
    assert collect_configured_secrets(broken_settings) == ("safe-pw-fallback",)

    # When get_settings() fails, collect returns () and redact still scrubs patterns.
    def _boom() -> Any:
        raise RuntimeError("settings unavailable")

    monkeypatch.setattr("polymer_kb.runtime.get_settings", _boom)
    assert collect_configured_secrets() == ()
    pattern_only = redact_secrets(
        "Bearer abc postgresql://u:p@h/db x-api-key=secret-val"
    )
    assert pattern_only == "Bearer [REDACTED] postgresql://[REDACTED]@h/db x-api-key=[REDACTED]"

    # service._redact_detail uses service.get_settings and handles failure without leaking.
    monkeypatch.setattr(service_mod, "get_settings", lambda: settings)
    assert inline_key not in _redact_detail(f"denied {inline_key} Bearer xyz")
    monkeypatch.setattr(service_mod, "get_settings", _boom)
    detail_on_err = _redact_detail("denied Bearer xyz postgresql://u:p@h/db")
    assert detail_on_err == "denied Bearer [REDACTED] postgresql://[REDACTED]@h/db"


def test_build_runtime_milvus_pg_fallback_and_close_resilience(tmp_path: Path) -> None:
    events: list[str] = []
    captured: dict[str, Any] = {}

    class FakeClient:
        def __init__(
            self,
            cache_dir: Path,
            *,
            api_key: str,
            base_url: str,
            trust_env: bool = True,
        ) -> None:
            captured["cache_dir"] = cache_dir
            captured["api_key"] = api_key
            captured["base_url"] = base_url
            captured["trust_env"] = trust_env

        def close(self) -> None:
            events.append("client")

    class FakeStore:
        def __init__(self, uri: str, collection_name: str = "") -> None:
            captured["uri"] = uri
            captured["collection_name"] = collection_name

        def close(self) -> None:
            events.append("store")

    class SpyService(PolymerKBService):
        def close(self) -> None:
            events.append("service")
            super().close()

    settings = Settings(
        _env_file=None,
        project_root=tmp_path,
        retrieval_backend="milvus",
        milvus_uri="http://milvus.local:19530",
        dashscope_api_key="sk-test",
    )
    target = resolve_profile_target(profile="stress100", settings=settings)

    with build_runtime(
        target,
        direct=True,
        enable_verification=False,
        settings=settings,
        dashscope_client_cls=FakeClient,
        index_store_cls=FakeStore,
        service_cls=SpyService,
    ) as handle:
        assert isinstance(handle, RuntimeHandle)
        assert handle.direct is True
        assert handle.enable_verification is False
        assert captured["trust_env"] is False
        assert captured["uri"] == "http://milvus.local:19530"
        assert captured["collection_name"] == STRESS_COLLECTION
        assert isinstance(handle.service._retriever, HybridRetriever)
        assert handle.service._retriever._owned_dashscope_client is handle.client
        assert handle.service._enable_answer_verification is False
        assert handle.service._database_url == target.database_url
    assert events == ["service", "client", "store"]

    # Calling close() a second time runs all three closers again in order.
    handle.close()
    assert events == ["service", "client", "store", "service", "client", "store"]

    # Exception resilience: all closers run, first exception is re-raised.
    err_order: list[str] = []

    class _FailCloser:
        def __init__(self, label: str, exc: BaseException | None = None) -> None:
            self.label = label
            self.exc = exc

        def close(self) -> None:
            err_order.append(self.label)
            if self.exc is not None:
                raise self.exc

    first_exc = RuntimeError("service boom")
    second_exc = RuntimeError("client boom")
    bad_handle = RuntimeHandle(
        target=target,
        service=_FailCloser("service", first_exc),
        client=_FailCloser("client", second_exc),
        index_store=_FailCloser("store"),
    )
    with pytest.raises(RuntimeError, match="service boom") as caught:
        bad_handle.close()
    assert caught.value is first_exc
    assert err_order == ["service", "client", "store"]

    # None / non-callable closers are safely skipped.
    RuntimeHandle(
        target=target,
        service=None,
        client=SimpleNamespace(close="not-callable"),
        index_store=object(),
    ).close()

    # pg_local_fallback via create_index_store (index_store_cls omitted).
    fb_settings = Settings(
        _env_file=None,
        project_root=tmp_path,
        retrieval_backend="pg_local_fallback",
        dashscope_api_key="sk-fb",
    )
    fb_target = resolve_profile_target(profile="v1", settings=fb_settings)
    fb_handle = build_runtime(
        fb_target,
        settings=fb_settings,
        dashscope_client_cls=FakeClient,
        service_cls=SpyService,
    )
    try:
        assert isinstance(fb_handle.index_store, PgLocalFallbackStore)
        assert fb_handle.index_store._database_url == fb_target.database_url
    finally:
        fb_handle.close()


def test_service_lazy_init_is_thread_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    num_threads = 12
    retriever_calls = 0
    retriever_count_lock = threading.Lock()
    barrier_r = threading.Barrier(num_threads)

    def slow_retriever_factory() -> Any:
        nonlocal retriever_calls
        time.sleep(0.02)
        with retriever_count_lock:
            retriever_calls += 1
        return HybridRetriever(object(), lambda _texts: [[0.0]])

    client_calls = 0
    client_count_lock = threading.Lock()
    barrier_c = threading.Barrier(num_threads)

    class FakeDashScopeClient:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            nonlocal client_calls
            time.sleep(0.02)
            with client_count_lock:
                client_calls += 1
            self.closed = False

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(service_mod, "DashScopeClient", FakeDashScopeClient)
    svc = PolymerKBService(retriever_factory=slow_retriever_factory)

    def fetch_retriever() -> Any:
        barrier_r.wait()
        return svc._require_retriever()

    def fetch_client() -> Any:
        barrier_c.wait()
        return svc._get_answer_client()

    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as pool:
        retrievers = [f.result() for f in [pool.submit(fetch_retriever) for _ in range(num_threads)]]
        clients = [f.result() for f in [pool.submit(fetch_client) for _ in range(num_threads)]]

    assert retriever_calls == 1
    assert all(item is retrievers[0] for item in retrievers)
    assert client_calls == 1
    assert all(item is clients[0] for item in clients)

    # Also verify lazy synthesizer and verifier wrappers build once under contention.
    synth_builds = 0
    verify_builds = 0
    barrier_s = threading.Barrier(num_threads)
    barrier_v = threading.Barrier(num_threads)

    def fake_synth_builder() -> Any:
        nonlocal synth_builds
        time.sleep(0.02)
        synth_builds += 1
        return lambda q, _p: f"s:{q}"

    def fake_verifier_builder(_client: Any) -> Any:
        nonlocal verify_builds
        time.sleep(0.02)
        verify_builds += 1
        return lambda q, _p, d: f"v:{q}:{d}"

    monkeypatch.setattr(svc, "_build_answer_synthesizer", fake_synth_builder)
    monkeypatch.setattr(service_mod, "dashscope_answer_verifier", fake_verifier_builder)
    synth_fn = svc._answer_synthesize_fn()
    verify_fn = svc._resolve_answer_verifier()
    assert verify_fn is not None

    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as pool:
        s_out = [
            f.result()
            for f in [
                pool.submit(lambda: (barrier_s.wait(), synth_fn("hi", ()))[1])
                for _ in range(num_threads)
            ]
        ]
        v_out = [
            f.result()
            for f in [
                pool.submit(lambda: (barrier_v.wait(), verify_fn("hi", (), "d"))[1])
                for _ in range(num_threads)
            ]
        ]

    assert synth_builds == 1
    assert all(x == "s:hi" for x in s_out)
    assert verify_builds == 1
    assert all(x == "v:hi:d" for x in v_out)

    svc.close()
    assert clients[0].closed is True
    # Repeated close is a no-op and does not raise.
    svc.close()


def test_build_runtime_halfway_failure_cleans_up(tmp_path: Path) -> None:
    closed: list[str] = []

    class FakeClient:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def close(self) -> None:
            closed.append("client")

    class FakeStore:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def close(self) -> None:
            closed.append("store")

    class BrokenStore:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("store init failed")

    class BrokenService:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("service init failed")

    settings = Settings(_env_file=None, project_root=tmp_path, dashscope_api_key="sk-fail")
    target = resolve_profile_target(profile="v1", settings=settings)

    with pytest.raises(RuntimeError, match="store init failed"):
        build_runtime(
            target,
            settings=settings,
            dashscope_client_cls=FakeClient,
            index_store_cls=BrokenStore,
            service_cls=PolymerKBService,
        )
    assert closed == ["client"]

    closed.clear()
    with pytest.raises(RuntimeError, match="service init failed"):
        build_runtime(
            target,
            settings=settings,
            dashscope_client_cls=FakeClient,
            index_store_cls=FakeStore,
            service_cls=BrokenService,
        )
    assert closed == ["client", "store"]


def test_service_post_close_lazy_init_raises_and_never_resurrects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    retriever_builds = 0
    client_builds = 0

    def counting_retriever_factory() -> Any:
        nonlocal retriever_builds
        retriever_builds += 1
        return HybridRetriever(object(), lambda _texts: [[0.0]])

    class CountingClient:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            nonlocal client_builds
            client_builds += 1
            self.closed = False

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(service_mod, "DashScopeClient", CountingClient)
    svc = PolymerKBService(retriever_factory=counting_retriever_factory)
    synth_fn = svc._answer_synthesize_fn()
    verify_fn = svc._resolve_answer_verifier()
    assert verify_fn is not None

    svc.close()

    with pytest.raises(RuntimeError, match="PolymerKBService is closed"):
        svc._require_retriever()
    with pytest.raises(RuntimeError, match="PolymerKBService is closed"):
        svc._get_answer_client()
    with pytest.raises(RuntimeError, match="PolymerKBService is closed"):
        synth_fn("q", ())
    with pytest.raises(RuntimeError, match="PolymerKBService is closed"):
        verify_fn("q", (), "draft")
    assert retriever_builds == 0
    assert client_builds == 0
    assert svc._retriever is None
    assert svc._answer_client is None
    assert svc._owned_clients == []

    # Concurrent close() vs lazy init: any retriever/client created before close wins
    # must be closed, and no new resource may remain attached after close().
    started = threading.Event()
    release = threading.Event()
    race_clients: list[Any] = []
    race_lock = threading.Lock()

    class SlowClient:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            started.set()
            release.wait(timeout=2.0)
            self.closed = False
            with race_lock:
                race_clients.append(self)

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(service_mod, "DashScopeClient", SlowClient)
    race_svc = PolymerKBService()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        init_future = pool.submit(race_svc._get_answer_client)
        assert started.wait(timeout=2.0)
        close_future = pool.submit(race_svc.close)
        release.set()
        init_future.result()
        close_future.result()

    assert len(race_clients) == 1
    assert race_clients[0].closed is True
    assert race_svc._answer_client is None
    assert race_svc._owned_clients == []
    with pytest.raises(RuntimeError, match="PolymerKBService is closed"):
        race_svc._get_answer_client()
    assert len(race_clients) == 1


def test_service_experiment_advisor_lazy_init_is_thread_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polymer_kb.api.schemas import ExperimentAdviseRequest
    from polymer_kb.experiments import advisor as advisor_mod

    num_threads = 10
    barrier = threading.Barrier(num_threads)
    builds = 0
    build_lock = threading.Lock()
    client_builds = 0

    class FakeClient:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            nonlocal client_builds
            client_builds += 1
            self.closed = False

        def close(self) -> None:
            self.closed = True

    def fake_dashscope_advisor(_client: Any) -> Any:
        nonlocal builds
        time.sleep(0.02)
        with build_lock:
            builds += 1
        return lambda _sys, _user: "proposal"

    def fake_run_advisor(
        _snapshot: Any,
        _query: str,
        *,
        literature_search_fn: Any = None,
        synthesize_fn: Any = None,
    ) -> str:
        assert synthesize_fn is not None
        barrier.wait()
        return synthesize_fn("sys", "user")

    monkeypatch.setattr(service_mod, "DashScopeClient", FakeClient)
    monkeypatch.setattr(advisor_mod, "dashscope_experiment_advisor", fake_dashscope_advisor)
    monkeypatch.setattr(advisor_mod, "advise_next_experiment", fake_run_advisor)

    svc = PolymerKBService()
    monkeypatch.setattr(svc, "get_project_snapshot", lambda _code, **_kw: object())
    req = ExperimentAdviseRequest(
        query="next run",
        caller_scope_filter="project:demo",
        include_literature=False,
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as pool:
        results = [
            f.result()
            for f in [pool.submit(svc.advise_next_experiment, "demo", req) for _ in range(num_threads)]
        ]

    assert builds == 1
    assert client_builds == 1
    assert results == ["proposal"] * num_threads
    svc.close()
