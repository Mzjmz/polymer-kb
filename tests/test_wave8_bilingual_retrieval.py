"""Offline unit tests for Wave 8 W8-02 bilingual retrieval and English metadata denoise."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import pytest

from polymer_kb.domain.bilingual import (
    POLYMER_BILINGUAL_GLOSSARY,
    build_glossary_fallback_en_query,
    cjk_ratio,
    dashscope_bilingual_query_rewriter,
    is_chinese_dominant,
    match_glossary_terms,
)
from polymer_kb.query.models import (
    CellCitation,
    ConditionBucketGroup,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)
from polymer_kb.query.retriever import (
    HybridRetriever,
    RetrievalConfig,
    extract_mechanism_subquery,
    is_literature_noise_hit,
)
from polymer_kb.sync.filter_builder import RetrievalFilter
from polymer_kb.sync.milvus_store import SearchHit


def _hit(**overrides: Any) -> SearchHit:
    data: dict[str, Any] = {
        "chunk_id": "blk-1",
        "score": 0.80,
        "chunk_kind": "parsed_chunk",
        "block_type": "text",
        "doc_id": "doc-1",
        "block_id": "blk-1",
        "doc_type": "PAPER",
        "polymer_family": "EP",
        "canonical_grade": "",
        "page_no": 1,
        "bbox_json": "[]",
        "trust_level": "model_extracted",
        "is_searchable": True,
        "scope_tag": "public",
        "header_context": "Results",
        "body_text": "Phosphorus-containing main-chain benzoxazine improves flame retardancy.",
        "footnote_text": "",
        "searchable_text": "Phosphorus-containing main-chain benzoxazine improves flame retardancy.",
        "exact_tokens": "",
        "channels": ("dense",),
    }
    data.update(overrides)
    return SearchHit(**data)


@dataclass(frozen=True)
class _FakeExtractionResponse:
    content: str
    parsed_json: Any = None


class _FakeDashScopeClient:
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
    ) -> _FakeExtractionResponse:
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


class _DualLangSpyIndex:
    """Returns different hit lists depending on whether query is Chinese-dominant."""

    def __init__(
        self,
        *,
        zh_hits: Sequence[SearchHit],
        en_hits: Sequence[SearchHit],
        delay_s: float = 0.0,
        conn: Any = None,
    ) -> None:
        self.zh_hits = list(zh_hits)
        self.en_hits = list(en_hits)
        self.delay_s = delay_s
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        if conn is not None:
            self._conn = conn

    def hybrid_search(self, query_text: str, **kwargs: Any) -> list[SearchHit]:
        with self._lock:
            self.calls.append(
                {
                    "query_text": query_text,
                    "thread": threading.get_ident(),
                    **kwargs,
                }
            )
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        chosen = self.zh_hits if is_chinese_dominant(query_text) else self.en_hits
        filt = kwargs.get("retrieval_filter")
        if isinstance(filt, RetrievalFilter) and filt.chunk_kinds is not None:
            allowed = set(filt.chunk_kinds)
            chosen = [h for h in chosen if h.chunk_kind in allowed]
        top_k = int(kwargs.get("top_k") or len(chosen) or 1)
        return list(chosen[:top_k])


def _gated_result() -> GatedQueryResult:
    conditions = ConditionEcho(condition_state="dry")
    fact = GatedPropertyFact(
        prop_id="prop-1",
        doc_id="doc-tds-1",
        doc_revision="v1",
        block_id="blk-tds-1",
        grade_id="grade-1",
        canonical_grade="Zytel 70G33L",
        polymer_family="PA66",
        property_category="mechanical",
        property_name_std="tensile_strength",
        value_role="typical",
        raw_value_str="185",
        raw_unit="MPa",
        value_relation="eq",
        si_lower=185.0,
        si_lower_inclusive=True,
        si_upper=185.0,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit="MPa",
        trust_level="expert_verified",
        review_status="approved",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=conditions,
        citation=CellCitation(doc_id="doc-tds-1", block_id="blk-tds-1", evidence_page=1),
    )
    return GatedQueryResult(
        abstained=False,
        abstention_reason=None,
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[fact],
        allowed_block_ids=[fact.block_id],
        buckets=[
            ConditionBucketGroup(
                grade_id=fact.grade_id,
                canonical_grade=fact.canonical_grade,
                property_name_std=fact.property_name_std,
                value_role_bucket="typical",
                conditions=conditions,
                facts=[fact],
                multi_source_values=False,
            )
        ],
    )


def _pa66_structured_query() -> MultiPropertyFilterQuery:
    return MultiPropertyFilterQuery(
        polymer_family="PA66",
        predicates=[
            PropertyPredicate(
                property_name_std="tensile_strength",
                comparator="gte",
                value_si=150.0,
            )
        ],
    )


# ---------------------------------------------------------------------------
# Part 1: bilingual.py tests
# ---------------------------------------------------------------------------


def test_cjk_ratio_and_is_chinese_dominant() -> None:
    assert cjk_ratio("") == 0.0
    assert cjk_ratio("   \t\n  ") == 0.0
    assert cjk_ratio("main-chain benzoxazine epoxy") == 0.0
    assert not is_chinese_dominant("main-chain benzoxazine epoxy")
    assert cjk_ratio("环氧树脂") == 1.0
    assert is_chinese_dominant("环氧树脂")
    # Short phrase (non_ws <= 20 and CJK >= 2) stays dominant even below 0.15 ratio
    short_mixed = "PBOZ-DOPO-MWCNT阻燃"
    assert len(short_mixed) <= 20
    assert cjk_ratio(short_mixed) < 0.15
    assert is_chinese_dominant(short_mixed)
    # Long English text with single incidental CJK char is not dominant
    long_en = "Main-chain benzoxazine flame retardant epoxy resin study 中"
    assert not is_chinese_dominant(long_en)


def test_glossary_longest_match_non_overlapping() -> None:
    assert len(POLYMER_BILINGUAL_GLOSSARY) >= 60
    q = "氨基化多壁碳纳米管与主链型苯并噁嗪在环氧树脂中的气相阻燃和凝聚相阻燃机理"
    matched_zh = [zh for zh, _en in match_glossary_terms(q)]
    assert "氨基化多壁碳纳米管" in matched_zh
    assert "多壁碳纳米管" not in matched_zh
    assert "碳纳米管" not in matched_zh
    assert "主链型苯并噁嗪" in matched_zh
    assert "苯并噁嗪" not in matched_zh
    assert "环氧树脂" in matched_zh
    assert "环氧" not in matched_zh
    assert "气相阻燃" in matched_zh
    assert "凝聚相阻燃机理" in matched_zh
    assert "凝聚相阻燃" not in matched_zh
    assert "阻燃机理" not in matched_zh


def test_build_glossary_fallback_en_query_preserves_ascii_and_caps_length() -> None:
    assert build_glossary_fallback_en_query("epoxy flame retardant mechanism") is None
    fallback = build_glossary_fallback_en_query(
        "Spartium junceum 与 PBOZ-DOPO、a-MWCNTs 在环氧树脂中的 UL94 V-0 气相与凝聚相阻燃机理"
    )
    assert fallback is not None
    assert "Spartium" in fallback
    assert "junceum" in fallback
    assert "PBOZ-DOPO" in fallback
    assert "a-MWCNTs" in fallback
    assert "UL94" in fallback
    assert "V-0" in fallback
    assert "epoxy resin" in fallback
    assert "gas-phase" in fallback
    assert "condensed-phase" in fallback
    assert "flame retardant mechanism" in fallback
    assert not is_chinese_dominant(fallback)
    assert len(fallback) <= 300

    # Pure unknown Chinese with no glossary matches returns None
    assert build_glossary_fallback_en_query("今天天气真不错") is None


def test_dashscope_rewriter_skips_english_and_caches_chinese() -> None:
    def handler(call: dict[str, Any]) -> _FakeExtractionResponse:
        assert call["temperature"] == 0.0
        assert call["response_format"] == {"type": "json_object"}
        assert call["max_tokens"] == 180
        payload = json.loads(call["messages"][1]["content"])
        assert any("main-chain benzoxazine" in t for t in payload["must_use_terms"])
        return _FakeExtractionResponse(
            content='{"en_query": "main-chain benzoxazine phosphorus epoxy gas-phase condensed-phase flame retardant mechanism"}',
            parsed_json={
                "en_query": "main-chain benzoxazine phosphorus epoxy gas-phase condensed-phase flame retardant mechanism"
            },
        )

    client = _FakeDashScopeClient(handler)
    rewriter = dashscope_bilingual_query_rewriter(client, cache_max_size=2)  # type: ignore[arg-type]

    # English query -> zero LLM calls
    assert rewriter("main-chain benzoxazine flame retardant mechanism") is None
    assert client.calls == []

    zh_query = "说明主链型苯并噁嗪含磷聚合物在环氧树脂中的气相与凝聚相阻燃机理"
    first = rewriter(zh_query)
    second = rewriter(zh_query)
    assert first == second
    assert first is not None and "main-chain benzoxazine" in first
    assert len(client.calls) == 1


def test_dashscope_rewriter_lru_eviction() -> None:
    client = _FakeDashScopeClient(
        lambda c: _FakeExtractionResponse(
            content='{"en_query": "epoxy flame retardant"}',
            parsed_json={"en_query": f"epoxy term {len(client.calls)}"},
        )
    )
    rewriter = dashscope_bilingual_query_rewriter(client, cache_max_size=2)  # type: ignore[arg-type]

    rewriter("环氧树脂阻燃")
    rewriter("聚碳酸酯阻燃")
    rewriter("环氧树脂阻燃")  # refreshes first
    rewriter("聚酰胺66阻燃")  # evicts second
    assert len(client.calls) == 3

    rewriter("环氧树脂阻燃")  # still cached
    assert len(client.calls) == 3
    rewriter("聚碳酸酯阻燃")  # evicted, triggers new call
    assert len(client.calls) == 4


@pytest.mark.parametrize(
    "bad_handler",
    [
        lambda _c: (_ for _ in ()).throw(RuntimeError("network timeout")),
        lambda _c: _FakeExtractionResponse(content="not json", parsed_json=None),
        lambda _c: _FakeExtractionResponse(content='{"en_query": ""}', parsed_json={"en_query": ""}),
        lambda _c: _FakeExtractionResponse(
            content='{"en_query": "依然是中文查询阻燃机理"}',
            parsed_json={"en_query": "依然是中文查询阻燃机理"},
        ),
        lambda _c: _FakeExtractionResponse(
            content=json.dumps({"en_query": "epoxy " * 80}),
            parsed_json={"en_query": "epoxy " * 80},
        ),
    ],
)
def test_dashscope_rewriter_degrades_to_glossary_fallback(bad_handler: Any) -> None:
    client = _FakeDashScopeClient(bad_handler)
    rewriter = dashscope_bilingual_query_rewriter(client)  # type: ignore[arg-type]
    zh_query = "主链型苯并噁嗪在环氧树脂中的气相阻燃机理"
    result = rewriter(zh_query)
    assert result == build_glossary_fallback_en_query(zh_query)
    assert result is not None
    assert "main-chain benzoxazine" in result
    assert "epoxy resin" in result


# ---------------------------------------------------------------------------
# Part 2: English metadata noise filter tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "Yiwen Wang, Qian Hu, Miaojia Ye, Xiaoyue Huang, Quankai Chen and Chuanqun Hu \\*",
        "John A. Smith 1, Jane Doe 2,* and Bob Lee 1",
        "Yiwen Wang1,2, Qian Hu1 and Chuanqun Hu1,*",
        "Yiwen Wang * and Chuanqun Hu *",
        "Academic Editor: Paul Joseph",
        "Editor: Jane Doe",
        "Citation: Wang, Y.; Hu, Q.; Main-Chain Benzoxazine Flame Retardancy in Epoxy Resins. Polymers 2026, 18, 123. https://doi.org/10.3390/polym18010123",
        "Citation: Wang, Y.; Hu, Q.; Main-Chain Benzoxazine Shows High Flame Retardancy. Polymers 2026, 18, 123.",
        "John Smith, Jane Doe and Bob Lee",
        "Y. Wang, Q. Hu, M. Ye",
        "Correspondence: huchuanqun@hbut.edu.cn; Tel.: +86-27-59750481",
        "Published: 15 January 2026",
        "Revised: 10 January 2026",
        "Available online 20 February 2026",
        "Article info: Received 1 December 2025",
        "Article history: Received 1 December 2025; Accepted 5 January 2026",
        "Keywords: main-chain benzoxazine; epoxy resin; flame retardancy",
        "Key words: polycarbonate, glass fiber, toughening",
        "Copyright © 2026 by the authors. Licensee MDPI, Basel, Switzerland.",
        "Open Access This article is distributed under the terms of the Creative Commons license.",
        "doi: 10.3390/polym18010123",
        "https://doi.org/10.1016/j.polymdegradstab.2026.110001",
        "Email: author@university.edu",
        "Polymers 2026, 18, 123",
        "Composites Part B 2025, 290, 112001",
    ],
)
def test_english_metadata_noise_blocked(body: str) -> None:
    hit = _hit(header_context="082_Polymers_2026_Main-Chain Benzoxazine", body_text=body)
    assert is_literature_noise_hit(hit) is True


@pytest.mark.parametrize(
    "body",
    [
        "Main-chain benzoxazine containing phosphorus improves the flame retardancy of epoxy resin via both gas-phase radical scavenging and condensed-phase compact char formation.",
        "Glass Fiber and Carbon Fiber",
        "Published studies show that PA66 composites with 30 wt% glass fiber exhibit higher tensile strength and modulus.",
        "The composite achieved a UL94 V-0 rating with a limiting oxygen index of 34.5% and a 62% reduction in PHRR.",
        "主链型苯并噁嗪含磷聚合物在环氧树脂固化过程中发生开环聚合，同时在燃烧时促进致密炭层形成并捕获气相自由基。",
        "Yiwen Wang, Qian Hu and Chuanqun Hu prepared the benzoxazine composite and tested its flame retardancy according to UL94.",
        "Open access to recycled PET mechanical datasets remains limited.",
        "Sodium Chloride, Calcium Carbonate, Magnesium Hydroxide",
        "Dimethyl Formamide, Tetrahydrofuran Acetate, Ethyl Acetate",
        "Tensile Testing, Flexural Testing, Dynamic Mechanical",
    ],
)
def test_substantive_prose_and_headings_not_blocked(body: str) -> None:
    hit = _hit(header_context="3.3. Flame-Retardant Mechanism", body_text=body)
    assert is_literature_noise_hit(hit) is False


def test_property_card_and_table_never_noise() -> None:
    card = _hit(chunk_kind="property_card", block_type="card", body_text="Academic Editor: X")
    table = _hit(chunk_kind="parsed_chunk", block_type="table", body_text="Citation: Y")
    assert is_literature_noise_hit(card) is False
    assert is_literature_noise_hit(table) is False


# ---------------------------------------------------------------------------
# Part 3: RetrievalConfig experiment gating & dual-language retrieval tests
# ---------------------------------------------------------------------------


def test_retrieval_config_bilingual_experiment_flags() -> None:
    for exp_id in ("E0", "E1", "E2a", "E2b", "E3", "E4a"):
        assert RetrievalConfig.for_experiment(exp_id).enable_bilingual_retrieval is False
    assert RetrievalConfig.for_experiment("E4b").enable_bilingual_retrieval is True
    assert RetrievalConfig().enable_bilingual_retrieval is True


def test_bilingual_mode_b_recalls_english_paper_and_reranks_per_language() -> None:
    zh_noise_hit = _hit(
        chunk_id="zh-002",
        doc_id="doc-002-pc",
        body_text="聚碳酸酯在常规条件下具有良好冲击强度，但与环氧树脂无关。",
        searchable_text="聚碳酸酯在常规条件下具有良好冲击强度，但与环氧树脂无关。",
        channels=("dense", "bm25"),
    )
    en_author_noise = _hit(
        chunk_id="en-author",
        doc_id="doc-082",
        header_context="082_Polymers_2026_Main-Chain Benzoxazine",
        body_text="Yiwen Wang, Qian Hu, Miaojia Ye, Xiaoyue Huang, Quankai Chen and Chuanqun Hu \\*",
        searchable_text="Yiwen Wang, Qian Hu, Miaojia Ye, Xiaoyue Huang, Quankai Chen and Chuanqun Hu \\*",
        channels=("dense", "bm25"),
    )
    en_target = _hit(
        chunk_id="en-082-mech",
        doc_id="doc-082",
        page_no=9,
        header_context="3.4. Flame-Retardant Mechanism",
        body_text=(
            "The phosphorus-containing main-chain benzoxazine acts in both the gas phase "
            "by releasing PO· free radical scavengers and in the condensed phase by forming "
            "a compact intumescent char layer in the epoxy resin matrix."
        ),
        searchable_text=(
            "The phosphorus-containing main-chain benzoxazine acts in both the gas phase "
            "by releasing PO· free radical scavengers and in the condensed phase by forming "
            "a compact intumescent char layer in the epoxy resin matrix."
        ),
        channels=("dense", "bm25", "exact"),
    )

    store = _DualLangSpyIndex(zh_hits=[zh_noise_hit], en_hits=[en_author_noise, en_target])
    embed_calls: list[list[str]] = []
    rerank_calls: list[tuple[str, int, list[str]]] = []
    rerank_lock = threading.Lock()

    def embed(texts: Sequence[str]) -> list[list[float]]:
        embed_calls.append(list(texts))
        return [[0.1, 0.2] for _ in texts]

    def rerank(query: str, docs: Sequence[str], _top_n: int | None) -> list[tuple[int, float]]:
        with rerank_lock:
            rerank_calls.append((query, threading.get_ident(), list(docs)))
        # Simulate severe cross-lingual penalty: EN target scores 0.91 on EN query,
        # while unrelated ZH doc scores 0.30 on ZH query.
        scores: list[tuple[int, float]] = []
        for idx, doc in enumerate(docs):
            if is_chinese_dominant(query):
                scores.append((idx, 0.30 if "聚碳酸酯" in doc else 0.12))
            else:
                scores.append((idx, 0.91 if "compact intumescent char layer" in doc else 0.15))
        return scores

    zh_query = "说明主链型苯并噁嗪含磷聚合物在环氧树脂中的气相与凝聚相阻燃机理"
    en_query = "main-chain benzoxazine phosphorus-containing polymer epoxy resin gas-phase condensed-phase flame retardant mechanism"

    retriever = HybridRetriever(
        store,
        embed,
        rerank_fn=rerank,
        bilingual_rewriter=lambda _q: en_query,
        config=RetrievalConfig(include_property_cards=False),
    )

    resp = retriever.query(zh_query)
    assert resp.route.mode == "B"
    assert not resp.abstained
    assert resp.bilingual_en_query == en_query
    # Single batched embed call for [zh_query, en_query]
    assert embed_calls == [[zh_query, en_query]]
    # Author byline noise stripped before rerank, EN target ranked #1
    assert [item.chunk_id for item in resp.mechanism_context] == ["en-082-mech", "zh-002"]
    assert resp.mechanism_context[0].rerank_score == pytest.approx(0.91)
    assert resp.mechanism_context[1].rerank_score == pytest.approx(0.30)
    # Language-aware reranking sent ZH doc with ZH query and EN doc with EN query
    assert len(rerank_calls) == 2
    by_lang = {is_chinese_dominant(q): (q, docs) for q, _tid, docs in rerank_calls}
    assert by_lang[True][0] == zh_query
    assert len(by_lang[True][1]) == 1 and "聚碳酸酯" in by_lang[True][1][0]
    assert by_lang[False][0] == en_query
    assert len(by_lang[False][1]) == 1 and "compact intumescent char layer" in by_lang[False][1][0]
    assert "bilingual_en_query" not in resp.as_dict()


def test_bilingual_rrf_deduplicates_and_unions_channels() -> None:
    shared_zh = _hit(chunk_id="shared-1", score=0.9, channels=("dense",))
    shared_en = _hit(chunk_id="shared-1", score=0.7, channels=("bm25", "exact"))
    en_only = _hit(chunk_id="en-only", doc_id="doc-2", score=0.6, channels=("bm25",))

    merged = HybridRetriever._rrf_merge_hits(
        [shared_zh],
        [shared_en, en_only],
        rrf_k=60,
        limit=10,
    )
    assert [h.chunk_id for h in merged] == ["shared-1", "en-only"]
    assert merged[0].channels == ("dense", "bm25", "exact")
    assert merged[0].score == pytest.approx(2.0 / 61.0)
    assert merged[1].score == pytest.approx(1.0 / 62.0)


def test_bilingual_rewriter_exception_falls_back_to_glossary() -> None:
    en_hit = _hit(
        chunk_id="en-1",
        body_text="Epoxy resin with main-chain benzoxazine shows gas-phase flame retardancy.",
        searchable_text="Epoxy resin with main-chain benzoxazine shows gas-phase flame retardancy.",
    )
    store = _DualLangSpyIndex(zh_hits=[], en_hits=[en_hit])

    def boom(_q: str) -> str:
        raise RuntimeError("LLM down")

    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=lambda _q, docs, _k: [(i, 0.88) for i in range(len(docs))],
        bilingual_rewriter=boom,
    )
    zh_query = "说明主链型苯并噁嗪在环氧树脂中的气相阻燃机理"
    result = retriever.search_literature(zh_query)
    assert not result.abstained
    assert result.bilingual_en_query == build_glossary_fallback_en_query(zh_query)
    assert [item.chunk_id for item in result.items] == ["en-1"]


def test_bilingual_disabled_or_english_query_stays_single_path() -> None:
    en_hit = _hit(chunk_id="en-1")
    store = _DualLangSpyIndex(zh_hits=[en_hit], en_hits=[en_hit])
    rewrite_calls: list[str] = []

    def spy_rewrite(q: str) -> str:
        rewrite_calls.append(q)
        return "main-chain benzoxazine epoxy"

    # Disabled via config
    retriever_off = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=lambda _q, docs, _k: [(i, 0.8) for i in range(len(docs))],
        bilingual_rewriter=spy_rewrite,
        config=RetrievalConfig(enable_bilingual_retrieval=False),
    )
    res_off = retriever_off.search_literature("主链型苯并噁嗪环氧树脂阻燃机理")
    assert res_off.bilingual_en_query is None
    assert rewrite_calls == []
    assert len(store.calls) == 1

    # English query
    store.calls.clear()
    retriever_on = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=lambda _q, docs, _k: [(i, 0.8) for i in range(len(docs))],
        bilingual_rewriter=spy_rewrite,
    )
    res_en = retriever_on.search_literature("main-chain benzoxazine flame retardant mechanism")
    assert res_en.bilingual_en_query is None
    assert rewrite_calls == []
    assert len(store.calls) == 1


def test_bilingual_mode_c_batches_and_propagates_en_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "polymer_kb.query.retriever.execute_pg_gate",
        lambda *_a, **_kw: _gated_result(),
    )
    en_hit = _hit(
        chunk_id="en-pa66-gf",
        polymer_family="PA66",
        body_text="Glass fiber carries applied load across the PA66 interface and improves tensile strength.",
        searchable_text="Glass fiber carries applied load across the PA66 interface and improves tensile strength.",
    )
    store = _DualLangSpyIndex(zh_hits=[], en_hits=[en_hit])
    embed_calls: list[list[str]] = []

    def embed(texts: Sequence[str]) -> list[list[float]]:
        embed_calls.append(list(texts))
        return [[0.1, 0.2] for _ in texts]

    en_query = "PA66 glass fiber reinforcement tensile strength mechanism"
    retriever = HybridRetriever(
        store,
        embed,
        rerank_fn=lambda _q, docs, _k: [(i, 0.90) for i in range(len(docs))],
        bilingual_rewriter=lambda _q: en_query,
        config=RetrievalConfig(fetch_mode_a_supplementary_context=False),
    )
    resp = retriever.query(
        "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？",
        structured_query=_pa66_structured_query(),
    )
    assert resp.route.mode == "C"
    assert not resp.abstained
    assert resp.bilingual_en_query == en_query
    assert [item.chunk_id for item in resp.mechanism_context] == ["en-pa66-gf"]
    # Single batch embed covers [mech_with_family, raw_mech_clause, en_query]
    assert len(embed_calls) == 1
    assert en_query in embed_calls[0]


def test_bilingual_injected_conn_store_runs_sequentially() -> None:
    zh_hit = _hit(chunk_id="zh-1", body_text="环氧树脂固化阻燃。", searchable_text="环氧树脂固化阻燃。")
    en_hit = _hit(chunk_id="en-1", body_text="Epoxy resin flame retardancy.", searchable_text="Epoxy resin flame retardancy.")
    store = _DualLangSpyIndex(zh_hits=[zh_hit], en_hits=[en_hit], conn=object())
    main_tid = threading.get_ident()

    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=lambda _q, docs, _k: [(i, 0.85) for i in range(len(docs))],
        bilingual_rewriter=lambda _q: "epoxy resin flame retardancy",
    )
    res = retriever.search_literature("环氧树脂阻燃机理")
    assert not res.abstained
    assert len(store.calls) == 2
    assert all(call["thread"] == main_tid for call in store.calls)


# ---------------------------------------------------------------------------
# Part 4: Adversarial review regression tests (P1-4, P2-6, P2-8)
# ---------------------------------------------------------------------------


def test_p1_4_bilingual_zero_noise_leak_from_noisy_en_branch() -> None:
    zh_good = _hit(
        chunk_id="zh-good",
        doc_id="doc-zh",
        body_text="环氧树脂中加入含磷阻燃剂可显著促进凝聚相炭层形成并提升阻燃性能。",
        searchable_text="环氧树脂中加入含磷阻燃剂可显著促进凝聚相炭层形成并提升阻燃性能。",
    )
    en_noise = _hit(
        chunk_id="en-noise",
        doc_id="doc-en-meta",
        header_context="082_Polymers_2026",
        body_text="Academic Editor: Paul Joseph",
        searchable_text="Academic Editor: Paul Joseph",
    )
    store = _DualLangSpyIndex(zh_hits=[zh_good], en_hits=[en_noise])
    reranked_docs: list[str] = []

    def rerank(_query: str, docs: Sequence[str], _top_n: int | None) -> list[tuple[int, float]]:
        reranked_docs.extend(docs)
        return [(i, 0.85) for i in range(len(docs))]

    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=rerank,
        bilingual_rewriter=lambda _q: "epoxy resin flame retardant mechanism",
    )
    res = retriever.search_literature("环氧树脂阻燃机理")
    assert not res.abstained
    assert [item.chunk_id for item in res.items] == ["zh-good"]
    assert all("Academic Editor" not in doc for doc in reranked_docs)


def test_p1_4_bilingual_partial_recall_failure_degrades_gracefully() -> None:
    zh_hit = _hit(
        chunk_id="zh-1",
        body_text="环氧树脂阻燃机理研究。",
        searchable_text="环氧树脂阻燃机理研究。",
    )
    en_hit = _hit(
        chunk_id="en-1",
        body_text="Epoxy resin flame retardancy improves char formation.",
        searchable_text="Epoxy resin flame retardancy improves char formation.",
    )

    class _FlakyLangIndex:
        def __init__(self, *, fail_zh: bool = False, fail_en: bool = False) -> None:
            self.fail_zh = fail_zh
            self.fail_en = fail_en

        def hybrid_search(self, query_text: str, **_kwargs: Any) -> list[SearchHit]:
            if is_chinese_dominant(query_text):
                if self.fail_zh:
                    raise RuntimeError("ZH branch timeout")
                return [zh_hit]
            if self.fail_en:
                raise RuntimeError("EN branch timeout")
            return [en_hit]

    # EN fails -> ZH survives
    r_en_fail = HybridRetriever(
        _FlakyLangIndex(fail_en=True),
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=lambda _q, docs, _k: [(i, 0.82) for i in range(len(docs))],
        bilingual_rewriter=lambda _q: "epoxy resin flame retardancy",
    )
    res_zh = r_en_fail.search_literature("环氧树脂阻燃机理")
    assert not res_zh.abstained
    assert [item.chunk_id for item in res_zh.items] == ["zh-1"]

    # ZH fails -> EN survives
    r_zh_fail = HybridRetriever(
        _FlakyLangIndex(fail_zh=True),
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=lambda _q, docs, _k: [(i, 0.88) for i in range(len(docs))],
        bilingual_rewriter=lambda _q: "epoxy resin flame retardancy",
    )
    res_en = r_zh_fail.search_literature("环氧树脂阻燃机理")
    assert not res_en.abstained
    assert [item.chunk_id for item in res_en.items] == ["en-1"]

    # Both fail -> re-raises
    r_both_fail = HybridRetriever(
        _FlakyLangIndex(fail_zh=True, fail_en=True),
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=lambda _q, docs, _k: [(i, 0.8) for i in range(len(docs))],
        bilingual_rewriter=lambda _q: "epoxy resin flame retardancy",
    )
    with pytest.raises(RuntimeError, match="branch timeout"):
        r_both_fail.search_literature("环氧树脂阻燃机理")


def test_p1_4_bilingual_partial_rerank_failure_degrades_gracefully() -> None:
    zh_hit = _hit(
        chunk_id="zh-1",
        body_text="环氧树脂阻燃机理研究。",
        searchable_text="环氧树脂阻燃机理研究。",
    )
    en_hit = _hit(
        chunk_id="en-1",
        body_text="Epoxy resin flame retardancy improves char formation.",
        searchable_text="Epoxy resin flame retardancy improves char formation.",
    )
    store = _DualLangSpyIndex(zh_hits=[zh_hit], en_hits=[en_hit])

    def rerank_en_fails(
        query: str,
        docs: Sequence[str],
        _top_n: int | None,
    ) -> list[tuple[int, float]]:
        if not is_chinese_dominant(query):
            raise RuntimeError("EN rerank 502")
        return [(i, 0.84) for i in range(len(docs))]

    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=rerank_en_fails,
        bilingual_rewriter=lambda _q: "epoxy resin flame retardancy",
    )
    res = retriever.search_literature("环氧树脂阻燃机理")
    assert not res.abstained
    assert [item.chunk_id for item in res.items] == ["zh-1"]

    def rerank_both_fail(
        _query: str,
        _docs: Sequence[str],
        _top_n: int | None,
    ) -> list[tuple[int, float]]:
        raise RuntimeError("rerank service down")

    retriever_down = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=rerank_both_fail,
        bilingual_rewriter=lambda _q: "epoxy resin flame retardancy",
    )
    with pytest.raises(RuntimeError, match="rerank service down"):
        retriever_down.search_literature("环氧树脂阻燃机理")


def test_p2_6_extract_mechanism_subquery_mechanism_first() -> None:
    assert (
        extract_mechanism_subquery(
            "请解释为什么 PA66 需要玻纤增强，并筛选拉伸强度 >= 150 MPa 的 PA66 牌号"
        )
        == "请解释为什么 PA66 需要玻纤增强"
    )
    assert (
        extract_mechanism_subquery(
            "请解释为什么需要玻纤增强，并筛选拉伸强度 >= 150 MPa 的 PA66 牌号"
        )
        == "PA66 请解释为什么需要玻纤增强"
    )
    assert (
        extract_mechanism_subquery(
            "请解释为什么 PA66 需要玻纤增强，并筛选拉伸强度 >= 150 MPa 的 PA66 牌号，并说明机理"
        )
        == "请解释为什么 PA66 需要玻纤增强"
    )
    assert (
        extract_mechanism_subquery(
            "Explain why PA66 needs glass fiber, and filter PA66 grades with tensile strength >= 150 MPa"
        )
        == "Explain why PA66 needs glass fiber"
    )


def test_p2_8_glossary_abbreviations_and_hash_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import polymer_kb.domain.bilingual as bilingual_mod

    fallback = build_glossary_fallback_en_query(
        "氨基功能化多壁碳纳米管、主链型苯并噁嗪、二乙基次磷酸铝、聚磷酸铵在阻燃中降低峰值热释放速率并提高极限氧指数与热变形温度"
    )
    assert fallback is not None
    assert len(fallback) <= 300
    for anchor in ("a-MWCNTs", "PBOZ", "ADP", "APP", "PHRR", "LOI", "HDT"):
        assert anchor in fallback, f"missing acronym {anchor} in {fallback!r}"

    # Verify must_use_terms drives content_hash invalidation when glossary changes.
    client = _FakeDashScopeClient(
        lambda _c: _FakeExtractionResponse(
            content='{"en_query": "main-chain benzoxazine PBOZ"}',
            parsed_json={"en_query": "main-chain benzoxazine PBOZ"},
        )
    )
    rewriter = dashscope_bilingual_query_rewriter(client)  # type: ignore[arg-type]
    zh_q = "主链型苯并噁嗪阻燃机理"
    rewriter(zh_q)
    assert len(client.calls) == 1
    hash_v1 = client.calls[0]["content_hash"]
    payload_v1 = json.loads(client.calls[0]["messages"][1]["content"])
    assert any("PBOZ" in term for term in payload_v1["must_use_terms"])

    updated_glossary = tuple(
        (zh, ("main-chain polybenzoxazine", "PBOZ") if zh == "主链型苯并噁嗪" else en)
        for zh, en in bilingual_mod._SORTED_GLOSSARY
    )
    monkeypatch.setattr(bilingual_mod, "_SORTED_GLOSSARY", updated_glossary)
    rewriter(zh_q)
    assert len(client.calls) == 2
    assert client.calls[1]["content_hash"] != hash_v1


# ---------------------------------------------------------------------------
# Part 5: W8-08 model fallback (qwen-flash -> qwen-plus) & space-tolerant glossary
# ---------------------------------------------------------------------------


def test_w8_08_rewriter_defaults_and_primary_success_skips_fallback() -> None:
    import inspect

    params = inspect.signature(dashscope_bilingual_query_rewriter).parameters
    assert params["model_id"].default == "qwen-flash"
    assert params["fallback_model_id"].default == "qwen-plus"
    assert params["prompt_version"].default == "bilingual-rewrite-v2"

    client = _FakeDashScopeClient(
        lambda _c: _FakeExtractionResponse(
            content='{"en_query": "recycled aramid fiber polyamide 6 PA6 interfacial adhesion"}',
            parsed_json={"en_query": "recycled aramid fiber polyamide 6 PA6 interfacial adhesion"},
        )
    )
    rewriter = dashscope_bilingual_query_rewriter(client)  # type: ignore[arg-type]
    result = rewriter("芳纶纤维增强聚酰胺 6 的界面结合")
    assert result == "recycled aramid fiber polyamide 6 PA6 interfacial adhesion"
    assert [call["model_id"] for call in client.calls] == ["qwen-flash"]
    assert client.calls[0]["prompt_version"] == "bilingual-rewrite-v2"
    # Original spaced query must NOT be mutated before sending to LLM.
    payload = json.loads(client.calls[0]["messages"][1]["content"])
    assert payload["query_zh"] == "芳纶纤维增强聚酰胺 6 的界面结合"


def test_w8_08_rewriter_falls_back_to_qwen_plus_on_404_or_invalid_output() -> None:
    # Case 1: primary HTTP 404 -> fallback succeeds with distinct cache hash.
    def handler_404(call: dict[str, Any]) -> _FakeExtractionResponse:
        if call["model_id"] == "qwen-flash":
            raise RuntimeError("HTTP 404: Model not exist")
        return _FakeExtractionResponse(
            content='{"en_query": "end-of-life firefighter protective clothing recycled aramid fiber PA6 multilayer structure"}',
            parsed_json={
                "en_query": "end-of-life firefighter protective clothing recycled aramid fiber PA6 multilayer structure"
            },
        )

    client_404 = _FakeDashScopeClient(handler_404)
    rewriter_404 = dashscope_bilingual_query_rewriter(client_404)  # type: ignore[arg-type]
    zh_q = "从退役消防防护服回收的芳纶纤维用于增强聚酰胺 6 复合材料时，面临哪些多层结构回收与界面结合挑战?"
    res_404 = rewriter_404(zh_q)
    assert res_404 is not None and "multilayer structure" in res_404
    assert [call["model_id"] for call in client_404.calls] == ["qwen-flash", "qwen-plus"]
    assert client_404.calls[0]["content_hash"] != client_404.calls[1]["content_hash"]

    # Case 2: primary returns invalid output -> fallback succeeds.
    def handler_invalid(call: dict[str, Any]) -> _FakeExtractionResponse:
        if call["model_id"] == "qwen-flash":
            return _FakeExtractionResponse(content='{"en_query": "依然是中文"}', parsed_json={"en_query": "依然是中文"})
        return _FakeExtractionResponse(
            content='{"en_query": "polyamide 6 PA6 aramid fiber interfacial adhesion"}',
            parsed_json={"en_query": "polyamide 6 PA6 aramid fiber interfacial adhesion"},
        )

    client_invalid = _FakeDashScopeClient(handler_invalid)
    rewriter_invalid = dashscope_bilingual_query_rewriter(client_invalid)  # type: ignore[arg-type]
    res_invalid = rewriter_invalid("芳纶纤维用于增强聚酰胺 6 复合材料")
    assert res_invalid == "polyamide 6 PA6 aramid fiber interfacial adhesion"
    assert [call["model_id"] for call in client_invalid.calls] == ["qwen-flash", "qwen-plus"]


def test_w8_08_rewriter_both_fail_or_no_fallback_degrades_to_glossary() -> None:
    zh_q = "从退役消防防护服回收的芳纶纤维用于增强聚酰胺 6 复合材料时，面临哪些多层结构回收与界面结合挑战?"
    expected_fallback = build_glossary_fallback_en_query(zh_q)
    assert expected_fallback is not None

    # Both primary and fallback fail -> glossary fallback, never raises.
    client_both = _FakeDashScopeClient(
        lambda c: (_ for _ in ()).throw(RuntimeError(f"{c['model_id']} failed"))
    )
    rewriter_both = dashscope_bilingual_query_rewriter(client_both)  # type: ignore[arg-type]
    assert rewriter_both(zh_q) == expected_fallback
    assert [call["model_id"] for call in client_both.calls] == ["qwen-flash", "qwen-plus"]

    # fallback_model_id=None -> only tries primary once, then glossary fallback.
    client_single = _FakeDashScopeClient(
        lambda _c: (_ for _ in ()).throw(RuntimeError("HTTP 404: Model not exist"))
    )
    rewriter_single = dashscope_bilingual_query_rewriter(
        client_single,  # type: ignore[arg-type]
        fallback_model_id=None,
    )
    assert rewriter_single(zh_q) == expected_fallback
    assert [call["model_id"] for call in client_single.calls] == ["qwen-flash"]


def test_w8_08_space_tolerant_cjk_digit_glossary_and_recycling_terms() -> None:
    short_matches = match_glossary_terms("芳纶纤维用于增强聚酰胺 6 复合材料")
    assert ("聚酰胺6", ("polyamide 6", "PA6")) in short_matches
    assert ("芳纶纤维", ("aramid fiber", "AF")) in short_matches

    full_q = "从退役消防防护服回收的芳纶纤维用于增强聚酰胺 6 复合材料时，面临哪些多层结构回收与界面结合挑战?"
    full_matches = dict(match_glossary_terms(full_q))
    for expected_zh in ("聚酰胺6", "退役消防防护服", "芳纶纤维", "多层结构", "界面结合"):
        assert expected_zh in full_matches, f"missing {expected_zh!r} in {list(full_matches)}"
    assert full_matches["界面结合"] == ("interfacial adhesion", "interfacial bonding")

    # Verify nylon/PA spacing variants and expanded recycling/interface terms.
    variant_matches = dict(
        match_glossary_terms(
            "聚酰胺 66、尼龙 6、尼龙 66、回收芳纶纤维、多层织物、硅烷偶联剂相容化、纤维拔出与界面脱粘及界面空隙循环回收"
        )
    )
    for expected_zh in (
        "聚酰胺66",
        "尼龙6",
        "尼龙66",
        "回收芳纶纤维",
        "多层织物",
        "硅烷偶联剂",
        "相容化",
        "纤维拔出",
        "界面脱粘",
        "界面空隙",
        "循环回收",
    ):
        assert expected_zh in variant_matches, f"missing {expected_zh!r} in {list(variant_matches)}"
    assert "脱粘" not in variant_matches
    assert "芳纶纤维" not in variant_matches
    assert "回收" not in variant_matches


def test_w8_08_rewriter_strips_and_ignores_blank_candidate_models() -> None:
    zh_q = "芳纶纤维用于增强聚酰胺 6 复合材料"
    expected_fallback = build_glossary_fallback_en_query(zh_q)
    assert expected_fallback is not None

    # Whitespace-only fallback_model_id must be ignored -> 1 call only.
    client_ws_fallback = _FakeDashScopeClient(
        lambda _c: (_ for _ in ()).throw(RuntimeError("HTTP 404: Model not exist"))
    )
    rewriter_ws_fallback = dashscope_bilingual_query_rewriter(
        client_ws_fallback,  # type: ignore[arg-type]
        model_id=" qwen-flash ",
        fallback_model_id="   ",
    )
    assert rewriter_ws_fallback(zh_q) == expected_fallback
    assert [call["model_id"] for call in client_ws_fallback.calls] == ["qwen-flash"]

    # Both primary and fallback blank -> 0 API calls, degrades directly to glossary fallback.
    client_all_blank = _FakeDashScopeClient(
        lambda _c: (_ for _ in ()).throw(AssertionError("should not be called"))
    )
    rewriter_all_blank = dashscope_bilingual_query_rewriter(
        client_all_blank,  # type: ignore[arg-type]
        model_id="   ",
        fallback_model_id="",
    )
    assert rewriter_all_blank(zh_q) == expected_fallback
    assert client_all_blank.calls == []

    # Same model after stripping -> deduplicated to 1 call only.
    client_dup = _FakeDashScopeClient(
        lambda _c: (_ for _ in ()).throw(RuntimeError("HTTP 500"))
    )
    rewriter_dup = dashscope_bilingual_query_rewriter(
        client_dup,  # type: ignore[arg-type]
        model_id="qwen-flash",
        fallback_model_id=" qwen-flash ",
    )
    assert rewriter_dup(zh_q) == expected_fallback
    assert [call["model_id"] for call in client_dup.calls] == ["qwen-flash"]


def test_w8_08_glossary_matches_eol_firefighter_suit_without_protective_word() -> None:
    matches = dict(match_glossary_terms("退役消防服回收芳纶纤维增强聚酰胺 6"))
    assert "退役消防服" in matches
    assert matches["退役消防服"] == (
        "end-of-life firefighter protective clothing",
        "firefighter protective clothing",
    )
    assert "消防服" not in matches
    fallback = build_glossary_fallback_en_query("退役消防服增强聚酰胺 6")
    assert fallback is not None
    assert "end-of-life firefighter protective clothing" in fallback


def test_w8_08_rewriter_warning_log_redacts_exception_message_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "sk-SUPER_SECRET_KEY_123456789"
    client = _FakeDashScopeClient(
        lambda _c: (_ for _ in ()).throw(RuntimeError(f"auth failed for api_key={secret}"))
    )
    rewriter = dashscope_bilingual_query_rewriter(client)  # type: ignore[arg-type]
    with caplog.at_level(logging.WARNING, logger="polymer_kb.domain.bilingual"):
        result = rewriter("芳纶纤维用于增强聚酰胺 6 复合材料")

    assert result == build_glossary_fallback_en_query("芳纶纤维用于增强聚酰胺 6 复合材料")
    warning_messages = [rec.getMessage() for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert len(warning_messages) == 2
    assert all("RuntimeError" in msg for msg in warning_messages)
    assert all(secret not in msg for msg in warning_messages)
    assert secret not in caplog.text
