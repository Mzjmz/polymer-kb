"""Unit tests for Wave 9B W9-05 glossary detox, query planner, and router intent signals."""

from __future__ import annotations

import inspect
import json
import logging
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import pytest

from polymer_kb.clients.dashscope import (
    CacheMissInOfflineModeError,
    NonZeroTemperatureError,
)
from polymer_kb.domain.bilingual import (
    POLYMER_BILINGUAL_GLOSSARY,
    SOFT_EXPANSION_GLOSSARY,
    STRICT_EN_ZH_GLOSSARY,
    STRICT_ZH_EN_GLOSSARY,
    QueryPlan,
    build_deterministic_query_plan,
    build_glossary_fallback_en_query,
    build_glossary_fallback_zh_query,
    dashscope_bilingual_query_rewriter,
    dashscope_query_planner,
    is_english_dominant,
    match_en_zh_glossary_terms,
    match_glossary_terms,
)
from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.query.router import (
    QueryIntentSignals,
    detect_query_intent_signals,
    route_query,
)


@dataclass(frozen=True)
class _FakeResponse:
    content: str
    parsed_json: Any = None


class _FakePlannerClient:
    """Fake DashScope client supporting ``enable_thinking``."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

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
    ) -> _FakeResponse:
        call = {
            "content_hash": content_hash,
            "messages": list(messages),
            "model_id": model_id,
            "prompt_version": prompt_version,
            "schema_version": schema_version,
            "temperature": temperature,
            "response_format": response_format,
            "max_tokens": max_tokens,
            "enable_thinking": enable_thinking,
        }
        with self._lock:
            self.calls.append(call)
        return self._handler(call)


class _LegacyNoThinkingClient:
    """Fake client whose ``extract_structured`` does NOT accept ``enable_thinking``."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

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
    ) -> _FakeResponse:
        call = {
            "content_hash": content_hash,
            "messages": list(messages),
            "model_id": model_id,
            "prompt_version": prompt_version,
            "schema_version": schema_version,
            "temperature": temperature,
            "response_format": response_format,
            "max_tokens": max_tokens,
        }
        self.calls.append(call)
        return self._handler(call)


# ---------------------------------------------------------------------------
# Part 1: Glossary detox & Level-1 / Level-2 split
# ---------------------------------------------------------------------------


def test_glossary_split_and_detox_strict_mappings() -> None:
    assert POLYMER_BILINGUAL_GLOSSARY == STRICT_ZH_EN_GLOSSARY
    zh_map = dict(STRICT_ZH_EN_GLOSSARY)
    en_map = dict(STRICT_EN_ZH_GLOSSARY)
    soft_map = dict(SOFT_EXPANSION_GLOSSARY)

    # No toxic speculative chemical hallucinations in Level-1 strict glossary.
    assert zh_map["含磷阻燃剂"] == ("phosphorus-containing flame retardant",)
    assert "DOPO" not in " ".join(zh_map["含磷阻燃剂"])
    assert "DOPO" not in " ".join(zh_map["含磷聚合物"])

    assert zh_map["相容剂"] == ("compatibilizer",)
    assert "maleic anhydride" not in " ".join(zh_map["相容剂"]).lower()

    assert zh_map["环氧丙烷"] == ("propylene oxide",)
    assert "epoxy" not in " ".join(zh_map["环氧丙烷"]).lower()
    assert "EP" not in zh_map["环氧丙烷"]

    assert zh_map["气相色谱"] == ("gas chromatography", "GC")
    assert "gas-phase" not in " ".join(zh_map["气相色谱"]).lower()
    assert "gas-phase flame retardancy" in zh_map["气相阻燃"]

    # Level-2 soft expansion keeps broad related keywords strictly separate.
    assert "organophosphorus" in soft_map["含磷阻燃剂"]
    assert "phosphinate" in soft_map["含磷阻燃剂"]
    assert "phosphate" in soft_map["含磷阻燃剂"]

    # EN -> ZH reverse glossary detoxed symmetrically.
    assert en_map["propylene oxide"] == ("环氧丙烷",)
    assert en_map["gas chromatography"] == ("气相色谱",)
    assert en_map["phosphorus-containing flame retardant"] == ("含磷阻燃剂",)
    assert en_map["compatibilizer"] == ("相容剂",)


