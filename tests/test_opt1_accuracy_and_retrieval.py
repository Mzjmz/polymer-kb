"""Wave 1 checks for retrieval noise, multi-grade Mode A, parsing, and metrics."""

from __future__ import annotations

import inspect
import json
from typing import Any

import httpx
import pytest
from eval.blind_eval import ANSWER_PROMPT_VERSION, ANSWER_SYSTEM
from eval.metrics import ABSTAIN_PHRASE, _required_measurements, structured_exact_from_rows

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.config import get_settings
from polymer_kb.domain.properties import UnsupportedUnitError, normalize_property_value
from polymer_kb.ingestion.block_builder import build_parsed_blocks
from polymer_kb.ingestion.extractor import _SYSTEM_PROMPT, extract_block_properties
from polymer_kb.ingestion.grade_resolver import DocumentGradeContext, GradeStore
from polymer_kb.ingestion.verifier import (
    ExtractedPropertyCandidate,
    ParsedBlockDraft,
    verify_extracted_candidate,
)
from polymer_kb.query.models import MultiPropertyFilterQuery, PropertyPredicate
from polymer_kb.query.pg_gate import execute_pg_gate
from polymer_kb.query.retriever import (
    HybridRetriever,
    RetrievalConfig,
    is_literature_noise_hit,
)
from polymer_kb.query.router import (
    StructuredParseError,
    dashscope_structured_query_parser,
    parse_structured_query,
)
from polymer_kb.query.sql_builder import build_multi_property_query
from polymer_kb.sync.milvus_store import SearchHit

_UNPARSEABLE = "筛选满足 >= 150 MPa 的未知玄学指标牌号"


def _hit(**overrides: Any) -> SearchHit:
    data: dict[str, Any] = {
        "chunk_id": "chunk-1",
        "score": 0.5,
        "chunk_kind": "parsed_chunk",
        "block_type": "text",
        "doc_id": "doc-1",
        "block_id": "doc-1_p1_text_abc",
        "doc_type": "PAPER",
        "polymer_family": "EPOXY",
        "canonical_grade": "",
        "page_no": 1,
        "bbox_json": "[]",
        "trust_level": "raw_fact",
        "is_searchable": True,
        "scope_tag": "public",
        "header_context": "环氧纳米复合材料",
        "body_text": "纳米粒子通过协同作用提高残炭并增强阻燃机理。",
        "footnote_text": "",
        "searchable_text": "body",
        "exact_tokens": "",
        "channels": ("dense",),
    }
    data.update(overrides)
    return SearchHit(**data)


class _Store:
    def __init__(self, hits: list[SearchHit]) -> None:
        self.hits = list(hits)
        self.calls: list[dict[str, Any]] = []

    def hybrid_search(self, query_text: str, **kwargs: Any) -> list[SearchHit]:
        self.calls.append({"query_text": query_text, **kwargs})
        top_k = int(kwargs.get("top_k") or 0)
        return list(self.hits[:top_k])


def _embed(texts: list[str]) -> list[list[float]]:
    return [[0.1, 0.2] for _ in texts]


def test_experiment_noise_flag_keeps_e0_raw() -> None:
    assert RetrievalConfig.for_experiment("E0").filter_literature_noise is False
    assert RetrievalConfig.for_experiment("E1").filter_literature_noise is True
    assert RetrievalConfig.for_experiment("E4b").filter_literature_noise is True
    assert RetrievalConfig.for_experiment("E1").top_k == 5
    assert RetrievalConfig.for_experiment("E1").recall_k == 20
    assert RetrievalConfig().filter_literature_noise is True


