"""Tests for Wave 7C Track 4: multi-turn coreference and SSE stage streaming."""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from polymer_kb.api.schemas import (
    AnswerRequest,
    AnswerResponse,
    ConversationTurnPayload,
    RouteDecisionPayload,
    RoutedQueryResponse,
)
from polymer_kb.api.streaming import STAGE_LABELS, create_streaming_router, format_sse_event
from polymer_kb.api.ui import render_web_ui_html
from polymer_kb.query.answerer import synthesize_grounded_answer
from polymer_kb.query.models import (
    CellCitation,
    ConditionBucketGroup,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)
from polymer_kb.query.multiturn import (
    ConversationTurn,
    extract_turn_context,
    resolve_followup_query,
)
from polymer_kb.query.retriever import EvidenceItem, HybridRetriever, QueryResponse, RetrievalConfig
from polymer_kb.query.router import RouteDecision, parse_structured_query, route_query
from polymer_kb.sync.milvus_store import SearchHit


def _sample_gated_result(
    *,
    grade: str = "Zytel 70G33L",
    polymer_family: str = "PA66",
    prop: str = "tensile_strength",
    condition_state: str = "dry",
) -> GatedQueryResult:
    conditions = ConditionEcho(condition_state=condition_state)  # type: ignore[arg-type]
    fact = GatedPropertyFact(
        prop_id="prop-1",
        doc_id="doc-1",
        doc_revision="rev1",
        block_id="blk-1",
        grade_id="grade-1",
        canonical_grade=grade,
        polymer_family=polymer_family,
        property_category="mechanical",
        property_name_std=prop,
        raw_value_str="200",
        raw_unit="MPa",
        value_relation="eq",
        si_lower=200.0,
        si_upper=200.0,
        si_lower_inclusive=True,
        si_upper_inclusive=True,
        si_unit="MPa",
        value_role="typical",
        is_approximate=False,
        trust_level="expert_verified",
        review_status="approved",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=conditions,
        citation=CellCitation(
            doc_id="doc-1",
            block_id="blk-1",
            evidence_page=1,
        ),
    )
    bucket = ConditionBucketGroup(
        grade_id="grade-1",
        canonical_grade=grade,
        property_name_std=prop,
        value_role_bucket="typical",
        conditions=conditions,
        facts=[fact],
        multi_source_values=False,
    )
    return GatedQueryResult(
        abstained=False,
        abstention_reason=None,
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[fact],
        allowed_block_ids=["blk-1"],
        buckets=[bucket],
    )


def _sample_hit(idx: int = 0) -> SearchHit:
    return SearchHit(
        chunk_id=f"blk-{idx}",
        doc_id=f"doc-{idx}",
        block_id=f"blk-{idx}",
        chunk_kind="parsed_chunk",
        block_type="text",
        doc_type="PAPER",
        polymer_family="PA66",
        canonical_grade="Zytel 70G33L",
        page_no=idx + 1,
        bbox_json="[]",
        trust_level="model_extracted",
        scope_tag="public",
        is_searchable=True,
        exact_tokens=(),
        header_context="增强机理",
        body_text=f"玻璃纤维增强提高了拉伸强度与热变形温度 {idx}。",
        footnote_text="",
        searchable_text=f"玻璃纤维增强提高了拉伸强度与热变形温度 {idx}。",
        score=0.9 - idx * 0.05,
        channels=("bm25", "dense"),
    )


def _sample_evidence(idx: int = 0) -> EvidenceItem:
    hit = _sample_hit(idx)
    return EvidenceItem(
        chunk_id=hit.chunk_id,
        chunk_kind=hit.chunk_kind,
        block_type=hit.block_type,
        evidence_role="literature_text",
        can_promote_numbers_as_verified_fact=False,
        doc_id=hit.doc_id,
        block_id=hit.block_id,
        doc_type=hit.doc_type,
        polymer_family=hit.polymer_family,
        canonical_grade=hit.canonical_grade,
        page_no=hit.page_no,
        bbox_json=hit.bbox_json,
        trust_level=hit.trust_level,
        scope_tag=hit.scope_tag,
        header_context=hit.header_context,
        body_text=hit.body_text,
        footnote_text=hit.footnote_text,
        searchable_text=hit.searchable_text,
        retrieval_score=hit.score,
        rerank_score=0.9,
        channels=hit.channels,
    )


def _sample_answer_response(
    *,
    query: str = "Zytel 70G33L 的干态拉伸强度是多少？",
    mode: str = "A",
    resolved_query: str | None = None,
) -> AnswerResponse:
    route = RouteDecisionPayload(
        mode=mode,  # type: ignore[arg-type]
        triggered_mode_a=mode in {"A", "C"},
        trigger_reasons=("grade_filter_or_lookup",) if mode in {"A", "C"} else (),
        has_mechanism_intent=mode in {"B", "C"},
        routing_enabled=True,
    )
    return AnswerResponse(
        query=query,
        route=route,
        abstained=False,
        answer_text="200 MPa [doc-1|blk-1|p.1]",
        structured_answer_text="200 MPa" if mode in {"A", "C"} else None,
        query_response=RoutedQueryResponse(
            query=resolved_query or query,
            route=route,
            abstained=False,
        ),
        resolved_query=resolved_query,
    )


def _parse_sse(raw: str) -> list[tuple[str, str]]:
    events: list[tuple[str, str]] = []
    for block in raw.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        lines = block.split("\n")
        if all(line.startswith(":") for line in lines):
            for line in lines:
                events.append(("comment", line))
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in lines:
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if data_lines:
            events.append((event_name, "\n".join(data_lines)))
    return events