def test_glossary_fallback_detox_on_queries_and_must_use_terms() -> None:
    q_phosphorus = "含磷阻燃剂与相容剂对材料热稳定性的影响"
    en_fallback = build_glossary_fallback_en_query(q_phosphorus)
    assert en_fallback is not None
    assert "phosphorus-containing flame retardant" in en_fallback
    assert "compatibilizer" in en_fallback
    assert "DOPO" not in en_fallback
    assert "maleic anhydride" not in en_fallback.lower()

    q_gc = "使用气相色谱分析热分解产物"
    en_gc = build_glossary_fallback_en_query(q_gc)
    assert en_gc is not None
    assert "gas chromatography" in en_gc
    assert "GC" in en_gc
    assert "gas-phase" not in en_gc.lower()

    q_po = "环氧丙烷开环聚合反应"
    en_po = build_glossary_fallback_en_query(q_po)
    assert en_po is not None
    assert "propylene oxide" in en_po
    assert "epoxy" not in en_po.lower()
    assert "EP" not in en_po.split()

    q_gp = "气相阻燃机理研究"
    en_gp = build_glossary_fallback_en_query(q_gp)
    assert en_gp is not None
    assert "gas-phase flame retardant mechanism" in en_gp

    # Backward-compatible rewriter must NOT put DOPO or maleic anhydride into must_use_terms.
    captured_payloads: list[dict[str, Any]] = []

    def handler(call: dict[str, Any]) -> _FakeResponse:
        captured_payloads.append(json.loads(call["messages"][1]["content"]))
        return _FakeResponse(
            content='{"en_query": "phosphorus-containing flame retardant compatibilizer thermal stability"}',
            parsed_json={
                "en_query": "phosphorus-containing flame retardant compatibilizer thermal stability"
            },
        )

    rewriter = dashscope_bilingual_query_rewriter(_FakePlannerClient(handler))  # type: ignore[arg-type]
    rewriter(q_phosphorus)
    must_use_str = " ".join(captured_payloads[0]["must_use_terms"])
    assert "DOPO" not in must_use_str
    assert "maleic anhydride" not in must_use_str.lower()
    assert "phosphorus-containing flame retardant" in must_use_str
    assert "compatibilizer" in must_use_str


@pytest.mark.parametrize(
    ("zh_term", "en_term"),
    [
        ("聚偏氟乙烯", "PVDF"),
        ("聚二甲基硅氧烷", "PDMS"),
        ("聚对苯二甲酸-己二酸丁二醇酯", "PBAT"),
        ("聚砜", "PSU"),
        ("聚苯砜", "PPSU"),
        ("聚醚砜", "PES"),
        ("聚醚酰亚胺", "PEI"),
        ("聚苯硫醚", "PPS"),
        ("聚醚醚酮", "PEEK"),
        ("聚四氟乙烯", "PTFE"),
        ("聚乳酸", "PLA"),
        ("聚丁二酸丁二醇酯", "PBS"),
        ("聚甲醛", "POM"),
        ("聚对苯二甲酸丁二醇酯", "PBT"),
        ("聚对苯二甲酸乙二醇酯", "PET"),
        ("聚甲基丙烯酸甲酯", "PMMA"),
        ("聚碳酸酯", "PC"),
        ("聚酰胺6", "PA6"),
        ("聚酰胺66", "PA66"),
        ("聚丙烯", "PP"),
        ("聚乙烯", "PE"),
        ("高密度聚乙烯", "HDPE"),
        ("超高分子量聚乙烯", "UHMWPE"),
        ("环氧树脂", "EP"),
        ("聚酰亚胺", "PI"),
    ],
)
def test_mainstream_polymers_present_bidirectionally(zh_term: str, en_term: str) -> None:
    zh_matched = dict(match_glossary_terms(zh_term))
    assert zh_term in zh_matched
    assert en_term in zh_matched[zh_term]

    en_matched = dict(match_en_zh_glossary_terms(en_term))
    assert en_term in en_matched
    assert zh_term in en_matched[en_term]


@pytest.mark.parametrize(
    ("en_phrase", "expected_zh"),
    [
        ("self-healing", "自修复"),
        ("microcapsule", "微胶囊"),
        ("carbon fiber", "碳纤维"),
        ("glass fiber", "玻璃纤维"),
        ("aramid fiber", "芳纶纤维"),
        ("recycled", "回收"),
        ("flame retardant", "阻燃"),
        ("flame retardancy", "阻燃性"),
        ("mechanism", "机理"),
        ("char formation", "成炭"),
        ("interfacial adhesion", "界面结合"),
        ("toughening", "增韧"),
        ("crystallization", "结晶"),
        ("thermal stability", "热稳定性"),
        ("degradation", "降解"),
        ("compatibilizer", "相容剂"),
        ("gravimetric method", "称重法"),
        ("extrusion", "挤出"),
        ("injection molding", "注塑成型"),
        ("twin-screw", "双螺杆"),
        ("glass transition temperature", "玻璃化转变温度"),
        ("heat deflection temperature", "热变形温度"),
        ("tensile strength", "拉伸强度"),
        ("impact strength", "冲击强度"),
        ("flexural modulus", "弯曲模量"),
        ("dielectric constant", "介电常数"),
        ("limiting oxygen index", "氧指数"),
        ("heat release rate", "热释放速率"),
    ],
)
def test_en_to_zh_methods_and_mechanisms_symmetry(en_phrase: str, expected_zh: str) -> None:
    zh_out = build_glossary_fallback_zh_query(en_phrase)
    assert expected_zh in zh_out, f"expected {expected_zh!r} in {zh_out!r} for {en_phrase!r}"