def test_is_literature_noise_hit_rules() -> None:
    assert is_literature_noise_hit(
        _hit(header_context="论文 > References", body_text="长参考文献段落 et al.")
    )
    assert is_literature_noise_hit(
        _hit(header_context="中文标题", body_text="■ REFERENCES (22)")
    )
    assert is_literature_noise_hit(_hit(header_context="标题", body_text="参考文献"))
    assert is_literature_noise_hit(
        _hit(body_text="[1] Smith, A. et al. Polymer, 2020.")
    )
    assert not is_literature_noise_hit(_hit(body_text="[1] Smith, A. wrote a note."))
    for body in (
        "DOI:10.1000/xyz",
        "文章编号：1001-1234",
        "中图分类号：TQ323",
        "文献标识码：A",
        "收稿日期：2020-01-01",
        "关键词：环氧树脂",
        "Key words: epoxy",
        "综述",
        "Abstract",
        "摘要",
    ):
        assert is_literature_noise_hit(_hit(body_text=body)), body
    assert is_literature_noise_hit(
        _hit(body_text="1. Department of Polymer Science, Tsinghua University")
    )
    assert not is_literature_noise_hit(
        _hit(
            body_text=(
                "1. The University laboratory studied the synergistic mechanism "
                "and the composite modulus."
            )
        )
    )
    assert is_literature_noise_hit(
        _hit(body_text="Wang$^{1}$, Li$^{1*}$, Chen$^{2}$")
    )
    assert is_literature_noise_hit(
        _hit(block_id="doc_p1_heading_abc", body_text="Introduction")
    )
    assert is_literature_noise_hit(
        _hit(header_context="论文 > 引言", body_text="引言")
    )
    prose = _hit()
    assert not is_literature_noise_hit(prose)
    assert not is_literature_noise_hit(
        _hit(chunk_kind="property_card", block_type="card", body_text="DOI:10.1/x")
    )
    assert not is_literature_noise_hit(
        _hit(block_type="table", body_text="■ REFERENCES (22)")
    )


def test_search_literature_drops_noise_and_falls_back() -> None:
    prose = _hit(chunk_id="prose", body_text="The char residue rises because of the synergistic mechanism.")
    noise = [
        _hit(chunk_id="doi", body_text="DOI:10.1000/abc"),
        _hit(chunk_id="heading", block_id="doc_p1_heading_111", body_text="引言"),
        _hit(chunk_id="refs", body_text="■ REFERENCES (22)"),
    ]
    seen: list[str] = []

    def rerank(_query: str, documents: list[str], top_n: int | None) -> list[tuple[int, float]]:
        seen.extend(documents)
        limit = len(documents) if top_n is None else min(top_n, len(documents))
        return [(index, 0.9) for index in range(limit)]

    store = _Store([*noise, prose])
    retriever = HybridRetriever(store, _embed, rerank_fn=rerank)
    result = retriever.search_literature("mechanism", alias_registry={})
    assert result.abstained is False
    assert [item.chunk_id for item in result.items] == ["prose"]
    assert seen
    assert all("DOI:10.1000/abc" not in document for document in seen)
    assert all("REFERENCES" not in document for document in seen)
    assert store.calls[-1]["top_k"] == 20

    headings = [
        _hit(chunk_id="h1", block_id="doc_p1_heading_aaa", body_text="引言"),
        _hit(chunk_id="h2", block_id="doc_p1_heading_bbb", body_text="结论"),
    ]
    fallback_store = _Store(headings)
    fallback = HybridRetriever(fallback_store, _embed, rerank_fn=None)
    kept = fallback.search_literature(
        "mechanism",
        alias_registry={},
        config=RetrievalConfig(use_rerank=False, use_dense=False),
    )
    assert kept.abstained is False
    assert {item.chunk_id for item in kept.items} == {"h1", "h2"}


def test_over_fetch_only_when_the_recall_page_is_saturated() -> None:
    noise = [
        _hit(chunk_id=f"n{index}", body_text="DOI:10.1000/xyz", block_id=f"doc_p1_text_{index}")
        for index in range(24)
    ]
    prose = _hit(chunk_id="late", body_text="Pages 2-6 describe the flame retardant mechanism in detail.")
    store = _Store([*noise, prose])
    retriever = HybridRetriever(store, _embed, rerank_fn=None)
    result = retriever.search_literature(
        "mechanism",
        alias_registry={},
        config=RetrievalConfig(use_rerank=False, use_dense=True, top_k=5, recall_k=20),
    )
    assert [item.chunk_id for item in result.items] == ["late"]
    assert [call["top_k"] for call in store.calls] == [20, 40]


