"""W13-02 Slice 2 regression tests: cold-start cache key, runtime models, linter & domain."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from polymer_kb.api.schemas import AnswerRequest
from polymer_kb.api.service import PolymerKBService, _answer_cache_key
from polymer_kb.config import Settings
from polymer_kb.domain.intervals import (
    InvalidIntervalError,
    NumericOverflowError,
    parse_value_expression,
)
from polymer_kb.domain.standards import normalize_test_standard
from polymer_kb.query.answerer import GroundedAnswer, lint_draft_against_passages
from polymer_kb.query.retriever import HybridRetriever, QueryResponse, RetrievalConfig
from polymer_kb.query.router import RouteDecision
from polymer_kb.runtime import (
    STRESS_V2_ALIAS,
    build_runtime,
    resolve_profile_target,
)

# ---------------------------------------------------------------------------
# 1. service.py: Cold-start cache_key alignment with warm cache_key
# ---------------------------------------------------------------------------


def _fake_grounded(query: str, text: str) -> GroundedAnswer:
    route = RouteDecision(
        mode="B",
        triggered_mode_a=False,
        trigger_reasons=("mechanism_intent",),
        has_mechanism_intent=True,
        routing_enabled=True,
    )
    qresp = QueryResponse(
        query=query,
        route=route,
        abstained=False,
        abstention_reason=None,
        gated_structured_facts=None,
        supplementary_context=[],
        mechanism_context=[],
    )
    return GroundedAnswer(
        query=query,
        route=route,
        abstained=False,
        abstention_reason=None,
        answer_text=text,
        query_response=qresp,
        citations=[],
        warnings=[],
    )


def test_service_cold_start_cache_key_matches_warm_request_and_hits_cache() -> None:
    events: list[str] = []
    seen_keys: list[str] = []
    warm_cfg = RetrievalConfig(
        min_relevance_score=0.42,
        crag_high_threshold=0.78,
        per_item_min_score_floor=0.22,
    )

    class _LazyStore:
        collection_name = "polymer_stress100_active"

        def __init__(self) -> None:
            self._ready = False
            self.collection_embedding_model: str | None = None

        def ensure_ready(self) -> None:
            events.append("ensure_ready")
            self._ready = True
            self.collection_embedding_model = "qwen3.7-text-embedding"

    class _FakeRetriever:
        def __init__(self) -> None:
            self.config = warm_cfg
            self.index_store = _LazyStore()
            self._runtime_embedding_model = "qwen3.7-text-embedding"
            self._runtime_rerank_model = "qwen3.7-text-rerank"
            self._runtime_rewrite_model = "deepseek-v4.1-flash"
            self.query_calls = 0

        def query(self, query: str, **_kwargs: Any) -> QueryResponse:
            self.query_calls += 1
            events.append("query")
            route = RouteDecision(
                mode="B",
                triggered_mode_a=False,
                trigger_reasons=("mechanism_intent",),
                has_mechanism_intent=True,
                routing_enabled=True,
            )
            return QueryResponse(
                query=query,
                route=route,
                abstained=False,
                abstention_reason=None,
                gated_structured_facts=None,
                supplementary_context=[],
                mechanism_context=[],
            )

    built_retriever = _FakeRetriever()

    def _factory() -> Any:
        events.append("factory")
        return built_retriever

    svc = PolymerKBService(
        database_url="postgresql://user:pw@localhost/test_db",
        retriever=None,
        retriever_factory=_factory,
        synthesize_fn=lambda _q, _p: "grounded answer",
        enable_answer_cache=True,
        enable_answer_verification=False,
    )
    req = AnswerRequest(query="Explain PA66 toughening mechanism", caller_scope_filter="public")

    orig_put = svc._put_cached_answer
    orig_get = svc._get_cached_answer

    def _spy_get(key: str, **kw: Any) -> Any:
        seen_keys.append(key)
        return orig_get(key, **kw)

    def _spy_put(key: str, resp: Any) -> None:
        seen_keys.append(key)
        orig_put(key, resp)

    fake_settings = SimpleNamespace(
        milvus_collection_name="legacy_col",
        embedding_model="text-embedding-v3",
        rerank_model="gte-rerank-v2",
        rewrite_model="legacy-rewrite",
        answer_model="qwen-plus",
        verifier_model="qwen-plus",
    )
    with (
        patch.object(svc, "_corpus_generation_token", return_value="gen-42"),
        patch.object(svc, "_get_cached_answer", side_effect=_spy_get),
        patch.object(svc, "_put_cached_answer", side_effect=_spy_put),
        patch("polymer_kb.api.service.get_settings", return_value=fake_settings),
        patch(
            "polymer_kb.api.service.synthesize_grounded_answer",
            return_value=_fake_grounded(req.query, "grounded answer"),
        ),
    ):
        first = svc.answer_query(req)
        second = svc.answer_query(req)

    # Cold request initialized retriever AND called ensure_ready BEFORE computing cache_key.
    assert events == ["factory", "ensure_ready", "query"]
    assert built_retriever.query_calls == 1
    assert first.answer_text == "grounded answer"
    assert second.answer_text == "grounded answer"
    # Cold get, cold put, and warm get must all share the exact same warm cache_key.
    expected_warm_key = _answer_cache_key(
        req,
        effective_query=req.query,
        corpus_gen_id="public=gen-42",
        effective_verify=False,
        retrieval_config=warm_cfg,
        rerank_model="qwen3.7-text-rerank",
        rewrite_model="deepseek-v4.1-flash",
        answer_model="qwen-plus",
        verifier_model="qwen-plus",
        embedding_model="qwen3.7-text-embedding",
        collection_name="polymer_stress100_active",
    )
    assert seen_keys == [expected_warm_key, expected_warm_key, expected_warm_key]


def test_service_cold_start_cache_key_survives_lazy_init_exceptions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    put_calls: list[str] = []

    class _ExplodingLazyStore:
        collection_name = "polymer_stress100_active"
        _ready = False
        collection_embedding_model = None

        def ensure_ready(self) -> None:
            raise RuntimeError("milvus unreachable Bearer sk-secret-xyz")

    class _FakeRetriever:
        def __init__(self) -> None:
            self.config = RetrievalConfig()
            self.index_store = _ExplodingLazyStore()
            self._runtime_embedding_model = "qwen3.7-text-embedding"
            self._runtime_rerank_model = "qwen3.7-text-rerank"
            self._runtime_rewrite_model = "deepseek-v4.1-flash"

        def query(self, query: str, **_kwargs: Any) -> QueryResponse:
            route = RouteDecision(
                mode="B",
                triggered_mode_a=False,
                trigger_reasons=("mechanism_intent",),
                has_mechanism_intent=True,
                routing_enabled=True,
            )
            return QueryResponse(
                query=query,
                route=route,
                abstained=False,
                abstention_reason=None,
                gated_structured_facts=None,
                supplementary_context=[],
                mechanism_context=[],
            )

    svc = PolymerKBService(
        database_url="postgresql://user:pw@localhost/test_db",
        retriever=None,
        retriever_factory=_FakeRetriever,
        synthesize_fn=lambda _q, _p: "fallback ok",
        enable_answer_cache=True,
        enable_answer_verification=False,
    )
    req = AnswerRequest(query="PA66 melting point?", caller_scope_filter="public")
    with (
        patch.object(svc, "_corpus_generation_token", return_value="gen-1"),
        patch.object(svc, "_put_cached_answer", side_effect=lambda k, _r: put_calls.append(k)),
        patch(
            "polymer_kb.api.service.synthesize_grounded_answer",
            return_value=_fake_grounded(req.query, "fallback ok"),
        ),
        caplog.at_level("WARNING"),
    ):
        resp = svc.answer_query(req)
    assert resp.answer_text == "fallback ok"
    # Failed lazy ensure_ready must skip cache writes and redact secrets in warning.
    assert put_calls == []
    assert any("ensure_ready failure" in r.message for r in caplog.records)
    assert not any("sk-secret-xyz" in r.message for r in caplog.records)


def test_service_lazy_builders_preserve_mounted_runtime_models(tmp_path: Path) -> None:
    captured_models: dict[str, str | None] = {}

    class FakeClient:
        def __init__(self, _cache_dir: Path, **_kwargs: Any) -> None:
            return None

        def close(self) -> None:
            return None

    class FakeStore:
        def __init__(self, _uri: str, collection_name: str = "") -> None:
            self.collection_name = collection_name
            self._ready = True
            self.collection_embedding_model = "qwen3.7-text-embedding"

        def close(self) -> None:
            return None

    custom_settings = Settings(
        _env_file=None,
        project_root=tmp_path,
        retrieval_backend="milvus",
        milvus_uri="http://milvus.local:19530",
        dashscope_api_key="sk-custom",
        answer_model="custom-answer-model",
        verifier_model="custom-verifier-model",
    )
    global_settings = SimpleNamespace(
        answer_model="global-wrong-answer",
        verifier_model="global-wrong-verifier",
        dashscope_api_key="sk-global",
        dashscope_base_url="https://dashscope.test/v1",
        llm_cache_dir=tmp_path,
    )
    target = resolve_profile_target(profile="stress100", settings=custom_settings)

    def _fake_synth(_client: Any, *, model_id: str = "") -> Any:
        captured_models["synth"] = model_id
        return lambda _q, _p: "ok"

    def _fake_stream_synth(_client: Any, *, model_id: str = "") -> Any:
        captured_models["stream_synth"] = model_id
        return lambda _q, _p, **_kw: "ok"

    def _fake_verifier(_client: Any, *, model_id: str = "") -> Any:
        captured_models["verifier"] = model_id
        return lambda _q, _p, _d: "ok"

    with build_runtime(
        target,
        settings=custom_settings,
        dashscope_client_cls=FakeClient,
        index_store_cls=FakeStore,
        service_cls=PolymerKBService,
    ) as handle:
        svc: PolymerKBService = handle.service
        assert svc._runtime_answer_model == "custom-answer-model"
        assert svc._runtime_verifier_model == "custom-verifier-model"
        with (
            patch("polymer_kb.api.service.get_settings", return_value=global_settings),
            patch.object(svc, "_get_answer_client", return_value=object()),
            patch.object(svc, "_get_verifier_client", return_value=object()),
            patch("polymer_kb.api.service.dashscope_answer_synthesizer", side_effect=_fake_synth),
            patch(
                "polymer_kb.api.service.dashscope_answer_stream_synthesizer",
                side_effect=_fake_stream_synth,
            ),
            patch(
                "polymer_kb.api.service.dashscope_answer_verifier",
                side_effect=_fake_verifier,
            ),
        ):
            svc._build_answer_synthesizer()
            svc._answer_stream_synthesize_fn()("q", [])
            verifier = svc._resolve_answer_verifier()
            assert verifier is not None
            verifier("q", [], "draft")

        assert captured_models == {
            "synth": "custom-answer-model",
            "stream_synth": "custom-answer-model",
            "verifier": "custom-verifier-model",
        }
        assert svc._runtime_answer_model == "custom-answer-model"
        assert svc._runtime_verifier_model == "custom-verifier-model"


# ---------------------------------------------------------------------------
# 2. runtime.py: lazy V2 embedding alignment & _runtime_*_model mounting
# ---------------------------------------------------------------------------


def test_build_runtime_aligns_lazy_v2_store_and_mounts_runtime_models(tmp_path: Path) -> None:
    store_events: list[str] = []

    class FakeClient:
        def __init__(self, _cache_dir: Path, **_kwargs: Any) -> None:
            return None

        def close(self) -> None:
            return None

    class LazyV2Store:
        def __init__(self, _uri: str, collection_name: str = "") -> None:
            self.collection_name = collection_name
            self._ready = False
            self.collection_embedding_model: str | None = None

        def ensure_ready(self) -> None:
            store_events.append("ensure_ready")
            self._ready = True
            self.collection_embedding_model = "qwen3.7-custom-emb"

        def close(self) -> None:
            return None

    settings = Settings(
        _env_file=None,
        project_root=tmp_path,
        retrieval_backend="milvus",
        milvus_uri="http://milvus.local:19530",
        dashscope_api_key="sk-test",
        embedding_model="text-embedding-v3",
        rerank_model="gte-rerank-v2",
        rewrite_model="deepseek-v4.1-flash",
        answer_model="qwen-max-test",
        verifier_model="qwen-plus-verifier",
    )
    target = resolve_profile_target(profile="stress100", settings=settings)
    target_v2 = replace(
        target,
        profile="stress100_v2",
        collection_name=STRESS_V2_ALIAS,
        embedding_model="qwen3.7-text-embedding",
        rerank_model="qwen3.7-text-rerank",
    )

    with build_runtime(
        target_v2,
        settings=settings,
        dashscope_client_cls=FakeClient,
        index_store_cls=LazyV2Store,
        service_cls=PolymerKBService,
    ) as handle:
        assert store_events == ["ensure_ready"]
        assert isinstance(handle.service._retriever, HybridRetriever)
        assert handle.service._retriever._runtime_embedding_model == "qwen3.7-custom-emb"
        assert handle.service._retriever._runtime_rerank_model == "qwen3.7-text-rerank"
        assert handle.service._retriever._runtime_rewrite_model == "deepseek-v4.1-flash"
        assert handle.service._runtime_answer_model == "qwen-max-test"
        assert handle.service._runtime_verifier_model == "qwen-plus-verifier"


def test_build_runtime_real_milvus_style_mismatch_alignment_vs_locked(tmp_path: Path) -> None:
    class FakeClient:
        def __init__(self, _cache_dir: Path, **_kwargs: Any) -> None:
            return None

        def close(self) -> None:
            return None

    class StrictCheckingLazyV2Store:
        def __init__(
            self,
            _uri: str,
            collection_name: str = "",
            expected_embedding_model: str | None = None,
        ) -> None:
            self.collection_name = collection_name
            self.expected_embedding_model = expected_embedding_model
            self.collection_embedding_model: str | None = None
            self._ready = False
            self.init_expected_arg = expected_embedding_model

        def ensure_ready(self) -> None:
            stored_model = "qwen3.7-custom-emb"
            self.collection_embedding_model = stored_model
            if (
                self.expected_embedding_model
                and self.expected_embedding_model.strip().casefold() != stored_model.casefold()
            ):
                raise ValueError(
                    f"Milvus collection {self.collection_name!r} uses "
                    f"embedding_model={stored_model!r}, but client is configured "
                    f"with {self.expected_embedding_model!r}; refusing silent vector-space mismatch."
                )
            self._ready = True

        def close(self) -> None:
            return None

    settings = Settings(
        _env_file=None,
        project_root=tmp_path,
        retrieval_backend="milvus",
        milvus_uri="http://milvus.local:19530",
        dashscope_api_key="sk-test",
        embedding_model="text-embedding-v3",
    )
    target = resolve_profile_target(profile="stress100", settings=settings)
    target_v2 = replace(
        target,
        profile="stress100_v2",
        collection_name=STRESS_V2_ALIAS,
        embedding_model="qwen3.7-text-embedding",
        rerank_model="qwen3.7-text-rerank",
    )

    # Unlocked default V2 target probes with expected_embedding_model=None, aligns & ends ready.
    with build_runtime(
        target_v2,
        settings=settings,
        dashscope_client_cls=FakeClient,
        index_store_cls=StrictCheckingLazyV2Store,
        service_cls=PolymerKBService,
    ) as handle:
        store = handle.index_store
        assert store.init_expected_arg is None
        assert store._ready is True
        assert store.collection_embedding_model == "qwen3.7-custom-emb"
        assert store.expected_embedding_model == "qwen3.7-custom-emb"
        assert handle.service._retriever._runtime_embedding_model == "qwen3.7-custom-emb"

    # Explicitly locked embedding_model MUST remain locked and surface mismatch on ensure_ready().
    with build_runtime(
        target_v2,
        settings=settings,
        embedding_model="text-embedding-v3",
        dashscope_client_cls=FakeClient,
        index_store_cls=StrictCheckingLazyV2Store,
        service_cls=PolymerKBService,
    ) as locked_handle:
        locked_store = locked_handle.index_store
        assert locked_store.init_expected_arg == "text-embedding-v3"
        assert locked_store.expected_embedding_model == "text-embedding-v3"
        assert locked_store._ready is False
        with pytest.raises(ValueError, match="refusing silent vector-space mismatch"):
            locked_store.ensure_ready()


def test_build_runtime_lazy_ensure_ready_failure_warns_and_degrades(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class FakeClient:
        def __init__(self, _cache_dir: Path, **_kwargs: Any) -> None:
            return None

        def close(self) -> None:
            return None

    class BrokenLazyStore:
        def __init__(self, _uri: str, collection_name: str = "") -> None:
            self.collection_name = collection_name
            self._ready = False
            self.collection_embedding_model: str | None = None

        def ensure_ready(self) -> None:
            raise RuntimeError("connect failed Bearer sk-secret-token")

        def close(self) -> None:
            return None

    class SlottedService:
        __slots__ = ("_database_url", "_enable_answer_verification", "_retriever")

        def __init__(
            self,
            *,
            database_url: str,
            retriever: Any,
            enable_answer_verification: bool,
        ) -> None:
            self._database_url = database_url
            self._retriever = retriever
            self._enable_answer_verification = enable_answer_verification

        def close(self) -> None:
            return None

    settings = Settings(
        _env_file=None,
        project_root=tmp_path,
        retrieval_backend="milvus",
        milvus_uri="http://milvus.local:19530",
        dashscope_api_key="sk-test",
        answer_model="qwen-max-test",
        verifier_model="qwen-plus-verifier",
    )
    target = resolve_profile_target(profile="stress100", settings=settings)
    target_v2 = replace(
        target,
        profile="stress100_v2",
        collection_name=STRESS_V2_ALIAS,
        embedding_model="qwen3.7-text-embedding",
        rerank_model="qwen3.7-text-rerank",
    )

    with caplog.at_level("WARNING"):
        handle = build_runtime(
            target_v2,
            settings=settings,
            dashscope_client_cls=FakeClient,
            index_store_cls=BrokenLazyStore,
            service_cls=SlottedService,
        )
    try:
        assert handle.service._retriever._runtime_embedding_model == "qwen3.7-text-embedding"
        assert any("V2 embedding_model alignment" in r.message for r in caplog.records)
        assert not any("sk-secret-token" in r.message for r in caplog.records)
    finally:
        handle.close()


# ---------------------------------------------------------------------------
# 3. answerer.py: Linter units (g/10min, Ω·m 100x, V/kV/kV/mm, Kelvin)
# ---------------------------------------------------------------------------


def test_linter_mfr_resistivity_100x_and_electrical_units() -> None:
    # g/10min & g/10 min
    passages_mfr = [
        {"doc_id": "d1", "block_id": "b1", "page_no": 1, "body_text": "MFR is 12 g/10 min."}
    ]
    assert not any(
        "CRITICAL" in a
        for a in lint_draft_against_passages("熔指为 12 g/10min [d1|b1|p.1]。", passages_mfr)
    )
    assert any(
        "CRITICAL unit scale mismatch" in a
        for a in lint_draft_against_passages("熔指为 120 g/10min [d1|b1|p.1]。", passages_mfr)
    )

    # Resistivity Ω·m vs Ω·cm: 100x mismatch caught, exact conversion passes.
    passages_res = [
        {
            "doc_id": "d2",
            "block_id": "b2",
            "page_no": 1,
            "body_text": "Volume resistivity is 1e14 Ω·cm.",
        }
    ]
    assert any(
        "CRITICAL unit scale mismatch" in a
        for a in lint_draft_against_passages("体积电阻率 1e14 Ω·m [d2|b2|p.1]。", passages_res)
    )
    assert any(
        "CRITICAL unit scale mismatch" in a
        for a in lint_draft_against_passages("体积电阻率 1e14 Ohm*m [d2|b2|p.1]。", passages_res)
    )
    assert not any(
        "CRITICAL" in a
        for a in lint_draft_against_passages("体积电阻率 1e12 Ω⋅m [d2|b2|p.1]。", passages_res)
    )

    # Electrical: kV/mm == MV/m, kV vs V (1000x), and UL94 ratings are NOT voltages.
    passages_elec = [
        {
            "doc_id": "d3",
            "block_id": "b3",
            "page_no": 1,
            "body_text": (
                "Dielectric strength is 20 kV/mm, CTI test voltage 600 V, "
                "UL94 V-0 at 1.6 mm (also 5VA / 5VB / V-1 / V-2)."
            ),
        }
    ]
    draft_elec_ok = (
        "介电强度 20 MV/m，电压 0.6 kV，阻燃 UL94 V-0（1.6 mm，5VA）[d3|b3|p.1]。"
    )
    assert not any("CRITICAL" in a for a in lint_draft_against_passages(draft_elec_ok, passages_elec))
    assert any(
        "CRITICAL unit scale mismatch" in a
        for a in lint_draft_against_passages("耐压为 600 kV [d3|b3|p.1]。", passages_elec)
    )
    # UL94 V-0 / V-1 / V-2 / 5VA must never collide with a voltage value like 0 V or 5 V.
    passages_ul = [
        {"doc_id": "d4", "block_id": "b4", "page_no": 1, "body_text": "Tested at 5 V supply."}
    ]
    alerts_ul = lint_draft_against_passages("UL94 1.6 mm V-0, V-1, V-2, 5VA, 5VB [d4|b4|p.1]。", passages_ul)
    assert not any("CRITICAL" in a for a in alerts_ul)


def test_linter_temperature_kelvin_vs_celsius_and_affine_exemption() -> None:
    passages_temp = [
        {"doc_id": "d1", "block_id": "b1", "page_no": 1, "body_text": "Tested at 23 °C."}
    ]
    # 23 K (-250.15 °C) vs 23 °C MUST raise CRITICAL.
    alerts_k_err = lint_draft_against_passages("测试温度 23 K [d1|b1|p.1]。", passages_temp)
    assert any("CRITICAL unit scale mismatch" in a for a in alerts_k_err)

    # 23 °F (-5 °C) vs 23 °C MUST raise CRITICAL.
    alerts_f_err = lint_draft_against_passages("测试温度 23 °F [d1|b1|p.1]。", passages_temp)
    assert any("CRITICAL unit scale mismatch" in a for a in alerts_f_err)

    # 296.15 K == 23 °C MUST pass cleanly.
    alerts_k_ok = lint_draft_against_passages("测试温度 296.15 K [d1|b1|p.1]。", passages_temp)
    assert not any("CRITICAL" in a for a in alerts_k_ok)

    # Affine scale 23 °C vs 230 °C remains exempt from 10x scale mismatch.
    alerts_affine = lint_draft_against_passages("加工温度 230 °C [d1|b1|p.1]。", passages_temp)
    assert not any("CRITICAL" in a for a in alerts_affine)

    # 0 K vs 0 °C MUST raise CRITICAL; -40 °F == -40 °C passes.
    passages_zero = [
        {"doc_id": "d2", "block_id": "b2", "page_no": 1, "body_text": "Reference 0 °C and -40 °C."}
    ]
    assert any(
        "CRITICAL unit scale mismatch" in a
        for a in lint_draft_against_passages("参考温度 0 K [d2|b2|p.1]。", passages_zero)
    )
    assert any(
        "CRITICAL unit scale mismatch" in a
        for a in lint_draft_against_passages("低温 -40 K [d2|b2|p.1]。", passages_zero)
    )
    assert not any(
        "CRITICAL" in a
        for a in lint_draft_against_passages("低温 -40 °F，冰点 273.15 K [d2|b2|p.1]。", passages_zero)
    )

    # ppm/K, W/(m·K), and K-value must NOT trigger Kelvin temperature alerts.
    passages_non_k = [
        {
            "doc_id": "d3",
            "block_id": "b3",
            "page_no": 1,
            "body_text": "CTE 50 ppm/K, thermal conductivity 0.25 W/(m·K), tested at 23 °C.",
        }
    ]
    draft_non_k = "CTE 50 ppm/K，导热 0.25 W/(m·K)，PVC 65 K-value，测试温度 23 °C [d3|b3|p.1]。"
    assert not any("CRITICAL" in a for a in lint_draft_against_passages(draft_non_k, passages_non_k))


def test_linter_non_ascii_temperature_ranges_not_negated() -> None:
    from polymer_kb.query.answerer import _extract_measurements

    for raw, expected_vals in [
        ("20℃-40℃", [20.0, 40.0]),
        ("20℃−40℃", [20.0, 40.0]),
        ("20℉-40℉", [20.0, 40.0]),
        ("20 °C-40 °C", [20.0, 40.0]),
    ]:
        meas = _extract_measurements(raw)
        assert [m.value for m in meas] == expected_vals, raw

    # Positive ranges in passage & draft must not trigger false negative-sign mismatches.
    passages_c = [
        {"doc_id": "d1", "block_id": "b1", "page_no": 1, "body_text": "使用温度 20℃-40℃。"}
    ]
    assert not any(
        "CRITICAL" in a
        for a in lint_draft_against_passages("适用范围 20℃−40℃（即 20 to 40 °C）[d1|b1|p.1]。", passages_c)
    )
    passages_f = [
        {"doc_id": "d2", "block_id": "b2", "page_no": 1, "body_text": "Operating 20℉-40℉."}
    ]
    assert not any(
        "CRITICAL" in a
        for a in lint_draft_against_passages("工作温度 -6.67 °C 至 4.44 °C [d2|b2|p.1]。", passages_f)
    )
    # Wrong negative sign on Kelvin/Celsius stays rejected.
    passages_neg = [
        {"doc_id": "d3", "block_id": "b3", "page_no": 1, "body_text": "20℃-40℃, -40℃."}
    ]
    assert any(
        "CRITICAL unit scale mismatch" in a
        for a in lint_draft_against_passages("温度 -40 K [d3|b3|p.1]。", passages_neg)
    )
    # Standalone leading negative temperature parses as -40.0 (not +40.0).
    assert [m.value for m in _extract_measurements("温度 -40 °C")] == [-40.0]
    assert [m.value for m in _extract_measurements("低温 -40℉")] == [-40.0]
    # Wrong positive range sign in passage "20℃-40℃" stays positive ([20, 40]).
    assert [m.value for m in _extract_measurements("20℃-40℃")] == [20.0, 40.0]


# ---------------------------------------------------------------------------
# 4. standards.py & intervals.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected_family", "expected_specimen"),
    [
        ("ASTM D638-22", "ASTM D638", None),
        ("ASTM D638-14", "ASTM D638", None),
        ("ASTM D638-22e1", "ASTM D638", None),
        ("ASTM D638-22a", "ASTM D638", None),
        ("ASTM D638-14 (2022)", "ASTM D638", None),
        ("ASTM D638-14(2022)e1", "ASTM D638", None),
        ("ASTM D790-17 Type I", "ASTM D790", "Type I"),
        ("ASTM D256-10e1", "ASTM D256", None),
        ("ASTM D638-1999", "ASTM D638", None),
        ("ASTM D638 Type I", "ASTM D638", "Type I"),
    ],
)
def test_normalize_astm_with_year_and_edition_suffixes(
    raw: str,
    expected_family: str,
    expected_specimen: str | None,
) -> None:
    result = normalize_test_standard(raw)
    assert result.family == expected_family
    assert result.specimen_code == expected_specimen


@pytest.mark.parametrize("raw", ["1e999", "-1e500", "+1e309"])
def test_parse_value_expression_rejects_plain_number_overflow(raw: str) -> None:
    assert issubclass(NumericOverflowError, InvalidIntervalError)
    with pytest.raises(NumericOverflowError, match="numeric overflow"):
        parse_value_expression(raw)


def test_parse_value_expression_keeps_finite_plain_numbers() -> None:
    assert parse_value_expression("123.45").raw_lower == 123.45
    assert parse_value_expression("1e14").raw_lower == 1e14
    assert parse_value_expression("-40").raw_lower == -40.0
    assert parse_value_expression("1e-999").raw_lower == 0.0