def test_is_english_dominant_and_en_to_zh_microcapsule_query() -> None:
    assert is_english_dominant("How is microcapsule content calculated in self-healing carbon fiber epoxy composites?")
    assert is_english_dominant("PA66/GF30")
    assert not is_english_dominant("")
    assert not is_english_dominant("   ")
    assert not is_english_dominant("123456")
    assert not is_english_dominant("环氧树脂阻燃机理")
    assert not is_english_dominant("PBOZ-DOPO阻燃")

    en_q = "How is microcapsule content calculated in self-healing carbon fiber epoxy composites?"
    zh_q = build_glossary_fallback_zh_query(en_q)
    for term in ("自修复", "微胶囊", "碳纤维", "环氧树脂"):
        assert term in zh_q, f"missing {term!r} in {zh_q!r}"

    # Short lowercase citation/words must NOT false-trigger uppercase polymer acronyms.
    assert build_glossary_fallback_zh_query("See pp. 12-18 and abs values with pi factor") == ""

    # Uppercase polymer acronyms & grades are preserved.
    zh_with_grade = build_glossary_fallback_zh_query("PA66 Zytel 70G33L tensile strength UL94 V-0")
    assert "聚酰胺66" in zh_with_grade
    assert "拉伸强度" in zh_with_grade
    assert "70G33L" in zh_with_grade
    assert "UL94" in zh_with_grade
    assert "V-0" in zh_with_grade


# ---------------------------------------------------------------------------
# Part 2: Deterministic & single-pass LLM QueryPlanner
# ---------------------------------------------------------------------------


def test_deterministic_query_plan_zh_en_and_comparison() -> None:
    en_q = "How is microcapsule content calculated in self-healing carbon fiber epoxy composites?"
    en_plan = build_deterministic_query_plan(en_q)
    assert isinstance(en_plan, QueryPlan)
    assert en_plan.query_lang == "en"
    assert en_plan.en_query == en_q
    assert en_plan.used_fallback is True
    assert en_plan.model_id is None
    for term in ("自修复", "微胶囊", "碳纤维", "环氧树脂"):
        assert term in en_plan.zh_query
    assert "EPOXY" in en_plan.soft_families
    assert all(f in POLYMER_FAMILIES and f != "MULTI" for f in en_plan.soft_families)

    # ZH query with Level-1 vs Level-2 separation.
    zh_q = "含磷阻燃剂在聚碳酸酯中的阻燃机理"
    zh_plan = build_deterministic_query_plan(zh_q)
    assert zh_plan.query_lang == "zh"
    assert zh_plan.zh_query == zh_q
    assert "phosphorus-containing flame retardant" in zh_plan.en_query
    assert "DOPO" not in zh_plan.en_query
    assert "organophosphorus" in zh_plan.lexical_synonyms

    # Comparison query produces sub_queries <= 3.
    cmp_q = "对比 PC 和 PA66 的阻燃机理"
    cmp_plan = build_deterministic_query_plan(cmp_q)
    assert cmp_plan.intent == "comparison"
    assert cmp_plan.soft_families == ("PC", "PA66")
    assert len(cmp_plan.sub_queries) == 2
    assert any("PC" in sq and "阻燃机理" in sq for sq in cmp_plan.sub_queries)
    assert any("PA66" in sq and "阻燃机理" in sq for sq in cmp_plan.sub_queries)