def test_multi_grade_parse_and_sql() -> None:
    epoxy = parse_structured_query(
        "What is the dry flexural strength of Araldite LY 556 compared with Epon 828?"
    )
    assert epoxy.grade is None
    assert epoxy.grades == ["Araldite LY 556", "Epon 828"]
    assert epoxy.predicates[0].property_name_std == "flexural_strength"
    assert epoxy.predicates[0].condition_state == "dry"
    zytel = parse_structured_query("Zytel 70G33L 干态拉伸强度与 Zytel 70G30HSL 相比是多少？")
    assert zytel.grade is None
    assert zytel.grades == ["Zytel 70G33L", "Zytel 70G30HSL"]
    built = build_multi_property_query(zytel)
    assert "%(grade_0)s" in built.sql
    assert "%(grade_norm_1)s" in built.sql
    assert built.params["grade_0"] == "Zytel 70G33L"
    assert built.params["grade_1"] == "Zytel 70G30HSL"
    single = build_multi_property_query(
        MultiPropertyFilterQuery(
            grade="Zytel 70G33L",
            predicates=[PropertyPredicate(property_name_std="tensile_strength")],
        )
    )
    lowered = single.sql.lower()
    assert "lower(v.canonical_grade) = lower(%(grade)s)" in lowered
    assert "%(grade_norm)s" in single.sql
    cleaned = MultiPropertyFilterQuery(
        grades=[" Araldite LY 556 ", "", "Araldite LY 556", "Epon 828"],
        predicates=[PropertyPredicate(property_name_std="density")],
    )
    assert cleaned.grades == ["Araldite LY 556", "Epon 828"]


def test_multi_grade_live_gate_returns_both_grades() -> None:
    epoxy = parse_structured_query(
        "What is the dry flexural strength of Araldite LY 556 compared with Epon 828?"
    )
    epoxy_rows = execute_pg_gate(epoxy, database_url=get_settings().database_url)
    epoxy_grades = {row.canonical_grade.casefold() for row in epoxy_rows.rows}
    assert "araldite ly 556" in epoxy_grades
    assert "epon 828" in epoxy_grades
    epoxy_buckets = {bucket.canonical_grade.casefold() for bucket in epoxy_rows.buckets}
    assert "araldite ly 556" in epoxy_buckets
    assert "epon 828" in epoxy_buckets

    zytel = parse_structured_query("Zytel 70G33L 干态拉伸强度与 Zytel 70G30HSL 相比是多少？")
    zytel_rows = execute_pg_gate(zytel, database_url=get_settings().database_url)
    zytel_grades = {row.canonical_grade.casefold() for row in zytel_rows.rows}
    assert "zytel 70g33l" in zytel_grades
    assert "zytel 70g30hsl" in zytel_grades


def test_dual_state_lookup_and_per_clause_predicates() -> None:
    lookup = parse_structured_query("Zytel 70G33L 干态和湿态拉伸强度分别是多少？")
    assert lookup.grade == "Zytel 70G33L"
    assert lookup.grades is None
    assert lookup.predicates[0].condition_state is None
    assert lookup.predicates[0].property_name_std == "tensile_strength"
    english = parse_structured_query(
        "Compare dry and conditioned tensile strength of Zytel 70G33L"
    )
    assert english.grade == "Zytel 70G33L"
    assert english.predicates[0].condition_state is None
    mixed = parse_structured_query("干态拉伸强度不低于 190 MPa 且湿态拉伸强度不低于 130 MPa")
    assert [
        (item.condition_state, item.comparator, item.value_si) for item in mixed.predicates
    ] == [("dry", "gte", 190.0), ("conditioned", "gte", 130.0)]
    with pytest.raises(StructuredParseError, match="structured_parse_failed"):
        parse_structured_query("干态和湿态拉伸强度不低于 190 MPa")

    result = execute_pg_gate(lookup, database_url=get_settings().database_url)
    states = {
        row.conditions.condition_state
        for row in result.rows
        if row.property_name_std == "tensile_strength"
    }
    assert "dry" in states
    assert "conditioned" in states
    assert result.multi_condition_bucket_warning is True


def _parser_client(tmp_path: Any, content: str) -> tuple[DashScopeClient, list[httpx.Request]]:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        body = {"choices": [{"message": {"role": "assistant", "content": content}}]}
        return httpx.Response(200, json=body)

    client = DashScopeClient(
        tmp_path,
        api_key="test-key",
        base_url="https://example.invalid/v1",
        transport=httpx.MockTransport(handler),
    )
    return client, calls


