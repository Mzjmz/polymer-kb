"""Unit tests for Milvus alias pre-check and configurable query planner timeout."""

from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from polymer_kb import runtime
from polymer_kb.api import service
from polymer_kb.config import Settings
from polymer_kb.sync.milvus_store import MilvusIndexStore


def _make_store(client: Any, *, timeout: float | None = 15.0) -> MilvusIndexStore:
    store = MilvusIndexStore.__new__(MilvusIndexStore)
    store._client = client
    store.collection_name = "polymer_knowledge_chunks"
    store._timeout = timeout
    return store


def _make_service_settings(tmp_path: Path, **overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "database_url": "postgresql://u:p@127.0.0.1:5432/polymer_kb",
        "milvus_collection_name": "polymer_knowledge_chunks",
        "embedding_model": "text-embedding-v3",
        "rerank_model": "qwen3.7-text-rerank",
        "rewrite_model": "deepseek-v4.1-flash",
        "query_planner_timeout_s": 14.0,
        "dashscope_api_key": "test-key",
        "dashscope_base_url": "https://example.com/v1",
        "dashscope_rerank_url": "",
        "rerank_api_format": "dashscope",
        "allow_local_no_api_key": True,
        "llm_cache_dir": tmp_path,
        "llm_cache_tenant_prefix": "",
        "gateway_circuit_breaker_threshold": 5,
        "gateway_circuit_breaker_reset_s": 30.0,
        "gateway_private_egress_policy": None,
        "private_egress_allowlist_hosts_tuple": (),
        "gateway_deployment_profile": "local_dev",
        "model_fields_set": set(),
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _make_runtime_settings(tmp_path: Path, **overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "dashscope_api_key": "test-key",
        "dashscope_base_url": "https://example.com/v1",
        "dashscope_rerank_url": "",
        "rerank_api_format": "dashscope",
        "allow_local_no_api_key": True,
        "llm_cache_dir": tmp_path,
        "llm_cache_tenant_prefix": "",
        "gateway_circuit_breaker_threshold": 5,
        "gateway_circuit_breaker_reset_s": 30.0,
        "embedding_model": "text-embedding-v3",
        "rerank_model": "qwen3.7-text-rerank",
        "rewrite_model": "deepseek-v4.1-flash",
        "query_planner_timeout_s": 9.5,
        "answer_model": "qwen-plus",
        "verifier_model": "",
        "milvus_uri": "http://127.0.0.1:19530",
        "database_url": "postgresql://u:p@127.0.0.1:5432/polymer_kb",
        "pg_host": "127.0.0.1",
        "pg_port": 5432,
        "pg_user": "u",
        "pg_password": "p",
        "pg_database": "polymer_kb",
        "milvus_collection_name": "polymer_knowledge_chunks",
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _patch_service_retriever_deps(
    monkeypatch: pytest.MonkeyPatch,
    fake_settings: Any,
    fake_planner: Any,
    fake_rewriter: Any,
) -> None:
    class _FakeClient:
        def __init__(self, cache_dir: Any, **kwargs: Any) -> None:
            pass

        def extract_structured(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {}

    class _FakeRetriever:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    monkeypatch.setattr(service, "get_settings", lambda: fake_settings)
    monkeypatch.setattr(service, "create_index_store", lambda *a, **kw: object())
    monkeypatch.setattr(service, "DashScopeClient", _FakeClient)
    monkeypatch.setattr(service, "HybridRetriever", _FakeRetriever)
    monkeypatch.setattr(service, "dashscope_embedder", lambda *a, **kw: object())
    monkeypatch.setattr(service, "dashscope_reranker", lambda *a, **kw: object())
    monkeypatch.setattr(
        service, "dashscope_structured_query_parser", lambda *a, **kw: object()
    )
    monkeypatch.setattr(service, "dashscope_query_planner", fake_planner)
    monkeypatch.setattr(service, "dashscope_bilingual_query_rewriter", fake_rewriter)


# ---------------------------------------------------------------------------
# MilvusIndexStore.describe_alias & drop_alias
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "collections",
    [
        ["polymer_knowledge_chunks", "other_col"],
        ("polymer_knowledge_chunks", "other_col"),
        {"polymer_knowledge_chunks", "other_col"},
        frozenset({"polymer_knowledge_chunks", "other_col"}),
    ],
)
def test_describe_alias_skips_rpc_when_name_is_physical_collection(
    collections: Any,
) -> None:
    calls: list[str] = []

    class _FakeClient:
        def list_collections(self) -> Any:
            return collections

        def describe_alias(self, alias: str) -> dict[str, Any]:
            calls.append(alias)
            return {"alias": alias, "collection_name": "should_not_be_called"}

    store = _make_store(_FakeClient())
    assert store.describe_alias("polymer_knowledge_chunks") is None
    assert calls == []


def test_describe_alias_forwards_timeout_to_list_collections() -> None:
    observed_timeouts: list[Any] = []
    describe_calls: list[str] = []

    class _FakeClient:
        def list_collections(self, timeout: float | None = None) -> list[str]:
            observed_timeouts.append(timeout)
            return ["polymer_knowledge_chunks"]

        def describe_alias(self, alias: str) -> dict[str, Any]:
            describe_calls.append(alias)
            return {"alias": alias, "collection_name": "unexpected"}

    store = _make_store(_FakeClient(), timeout=7.25)
    assert store.describe_alias("polymer_knowledge_chunks") is None
    assert observed_timeouts == [7.25]
    assert describe_calls == []


def test_describe_alias_queries_rpc_when_name_not_in_collections() -> None:
    calls: list[str] = []

    class _FakeClient:
        def list_collections(self) -> list[str]:
            return ["polymer_knowledge_chunks_v2"]

        def describe_alias(self, alias: str) -> dict[str, Any]:
            calls.append(alias)
            return {"alias": alias, "collection_name": "polymer_knowledge_chunks_v2"}

    store = _make_store(_FakeClient())
    result = store.describe_alias("polymer_stress100_active")
    assert result == {
        "alias": "polymer_stress100_active",
        "collection_name": "polymer_knowledge_chunks_v2",
    }
    assert calls == ["polymer_stress100_active"]


def test_describe_alias_validates_alias_before_listing_collections() -> None:
    list_calls = 0

    class _FakeClient:
        def list_collections(self) -> list[str]:
            nonlocal list_calls
            list_calls += 1
            return ["polymer_knowledge_chunks"]

        def describe_alias(self, alias: str) -> dict[str, Any]:
            raise AssertionError("describe_alias must not be called for invalid alias")

    store = _make_store(_FakeClient())
    with pytest.raises(ValueError, match="invalid Milvus alias name"):
        store.describe_alias("bad-alias;drop")
    assert list_calls == 0


def test_describe_alias_fallback_without_list_collections() -> None:
    calls: list[str] = []

    class _FakeClient:
        def describe_alias(self, alias: str) -> dict[str, Any]:
            calls.append(alias)
            return {"alias": alias, "collection_name": "target_col"}

    store = _make_store(_FakeClient())
    assert store.describe_alias("active_alias") == {
        "alias": "active_alias",
        "collection_name": "target_col",
    }
    assert calls == ["active_alias"]


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("rpc timed out"),
        ConnectionError("connection refused"),
        RuntimeError("Deadline exceeded waiting for Milvus"),
        RuntimeError("service unavailable"),
        RuntimeError("Unauthenticated: invalid token"),
        RuntimeError("Permission denied"),
        RuntimeError("failed to connect to milvus"),
        RuntimeError("unexpected internal error"),
    ],
)
def test_describe_alias_reraises_fatal_and_non_compat_list_collections_errors(
    exc: Exception,
) -> None:
    describe_calls: list[str] = []

    class _FakeClient:
        def list_collections(self) -> list[str]:
            raise exc

        def describe_alias(self, alias: str) -> dict[str, Any]:
            describe_calls.append(alias)
            raise AssertionError("describe_alias must not run after fatal error")

    store = _make_store(_FakeClient())
    with pytest.raises(type(exc)):
        store.describe_alias("polymer_knowledge_chunks")
    assert describe_calls == []