def test_dashscope_query_planner_defaults_enable_thinking_and_validation() -> None:
    params = inspect.signature(dashscope_query_planner).parameters
    assert params["model_id"].default == "deepseek-v4.1-flash"
    assert params["fallback_model_id"].default == "qwen-flash"
    assert params["timeout_s"].default == 3.0
    assert params["max_cache_size"].default == 512

    def handler(call: dict[str, Any]) -> _FakeResponse:
        assert call["model_id"] == "deepseek-v4.1-flash"
        assert call["enable_thinking"] is False
        assert call["temperature"] == 0.0
        assert call["response_format"] == {"type": "json_object"}
        assert call["max_tokens"] == 320
        payload = {
            "query_lang": "zh",
            "intent": "comparison",
            "standalone_query": "对比 PC、PA66 和 PEEK 的阻燃机理",
            "zh_query": "PC PA66 PEEK 阻燃机理 对比",
            "en_query": "PC PA66 PEEK flame retardant mechanism comparison",
            "sub_queries": ["PC 阻燃机理", "PA66 阻燃机理", "PEEK 阻燃机理", "EXTRA 4TH DROP"],
            "soft_families": ["pc", "PA66", "INVALID_RESIN", "MULTI", "PEEK", "PC"],
            "soft_entities": ["UL94", "V-0", "ul94"],
            "lexical_synonyms": ["fire retardancy", "char formation"],
        }
        return _FakeResponse(content=json.dumps(payload), parsed_json=payload)

    client = _FakePlannerClient(handler)
    planner = dashscope_query_planner(client)  # type: ignore[arg-type]

    history = [
        {"role": "user", "content": "介绍一下工程塑料的阻燃性能"},
        {"role": "assistant", "content": "PC 和 PA66 是常见工程塑料。"},
    ]
    plan = planner("对比这三种材料的阻燃机理", conversation_history=history)
    assert plan.used_fallback is False
    assert plan.model_id == "deepseek-v4.1-flash"
    assert plan.intent == "comparison"
    assert plan.query_lang == "zh"
    # sub_queries capped at <= 3
    assert len(plan.sub_queries) == 3
    assert "EXTRA 4TH DROP" not in plan.sub_queries
    # soft_families strictly filtered to POLYMER_FAMILIES (excluding MULTI)
    assert plan.soft_families == ("PC", "PA66", "PEEK")
    assert plan.soft_entities == ("UL94", "V-0")
    assert plan.lexical_synonyms == ("fire retardancy", "char formation")

    # Conversation history was sent to the LLM.
    user_payload = json.loads(client.calls[0]["messages"][1]["content"])
    assert len(user_payload["conversation_history"]) == 2

    # Same query + history hits RAM LRU cache.
    cached = planner("对比这三种材料的阻燃机理", conversation_history=history)
    assert cached == plan
    assert len(client.calls) == 1

    # Different history invalidates cache key.
    other_history = [{"role": "user", "content": "另一种上下文"}]
    planner("对比这三种材料的阻燃机理", conversation_history=other_history)
    assert len(client.calls) == 2


def test_dashscope_query_planner_legacy_client_without_enable_thinking() -> None:
    def handler(_call: dict[str, Any]) -> _FakeResponse:
        payload = {
            "query_lang": "en",
            "intent": "mechanism",
            "standalone_query": "self-healing epoxy microcapsule",
            "zh_query": "自修复 微胶囊 环氧树脂",
            "en_query": "self-healing epoxy microcapsule",
            "sub_queries": [],
            "soft_families": ["EPOXY"],
            "soft_entities": ["microcapsule"],
            "lexical_synonyms": [],
        }
        return _FakeResponse(content=json.dumps(payload), parsed_json=payload)

    legacy_client = _LegacyNoThinkingClient(handler)
    planner = dashscope_query_planner(legacy_client)  # type: ignore[arg-type]
    plan = planner("self-healing epoxy microcapsule")
    assert plan.used_fallback is False
    assert plan.zh_query == "自修复 微胶囊 环氧树脂"
    assert len(legacy_client.calls) == 1