class _FakeIndexStore:
    def __init__(self, hits: Sequence[SearchHit]) -> None:
        self.hits = list(hits)

    def hybrid_search(self, *_args: Any, **_kwargs: Any) -> list[SearchHit]:
        return list(self.hits)


# ---------------------------------------------------------------------------
# Multi-turn coreference resolution tests
# ---------------------------------------------------------------------------


def test_extract_turn_context_from_object_and_dict_caps_summary() -> None:
    long_text = "A" * 450
    resp_obj = SimpleNamespace(
        route=SimpleNamespace(mode="A"),
        answer_text=long_text,
        query_response=SimpleNamespace(
            gated_structured_facts=_sample_gated_result(
                grade="Zytel 70G33L",
                polymer_family="PA66",
                prop="tensile_strength",
                condition_state="dry",
            )
        ),
    )
    turn = extract_turn_context("查一下拉伸强度", resp_obj)
    assert turn.mode == "A"
    assert len(turn.answer_summary) == 300
    assert turn.grades == ("Zytel 70G33L",)
    assert turn.polymer_families == ("PA66",)
    assert "tensile_strength" in turn.properties
    assert turn.condition_state == "dry"

    resp_dict = {
        "route": {"mode": "A"},
        "answer_text": "ok",
        "query_response": {
            "gated_structured_facts": {
                "rows": [
                    {
                        "canonical_grade": "Makrolon 2805",
                        "polymer_family": "PC",
                        "property_name_std": "hdt",
                        "conditions": {"condition_state": "conditioned"},
                    }
                ]
            }
        },
    }
    dict_turn = extract_turn_context("调节态呢？", resp_dict)
    assert dict_turn.grades == ("Makrolon 2805",)
    assert dict_turn.polymer_families == ("PC",)
    assert dict_turn.properties == ("hdt",)
    assert dict_turn.condition_state == "conditioned"


def test_resolve_followup_non_pollution_guarantees() -> None:
    history = [
        ConversationTurn(
            query="Zytel 70G33L 的干态拉伸强度是多少？",
            mode="A",
            grades=("Zytel 70G33L",),
            polymer_families=("PA66",),
            properties=("tensile_strength",),
            condition_state="dry",
        )
    ]
    # Empty history never rewrites.
    empty = resolve_followup_query("它的热变形温度是多少？", [])
    assert not empty.rewritten
    assert empty.resolved_query == "它的热变形温度是多少？"

    # Self-contained grade query never rewrites.
    self_grade = resolve_followup_query("Makrolon 2805 的拉伸强度是多少？", history)
    assert not self_grade.rewritten
    assert self_grade.resolved_query == "Makrolon 2805 的拉伸强度是多少？"

    # Self-contained family query never rewrites.
    self_family = resolve_followup_query("为什么聚乳酸在水热条件下会降解？", history)
    assert not self_family.rewritten
    assert self_family.resolved_query == "为什么聚乳酸在水热条件下会降解？"

    # Definitional property question without ellipsis does not get polluted.
    defn = resolve_followup_query("什么是热变形温度？", history)
    assert not defn.rewritten

    # MF-1: Unsupported polymer families without pronouns are treated as self-contained.
    for unsupported in (
        "PVC tensile strength >= 50 MPa",
        "PBT 的热变形温度是多少？",
        "PMMA HDT >= 90 °C",
    ):
        res = resolve_followup_query(unsupported, history)
        assert not res.rewritten, unsupported
        assert res.resolved_query == unsupported

    # MF-2a: "其它" must not be corrupted as bare pronoun "它".
    other = resolve_followup_query("其它材料的密度是多少？", history)
    assert not other.rewritten
    assert other.resolved_query == "其它材料的密度是多少？"

    # MF-2e: Mechanism, conceptual, comparison, and dummy-it questions must not be hijacked.
    for non_followup in (
        "为什么干态测试很重要？",
        "What is the effect of dry storage on properties?",
        "为什么干态下拉伸强度更高？",
        "Is it possible to measure HDT?",
        "拉伸强度和弯曲模量谁更重要？",
    ):
        res = resolve_followup_query(non_followup, history)
        assert not res.rewritten, non_followup
        assert res.resolved_query == non_followup