@pytest.mark.parametrize(
    "exc",
    [
        TypeError("unexpected signature"),
        NotImplementedError("list_collections not implemented"),
        AttributeError("missing backend attr"),
    ],
)
def test_describe_alias_falls_back_on_compatibility_errors(exc: Exception) -> None:
    describe_calls: list[str] = []

    class _FakeClient:
        def list_collections(self) -> list[str]:
            raise exc

        def describe_alias(self, alias: str) -> dict[str, Any]:
            describe_calls.append(alias)
            return {"alias": alias, "collection_name": "fallback_col"}

    store = _make_store(_FakeClient())
    assert store.describe_alias("active_alias") == {
        "alias": "active_alias",
        "collection_name": "fallback_col",
    }
    assert describe_calls == ["active_alias"]


@pytest.mark.parametrize(
    "raw_collections",
    [
        "polymer_knowledge_chunks",
        b"polymer_knowledge_chunks",
        bytearray(b"polymer_knowledge_chunks"),
        None,
    ],
)
def test_describe_alias_ignores_non_collection_list_returns(
    raw_collections: Any,
) -> None:
    calls: list[str] = []

    class _FakeClient:
        def list_collections(self) -> Any:
            return raw_collections

        def describe_alias(self, alias: str) -> dict[str, Any]:
            calls.append(alias)
            return {"alias": alias, "collection_name": "target_col"}

    store = _make_store(_FakeClient())
    assert store.describe_alias("polymer_knowledge_chunks") == {
        "alias": "polymer_knowledge_chunks",
        "collection_name": "target_col",
    }
    assert calls == ["polymer_knowledge_chunks"]