def test_dashscope_query_planner_fallback_to_qwen_flash_and_deterministic(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "sk-TOP_SECRET_999"

    # Case 1: primary fails fast -> falls back to qwen-flash (enable_thinking=None).
    def primary_fails(call: dict[str, Any]) -> _FakeResponse:
        if call["model_id"] == "deepseek-v4.1-flash":
            assert call["enable_thinking"] is False
            raise RuntimeError(f"404 secret={secret}")
        assert call["model_id"] == "qwen-flash"
        assert call["enable_thinking"] is None
        payload = {
            "query_lang": "en",
            "intent": "mechanism",
            "standalone_query": "microcapsule content self-healing carbon fiber epoxy",
            "zh_query": "自修复 碳纤维 环氧树脂 微胶囊含量 计算",
            "en_query": "microcapsule content self-healing carbon fiber epoxy",
            "sub_queries": [],
            "soft_families": ["EPOXY"],
            "soft_entities": ["carbon fiber", "microcapsule"],
            "lexical_synonyms": ["self-repair"],
        }
        return _FakeResponse(content=json.dumps(payload), parsed_json=payload)

    client1 = _FakePlannerClient(primary_fails)
    planner1 = dashscope_query_planner(client1)  # type: ignore[arg-type]
    with caplog.at_level(logging.WARNING, logger="polymer_kb.domain.bilingual"):
        plan1 = planner1("How is microcapsule content calculated in self-healing carbon fiber epoxy composites?")

    assert plan1.used_fallback is False
    assert plan1.model_id == "qwen-flash"
    assert [c["model_id"] for c in client1.calls] == ["deepseek-v4.1-flash", "qwen-flash"]
    assert secret not in caplog.text

    # Case 2: both models return invalid JSON -> deterministic plan (used_fallback=True).
    client2 = _FakePlannerClient(lambda _c: _FakeResponse(content="not json", parsed_json=None))
    planner2 = dashscope_query_planner(client2)  # type: ignore[arg-type]
    plan2 = planner2("对比 PC 和 PA66 的阻燃机理")
    assert plan2.used_fallback is True
    assert plan2.model_id is None
    assert plan2.intent == "comparison"
    assert plan2.soft_families == ("PC", "PA66")
    assert len(plan2.sub_queries) == 2


def test_dashscope_query_planner_hard_timeout_does_not_hang() -> None:
    release = threading.Event()

    def slow_handler(_call: dict[str, Any]) -> _FakeResponse:
        # Simulate a hung upstream DashScope request that would block for 5s.
        release.wait(timeout=5.0)
        return _FakeResponse(
            content='{"zh_query": "late", "en_query": "late"}',
            parsed_json={"zh_query": "late", "en_query": "late"},
        )

    client = _FakePlannerClient(slow_handler)
    planner = dashscope_query_planner(client, timeout_s=0.15)  # type: ignore[arg-type]

    start = time.monotonic()
    plan = planner("对比 PC 和 PA66 的阻燃机理")
    elapsed = time.monotonic() - start
    release.set()

    assert elapsed < 1.0, f"planner hung for {elapsed:.2f}s despite timeout_s=0.15"
    assert plan.used_fallback is True
    assert plan.model_id is None
    assert plan.soft_families == ("PC", "PA66")
    assert plan.intent == "comparison"


def test_dashscope_query_planner_auto_disables_thinking_for_qwen3() -> None:
    def handler(call: dict[str, Any]) -> _FakeResponse:
        assert call["enable_thinking"] is False
        payload = {
            "query_lang": "zh",
            "intent": "mechanism",
            "standalone_query": "环氧树脂阻燃机理",
            "zh_query": "环氧树脂阻燃机理",
            "en_query": "epoxy resin flame retardant mechanism",
        }
        return _FakeResponse(content=json.dumps(payload), parsed_json=payload)

    client = _FakePlannerClient(handler)
    planner = dashscope_query_planner(client, model_id="qwen3.5-flash", fallback_model_id=None)  # type: ignore[arg-type]
    plan = planner("环氧树脂阻燃机理")
    assert plan.used_fallback is False
    assert plan.model_id == "qwen3.5-flash"


# ---------------------------------------------------------------------------
# Part 3: Router intent, comparison, family boundary & exact-code signals
# ---------------------------------------------------------------------------


def test_router_intent_signals_comparison_and_multi_family() -> None:
    sig_zh = detect_query_intent_signals("对比 PC 和 PA66 的阻燃机理")
    assert isinstance(sig_zh, QueryIntentSignals)
    assert sig_zh.is_comparison is True
    assert sig_zh.comparison_targets == ("PC", "PA66")
    assert sig_zh.soft_families == ("PC", "PA66")
    assert sig_zh.has_exact_code is False
    assert sig_zh.suggested_intent == "comparison"

    sig_en = detect_query_intent_signals("Compare the thermal stability of PEEK vs PSU and PVDF")
    assert sig_en.is_comparison is True
    assert sig_en.soft_families == ("PEEK", "PSU", "PVDF")
    assert sig_en.comparison_targets[:3] == ("PEEK", "PSU", "PVDF")
    assert sig_en.suggested_intent == "comparison"


def test_router_intent_signals_word_boundaries_no_false_collisions() -> None:
    sig_cite = detect_query_intent_signals("See pp. 12-18 and pS results from 2025 studies")
    assert sig_cite.soft_families == ()
    assert sig_cite.has_exact_code is False
    assert sig_cite.is_comparison is False

    # Propylene oxide (环氧丙烷) must NOT false-trigger EPOXY.
    sig_po = detect_query_intent_signals("环氧丙烷开环反应动力学")
    assert "EPOXY" not in sig_po.soft_families

    # PPS / PPO must NOT false-trigger PP; PEEK / PET / PES must NOT false-trigger PE.
    sig_peek = detect_query_intent_signals("PEEK and PET thermal behavior")
    assert sig_peek.soft_families == ("PEEK", "PET")
    assert "PE" not in sig_peek.soft_families


def test_router_intent_signals_exact_code_and_modes_unchanged() -> None:
    sig_grade = detect_query_intent_signals("Zytel 70G33L 的拉伸强度是多少")
    assert sig_grade.has_exact_code is True
    assert sig_grade.suggested_intent == "lookup"

    sig_std = detect_query_intent_signals("按 ASTM D638 测试 PA66 拉伸强度")
    assert sig_std.has_exact_code is True
    assert sig_std.soft_families == ("PA66",)

    sig_ul = detect_query_intent_signals("筛选 UL94 V-0 的 PA66 牌号")
    assert sig_ul.has_exact_code is True
    assert sig_ul.suggested_intent == "screening"

    sig_hybrid = detect_query_intent_signals("筛选拉伸强度 >= 150 MPa 的 PA66 牌号并解释原因")
    assert sig_hybrid.suggested_intent == "hybrid"

    # Existing route_query behavior stays 100% intact.
    assert route_query("对比 PC 和 PA66 的阻燃机理").mode == "B"
    assert route_query("筛选拉伸强度 >= 150 MPa 的 PA66 牌号并解释原因").mode == "C"
    assert route_query("Zytel 70G33L 的拉伸强度是多少").mode == "A"


# ---------------------------------------------------------------------------
# Part 4: Adversarial review regression tests (P1-3..P1-8, P2-5..P2-9)
# ---------------------------------------------------------------------------


def test_p1_3_planner_passes_timeout_and_max_retries_and_skips_fallback_on_low_budget() -> None:
    captured_calls: list[dict[str, Any]] = []

    class _TimeoutAwareClient:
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
        ) -> _FakeResponse:
            captured_calls.append(
                {
                    "model_id": model_id,
                    "timeout": timeout,
                    "max_retries": max_retries,
                    "enable_thinking": enable_thinking,
                }
            )
            if model_id == "deepseek-v4.1-flash":
                # Simulate fast failure when budget is too tiny for fallback (< 0.35s).
                raise RuntimeError("fast failure")
            payload = {
                "query_lang": "zh",
                "intent": "mechanism",
                "zh_query": "环氧树脂阻燃机理",
                "en_query": "epoxy resin flame retardant mechanism",
            }
            return _FakeResponse(content=json.dumps(payload), parsed_json=payload)

    # With budget 0.25s (< 0.35s min fallback budget), fallback model MUST NOT be invoked.
    planner_tight = dashscope_query_planner(_TimeoutAwareClient(), timeout_s=0.25)  # type: ignore[arg-type]
    plan_tight = planner_tight("环氧树脂阻燃机理")
    assert plan_tight.used_fallback is True
    assert len(captured_calls) == 1
    assert captured_calls[0]["max_retries"] == 0
    assert captured_calls[0]["timeout"] is not None
    assert 0.0 < captured_calls[0]["timeout"] <= 0.25

    # With budget 3.0s, fallback IS invoked with bounded remaining timeout and max_retries=0.
    captured_calls.clear()
    planner_ok = dashscope_query_planner(_TimeoutAwareClient(), timeout_s=3.0)  # type: ignore[arg-type]
    plan_ok = planner_ok("环氧树脂阻燃机理")
    assert plan_ok.used_fallback is False
    assert plan_ok.model_id == "qwen-flash"
    assert [c["model_id"] for c in captured_calls] == ["deepseek-v4.1-flash", "qwen-flash"]
    assert all(c["max_retries"] == 0 for c in captured_calls)
    assert all(isinstance(c["timeout"], float) and 0.0 < c["timeout"] <= 3.0 for c in captured_calls)


