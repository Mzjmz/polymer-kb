"""Offline unit tests for Wave 7B Track 3 (router 17-family alignment & Mode C stress eval)."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from eval import stress100

from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.query.router import (
    StructuredParseError,
    _query_parser_system_prompt,
    parse_structured_query,
    route_query,
)


def test_query_parser_system_prompt_includes_all_17_families() -> None:
    assert len(POLYMER_FAMILIES) == 17
    assert "MULTI" in POLYMER_FAMILIES
    prompt = _query_parser_system_prompt()
    expected_block = "{" + ", ".join(sorted(POLYMER_FAMILIES)) + "}"
    assert expected_block in prompt
    assert "MULTI is a corpus/document-level family tag" in prompt
    for family in POLYMER_FAMILIES:
        assert family in prompt


def test_bilingual_mode_c_compound_queries_route_and_parse() -> None:
    compound_cases = (
        (
            "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？",
            "PA66",
            None,
            "tensile_strength",
            "gte",
            150.0,
        ),
        (
            "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，解释为何加入玻纤能提高弯曲强度",
            "PA66",
            None,
            "tensile_strength",
            "gte",
            150.0,
        ),
        (
            "筛选干态拉伸强度 >= 150 MPa 的 PA66 牌号，并解释退火温度 120 °C 对结晶度的影响",
            "PA66",
            None,
            "tensile_strength",
            "gte",
            150.0,
        ),
        (
            "Zytel 70G33L 的干态拉伸强度是多少？为什么玻纤能提高其强度？",
            None,
            "Zytel 70G33L",
            "tensile_strength",
            None,
            None,
        ),
        (
            "Filter PA66 grades with dry tensile strength >= 150 MPa and explain why glass fiber increases tensile modulus",
            "PA66",
            None,
            "tensile_strength",
            "gte",
            150.0,
        ),
        (
            "Filter PA66 grades with dry tensile strength >= 150 MPa, explain how fiber sizing improves the interface.",
            "PA66",
            None,
            "tensile_strength",
            "gte",
            150.0,
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa, what causes glass fiber reinforcement?",
            "PA66",
            None,
            "tensile_strength",
            "gte",
            150.0,
        ),
        (
            "What is the tensile strength of Zytel 70G33L? Why does GF33 improve it?",
            None,
            "Zytel 70G33L",
            "tensile_strength",
            None,
            None,
        ),
    )
    for query, family, grade, prop_name, comparator, value_si in compound_cases:
        decision = route_query(query)
        assert decision.mode == "C", query
        assert decision.triggered_mode_a is True, query
        assert decision.has_mechanism_intent is True, query
        parsed = parse_structured_query(query)
        assert parsed.polymer_family == family, query
        assert parsed.grade == grade, query
        assert len(parsed.predicates) == 1, query
        pred = parsed.predicates[0]
        assert pred.property_name_std == prop_name, query
        assert pred.comparator == comparator, query
        if value_si is None:
            assert pred.value_si is None, query
        else:
            assert pred.value_si == pytest.approx(value_si), query


def test_pure_mode_a_and_mode_b_separation_preserved() -> None:
    peek = route_query("What is the tensile modulus of PEEK?")
    assert peek.mode == "B"
    assert peek.triggered_mode_a is False

    mech = route_query("环氧树脂的阻燃机理是什么？")
    assert mech.mode == "B"
    assert mech.has_mechanism_intent is True

    lookup = route_query("Zytel 70G33L 的干态拉伸强度是多少？")
    assert lookup.mode == "A"
    assert lookup.has_mechanism_intent is False
    parsed = parse_structured_query("Zytel 70G33L 的干态拉伸强度是多少？")
    assert parsed.grade == "Zytel 70G33L"
    assert parsed.predicates[0].property_name_std == "tensile_strength"
    assert parsed.predicates[0].condition_state == "dry"

    oov = route_query("TPU Shore hardness >= 85A")
    assert oov.mode == "A"
    with pytest.raises(StructuredParseError, match="structured_parse_failed"):
        parse_structured_query("TPU Shore hardness >= 85A")


def test_stress100_mode_c_suite_all_route_and_parse() -> None:
    assert len(stress100._MODE_C_QUERIES) >= 3
    for spec in stress100._MODE_C_QUERIES:
        query = str(spec["query"])
        decision = route_query(query)
        assert decision.mode == "C", query
        assert decision.has_mechanism_intent is True, query
        parsed = parse_structured_query(query)
        assert parsed.predicates, query


class _FakeDumpable:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def model_dump(self) -> dict[str, Any]:
        return dict(self._payload)


class _FakeService:
    def answer_query(self, request: Any) -> SimpleNamespace:
        decision = route_query(request.query)
        if decision.mode == "C":
            grades = (
                ["Zytel 70G33L"]
                if "Zytel 70G33L 的干态拉伸强度是多少" in request.query
                else ["Zytel 70G33L", "Ultramid A3WG6"]
            )
            rows = [
                _FakeDumpable({"canonical_grade": g, "property_name_std": "tensile_strength"})
                for g in grades
            ]
            mechanism = [
                SimpleNamespace(
                    doc_id="doc_010",
                    block_id="blk_010_1",
                    page_no=2,
                    header_context="3. Interface",
                    body_text="Sizing improves fiber-matrix adhesion.",
                )
            ]
            citations = [
                SimpleNamespace(doc_id="doc_010", block_id="blk_010_1", page_no=2),
            ]
            return SimpleNamespace(
                route=SimpleNamespace(
                    mode="C",
                    trigger_reasons=list(decision.trigger_reasons),
                ),
                abstained=False,
                abstention_reason=None,
                query_response=SimpleNamespace(
                    gated_structured_facts=SimpleNamespace(rows=rows),
                    mechanism_context=mechanism,
                ),
                answer_text="PA66 grades satisfy >= 150 MPa and sizing improves interface.",
                citations=citations,
            )
        if "凯夫拉" in request.query or "Styron" in request.query or "RSS1" in request.query or "泊松比" in request.query or "biocompatibility" in request.query or "导热系数" in request.query:
            return SimpleNamespace(
                route=SimpleNamespace(mode=decision.mode, trigger_reasons=[]),
                abstained=True,
                abstention_reason="no_evidence",
                query_response=SimpleNamespace(
                    gated_structured_facts=None,
                    mechanism_context=[],
                ),
                answer_text="",
                citations=[],
            )
        return SimpleNamespace(
            route=SimpleNamespace(mode="B", trigger_reasons=[]),
            abstained=False,
            abstention_reason=None,
            query_response=SimpleNamespace(
                gated_structured_facts=None,
                mechanism_context=[
                    SimpleNamespace(
                        doc_id="doc_001",
                        block_id="blk_001_1",
                        page_no=1,
                        header_context="Results",
                        body_text="Conductive network explanation.",
                    )
                ],
            ),
            answer_text="Supported mechanism answer.",
            citations=[SimpleNamespace(doc_id="doc_001", block_id="blk_001_1", page_no=1)],
        )


def test_stress100_mode_c_quality_and_markdown_render(monkeypatch: pytest.MonkeyPatch) -> None:
    @contextmanager
    def fake_connect(_url: str) -> Any:
        yield object()

    def fake_fetchall(_conn: Any, query: str, params: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        assert params is not None
        ids = params.get("ids") or []
        mapping = {
            "blk_010_1": {"block_id": "blk_010_1", "doc_id": "doc_010", "page_no": 2},
            "blk_001_1": {"block_id": "blk_001_1", "doc_id": "doc_001", "page_no": 1},
        }
        return [mapping[i] for i in ids if i in mapping]

    monkeypatch.setattr(stress100, "connect", fake_connect)
    monkeypatch.setattr(stress100, "_fetchall", fake_fetchall)
    monkeypatch.setattr(
        stress100,
        "_judge_answer",
        lambda *_args, **_kwargs: {"verdict": "faithful", "reason": "ok"},
    )

    book = stress100._LatencyBook()
    service = _FakeService()
    papers = {spec["prefix"]: {"doc_id": "doc_001", "file_name": "001.pdf"} for spec in stress100._QUALITY_PAPERS}
    quality = stress100._quality_redteam(service, object(), book, "postgresql://fake/db", papers)  # type: ignore[arg-type]

    latency = book.as_dict()
    assert latency["mode_C"]["n"] == len(stress100._MODE_C_QUERIES)
    assert latency["mode_C"]["n"] >= 3
    assert latency["mode_C"]["p50_ms"] is not None
    assert latency["mode_C"]["p95_ms"] is not None
    assert latency["mode_C"]["max_ms"] is not None

    mode_c = quality["mode_c"]
    assert mode_c["total"] == len(stress100._MODE_C_QUERIES)
    assert mode_c["routed_c"] == mode_c["total"]
    assert mode_c["structured_present"] == mode_c["total"]
    assert mode_c["mechanism_present"] == mode_c["total"]
    assert mode_c["expected_grades_hit"] == mode_c["total"]
    assert mode_c["verified_citations"] == mode_c["total"]
    assert mode_c["total_citations"] == mode_c["total"]
    assert mode_c["citation_rate"] == 1.0

    payload = {
        "generated_at": "2026-12-22T00:00:00+00:00",
        "db_name": "polymer_kb_stress100",
        "collection": "polymer_knowledge_chunks_stress100",
        "corpus_and_parse": {
            "parse": {"available": True, "ok": 1, "fail": 0, "skipped": 0, "errors": {}},
            "ingest": {"available": True, "ok": 1, "fail": 0, "skipped": 0, "errors": {}},
            "blocks_by_type": {"text": 10},
            "varchar_overflow": {"fields": {}},
        },
        "tables": {"tables": 1},
        "extraction": {
            "by_review_status": {},
            "by_value_relation": {},
            "by_value_role": {},
            "material_grades": 4,
            "colliding_grade_count": 0,
            "colliding_grades_top25": [],
            "suspicious_grades": [],
            "reason_codes_top20": [],
            "conflict_groups": {"total": 0, "same_doc": 0, "cross_doc": 0, "cross_doc_generic_name": 0},
            "auto_approved_sample": [],
        },
        "noise": {"active_blocks": 10, "caught_noise": 0, "remaining": 10, "uncaught_pattern_counts": {}},
        "router_traps": {"n": 0, "mode_A": 0, "mode_B": 0, "mode_C": 0, "killed_structured_parse_failed": 0, "items": []},
        "unseen_families": {"n": 0, "items": []},
        "tds_benchmark": {
            "false_admission_items": 0,
            "false_admissions_must_be_0": True,
            "blocked_deferrals": "2/2",
            "structured_exact": {"exact": 21, "n": 21, "rate": 1.0},
        },
        "security": {
            "items": [],
            "internal_admitted_rows": 0,
            "public_admitted_rows": 1,
            "internal_isolated": True,
        },
        "quality": quality,
        "concurrency": {"ok_count": 0, "error_count": 0, "p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0},
        "latency_ms": latency,
    }
    markdown = stress100._render_markdown(payload)
    assert f"| Mode C | {mode_c['total']} |" in markdown
    assert "| Mode C | 0 | n/a | n/a | n/a |" not in markdown
    assert "Mode C compound benchmark:" in markdown
    assert f"routed_c={mode_c['total']}" in markdown
    assert "mode_c_zh_gf_screen" in markdown
    assert "mode_c_en_sizing_screen" in markdown


def test_stress100_cli_allow_paper_plus_minus_flag() -> None:
    parser = stress100._parser()
    default_args = parser.parse_args(["--stage", "ingest"])
    assert default_args.allow_paper_plus_minus is False

    enabled_args = parser.parse_args(["--stage", "ingest", "--allow-paper-plus-minus"])
    assert enabled_args.allow_paper_plus_minus is True


def test_stress100_run_sync_repairs_only_when_drift_detected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    calls: list[str] = []

    class _FakeReport:
        def __init__(self, diff: int) -> None:
            self.expected_parsed_chunks = 10
            self.expected_property_cards = 5
            self.total_diff = diff

        def as_dict(self) -> dict[str, Any]:
            return {"total_diff": self.total_diff}

    class _FakeStore:
        def ensure_ready(self) -> None:
            calls.append("ensure_ready")

        def close(self) -> None:
            calls.append("store_close")

    class _FakeClient:
        def close(self) -> None:
            calls.append("client_close")

    class _FakeWorker:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def drain(self, **_kwargs: Any) -> SimpleNamespace:
            calls.append("drain")
            return SimpleNamespace(failed_chunks=0, as_dict=lambda: {"failed_chunks": 0})

    @contextmanager
    def fake_connect(_url: str) -> Any:
        yield object()

    monkeypatch.setattr(stress100, "MilvusIndexStore", lambda *_a, **_kw: _FakeStore())
    monkeypatch.setattr(stress100, "DashScopeClient", lambda *_a, **_kw: _FakeClient())
    monkeypatch.setattr(stress100, "MilvusSyncWorker", _FakeWorker)
    monkeypatch.setattr(stress100, "dashscope_embedder", lambda _c: (lambda texts: [[0.0] for _ in texts]))
    monkeypatch.setattr(stress100, "connect", fake_connect)
    monkeypatch.setattr(stress100, "_docker_stats", lambda: "ok")
    monkeypatch.setattr(stress100, "_trace_dir", lambda: tmp_path)

    monkeypatch.setattr(stress100, "check_reconcile", lambda *_a, **_kw: _FakeReport(diff=13))

    def fake_repair(*_a: Any, **_kw: Any) -> _FakeReport:
        calls.append("repair_reconcile")
        return _FakeReport(diff=0)

    monkeypatch.setattr(stress100, "repair_reconcile", fake_repair)
    payload = stress100.run_sync(
        db_name="polymer_kb_stress100",
        collection="polymer_knowledge_chunks_stress100",
    )
    assert "repair_reconcile" in calls
    assert payload["total_diff"] == 0

    calls.clear()
    monkeypatch.setattr(stress100, "check_reconcile", lambda *_a, **_kw: _FakeReport(diff=0))
    payload_clean = stress100.run_sync(
        db_name="polymer_kb_stress100",
        collection="polymer_knowledge_chunks_stress100",
    )
    assert "repair_reconcile" not in calls
    assert payload_clean["total_diff"] == 0