def test_drop_alias_noop_for_physical_collection() -> None:
    dropped: list[str] = []
    described: list[str] = []

    class _FakeClient:
        def list_collections(self) -> list[str]:
            return ["polymer_knowledge_chunks_v2"]

        def describe_alias(self, alias: str) -> dict[str, Any]:
            described.append(alias)
            return {"alias": alias, "collection_name": "polymer_knowledge_chunks_v2"}

        def drop_alias(self, alias: str) -> None:
            dropped.append(alias)

    store = _make_store(_FakeClient())
    store.drop_alias("polymer_knowledge_chunks_v2")
    assert described == []
    assert dropped == []


# ---------------------------------------------------------------------------
# Settings.query_planner_timeout_s
# ---------------------------------------------------------------------------


def test_settings_query_planner_timeout_default_override_and_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("QUERY_PLANNER_TIMEOUT_S", raising=False)
    monkeypatch.delenv("query_planner_timeout_s", raising=False)
    assert Settings(_env_file=None).query_planner_timeout_s == 12.0

    monkeypatch.setenv("QUERY_PLANNER_TIMEOUT_S", "7.5")
    assert Settings(_env_file=None).query_planner_timeout_s == 7.5

    monkeypatch.delenv("QUERY_PLANNER_TIMEOUT_S", raising=False)
    monkeypatch.setenv("query_planner_timeout_s", "8.25")
    assert Settings(_env_file=None).query_planner_timeout_s == 8.25

    for valid, expected in [("0.001", 0.001), ("30", 30.0), ("30.0", 30.0), ("", 12.0), ("   ", 12.0)]:
        monkeypatch.setenv("QUERY_PLANNER_TIMEOUT_S", valid)
        assert Settings(_env_file=None).query_planner_timeout_s == expected

    for invalid in ("0", "-1.5", "30.1", "999", "nan", "inf", "-inf"):
        monkeypatch.setenv("QUERY_PLANNER_TIMEOUT_S", invalid)
        with pytest.raises(ValidationError):
            Settings(_env_file=None)


@pytest.mark.parametrize("bad_bool", [True, False])
def test_settings_rejects_bool_query_planner_timeout_s(bad_bool: bool) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, query_planner_timeout_s=bad_bool)
    with pytest.raises(ValidationError):
        Settings.model_validate({"query_planner_timeout_s": bad_bool})


# ---------------------------------------------------------------------------
# runtime.build_runtime & service.build_default_retriever forwarding
# ---------------------------------------------------------------------------