def test_resolve_followup_former_latter_unit_mismatch_comparator_and_ul94() -> None:
    two_grades = [
        ConversationTurn(
            query="比较 Zytel 70G33L 和 Makrolon 2805 的拉伸强度",
            mode="A",
            grades=("Zytel 70G33L", "Makrolon 2805"),
            polymer_families=("PA66", "PC"),
            properties=("tensile_strength",),
        )
    ]
    # MF-2b: 前者/后者 resolve to distinct 1st and 2nd anchors.
    former = resolve_followup_query("前者的拉伸强度是多少？", two_grades)
    assert former.rewritten
    assert "Zytel 70G33L" in former.resolved_query
    assert "Makrolon 2805" not in former.resolved_query

    latter = resolve_followup_query("后者的热变形温度是多少？", two_grades)
    assert latter.rewritten
    assert "Makrolon 2805" in latter.resolved_query
    assert "Zytel 70G33L" not in latter.resolved_query

    both = resolve_followup_query("比较前者和后者的热变形温度", two_grades)
    assert both.rewritten
    assert "Zytel 70G33L" in both.resolved_query
    assert "Makrolon 2805" in both.resolved_query

    # Single anchor: 前者 maps to anchor[0], 后者 does not invent a bogus plural or hijack.
    single_grade = [
        ConversationTurn(
            query="Zytel 70G33L 的干态拉伸强度是多少？",
            mode="A",
            grades=("Zytel 70G33L",),
            polymer_families=("PA66",),
            properties=("tensile_strength",),
            condition_state="dry",
        )
    ]
    single_former = resolve_followup_query("前者的拉伸强度是多少？", single_grade)
    assert single_former.rewritten
    assert "Zytel 70G33L" in single_former.resolved_query
    single_latter = resolve_followup_query("后者的热变形温度是多少？", single_grade)
    assert not single_latter.rewritten

    # Two-family anchor works for 前者/后者 too.
    two_fams = [
        ConversationTurn(
            query="比较 PA66 和 PC 的拉伸强度",
            mode="A",
            polymer_families=("PA66", "PC"),
            properties=("tensile_strength",),
        )
    ]
    assert "PA66" in resolve_followup_query("前者呢？", two_fams).resolved_query
    assert "PC" in resolve_followup_query("后者呢？", two_fams).resolved_query

    # MF-2c: Unit/property mismatch must never produce "拉伸强度 > 220 °C".
    screen_hist = [
        ConversationTurn(
            query="筛选 PA66 拉伸强度 >= 150 MPa",
            mode="A",
            polymer_families=("PA66",),
            properties=("tensile_strength",),
        )
    ]
    temp_change = resolve_followup_query("如果温度改成 > 220 °C 呢？", screen_hist)
    assert "拉伸强度" not in temp_change.resolved_query
    if temp_change.rewritten:
        parsed_temp = parse_structured_query(temp_change.resolved_query)
        assert len(parsed_temp.predicates) == 1
        assert parsed_temp.predicates[0].property_name_std == "hdt"
        assert parsed_temp.predicates[0].comparator == "gt"
        assert parsed_temp.predicates[0].value_si == 220.0

    bare_temp = resolve_followup_query("如果改成 > 220 °C 呢？", screen_hist)
    assert not bare_temp.rewritten

    # MF-2d: Operator-less relaxation preserves prior comparator (>= -> gte).
    relax = resolve_followup_query("如果放宽到 120 MPa 呢？", screen_hist)
    assert relax.rewritten
    assert ">= 120 MPa" in relax.resolved_query
    parsed_relax = parse_structured_query(relax.resolved_query)
    assert len(parsed_relax.predicates) == 1
    assert parsed_relax.predicates[0].property_name_std == "tensile_strength"
    assert parsed_relax.predicates[0].comparator == "gte"
    assert parsed_relax.predicates[0].value_si == 120.0

    # NH-9: UL94 relaxation emits single predicate (not both 阻燃等级 and UL94).
    ul_hist = [
        ConversationTurn(
            query="筛选 PA66 阻燃等级 V-0",
            mode="A",
            polymer_families=("PA66",),
            properties=("ul94_rating",),
        )
    ]
    ul_relax = resolve_followup_query("放宽到 V-2 呢？", ul_hist)
    assert ul_relax.rewritten
    assert ul_relax.resolved_query == "筛选 PA66 的 UL94 V-2"
    parsed_ul = parse_structured_query(ul_relax.resolved_query)
    assert parsed_ul.polymer_family == "PA66"
    assert parsed_ul.grade is None
    assert len(parsed_ul.predicates) == 1
    assert parsed_ul.predicates[0].property_name_std == "ul94_rating"
    assert parsed_ul.predicates[0].enum_value_std == "V-2"

    # Dummy-it alongside real possessive "its" substitutes only "its".
    mixed_it = resolve_followup_query("Is it possible to measure its HDT?", single_grade)
    assert mixed_it.rewritten
    assert "Is it possible" in mixed_it.resolved_query
    assert "Zytel 70G33L's HDT" in mixed_it.resolved_query