def test_p1_4_planner_reraises_offline_cache_miss_and_nonzero_temp() -> None:
    client_miss = _FakePlannerClient(
        lambda _c: (_ for _ in ()).throw(CacheMissInOfflineModeError("offline miss"))
    )
    planner_miss = dashscope_query_planner(client_miss)  # type: ignore[arg-type]
    with pytest.raises(CacheMissInOfflineModeError):
        planner_miss("环氧树脂阻燃机理")

    client_temp = _FakePlannerClient(
        lambda _c: (_ for _ in ()).throw(NonZeroTemperatureError("non-zero temp"))
    )
    planner_temp = dashscope_query_planner(client_temp)  # type: ignore[arg-type]
    with pytest.raises(NonZeroTemperatureError):
        planner_temp("环氧树脂阻燃机理")


def test_p1_5_has_exact_code_rejects_ordinary_numbers_and_keeps_codes() -> None:
    # Ordinary numeric measurements / process conditions must NOT trigger exact-code boost.
    assert detect_query_intent_signals("在 150 MPa 条件下 PA66 的拉伸强度").has_exact_code is False
    assert detect_query_intent_signals("添加 20 wt% 玻纤后弯曲模量是多少").has_exact_code is False
    assert detect_query_intent_signals("在 120 °C 退火 30 min 后的结晶机理").has_exact_code is False

    # Concrete grades, standards, ratings, and sample codes MUST trigger exact-code boost.
    assert detect_query_intent_signals("Zytel 70G33L 的拉伸强度是多少").has_exact_code is True
    assert detect_query_intent_signals("Ultramid A3WG6 弯曲模量").has_exact_code is True
    assert detect_query_intent_signals("ISO 527 拉伸测试").has_exact_code is True
    assert detect_query_intent_signals("ASTM D638 测试 PA66").has_exact_code is True
    assert detect_query_intent_signals("m_MC1 的热稳定性").has_exact_code is True
    assert detect_query_intent_signals("Hb-Si@MAH 的阻燃机理").has_exact_code is True