def test_runtime_forwards_real_default_settings_timeout_s(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import polymer_kb.domain.bilingual as bilingual_mod

    monkeypatch.delenv("QUERY_PLANNER_TIMEOUT_S", raising=False)
    monkeypatch.delenv("query_planner_timeout_s", raising=False)
    real_settings = Settings(_env_file=None, llm_cache_dir=tmp_path)

    captured_planner: list[dict[str, Any]] = []
    captured_rewriter: list[dict[str, Any]] = []

    def _fake_planner(
        client: Any, *, model_id: str = "", timeout_s: float | None = None
    ) -> Any:
        captured_planner.append({"model_id": model_id, "timeout_s": timeout_s})
        return lambda q, conversation_history=None: None

    def _fake_rewriter(
        client: Any, *, model_id: str = "", timeout_s: float | None = None
    ) -> Any:
        captured_rewriter.append({"model_id": model_id, "timeout_s": timeout_s})
        return lambda q: None

    monkeypatch.setattr(bilingual_mod, "dashscope_query_planner", _fake_planner)
    monkeypatch.setattr(
        bilingual_mod, "dashscope_bilingual_query_rewriter", _fake_rewriter
    )

    class _FakeClient:
        def __init__(self, cache_dir: Any, **kwargs: Any) -> None:
            pass

        def extract_structured(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {}

        def close(self) -> None:
            pass

    class _FakeStore:
        def __init__(self, uri: str, **kwargs: Any) -> None:
            self.collection_name = kwargs.get("collection_name", "c")

        def close(self) -> None:
            pass

    class _FakeService:
        def __init__(self, **kwargs: Any) -> None:
            pass

    target = runtime.ProfileTarget(
        profile="v1",
        db_name="polymer_kb",
        collection_name="polymer_knowledge_chunks",
        database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb",
    )
    runtime.build_runtime(
        target,
        settings=real_settings,
        dashscope_client_cls=_FakeClient,
        index_store_cls=_FakeStore,
        service_cls=_FakeService,
    )

    assert captured_planner == [
        {"model_id": real_settings.rewrite_model, "timeout_s": 12.0}
    ]
    assert captured_rewriter == [
        {"model_id": real_settings.rewrite_model, "timeout_s": 12.0}
    ]


def test_runtime_forwards_and_sanitizes_query_planner_timeout_s(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import polymer_kb.domain.bilingual as bilingual_mod

    captured_planner: list[dict[str, Any]] = []
    captured_rewriter: list[dict[str, Any]] = []

    def _fake_planner(
        client: Any, *, model_id: str = "", timeout_s: float | None = None
    ) -> Any:
        captured_planner.append({"model_id": model_id, "timeout_s": timeout_s})
        return lambda q, conversation_history=None: None

    def _fake_rewriter(
        client: Any, *, model_id: str = "", timeout_s: float | None = None
    ) -> Any:
        captured_rewriter.append({"model_id": model_id, "timeout_s": timeout_s})
        return lambda q: None

    monkeypatch.setattr(bilingual_mod, "dashscope_query_planner", _fake_planner)
    monkeypatch.setattr(
        bilingual_mod, "dashscope_bilingual_query_rewriter", _fake_rewriter
    )

    class _FakeClient:
        def __init__(self, cache_dir: Any, **kwargs: Any) -> None:
            pass

        def extract_structured(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {}

        def close(self) -> None:
            pass

    class _FakeStore:
        def __init__(self, uri: str, **kwargs: Any) -> None:
            self.collection_name = kwargs.get("collection_name", "c")

        def close(self) -> None:
            pass

    class _FakeService:
        def __init__(self, **kwargs: Any) -> None:
            pass

    target = runtime.ProfileTarget(
        profile="v1",
        db_name="polymer_kb",
        collection_name="polymer_knowledge_chunks",
        database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb",
    )

    runtime.build_runtime(
        target,
        settings=_make_runtime_settings(tmp_path, query_planner_timeout_s=9.5),
        dashscope_client_cls=_FakeClient,
        index_store_cls=_FakeStore,
        service_cls=_FakeService,
    )
    runtime.build_runtime(
        target,
        settings=_make_runtime_settings(tmp_path, query_planner_timeout_s=True),
        dashscope_client_cls=_FakeClient,
        index_store_cls=_FakeStore,
        service_cls=_FakeService,
    )

    assert captured_planner == [
        {"model_id": "deepseek-v4.1-flash", "timeout_s": 9.5},
        {"model_id": "deepseek-v4.1-flash", "timeout_s": None},
    ]
    assert captured_rewriter == [
        {"model_id": "deepseek-v4.1-flash", "timeout_s": 9.5},
        {"model_id": "deepseek-v4.1-flash", "timeout_s": None},
    ]


def test_service_build_default_retriever_forwards_real_default_settings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("QUERY_PLANNER_TIMEOUT_S", raising=False)
    monkeypatch.delenv("query_planner_timeout_s", raising=False)
    real_settings = Settings(_env_file=None, llm_cache_dir=tmp_path)

    captured_planner: list[dict[str, Any]] = []
    captured_rewriter: list[dict[str, Any]] = []

    def _fake_planner(
        client: Any, *, model_id: str = "", timeout_s: float | None = None
    ) -> Any:
        captured_planner.append({"model_id": model_id, "timeout_s": timeout_s})
        return lambda q, conversation_history=None: None

    def _fake_rewriter(
        client: Any, *, model_id: str = "", timeout_s: float | None = None
    ) -> Any:
        captured_rewriter.append({"model_id": model_id, "timeout_s": timeout_s})
        return lambda q: None

    _patch_service_retriever_deps(
        monkeypatch, real_settings, _fake_planner, _fake_rewriter
    )
    service.build_default_retriever()

    assert captured_planner == [
        {"model_id": real_settings.rewrite_model, "timeout_s": 12.0}
    ]
    assert captured_rewriter == [
        {"model_id": real_settings.rewrite_model, "timeout_s": 12.0}
    ]


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        ("MISSING", None),
        (None, None),
        (0, None),
        (-1.0, None),
        (math.nan, None),
        (math.inf, None),
        (-math.inf, None),
        (45.0, 30.0),
        (10**400, None),
        (True, None),
        (False, None),
        (14.0, 14.0),
    ],
)
def test_service_build_default_retriever_sanitizes_timeout_s(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    raw_value: Any,
    expected: float | None,
) -> None:
    captured_planner: list[dict[str, Any]] = []
    captured_rewriter: list[dict[str, Any]] = []

    def _fake_planner(
        client: Any, *, model_id: str = "", timeout_s: float | None = None
    ) -> Any:
        captured_planner.append({"model_id": model_id, "timeout_s": timeout_s})
        return lambda q, conversation_history=None: None

    def _fake_rewriter(
        client: Any, *, model_id: str = "", timeout_s: float | None = None
    ) -> Any:
        captured_rewriter.append({"model_id": model_id, "timeout_s": timeout_s})
        return lambda q: None

    fake_settings = _make_service_settings(tmp_path)
    if raw_value == "MISSING":
        delattr(fake_settings, "query_planner_timeout_s")
    else:
        fake_settings.query_planner_timeout_s = raw_value

    _patch_service_retriever_deps(
        monkeypatch, fake_settings, _fake_planner, _fake_rewriter
    )
    service.build_default_retriever()

    assert captured_planner == [
        {"model_id": "deepseek-v4.1-flash", "timeout_s": expected}
    ]
    assert captured_rewriter == [
        {"model_id": "deepseek-v4.1-flash", "timeout_s": expected}
    ]


def test_service_build_default_retriever_skips_timeout_kwarg_when_unsupported(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured_planner: list[str] = []
    captured_rewriter: list[str] = []

    def _fake_planner(client: Any, *, model_id: str = "") -> Any:
        captured_planner.append(model_id)
        return lambda q, conversation_history=None: None

    def _fake_rewriter(client: Any, *, model_id: str = "") -> Any:
        captured_rewriter.append(model_id)
        return lambda q: None

    fake_settings = _make_service_settings(tmp_path, query_planner_timeout_s=14.0)
    _patch_service_retriever_deps(
        monkeypatch, fake_settings, _fake_planner, _fake_rewriter
    )
    service.build_default_retriever()

    assert captured_planner == ["deepseek-v4.1-flash"]
    assert captured_rewriter == ["deepseek-v4.1-flash"]