def test_resolve_followup_all_patterns_and_routing() -> None:
    grade_history = [
        ConversationTurn(
            query="Zytel 70G33L 的干态拉伸强度是多少？",
            mode="A",
            grades=("Zytel 70G33L",),
            polymer_families=("PA66",),
            properties=("tensile_strength",),
            condition_state="dry",
        )
    ]

    # 1. Pronoun substitution (CN & EN).
    p_cn = resolve_followup_query("它的热变形温度是多少？", grade_history)
    assert p_cn.rewritten
    assert "Zytel 70G33L" in p_cn.resolved_query
    assert "[" not in p_cn.resolved_query
    assert route_query(p_cn.resolved_query).mode == "A"

    p_en = resolve_followup_query("What is its HDT?", grade_history)
    assert p_en.rewritten
    assert "Zytel 70G33L" in p_en.resolved_query
    assert "[" not in p_en.resolved_query
    assert route_query(p_en.resolved_query).mode == "A"

    p_label = resolve_followup_query("该牌号的阻燃等级？", grade_history)
    assert p_label.rewritten
    assert "Zytel 70G33L" in p_label.resolved_query
    assert route_query(p_label.resolved_query).mode == "A"

    # 2. Elliptical condition pivot (CN & EN).
    c_cn = resolve_followup_query("那它在湿态下呢？", grade_history)
    assert c_cn.rewritten
    assert c_cn.inherited_condition == "conditioned"
    assert "Zytel 70G33L" in c_cn.resolved_query
    assert "拉伸强度" in c_cn.resolved_query
    assert route_query(c_cn.resolved_query).mode == "A"

    c_cond = resolve_followup_query("调节态下呢？", grade_history)
    assert c_cond.rewritten
    assert c_cond.inherited_condition == "conditioned"
    assert route_query(c_cond.resolved_query).mode == "A"

    c_en = resolve_followup_query("What about conditioned?", grade_history)
    assert c_en.rewritten
    assert c_en.inherited_condition == "conditioned"
    assert "Zytel 70G33L" in c_en.resolved_query
    assert "tensile strength" in c_en.resolved_query
    assert route_query(c_en.resolved_query).mode == "A"

    # 3. Elliptical property pivot (CN & EN).
    prop_cn = resolve_followup_query("热变形温度呢？", grade_history)
    assert prop_cn.rewritten
    assert "Zytel 70G33L" in prop_cn.resolved_query
    assert route_query(prop_cn.resolved_query).mode == "A"

    prop_en = resolve_followup_query("What about HDT?", grade_history)
    assert prop_en.rewritten
    assert "Zytel 70G33L" in prop_en.resolved_query
    assert route_query(prop_en.resolved_query).mode == "A"

    # 4. Mechanism / Why follow-up (CN & EN).
    m_cn = resolve_followup_query("为什么？", grade_history)
    assert m_cn.rewritten
    assert "Zytel 70G33L" in m_cn.resolved_query
    assert route_query(m_cn.resolved_query).mode == "C"

    m_en = resolve_followup_query("Explain the mechanism", grade_history)
    assert m_en.rewritten
    assert "Zytel 70G33L" in m_en.resolved_query
    assert route_query(m_en.resolved_query).mode == "C"

    # 5. Threshold / constraint relaxation (family anchor).
    fam_history = [
        {"query": "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号", "polymer_families": ["PA66"]}
    ]
    r_cn = resolve_followup_query("如果放宽到 >= 120 MPa 呢？", fam_history)
    assert r_cn.rewritten
    assert "PA66" in r_cn.resolved_query
    assert ">= 120 MPa" in r_cn.resolved_query
    assert route_query(r_cn.resolved_query).mode == "A"

    r_temp = resolve_followup_query("如果要求 > 220 °C 呢？", [
        ConversationTurn(
            query="筛选 PA66 热变形温度 > 240 °C",
            polymer_families=("PA66",),
            properties=("hdt",),
        )
    ])
    assert r_temp.rewritten
    assert "PA66" in r_temp.resolved_query
    assert "热变形温度" in r_temp.resolved_query
    assert route_query(r_temp.resolved_query).mode == "A"


# ---------------------------------------------------------------------------
# Stage callback tests (retriever & answerer)
# ---------------------------------------------------------------------------


def test_retriever_and_answerer_stage_callbacks_and_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hits = [_sample_hit(0), _sample_hit(1)]
    retriever = HybridRetriever(
        index_store=_FakeIndexStore(hits),
        embed_fn=lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=lambda _q, docs, _k: [(i, 0.9 - i * 0.1) for i in range(len(docs))],
        config=RetrievalConfig(fetch_mode_a_supplementary_context=False),
    )

    # Mode A: routing -> retrieving (no LLM stages).
    monkeypatch.setattr(
        "polymer_kb.query.retriever.execute_pg_gate",
        lambda *_a, **_kw: _sample_gated_result(),
    )
    events_a: list[tuple[str, dict[str, Any]]] = []
    resp_a = retriever.query(
        "Zytel 70G33L 的干态拉伸强度是多少？",
        on_stage=lambda s, d: events_a.append((s, d)),
    )
    assert resp_a.route.mode == "A"
    assert [s for s, _ in events_a] == ["routing", "retrieving"]
    assert events_a[1][1]["mode"] == "A"
    synthesize_grounded_answer(
        resp_a,
        on_stage=lambda s, d: events_a.append((s, d)),
    )
    assert [s for s, _ in events_a] == ["routing", "retrieving"]

    # Mode B: routing -> retrieving -> reranking -> synthesizing -> verifying.
    events_b: list[tuple[str, dict[str, Any]]] = []
    resp_b = retriever.query(
        "玻璃纤维增强聚酰胺的机理是什么？",
        on_stage=lambda s, d: events_b.append((s, d)),
    )
    assert resp_b.route.mode == "B"
    assert [s for s, _ in events_b] == ["routing", "retrieving", "reranking"]
    assert events_b[2][1]["candidates"] == 2
    ans_b = synthesize_grounded_answer(
        resp_b,
        synthesize_fn=lambda _q, _p: "玻纤提升力学性能 [doc-0|blk-0|p.1]。",
        verify_fn=lambda _q, _p, draft: draft,
        on_stage=lambda s, d: events_b.append((s, d)),
    )
    assert not ans_b.abstained
    assert [s for s, _ in events_b] == [
        "routing",
        "retrieving",
        "reranking",
        "synthesizing",
        "verifying",
    ]

    # Mode C: routing -> retrieving(mode=C) -> reranking -> synthesizing -> verifying.
    events_c: list[tuple[str, dict[str, Any]]] = []
    resp_c = retriever.query(
        "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释玻纤增强机理",
        structured_query=MultiPropertyFilterQuery(
            polymer_family="PA66",
            predicates=[
                PropertyPredicate(
                    property_name_std="tensile_strength",
                    comparator="gte",
                    value_si=150.0,
                )
            ],
        ),
        on_stage=lambda s, d: events_c.append((s, d)),
    )
    assert resp_c.route.mode == "C"
    assert events_c[1][1]["mode"] == "C"
    synthesize_grounded_answer(
        resp_c,
        synthesize_fn=lambda _q, _p: "玻纤提升力学性能 [doc-0|blk-0|p.1]。",
        verify_fn=lambda _q, _p, draft: draft,
        on_stage=lambda s, d: events_c.append((s, d)),
    )
    assert [s for s, _ in events_c] == [
        "routing",
        "retrieving",
        "reranking",
        "synthesizing",
        "verifying",
    ]

    # Direct search_literature emits retrieving -> reranking.
    lit_events: list[tuple[str, dict[str, Any]]] = []
    lit_res = retriever.search_literature(
        "玻纤增强机理",
        on_stage=lambda s, d: lit_events.append((s, d)),
    )
    assert not lit_res.abstained
    assert [s for s, _ in lit_events] == ["retrieving", "reranking"]

    # Callback exceptions never break retrieval or synthesis.
    def _boom(_stage: str, _detail: dict[str, Any]) -> None:
        raise RuntimeError("callback failure")

    safe_b = retriever.query("玻璃纤维增强机理是什么？", on_stage=_boom)
    assert not safe_b.abstained
    safe_ans = synthesize_grounded_answer(
        safe_b,
        synthesize_fn=lambda _q, _p: "玻纤提升力学性能 [doc-0|blk-0|p.1]。",
        verify_fn=lambda _q, _p, draft: draft,
        on_stage=_boom,
    )
    assert not safe_ans.abstained