def test_p1_6_comparison_false_positives_guarded() -> None:
    sig_high = detect_query_intent_signals("PA66 的吸水率比较高，为什么？")
    assert sig_high.is_comparison is False
    assert sig_high.suggested_intent == "mechanism"

    sig_ctrl = detect_query_intent_signals("对照组的拉伸强度是多少？")
    assert sig_ctrl.is_comparison is False
    assert sig_ctrl.suggested_intent == "lookup"

    # Real comparison using "比较 ... 和 ... 差异" MUST still trigger.
    sig_real = detect_query_intent_signals("比较 PC 和 PA66 的阻燃机理差异")
    assert sig_real.is_comparison is True
    assert sig_real.suggested_intent == "comparison"


def test_p1_7_extended_glossary_and_epoxy_family_detox() -> None:
    en_eo = build_glossary_fallback_en_query("环氧乙烷开环反应")
    assert en_eo is not None and "ethylene oxide" in en_eo
    assert "epoxy" not in en_eo.lower() and "EP" not in en_eo.split()

    en_ech = build_glossary_fallback_en_query("环氧氯丙烷合成路径")
    assert en_ech is not None and "epichlorohydrin" in en_ech
    assert "epoxy" not in en_ech.lower()

    en_eso = build_glossary_fallback_en_query("环氧大豆油增韧效果")
    assert en_eso is not None and "epoxidized soybean oil" in en_eso
    assert "epoxy" not in en_eso.lower()

    for zh_silica in ("气相二氧化硅填充体系", "气相白炭黑分散性"):
        en_s = build_glossary_fallback_en_query(zh_silica)
        assert en_s is not None and "fumed silica" in en_s
        assert "gas-phase" not in en_s.lower()

    # Router soft_families must NOT emit EPOXY for monomers/epoxidation terms.
    for non_epoxy in ("环氧乙烷开环反应", "环氧氯丙烷合成", "环氧大豆油增塑剂", "环氧化反应"):
        assert "EPOXY" not in detect_query_intent_signals(non_epoxy).soft_families
    assert "EPOXY" in detect_query_intent_signals("环氧树脂基复合材料").soft_families


def test_p1_8_clean_comparison_targets_and_en_sub_queries() -> None:
    # Grade spans must not duplicate trailing alphanumeric code ("A3WG6").
    sig_grades = detect_query_intent_signals("Compare Zytel 70G33L and Ultramid A3WG6")
    assert sig_grades.comparison_targets == ("Zytel 70G33L", "Ultramid A3WG6")

    # Lowercase English hyphenated adjectives must not pollute targets.
    sig_adj = detect_query_intent_signals("Compare flame-retardant high-temperature PA66 vs PEEK")
    assert "flame-retardant" not in sig_adj.comparison_targets
    assert "high-temperature" not in sig_adj.comparison_targets
    assert sig_adj.comparison_targets == ("PA66", "PEEK")

    # Specific subtypes suppress redundant parent family in comparison_targets.
    sig_sub = detect_query_intent_signals("Compare HDPE and PP thermal stability")
    assert "HDPE" in sig_sub.comparison_targets
    assert "PE" not in sig_sub.comparison_targets

    sig_pes = detect_query_intent_signals("Compare polyethersulfone and PES vs PEEK")
    assert "PES" in sig_pes.comparison_targets
    assert "PSU" not in sig_pes.comparison_targets

    # EN deterministic sub_queries extract topic before "of".
    en_plan = build_deterministic_query_plan(
        "Compare the thermal stability of PEEK vs PSU and PVDF"
    )
    assert en_plan.sub_queries == (
        "PEEK thermal stability",
        "PSU thermal stability",
        "PVDF thermal stability",
    )