def test_dashscope_structured_query_parser_offline(tmp_path: Any) -> None:
    payload = {
        "predicates": [
            {
                "property_name_std": "tensile_strength",
                "comparator": "gte",
                "value_si": 150,
            }
        ]
    }
    client, calls = _parser_client(tmp_path, json.dumps(payload))
    parser = dashscope_structured_query_parser(client)
    parsed = parse_structured_query(
        _UNPARSEABLE,
        llm_parser=parser,
        caller_scope_filter="lab",
    )
    assert parsed.predicates[0].property_name_std == "tensile_strength"
    assert parsed.predicates[0].value_si == 150
    assert parsed.caller_scope_filter == "lab"
    body = json.loads(calls[0].content)
    assert body["temperature"] == 0
    assert body["model"] == "qwen-plus"
    assert body["response_format"] == {"type": "json_object"}
    assert "tensile_strength" in body["messages"][0]["content"]
    assert "limiting_oxygen_index" in body["messages"][0]["content"]
    parse_structured_query(_UNPARSEABLE, llm_parser=parser, caller_scope_filter="lab")
    assert len(calls) == 1
    cached = list((tmp_path / "extraction").rglob("*.json"))
    assert cached
    record = json.loads(cached[0].read_text(encoding="utf-8"))
    assert record["prompt_version"] == "router-v1"
    assert record["schema_version"] == "mpfq-v1"
    assert record["model_id"] == "qwen-plus"

    offline = HybridRetriever(_Store([]), _embed)
    assert offline.llm_parser is None


@pytest.mark.parametrize(
    "content",
    [
        '{"unparseable": true}',
        '{"predicates": [{"property_name_std": "loi", "comparator": "gte", "value_si": 30}]}',
        "not-json",
        '{"grade": "Zytel 70G33L"}',
    ],
)
def test_dashscope_parser_rejects_bad_payloads(tmp_path: Any, content: str) -> None:
    client, _calls = _parser_client(tmp_path, content)
    parser = dashscope_structured_query_parser(client)
    assert parser(_UNPARSEABLE) is None
    with pytest.raises(StructuredParseError, match="structured_parse_failed"):
        parse_structured_query(_UNPARSEABLE, llm_parser=parser)