# ---------------------------------------------------------------------------
# SSE streaming router tests
# ---------------------------------------------------------------------------


def test_format_sse_event() -> None:
    frame = format_sse_event("stage", {"stage": "routing", "label": "正在路由"})
    assert frame.startswith("event: stage\ndata: ")
    assert frame.endswith("\n\n")
    assert '"正在路由"' in frame


def test_streaming_router_stages_dedup_done_and_openapi() -> None:
    class _StageService:
        def answer_query(self, body: AnswerRequest, on_stage: Any = None) -> AnswerResponse:
            # Duplicate bare routing should be deduplicated against initial frame.
            on_stage("routing", {})
            on_stage("retrieving", {"mode": "B", "trigger_reasons": []})
            on_stage("reranking", {"candidates": 3})
            on_stage("synthesizing", {"passages": 2, "mode": "B"})
            on_stage("verifying", {"passages": 2})
            return _sample_answer_response(query=body.query, mode="B")

    app = FastAPI()
    app.include_router(
        create_streaming_router(_StageService(), enforce_scope=lambda s: s)
    )
    with TestClient(app) as client:
        openapi = client.get("/openapi.json")
        assert "/api/v1/answer/stream" not in openapi.json()["paths"]

        resp = client.post(
            "/api/v1/answer/stream",
            json={"query": "为什么玻纤能增强 PA66？"},
        )
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]
    assert resp.headers["cache-control"] == "no-cache"
    assert resp.headers["x-accel-buffering"] == "no"

    import json

    events = _parse_sse(resp.text)
    stage_names = [json.loads(data)["stage"] for name, data in events if name == "stage"]
    assert stage_names == ["routing", "retrieving", "reranking", "synthesizing", "verifying"]
    for name, data in events:
        if name == "stage":
            payload = json.loads(data)
            assert payload["label"] == STAGE_LABELS[payload["stage"]]
    done_payloads = [json.loads(data) for name, data in events if name == "done"]
    assert len(done_payloads) == 1
    parsed_answer = AnswerResponse.model_validate(done_payloads[0])
    assert parsed_answer.route.mode == "B"