def test_p2_5_to_p2_9_hardening_fixes() -> None:
    # P2-5: reject Chinese-dominant en_query and fall back to deterministic en_query.
    def chinese_en_handler(_call: dict[str, Any]) -> _FakeResponse:
        payload = {
            "query_lang": "zh",
            "intent": "mechanism",
            "zh_query": "环氧树脂阻燃机理",
            "en_query": "这是中文而不是英文阻燃机理",
        }
        return _FakeResponse(content=json.dumps(payload), parsed_json=payload)

    planner_p25 = dashscope_query_planner(_FakePlannerClient(chinese_en_handler))  # type: ignore[arg-type]
    plan_p25 = planner_p25("环氧树脂阻燃机理")
    assert "epoxy resin" in plan_p25.en_query.lower()

    # P2-6: strip markdown code fences around JSON response.
    fenced = '```json\n{"query_lang": "zh", "intent": "mechanism", "zh_query": "环氧树脂", "en_query": "epoxy resin"}\n```'
    planner_p26 = dashscope_query_planner(
        _FakePlannerClient(lambda _c: _FakeResponse(content=fenced, parsed_json=None))  # type: ignore[arg-type]
    )
    plan_p26 = planner_p26("环氧树脂")
    assert plan_p26.used_fallback is False
    assert plan_p26.en_query == "epoxy resin"

    # P2-7: history digest distinguishes content past char 240 and ignores non-str content.
    client_p27 = _FakePlannerClient(
        lambda _c: _FakeResponse(
            content='{"query_lang": "zh", "intent": "mechanism", "zh_query": "环氧树脂", "en_query": "epoxy resin"}',
            parsed_json={
                "query_lang": "zh",
                "intent": "mechanism",
                "zh_query": "环氧树脂",
                "en_query": "epoxy resin",
            },
        )
    )
    planner_p27 = dashscope_query_planner(client_p27)  # type: ignore[arg-type]
    prefix = "A" * 300
    planner_p27("环氧树脂", conversation_history=[{"role": "user", "content": prefix + "ONE"}, {"role": "user", "content": 123}])
    planner_p27("环氧树脂", conversation_history=[{"role": "user", "content": prefix + "TWO"}])
    assert len(client_p27.calls) == 2

    # P2-8: invalid timeout_s rejected cleanly.
    for bad_timeout in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            dashscope_query_planner(client_p27, timeout_s=bad_timeout)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        dashscope_query_planner(client_p27, timeout_s=True)  # type: ignore[arg-type, arg-type]

    # P2-9: PBAT full name, uppercase "PP. 12-18" non-collision, and ABS Chinese full name first.
    assert "PBAT" in detect_query_intent_signals("polybutylene adipate terephthalate blend").soft_families
    assert "PP" not in detect_query_intent_signals("See PP. 12-18 for details").soft_families
    assert "PP" in detect_query_intent_signals("对比 PA66 和 PP.").soft_families
    assert dict(STRICT_EN_ZH_GLOSSARY)["ABS"][0] == "丙烯腈-丁二烯-苯乙烯共聚物"


def test_r2_p1_b_and_r2_p2_1_comparison_brands_years_and_zh_recall() -> None:
    # R2-P1-B: comparison words / families / years must not become fake brand targets,
    # and compound targets (PA66-GF30 / PA66-CF30) suppress bare parent PA66.
    sig_cmp = detect_query_intent_signals("Compare PA66-GF30 vs PA66-CF30")
    assert sig_cmp.is_comparison is True
    assert sig_cmp.comparison_targets == ("PA66-GF30", "PA66-CF30")
    plan_cmp = build_deterministic_query_plan("Compare PA66-GF30 vs PA66-CF30")
    assert len(plan_cmp.sub_queries) == 2
    assert all("Compare PA66-GF30" not in sq for sq in plan_cmp.sub_queries)
    assert all("vs PA66-CF30" not in sq for sq in plan_cmp.sub_queries)

    sig_years = detect_query_intent_signals("PA66 2024 vs 2025")
    assert sig_years.is_comparison is True
    assert "PA66 2024" not in sig_years.comparison_targets
    assert "vs 2025" not in sig_years.comparison_targets
    assert "2024" not in sig_years.comparison_targets
    assert "2025" not in sig_years.comparison_targets

    # R2-P2-1: Chinese 比较 recall (while keeping adverbial 比较高 and 对照组 excluded).
    for q in ("PA66 和 PC 比较哪个阻燃更好？", "PA66 与 PC 比较", "比较不同配方"):
        assert detect_query_intent_signals(q).is_comparison is True, f"expected True for {q!r}"
    assert detect_query_intent_signals("PA66 的吸水率比较高，为什么？").is_comparison is False
    assert detect_query_intent_signals("对照组的拉伸强度是多少？").is_comparison is False