def test_build_default_retriever_wires_llm_parser(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    from polymer_kb.api.service import build_default_retriever

    settings = type(
        "Settings",
        (),
        {
            "database_url": "postgresql://example.invalid/polymer",
            "llm_cache_dir": tmp_path,
            "dashscope_api_key": "test-key",
            "dashscope_base_url": "https://example.invalid/v1",
        },
    )()
    monkeypatch.setattr("polymer_kb.api.service.get_settings", lambda: settings)
    monkeypatch.setattr("polymer_kb.api.service.create_index_store", lambda *_a, **_k: object())
    retriever = build_default_retriever()
    assert retriever.llm_parser is not None


@pytest.mark.parametrize(
    ("name", "value", "unit", "si"),
    [
        ("density", "1.39", "g/cm $^{3}$", 1.39),
        ("density", "1.18", "$g/cm^{3}$", 1.18),
        ("density", "1.20", "$g/cm^3$", 1.20),
        ("notched_impact_kj_m2", "13.5", r"$\text{kJ}\cdot\text{m}^{-2}$", 13.5),
        ("hdt", "252", r"$^{\circ}\text{C}$", 252.0),
        ("volume_resistivity", "1e15", r"$\Omega\cdot\text{cm}$", 1e15),
        ("cte", "25", r"$10^{-6}/\text{K}$", 25.0),
    ],
)
def test_latex_units_normalize(name: str, value: str, unit: str, si: float) -> None:
    result = normalize_property_value(name, value, unit)
    assert result.ok is True
    assert result.si_lower == pytest.approx(si)
    if name == "density":
        assert result.si_unit == "g/cm3"


def test_forbidden_units_still_raise() -> None:
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value("notched_impact_kj_m2", "10", "J/m")
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value("cte", "25", "/K")
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value("tensile_strength", "50", "%")


def test_text_footnote_binds_without_changing_the_text_block() -> None:
    html = """
    <table>
      <tr><td>Property</td><td>Test Standard</td><td>Condition</td>
          <td>Zytel 70G33L</td><td>Unit</td></tr>
      <tr><td>Tensile strength</td><td>ISO 527</td><td>Dry, 23 °C 1)</td>
          <td>195</td><td>MPa</td></tr>
      <tr><td>Tensile strength</td><td>ISO 527</td>
          <td>Conditioned, 23 °C, 50% RH 2)</td><td>135</td><td>MPa</td></tr>
    </table>
    """
    drafts = build_parsed_blocks(
        "doc-opt1",
        "run-opt1",
        [
            {"type": "table", "page_idx": 0, "bbox": [0, 10, 400, 200], "table_body": html},
            {
                "type": "text",
                "page_idx": 0,
                "bbox": [0, 220, 400, 250],
                "text": "2) Conditioned, 23 °C, 50% RH",
            },
            {
                "type": "table",
                "page_idx": 1,
                "bbox": [0, 10, 400, 180],
                "table_body": (
                    "<table><tr><td>Property</td><td>Value</td></tr>"
                    "<tr><td>Density</td><td>1.14</td></tr></table>"
                ),
            },
            {
                "type": "text",
                "page_idx": 1,
                "bbox": [0, 220, 400, 260],
                "text": "1) The experiment continued after the density measurement.",
            },
        ],
    )
    notes = [draft for draft in drafts if draft.block_type == "text"]
    assert len(notes) == 2
    assert all("_text_" in draft.block_id for draft in notes)
    assert notes[0].content_text == "2) Conditioned, 23 °C, 50% RH"
    tables = [draft for draft in drafts if draft.block_type == "table"]
    assert tables[0].table_grid_json is not None
    assert "2" in tables[0].table_grid_json["footnote_map"]
    assert "Conditioned, 23 °C, 50% RH" in (tables[0].linked_footnote_text or "")
    assert tables[1].table_grid_json is not None
    assert "1" not in tables[1].table_grid_json["footnote_map"]
    assert not tables[1].linked_footnote_text


def _cell(
    text: str,
    *,
    row_headers: list[str] | None = None,
    col_headers: list[str] | None = None,
    markers: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "text": text,
        "row_headers": list(row_headers or []),
        "col_headers": list(col_headers or []),
        "footnote_markers": list(markers or []),
    }


def _zytel_table(*, leak: bool) -> ParsedBlockDraft:
    label = "Tensile strength"
    rows = [
        [
            _cell("Property"),
            _cell("Test Standard"),
            _cell("Condition"),
            _cell("Zytel 70G33L"),
            _cell("Zytel 70G30HSL"),
            _cell("Unit"),
        ],
        [
            _cell(label),
            _cell("ISO 527", row_headers=[label], col_headers=["Test Standard"]),
            _cell("Dry, 23 °C 1)", row_headers=[label], col_headers=["Condition"], markers=["1"]),
            _cell("195", row_headers=[label], col_headers=["Zytel 70G33L"]),
            _cell(
                "180",
                row_headers=[label],
                col_headers=["Zytel 70G30HSL"],
                markers=["9"] if leak else None,
            ),
            _cell("MPa", row_headers=[label], col_headers=["Unit"]),
        ],
        [
            _cell(label),
            _cell("ISO 527", row_headers=[label], col_headers=["Test Standard"]),
            _cell(
                "Conditioned, 23 °C, 50% RH 2)",
                row_headers=[label],
                col_headers=["Condition"],
                markers=["2"],
            ),
            _cell("135", row_headers=[label], col_headers=["Zytel 70G33L"]),
            _cell("122", row_headers=[label], col_headers=["Zytel 70G30HSL"]),
            _cell("MPa", row_headers=[label], col_headers=["Unit"]),
        ],
        [
            _cell(label),
            _cell("ISO 527", row_headers=[label], col_headers=["Test Standard"]),
            _cell("Other 3)", row_headers=[label], col_headers=["Condition"], markers=["3"]),
            _cell("100", row_headers=[label], col_headers=["Zytel 70G33L"]),
            _cell("90", row_headers=[label], col_headers=["Zytel 70G30HSL"]),
            _cell("MPa", row_headers=[label], col_headers=["Unit"]),
        ],
    ]
    return ParsedBlockDraft(
        doc_id="doc-1",
        parser_run_id="run-1",
        block_type="table",
        page_no=1,
        block_id="block-zytel",
        content_hash="hash-opt1",
        table_grid_json={
            "has_valid_header": True,
            "header_row_count": 1,
            "num_rows": len(rows),
            "num_cols": 6,
            "cells": rows,
            "footnote_map": {
                "1": "1) Dry, 23 °C",
                "2": "2) Conditioned, 23 °C, 50% RH",
                "3": "3) unrelated",
                "9": "9) sibling grade only",
            },
        },
    )


def _verify(raw: str, row: int, col: int, block: ParsedBlockDraft) -> list[str]:
    store = GradeStore()
    store.register_grade(canonical_grade="Zytel 70G33L", grade_id="g-l", polymer_family="PA66")
    store.register_grade(canonical_grade="Zytel 70G30HSL", grade_id="g-h", polymer_family="PA66")
    context = DocumentGradeContext(
        primary_grade_id="g-l",
        primary_canonical_grade="Zytel 70G33L",
        is_single_grade_table=False,
        polymer_family="PA66",
        doc_id="doc-1",
    )
    draft = verify_extracted_candidate(
        ExtractedPropertyCandidate.model_validate(
            {
                "property_name_std": "tensile_strength",
                "raw_value_str": raw,
                "raw_unit": "MPa",
                "source_row_idx": row,
                "source_col_idx": col,
                "evidence_page": 1,
            }
        ),
        block,
        context,
        store,
    )
    return list(draft.bound_footnote_markers)


def test_condition_column_markers_bind_without_grade_leak() -> None:
    clean = _zytel_table(leak=False)
    assert _verify("195", 1, 3, clean) == ["1"]
    assert _verify("180", 1, 4, clean) == ["1"]
    assert _verify("135", 2, 3, clean) == ["2"]
    assert _verify("122", 2, 4, clean) == ["2"]
    leaked = _zytel_table(leak=True)
    left = _verify("195", 1, 3, leaked)
    right = _verify("180", 1, 4, leaked)
    assert left == ["1"]
    assert "9" not in left
    assert "3" not in left
    assert "9" in right
    assert "1" in right
    assert "3" not in _verify("135", 2, 3, leaked)


def test_sentence_scoped_grade_inheritance() -> None:
    known = ["Zytel 70G33L", "Zytel 70G30HSL", "Araldite LY 556", "Epon 828"]
    comparison = {
        "question_type": "condition_grade_comparison",
        "expected_mode": "A",
        "should_abstain": False,
        "blocked_by_review": False,
        "expected_grades": ["Zytel 70G33L"],
        "forbidden_grades": [],
        "query": "Compare the dry tensile strength of Zytel 70G33L with Zytel 70G30HSL",
        "reference_answer": (
            "Dry tensile strength is 195 MPa for Zytel 70G33L and 180 MPa for Zytel 70G30HSL."
        ),
    }
    assert structured_exact_from_rows(
        comparison,
        [{"canonical_grade": "Zytel 70G33L", "raw_value_str": "195"}],
        known,
    ) is True
    epoxy = {
        "question_type": "interval_filter",
        "expected_mode": "A",
        "should_abstain": False,
        "blocked_by_review": False,
        "expected_grades": ["Araldite LY 556"],
        "forbidden_grades": ["Epon 828"],
        "query": "筛选干态拉伸强度不低于 80 MPa 且弯曲强度不低于 120 MPa 的环氧树脂牌号",
        "reference_answer": (
            "干态同时满足拉伸强度不低于 80 MPa 且弯曲强度不低于 120 MPa 的环氧树脂牌号是 "
            "Araldite LY 556（85 MPa，125 MPa）。Epon 828 为 72 MPa 和 110 MPa。"
        ),
    }
    numbers, _enums = _required_measurements(epoxy, known)
    assert "85" in numbers
    assert "125" in numbers
    assert "72" not in numbers
    assert "110" not in numbers
    assert "556" not in numbers
    assert structured_exact_from_rows(
        epoxy,
        [
            {"canonical_grade": "Araldite LY 556", "raw_value_str": "85"},
            {"canonical_grade": "Araldite LY 556", "raw_value_str": "125"},
        ],
        known,
    ) is True


def test_extractor_negative_scope_keeps_ext_v1() -> None:
    assert "sample-per-row academic tables" in _SYSTEM_PROMPT
    assert "notched_impact_kj_m2" in _SYSTEM_PROMPT
    assert "ppm/K" in _SYSTEM_PROMPT
    assert "limiting_oxygen_index" in _SYSTEM_PROMPT
    assert "melt_flow_rate" in _SYSTEM_PROMPT
    assert "MVR" in _SYSTEM_PROMPT
    assert "Omit Limiting Oxygen Index" not in _SYSTEM_PROMPT
    assert "T5%" in _SYSTEM_PROMPT
    assert "Young's modulus change (%)" in _SYSTEM_PROMPT
    default = inspect.signature(extract_block_properties).parameters["prompt_version"].default
    assert default == "ext-v1"


def test_answer_prompt_permits_cited_synthesis() -> None:
    assert ANSWER_PROMPT_VERSION == "s5-02-answer-v2"
    assert ABSTAIN_PHRASE in ANSWER_SYSTEM
    assert "atomistic equations" in ANSWER_SYSTEM
    assert "Do not invent grades, numbers, standards, or mechanisms." in ANSWER_SYSTEM