def test_streaming_router_mode_a_stub_keepalive_error_redaction_and_scope(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 1. Stub service without on_stage parameter (e.g. _FakeGatewayService).
    class _NoHookService:
        def answer_query(self, body: AnswerRequest) -> AnswerResponse:
            return _sample_answer_response(query=body.query, mode="A")

    app_stub = FastAPI()
    app_stub.include_router(
        create_streaming_router(_NoHookService(), enforce_scope=lambda s: s)
    )
    with TestClient(app_stub) as client:
        resp = client.post("/api/v1/answer/stream", json={"query": "Zytel 70G33L 拉伸强度？"})
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    assert [n for n, _ in events] == ["stage", "done"]

    # 2. Keepalive emitted when worker sleeps past keepalive_interval_s.
    class _SlowService:
        def answer_query(self, body: AnswerRequest, on_stage: Any = None) -> AnswerResponse:
            time.sleep(0.18)
            return _sample_answer_response(query=body.query, mode="A")

    app_slow = FastAPI()
    app_slow.include_router(
        create_streaming_router(
            _SlowService(),
            enforce_scope=lambda s: s,
            keepalive_interval_s=0.04,
        )
    )
    with TestClient(app_slow) as client:
        resp = client.post("/api/v1/answer/stream", json={"query": "slow"})
    assert ": keepalive" in resp.text

    # 3. Error event returns generic message and logs redacted exception server-side.
    import json

    class _ErrorService:
        def answer_query(self, _body: AnswerRequest, on_stage: Any = None) -> AnswerResponse:
            raise RuntimeError(
                "db fail postgresql://admin:super-secret-pw@localhost/kb Bearer tok-abc123"
            )

    app_err = FastAPI()
    app_err.include_router(
        create_streaming_router(_ErrorService(), enforce_scope=lambda s: s)
    )
    with caplog.at_level("ERROR", logger="polymer_kb.gateway.audit"), TestClient(app_err) as client:
        resp = client.post("/api/v1/answer/stream", json={"query": "boom"})
    assert resp.status_code == 200
    assert "super-secret-pw" not in resp.text
    assert "tok-abc123" not in resp.text
    err_events = _parse_sse(resp.text)
    assert err_events[-1][0] == "error"
    err_payload = json.loads(err_events[-1][1])
    assert err_payload["message"] == "Internal server error."
    assert "super-secret-pw" not in caplog.text
    assert "tok-abc123" not in caplog.text
    assert "[REDACTED]" in caplog.text

    # 4. Scope enforcement returns HTTP 403 before starting stream (top-level & nested).
    def _deny_private(scope: str) -> str:
        if scope != "public":
            raise HTTPException(status_code=403, detail="forbidden_scope")
        return scope

    app_scope = FastAPI()
    app_scope.include_router(
        create_streaming_router(_NoHookService(), enforce_scope=_deny_private)
    )
    with TestClient(app_scope) as client:
        r_top = client.post(
            "/api/v1/answer/stream",
            json={"query": "q", "caller_scope_filter": "project:secret"},
        )
        r_nested = client.post(
            "/api/v1/answer/stream",
            json={
                "query": "q",
                "caller_scope_filter": "public",
                "structured_query": {
                    "caller_scope_filter": "project:secret",
                    "predicates": [
                        {
                            "property_name_std": "tensile_strength",
                            "comparator": "gte",
                            "value_si": 100.0,
                        }
                    ],
                },
            },
        )
    assert r_top.status_code == 403
    assert r_nested.status_code == 403


def test_schemas_backward_compat_and_multiturn_fields() -> None:
    req = AnswerRequest(query="hello")
    assert req.conversation_history == []

    turn = ConversationTurnPayload(query="Zytel 70G33L tensile strength?", grades=["Zytel 70G33L"])
    req2 = AnswerRequest(query="And HDT?", conversation_history=[turn])
    assert len(req2.conversation_history) == 1

    resp = _sample_answer_response()
    assert resp.resolved_query is None
    resp2 = _sample_answer_response(resolved_query="Zytel 70G33L 的湿态拉伸强度是多少？")
    assert resp2.resolved_query == "Zytel 70G33L 的湿态拉伸强度是多少？"


# ---------------------------------------------------------------------------
# UI invariants & JS syntax tests
# ---------------------------------------------------------------------------


def test_ui_sse_and_multiturn_invariants_and_js_check(tmp_path: Any) -> None:
    page = render_web_ui_html()
    for token in (
        "/api/v1/answer/stream",
        "/api/v1/answer",
        'id="use-context"',
        'id="clear-context-btn"',
        'id="stream-stage-bar"',
        'id="stream-stage-label"',
        'id="answer-resolved-query"',
        "parseSseFrames",
        "runSyncAnswerFallback",
        "已承接上下文改写为：",
    ):
        assert token in page

    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert forbidden not in page
    for cdn in (
        "https://",
        "http://",
        "fonts.googleapis",
        "unpkg.com",
        "jsdelivr",
    ):
        assert cdn not in page

    match = re.search(r"<script>\s*(.*?)\s*</script>", page, re.DOTALL)
    assert match is not None
    node = shutil.which("node")
    if node is not None:
        js_path = tmp_path / "ui_wave7c.js"
        js_path.write_text(match.group(1), encoding="utf-8")
        proc = subprocess.run(
            [node, "--check", str(js_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout

        # MF-3: Verify parseSseFrames handles CRLF split across chunk boundaries and flushFinal.
        fn_match = re.search(
            r"(function parseSseFrames\(buffer, flushFinal\) \{.*?\n  \})",
            match.group(1),
            re.DOTALL,
        )
        assert fn_match is not None
        assert "reader.cancel" in match.group(1)
        assert "流式响应解析失败。" in match.group(1)
        harness = (
            fn_match.group(1)
            + "\n"
            + r"""
const assert = require("assert");
function runChunks(chunks) {
  let buf = "";
  const out = [];
  for (const ch of chunks) {
    buf += ch;
    const res = parseSseFrames(buf, false);
    buf = res.rest;
    out.push(...res.events);
  }
  const tail = parseSseFrames(buf, true);
  out.push(...tail.events);
  return out;
}
// Case 1: split \r\n between event and data lines
const c1 = runChunks(["event: done\r", "\ndata: {\"ok\":true}\r\n\r\n"]);
assert.strictEqual(c1.length, 1);
assert.strictEqual(c1[0].event, "done");
assert.deepStrictEqual(c1[0].data, { ok: true });

// Case 2: split \r\n inside frame must not fabricate a \n\n frame break
const c2Chunks = ["event: stage\r\ndata: {\"stage\":\r", "\n\"routing\"}\r\n\r\n"];
const c2Split = runChunks(c2Chunks);
const c2Joined = runChunks([c2Chunks.join("")]);
assert.strictEqual(c2Split.length, 1);
assert.deepStrictEqual(c2Split, c2Joined);

// Case 3: split \r\n across multi-line data field preserves both lines in one frame
const c3 = runChunks(["event: stage\r\ndata: {\"stage\":\r", "\ndata: \"routing\"}\r\n\r\n"]);
assert.strictEqual(c3.length, 1);
assert.strictEqual(c3[0].event, "stage");
assert.strictEqual(c3[0].raw, "{\"stage\":\n\"routing\"}");

// Case 4: split final \r\n\r\n boundary
const c4 = runChunks(["event: done\r\ndata: {\"ok\":1}\r\n\r", "\n"]);
assert.strictEqual(c4.length, 1);
assert.strictEqual(c4[0].event, "done");
assert.deepStrictEqual(c4[0].data, { ok: 1 });

// Case 5: flushFinal normalizes trailing bare \r and flushes incomplete frame
const c5 = parseSseFrames("event: done\rdata: {\"ok\":2}", true);
assert.strictEqual(c5.events.length, 1);
assert.strictEqual(c5.events[0].event, "done");
assert.deepStrictEqual(c5.events[0].data, { ok: 2 });
assert.strictEqual(c5.rest, "");
console.log("OK");
"""
        )
        harness_path = tmp_path / "test_parse_sse_frames.js"
        harness_path.write_text(harness, encoding="utf-8")
        res = subprocess.run(
            [node, str(harness_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr or res.stdout
        assert "OK" in res.stdout


# ---------------------------------------------------------------------------
# End-to-end app.py + service.py + cli.py multi-turn & SSE integration tests
# ---------------------------------------------------------------------------


def test_app_sse_stream_and_service_multiturn_end_to_end() -> None:
    import json

    from polymer_kb.api.app import create_app
    from polymer_kb.api.auth import AuthPolicy, AuthPrincipal
    from polymer_kb.api.service import PolymerKBService

    seen_queries: list[str] = []

    class _SpyRetriever:
        def query(
            self,
            query_text: str,
            *,
            on_stage: Any = None,
            **_kwargs: Any,
        ) -> QueryResponse:
            seen_queries.append(query_text)
            if callable(on_stage):
                on_stage("routing", {})
                on_stage("retrieving", {"mode": "B"})
                on_stage("reranking", {"candidates": 2})
            return QueryResponse(
                query=query_text,
                route=RouteDecision(
                    mode="B",
                    triggered_mode_a=False,
                    trigger_reasons=(),
                    has_mechanism_intent=True,
                    routing_enabled=True,
                ),
                abstained=False,
                abstention_reason=None,
                gated_structured_facts=None,
                supplementary_context=[],
                mechanism_context=[
                    EvidenceItem(
                        chunk_id="chk_1",
                        chunk_kind="parsed_chunk",
                        block_type="text",
                        evidence_role="literature_text",
                        can_promote_numbers_as_verified_fact=False,
                        doc_id="doc_1",
                        block_id="blk_1",
                        doc_type="PAPER",
                        polymer_family="PA66",
                        canonical_grade="",
                        page_no=2,
                        bbox_json=None,
                        trust_level="model_extracted",
                        scope_tag="public",
                        header_context="Mechanism",
                        body_text="玻纤增强提高拉伸强度。",
                        footnote_text="",
                        searchable_text="玻纤增强提高拉伸强度。",
                        retrieval_score=0.92,
                        rerank_score=0.95,
                        channels=("dense",),
                    )
                ],
                experiment_id="E4b",
            )

    def _synth(q: str, _passages: Any) -> str:
        return f"围绕 {q}，玻纤增强提升拉伸强度 [doc_1|blk_1|p.2]。"

    def _verify(_q: str, _passages: Any, draft: str) -> str:
        return draft

    service = PolymerKBService(
        retriever=_SpyRetriever(),  # type: ignore[arg-type]
        synthesize_fn=_synth,
        answer_verifier=_verify,
        enable_answer_verification=True,
    )
    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-pub": AuthPrincipal(
                caller_id="pub",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
        },
    )
    app = create_app(service, auth_policy=policy, enable_mcp_http=False)
    with TestClient(app) as client:
        # 1) Unauthorized scope rejected with 403 before stream starts
        r_denied = client.post(
            "/api/v1/answer/stream",
            headers={"X-API-Key": "pk-pub"},
            json={"query": "为什么？", "caller_scope_filter": "project:secret"},
        )
        assert r_denied.status_code == 403

        # 2) Stateless direct call (no conversation_history) -> query NOT rewritten
        r_direct = client.post(
            "/api/v1/answer",
            headers={"X-API-Key": "pk-pub"},
            json={"query": "那它在湿态下呢？"},
        )
        assert r_direct.status_code == 200
        assert r_direct.json()["resolved_query"] is None
        assert seen_queries[-1] == "那它在湿态下呢？"

        # 3) SSE stream with conversation_history -> rewrites follow-up & emits all 5 stages + done
        r_stream = client.post(
            "/api/v1/answer/stream",
            headers={"X-API-Key": "pk-pub"},
            json={
                "query": "那它在湿态下呢？",
                "conversation_history": [
                    {
                        "query": "Zytel 70G33L 的干态拉伸强度是多少？",
                        "mode": "A",
                        "grades": ["Zytel 70G33L"],
                        "properties": ["tensile_strength"],
                        "condition_state": "dry",
                    }
                ],
            },
        )
        assert r_stream.status_code == 200
        assert "text/event-stream" in r_stream.headers["content-type"]
        events = _parse_sse(r_stream.text)
        stage_names = [json.loads(data)["stage"] for name, data in events if name == "stage"]
        assert stage_names == ["routing", "retrieving", "reranking", "synthesizing", "verifying"]
        done_body = json.loads(next(data for name, data in events if name == "done"))
        assert done_body["query"] == "那它在湿态下呢？"
        assert done_body["resolved_query"] is not None
        assert "Zytel 70G33L" in done_body["resolved_query"]
        assert "Zytel 70G33L" in seen_queries[-1]


def test_cli_chat_multiturn_context_and_reset(capsys: Any) -> None:
    import argparse

    import polymer_kb.cli as cli_mod
    from polymer_kb.runtime import ProfileTarget

    captured_requests: list[AnswerRequest] = []

    class _FakeChatService:
        def answer_query(self, req: AnswerRequest) -> AnswerResponse:
            captured_requests.append(req)
            resolved = None
            if req.conversation_history:
                from polymer_kb.query.multiturn import resolve_followup_query

                rw = resolve_followup_query(
                    req.query,
                    [t.model_dump() for t in req.conversation_history],
                )
                if rw.rewritten:
                    resolved = rw.resolved_query
            return _sample_answer_response(query=req.query, mode="A", resolved_query=resolved)

    args = argparse.Namespace(
        scope="public",
        cross_doc=False,
        experiment_id="E4b",
        top_k=5,
    )
    target = ProfileTarget(
        profile="v1",
        db_name="polymer_kb",
        collection_name="polymer_knowledge_chunks",
        database_url="postgresql://test/db",
    )
    svc = _FakeChatService()
    history: list[ConversationTurnPayload] = []

    assert cli_mod._dispatch_chat_line(
        args, target, svc, "Zytel 70G33L 的干态拉伸强度是多少？", history=history  # type: ignore[arg-type]
    ) is False
    assert len(history) == 1
    assert captured_requests[-1].conversation_history == []

    assert cli_mod._dispatch_chat_line(
        args, target, svc, "那它在湿态下呢？", history=history  # type: ignore[arg-type]
    ) is False
    assert len(captured_requests[-1].conversation_history) == 1
    out = capsys.readouterr().out
    assert "Context rewrite:" in out
    assert "Zytel 70G33L" in out

    # /reset clears history cleanly
    assert cli_mod._dispatch_chat_line(
        args, target, svc, "/reset", history=history  # type: ignore[arg-type]
    ) is False
    assert history == []

    assert cli_mod._dispatch_chat_line(
        args, target, svc, "那它在湿态下呢？", history=history  # type: ignore[arg-type]
    ) is False
    assert captured_requests[-1].conversation_history == []

    # R-1 regression: UL94 relaxation must NOT produce bogus grade='PA66 UL94'
    from polymer_kb.query.router import parse_structured_query as _parse_sq

    r_ul94 = resolve_followup_query(
        "放宽到 V-2 呢？",
        [
            ConversationTurn(
                query="筛选 PA66 UL94 V-0 的牌号",
                polymer_families=("PA66",),
                properties=("ul94_rating",),
            )
        ],
    )
    assert r_ul94.rewritten is True
    parsed_ul94 = _parse_sq(r_ul94.resolved_query)
    assert parsed_ul94.polymer_family == "PA66"
    assert parsed_ul94.grade is None
    assert len(parsed_ul94.predicates) == 1
    assert parsed_ul94.predicates[0].property_name_std == "ul94_rating"
    assert parsed_ul94.predicates[0].enum_value_std == "V-2"

    # P2 regression: do not duplicate condition word when body already has 湿态
    r_wet_prop = resolve_followup_query(
        "湿态弯曲模量呢？",
        [
            ConversationTurn(
                query="Zytel 70G33L 的干态拉伸强度是多少？",
                grades=("Zytel 70G33L",),
                polymer_families=("PA66",),
                properties=("tensile_strength",),
                condition_state="dry",
            )
        ],
    )
    assert r_wet_prop.rewritten is True
    assert "湿态湿态" not in r_wet_prop.resolved_query

    # MF-5 regression: response with 25 grades must NOT raise ValidationError
    # on ConversationTurnPayload(max_length=20) and must cleanly record history.
    many_facts = [
        _sample_gated_result(grade=f"Zytel 70G{i:02d}L").rows[0]
        for i in range(25)
    ]
    big_gated = _sample_gated_result().model_copy(
        update={"rows": many_facts, "buckets": []}
    )

    class _ManyGradesService:
        def answer_query(self, req: AnswerRequest) -> AnswerResponse:
            return AnswerResponse(
                query=req.query,
                route=RouteDecisionPayload(
                    mode="A",
                    triggered_mode_a=True,
                    trigger_reasons=["property_filter"],
                    has_mechanism_intent=False,
                    routing_enabled=True,
                ),
                abstained=False,
                answer_text="x" * 900,
                query_response=RoutedQueryResponse(
                    query=req.query,
                    route=RouteDecisionPayload(
                        mode="A",
                        triggered_mode_a=True,
                        trigger_reasons=["property_filter"],
                        has_mechanism_intent=False,
                        routing_enabled=True,
                    ),
                    abstained=False,
                    gated_structured_facts=big_gated,
                ),
            )

    big_history: list[ConversationTurnPayload] = []
    assert cli_mod._dispatch_chat_line(
        args,
        target,
        _ManyGradesService(),  # type: ignore[arg-type]
        "筛选拉伸强度 >= 100 MPa 的 PA66 牌号",
        history=big_history,
    ) is False
    assert len(big_history) == 1
    assert len(big_history[0].grades) == 20
    assert len(big_history[0].answer_summary) <= 500
