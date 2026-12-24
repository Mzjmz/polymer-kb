"""Offline tests for Wave 8 W8-03: bilingual highlights, service wiring, and Mode D guardrails."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import polymer_kb.api.service as service_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal
from polymer_kb.api.schemas import (
    AnswerRequest,
    EvidenceItemPayload,
    ExperimentAdviseRequest,
    LiteratureSearchRequest,
)
from polymer_kb.api.service import PolymerKBService, build_default_retriever
from polymer_kb.experiments.advisor import (
    advise_next_experiment,
    audit_proposal_guardrails,
    build_external_literature_queries,
    build_external_literature_query,
)
from polymer_kb.experiments.analytics import compute_project_analysis
from polymer_kb.experiments.models import (
    ExternalLiteratureRef,
    FormulationComponentInput,
    OutcomeNoteInput,
    ProjectSpecInput,
    RedlineItem,
    RunPropertySummary,
    RunSummary,
    TargetSpecItem,
)
from polymer_kb.query.answerer import (
    _is_highlight_metadata_sentence,
    extract_evidence_highlights,
)
from polymer_kb.query.retriever import EvidenceItem, QueryResponse
from polymer_kb.query.router import RouteDecision


def _evidence_item(
    *,
    doc_id: str = "doc_en_1",
    block_id: str = "blk_1",
    page_no: int = 1,
    body_text: str,
    evidence_role: str = "literature_text",
) -> EvidenceItem:
    return EvidenceItem(
        chunk_id=f"chk_{block_id}",
        chunk_kind="text_chunk",
        block_type="text",
        evidence_role=evidence_role,
        can_promote_numbers_as_verified_fact=False,
        doc_id=doc_id,
        block_id=block_id,
        doc_type="paper",
        polymer_family="PA66",
        canonical_grade="",
        page_no=page_no,
        bbox_json="",
        trust_level="silver",
        scope_tag="public",
        header_context="",
        body_text=body_text,
        footnote_text="",
        searchable_text=body_text,
        retrieval_score=0.8,
        rerank_score=0.7,
        channels=("bm25",),
    )


def _evidence_payload(
    *,
    doc_id: str = "doc_en_1",
    block_id: str = "blk_1",
    page_no: int = 1,
    body_text: str,
) -> EvidenceItemPayload:
    return EvidenceItemPayload(
        chunk_id=f"chk_{block_id}",
        chunk_kind="text_chunk",
        block_type="text",
        evidence_role="literature_text",
        can_promote_numbers_as_verified_fact=False,
        doc_id=doc_id,
        block_id=block_id,
        doc_type="paper",
        polymer_family="PA66",
        canonical_grade="",
        page_no=page_no,
        bbox_json="",
        trust_level="silver",
        scope_tag="public",
        header_context="",
        body_text=body_text,
        footnote_text="",
        retrieval_score=0.8,
        rerank_score=0.7,
        channels=["bm25"],
    )


def _sample_snapshot(
    *,
    redlines: list[RedlineItem] | None = None,
    runs: list[RunSummary] | None = None,
    targets: list[TargetSpecItem] | None = None,
) -> Any:
    project = ProjectSpecInput(
        project_code="pa66_w8",
        title="PA66 W8 Mode D",
        polymer_family="PA66",
        status="active",
        target_spec=targets
        if targets is not None
        else [
            TargetSpecItem(
                property_name_std="notched_impact_kj_m2",
                op=">=",
                target_value=14.0,
                unit="kJ/m2",
                priority="must",
            ),
            TargetSpecItem(
                property_name_std="ul94_rating",
                op="==",
                enum_value="V-0",
                priority="must",
            ),
        ],
        constraints={"max_melt_temp_c": 295.0},
    )
    run_list = (
        runs
        if runs is not None
        else [
            RunSummary(
                run_id="r1",
                run_code="Run-01",
                overall_status="completed",
                formulation=[
                    FormulationComponentInput(
                        component_role="matrix",
                        material_name="PA66",
                        amount_value=60.0,
                        amount_unit="wt%",
                    ),
                    FormulationComponentInput(
                        component_role="filler",
                        material_name="GF30",
                        amount_value=30.0,
                        amount_unit="wt%",
                    ),
                    FormulationComponentInput(
                        component_role="flame_retardant",
                        material_name="ADP",
                        amount_value=10.0,
                        amount_unit="wt%",
                    ),
                ],
                properties=[
                    RunPropertySummary(
                        prop_id="p1",
                        property_name_std="notched_impact_kj_m2",
                        si_lower=10.2,
                        si_upper=10.2,
                        si_unit="kJ/m2",
                    ),
                    RunPropertySummary(
                        prop_id="p2",
                        property_name_std="ul94_rating",
                        enum_value_std="V-1",
                    ),
                ],
                outcomes=[
                    OutcomeNoteInput(
                        outcome_type="observation",
                        severity="info",
                        summary_text="Baseline stable.",
                    )
                ],
            ),
            RunSummary(
                run_id="r2",
                run_code="Run-02",
                parent_run_code="Run-01",
                overall_status="partial",
                formulation=[
                    FormulationComponentInput(
                        component_role="matrix",
                        material_name="PA66",
                        amount_value=56.0,
                        amount_unit="wt%",
                    ),
                    FormulationComponentInput(
                        component_role="filler",
                        material_name="GF30",
                        amount_value=30.0,
                        amount_unit="wt%",
                    ),
                    FormulationComponentInput(
                        component_role="flame_retardant",
                        material_name="ADP",
                        amount_value=14.0,
                        amount_unit="wt%",
                    ),
                ],
                properties=[
                    RunPropertySummary(
                        prop_id="p3",
                        property_name_std="notched_impact_kj_m2",
                        si_lower=11.0,
                        si_upper=11.0,
                        si_unit="kJ/m2",
                    ),
                    RunPropertySummary(
                        prop_id="p4",
                        property_name_std="ul94_rating",
                        enum_value_std="V-0",
                    ),
                ],
                outcomes=[],
            ),
        ]
    )
    snap = compute_project_analysis(
        project,
        run_list,
        project_id="prj_w8",
        scope_tag="project:pa66_w8",
    )
    if redlines is not None:
        return snap.model_copy(update={"redlines": redlines})
    return snap


# ---------------------------------------------------------------------------
# 1. Language-Aware Verbatim Highlights & Metadata Guard
# ---------------------------------------------------------------------------


def test_highlights_chinese_query_on_english_chunk_with_en_query_and_glossary() -> None:
    en_body = (
        "Yiwen Wang, Qian Hu, Xiaodong Li, *\n"
        "Academic Editor: Jean-Francois Gerard\n"
        "Polymers were prepared by melt blending in a twin-screw extruder. "
        "Adding a compact char layer modifier suppresses peak heat release rate in condensed-phase flame retardancy. "
        "However, excessive loading promotes brittle fracture during Izod testing."
    )
    item = _evidence_item(body_text=en_body, page_no=3)

    # Explicit en_query matches target sentence and attaches caveat.
    hl_explicit = extract_evidence_highlights(
        [item],
        "阻燃机理是什么？",
        en_query="condensed-phase compact char layer peak heat release rate",
    )
    assert len(hl_explicit) == 1
    assert "compact char layer" in hl_explicit[0]["excerpt"]
    assert "However, excessive loading" in hl_explicit[0]["excerpt"]
    assert "Yiwen Wang" not in hl_explicit[0]["excerpt"]

    # Without en_query, deterministic glossary fallback still hits the English sentence.
    hl_glossary = extract_evidence_highlights(
        [item],
        "凝聚相阻燃机理和致密炭层如何降低峰值热释放速率？",
        en_query=None,
    )
    assert len(hl_glossary) == 1
    assert "compact char layer" in hl_glossary[0]["excerpt"]
    assert "peak heat release rate" in hl_glossary[0]["excerpt"]
    assert "Yiwen Wang" not in hl_glossary[0]["excerpt"]


def test_highlights_metadata_guard_wins_on_zero_score_tie_and_handles_pydantic() -> None:
    assert _is_highlight_metadata_sentence("Yiwen Wang, Qian Hu, Xiaodong Li \\*") is True
    assert _is_highlight_metadata_sentence("Yiwen Wang, Qian Hu, Xiaodong Li, *") is True
    assert _is_highlight_metadata_sentence("Yiwen Wang 1, Qian Hu 1,2 and Wei Zhang *") is True
    assert _is_highlight_metadata_sentence("Academic Editor: Maria Lopez") is True
    assert _is_highlight_metadata_sentence("Citation: Wang, Y.; Hu, Q. Polymers 2024.") is True
    assert _is_highlight_metadata_sentence("Correspondence: wang@example.edu") is True
    assert _is_highlight_metadata_sentence("Received: 1 Jan 2024") is True
    assert _is_highlight_metadata_sentence("Published: 10 Jan 2024") is True
    assert _is_highlight_metadata_sentence("Contact us at editor@journal.org.") is True
    assert _is_highlight_metadata_sentence("PA66, GF30, ADP, and POE-g-MAH.") is False
    assert (
        _is_highlight_metadata_sentence(
            "Silica nanoparticles improved interfacial adhesion significantly."
        )
        is False
    )

    body = (
        "Yiwen Wang, Qian Hu, Xiaodong Li \\*\n"
        "Citation: Wang et al. Polymers 2024.\n"
        "Received: 10 May 2024; Published: 20 May 2024\n"
        "The composite matrix exhibited stable viscosity under processing conditions."
    )
    payload_item = _evidence_payload(body_text=body)
    # Zero overlap query: substantive prose sentence must still beat metadata lines.
    hl = extract_evidence_highlights([payload_item], "无关查询词")
    assert len(hl) == 1
    assert "exhibited stable viscosity" in hl[0]["excerpt"]
    assert "Yiwen Wang" not in hl[0]["excerpt"]

    # All-metadata chunk falls back cleanly to sentence 0 without crashing.
    all_meta = _evidence_item(
        body_text="Academic Editor: Alice Smith\nCorrespondence: alice@example.edu"
    )
    hl_meta = extract_evidence_highlights([all_meta], "anything")
    assert len(hl_meta) == 1
    assert "Academic Editor: Alice Smith" in hl_meta[0]["excerpt"]


def test_highlights_author_byline_linear_time_and_chemical_list_rejection() -> None:
    import time

    t0 = time.perf_counter()
    result = _is_highlight_metadata_sentence("Ab Cd " + "1" * 40 + ", Ee Ff!")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0, f"Expected linear-time check (<50 ms), got {elapsed_ms:.2f} ms"
    assert result is False

    # Without sentence punctuation, still strictly linear time.
    t1 = time.perf_counter()
    _is_highlight_metadata_sentence("Ab Cd " + "1" * 40 + ", Ee Ff")
    elapsed_no_bang_ms = (time.perf_counter() - t1) * 1000.0
    assert elapsed_no_bang_ms < 50.0, (
        f"Expected linear-time check (<50 ms), got {elapsed_no_bang_ms:.2f} ms"
    )

    assert _is_highlight_metadata_sentence("Yiwen Wang, Qian Hu, Xiaodong Li \\*") is True
    assert _is_highlight_metadata_sentence("John A. Smith, Mary B. Jones") is True
    assert _is_highlight_metadata_sentence("Jean-Francois Gerard and Maria Lopez") is True
    assert (
        _is_highlight_metadata_sentence(
            "Sodium Chloride, Calcium Carbonate, Magnesium Hydroxide"
        )
        is False
    )
    assert _is_highlight_metadata_sentence("Sodium Chloride and Calcium Carbonate") is False


def test_highlights_chinese_chunk_scores_with_zh_tokens() -> None:
    zh_item = _evidence_item(
        doc_id="doc_zh_1",
        block_id="blk_zh_1",
        body_text=(
            "样品在注塑成型前进行了充分干燥。"
            "引入相容剂能够显著改善环氧树脂与玻璃纤维的界面结合。"
            "但是过量添加会导致弯曲强度下降。"
        ),
    )
    hl = extract_evidence_highlights([zh_item], "相容剂如何影响界面结合？")
    assert len(hl) == 1
    assert "界面结合" in hl[0]["excerpt"]
    assert "但是过量添加会导致弯曲强度下降。" in hl[0]["excerpt"]


# ---------------------------------------------------------------------------
# 2. Service Wiring, Cache Bump & Sentence-Window Excerpts
# ---------------------------------------------------------------------------


def test_service_cache_version_and_default_retriever_wires_bilingual_rewriter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert service_mod._ANSWER_CACHE_PROMPT_VERSIONS == "answer-v7|answer-verify-v7|bilingual-v2"

    captured_rewriter: list[Any] = []
    sentinel_rewriter = lambda q: f"en:{q}"

    monkeypatch.setattr(
        service_mod,
        "get_settings",
        lambda: SimpleNamespace(
            database_url="postgresql://invalid/none",
            llm_cache_dir="tmp_cache",
            dashscope_api_key="test-key",
            dashscope_base_url="https://example.invalid",
        ),
    )
    monkeypatch.setattr(service_mod, "create_index_store", lambda *_a, **_kw: object())

    class _FakeClient:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(service_mod, "DashScopeClient", _FakeClient)
    monkeypatch.setattr(service_mod, "dashscope_embedder", lambda _c: lambda _t: [])
    monkeypatch.setattr(service_mod, "dashscope_reranker", lambda _c: lambda _q, _d: [])
    monkeypatch.setattr(
        service_mod,
        "dashscope_structured_query_parser",
        lambda _c: lambda _q: None,
    )
    monkeypatch.setattr(
        service_mod,
        "dashscope_bilingual_query_rewriter",
        lambda c: captured_rewriter.append(c) or sentinel_rewriter,
    )

    retriever = build_default_retriever("postgresql://invalid/none")
    assert retriever.bilingual_rewriter is sentinel_rewriter
    assert len(captured_rewriter) == 1
    assert isinstance(retriever._owned_dashscope_client, _FakeClient)


def test_service_answer_query_passes_en_query_on_live_and_none_on_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_en_queries: list[str | None] = []
    orig_extract = extract_evidence_highlights

    def _spy_extract(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        seen_en_queries.append(kwargs.get("en_query"))
        return orig_extract(*args, **kwargs)

    monkeypatch.setattr(service_mod, "extract_evidence_highlights", _spy_extract)

    en_item = _evidence_item(
        body_text=(
            "Yiwen Wang, Qian Hu, Xiaodong Li \\*\n"
            "Compacting the char layer suppresses heat release rate effectively."
        ),
    )

    class _FakeRetriever:
        def __init__(self) -> None:
            self.calls = 0

        def query(self, query_text: str, **_kwargs: Any) -> QueryResponse:
            self.calls += 1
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
                experiment_id="E4b",
                gated_structured_facts=None,
                supplementary_context=[],
                mechanism_context=[en_item],
                bilingual_en_query="char layer heat release rate",
            )

    retriever = _FakeRetriever()
    svc = PolymerKBService(
        retriever=retriever,  # type: ignore[arg-type]
        synthesize_fn=lambda _q, _p: "致密炭层降低热释放速率 [doc_en_1|blk_1|p.1]。",
        enable_answer_cache=True,
    )
    monkeypatch.setattr(svc, "_corpus_generation_token", lambda _scope: "gen-1")

    live_ev: list[list[dict[str, Any]]] = []
    svc.answer_query(
        AnswerRequest(query="炭层如何降低热释放速率？"),
        on_evidence=live_ev.append,
    )
    assert retriever.calls == 1
    assert seen_en_queries == ["char layer heat release rate"]
    assert "Compacting the char layer" in live_ev[0][0]["excerpt"]

    # Second call hits answer cache and passes en_query=None (uses glossary fallback).
    cached_ev: list[list[dict[str, Any]]] = []
    svc.answer_query(
        AnswerRequest(query="炭层如何降低热释放速率？"),
        on_evidence=cached_ev.append,
    )
    assert retriever.calls == 1
    assert seen_en_queries == ["char layer heat release rate", None]
    assert "Compacting the char layer" in cached_ev[0][0]["excerpt"]


def test_mode_d_service_and_wave6d_stream_use_sentence_window_excerpts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snap = _sample_snapshot(redlines=[])
    long_body = (
        "Yiwen Wang, Qian Hu, Xiaodong Li \\*\n"
        + ("Introductory background filler sentence for experimental context. " * 6)
        + "Maleic anhydride grafted POE compatibilization improves notched impact strength significantly. "
        + "However, excess elastomer causes stiffness loss."
    )
    lit_payload = _evidence_payload(
        doc_id="doc_pub_w8",
        block_id="blk_pub_w8",
        page_no=6,
        body_text=long_body,
    )
    lit_calls: list[LiteratureSearchRequest] = []

    class _FakeLitService(PolymerKBService):
        def get_project_snapshot(
            self,
            project_code: str,
            *,
            caller_scope_filter: str = "public",
        ) -> Any:
            return snap if caller_scope_filter == "project:pa66_w8" else None

        def search_literature_evidence(self, request: LiteratureSearchRequest) -> Any:
            lit_calls.append(request)
            return SimpleNamespace(results=[lit_payload])

        def _lookup_doc_file_names(
            self,
            doc_ids: Any,
            *,
            caller_scope_filter: str = "public",
        ) -> dict[str, str]:
            assert caller_scope_filter == "public"
            return {d: f"{d}.pdf" for d in doc_ids}

    svc = _FakeLitService(
        experiment_advisor_fn=lambda _s, _u: (
            "建议方案（[外部文献|doc_pub_w8|blk_pub_w8|p.6]），参考 [Run-02]。"
        ),
    )

    # 1) Service path
    res = svc.advise_next_experiment(
        "pa66_w8",
        ExperimentAdviseRequest(
            query="如何提升缺口冲击？",
            caller_scope_filter="project:pa66_w8",
            include_literature=True,
            top_k=2,
        ),
    )
    assert res is not None
    assert len(res.literature_refs) == 1
    assert "notched impact strength" in res.literature_refs[0].excerpt
    assert "However, excess elastomer" in res.literature_refs[0].excerpt
    assert "Yiwen Wang" not in res.literature_refs[0].excerpt
    assert lit_calls[-1].caller_scope_filter == "public"

    # 2) Wave6D SSE stream path + project-only isolation
    auth = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-both": AuthPrincipal(
                caller_id="both",
                role="reader",
                allowed_scopes=frozenset({"public", "project:pa66_w8"}),
                authenticated=True,
            ),
            "key-proj-only": AuthPrincipal(
                caller_id="proj_only",
                role="reader",
                allowed_scopes=frozenset({"project:pa66_w8"}),
                authenticated=True,
            ),
        },
    )
    app = create_app(service=svc, enable_mcp_http=False, auth_policy=auth)
    with TestClient(app) as client:
        r_both = client.post(
            "/api/v1/projects/pa66_w8/advise/stream",
            headers={"X-API-Key": "key-both"},
            json={"query": "如何提升缺口冲击？", "include_literature": True, "top_k": 2},
        )
        assert r_both.status_code == 200
        lit_event = _extract_sse_event(r_both.text, "literature")
        assert lit_event is not None
        excerpt = lit_event["literature_refs"][0]["excerpt"]
        assert "notched impact strength" in excerpt
        assert "However, excess elastomer" in excerpt
        assert "Yiwen Wang" not in excerpt
        assert lit_calls[-1].caller_scope_filter == "public"

        before_count = len(lit_calls)
        r_proj_only = client.post(
            "/api/v1/projects/pa66_w8/advise/stream",
            headers={"X-API-Key": "key-proj-only"},
            json={"query": "如何提升缺口冲击？", "include_literature": True},
        )
        assert r_proj_only.status_code == 200
        assert len(lit_calls) == before_count
        proj_lit_event = _extract_sse_event(r_proj_only.text, "literature")
        assert proj_lit_event is not None
        assert proj_lit_event["literature_refs"] == []


def _extract_sse_event(raw_text: str, target_event: str) -> dict[str, Any] | None:
    for block in raw_text.split("\n\n"):
        event_name = ""
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line.partition(":")[2].strip()
            elif line.startswith("data:"):
                data_lines.append(line.partition(":")[2].strip())
        if event_name == target_event and data_lines:
            return json.loads("\n".join(data_lines))
    return None


# ---------------------------------------------------------------------------
# 3. Mode D Bilingual Multi-Query & Deduplication / Graceful Degradation
# ---------------------------------------------------------------------------


def test_bilingual_external_literature_queries_and_dedup_degradation() -> None:
    snap_bloom = _sample_snapshot(
        redlines=[
            RedlineItem(
                run_code="Run-02",
                severity="blocker",
                failure_category="surface_blooming",
                summary_text="添加过量阻燃剂导致表面起霜和迁移析出",
            )
        ]
    )
    q1 = build_external_literature_query(snap_bloom, "如何抑制起霜并提高缺口冲击？")
    assert "blooming" in q1.lower()
    assert "notched impact" in q1.lower()

    snap_distinct_redline = _sample_snapshot(
        redlines=[
            RedlineItem(
                run_code="Run-02",
                severity="warning",
                failure_category="warpage_void",
                summary_text="厚壁件出现翘曲与空洞 void / delamination",
            )
        ]
    )
    queries = build_external_literature_queries(snap_distinct_redline, "如何提升缺口冲击？")
    assert len(queries) == 2
    assert "PA66" in queries[1]
    assert "warpage" in queries[1].lower()
    assert "void" in queries[1].lower()
    assert "delamination" in queries[1].lower()

    # No distinct redline keywords -> single query only.
    snap_no_kw = _sample_snapshot(
        redlines=[
            RedlineItem(
                run_code="Run-02",
                severity="blocker",
                failure_category="thermal_degradation",
                summary_text="熔体温度过高导致降解",
            )
        ]
    )
    assert len(build_external_literature_queries(snap_no_kw, "如何提升缺口冲击？")) == 1

    # Multi-query execution deduplicates by (doc_id, block_id) and degrades on partial error.
    seen_queries: list[str] = []

    def _search_fn(q: str) -> list[ExternalLiteratureRef]:
        seen_queries.append(q)
        if len(seen_queries) == 1:
            return [
                ExternalLiteratureRef(
                    doc_id="d1", block_id="b1", page_no=2, excerpt="First hit."
                ),
                ExternalLiteratureRef(
                    doc_id="d2", block_id="b2", page_no=3, excerpt="Shared hit."
                ),
            ]
        return [
            ExternalLiteratureRef(
                doc_id="d2", block_id="b2", page_no=3, excerpt="Duplicate hit."
            ),
            ExternalLiteratureRef(
                doc_id="d3", block_id="b3", page_no=4, excerpt="Redline hit."
            ),
        ]

    res = advise_next_experiment(
        snap_distinct_redline,
        "如何提升缺口冲击？",
        literature_search_fn=_search_fn,
        synthesize_fn=None,
    )
    assert len(seen_queries) == 2
    assert [(r.doc_id, r.block_id) for r in res.literature_refs] == [
        ("d1", "b1"),
        ("d2", "b2"),
        ("d3", "b3"),
    ]
    assert res.literature_refs[1].excerpt == "Shared hit."

    # If Query 1 raises, Query 2 still succeeds.
    attempt = 0

    def _partial_boom(_q: str) -> list[ExternalLiteratureRef]:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise RuntimeError("transient error")
        return [
            ExternalLiteratureRef(
                doc_id="d3", block_id="b3", page_no=4, excerpt="Survived hit."
            )
        ]

    res_partial = advise_next_experiment(
        snap_distinct_redline,
        "如何提升缺口冲击？",
        literature_search_fn=_partial_boom,
        synthesize_fn=None,
    )
    assert len(res_partial.literature_refs) == 1
    assert res_partial.literature_refs[0].doc_id == "d3"


def test_bilingual_queries_word_boundary_dedup_and_cancel_between_queries() -> None:
    import threading

    snap_void = _sample_snapshot(
        redlines=[
            RedlineItem(
                run_code="Run-02",
                severity="warning",
                failure_category="internal_void",
                summary_text="void formation observed",
            )
        ]
    )
    # "avoid" in Query 1 must NOT suppress standalone "void" in Query 2.
    queries = build_external_literature_queries(
        snap_void,
        "How to avoid defects and improve notched impact?",
    )
    assert len(queries) == 2
    assert "avoid" in queries[0].lower()
    assert re.search(r"\bvoid\b", queries[1].lower()) is not None

    # Cancel event set during Query 1 prevents Query 2 from executing.
    cancel_event = threading.Event()
    called_queries: list[str] = []

    def _cancelling_search(q: str) -> list[ExternalLiteratureRef]:
        called_queries.append(q)
        cancel_event.set()
        return [
            ExternalLiteratureRef(
                doc_id="d1", block_id="b1", page_no=1, excerpt="Hit before cancel."
            )
        ]

    res_cancelled = advise_next_experiment(
        snap_void,
        "How to avoid defects and improve notched impact?",
        literature_search_fn=_cancelling_search,
        synthesize_fn=None,
        cancel_event=cancel_event,
    )
    assert len(called_queries) == 1
    assert res_cancelled.abstained is True
    assert res_cancelled.abstention_reason == "cancelled"


# ---------------------------------------------------------------------------
# 4. Zero-LLM Citation & Run-Reference Guardrails
# ---------------------------------------------------------------------------


def test_audit_proposal_guardrails_external_citations_and_run_refs() -> None:
    snap = _sample_snapshot(redlines=[])
    refs = [
        ExternalLiteratureRef(
            doc_id="doc_valid",
            block_id="blk_10",
            page_no=5,
            excerpt="Valid excerpt.",
        )
    ]

    # Backward compatibility: literature_refs=None disables external citation audit.
    text_with_ext = "参考 [外部文献|doc_fake|blk_99|p.7] 与 [Run-01] [Run-2] [Run-01 -> Run-02]。"
    w_none = audit_proposal_guardrails(text_with_ext, snap, literature_refs=None)
    assert not any(w.code == "unknown_external_citation_warning" for w in w_none)
    assert not any(w.code == "unknown_run_reference_warning" for w in w_none)

    # With literature_refs provided: valid ref passes, unknown ref/page warns (deduped).
    mixed_text = (
        "有效 [外部文献|doc_valid|blk_10|p.5]，"
        "错页 [外部文献|doc_valid|blk_10|p.9]，"
        "幻觉 [外部文献|doc_ghost|blk_1|p.2]，"
        "重复 [外部文献|doc_ghost|blk_1|p.2]。\n"
        "未知历史轮次 [Run-99]、重复 [Run-99]、箭头 [Run-01 -> Run-88]。\n"
        "未来标签应忽略：建议 [Run-05]、下一轮 [Run-06]、新增 [Run-07]、"
        "planned [Run-08]、方案 [Run-09]、proposed [Run-10]。"
    )
    warnings = audit_proposal_guardrails(mixed_text, snap, literature_refs=refs)
    ext_warns = [w for w in warnings if w.code == "unknown_external_citation_warning"]
    run_warns = [w for w in warnings if w.code == "unknown_run_reference_warning"]

    assert len(ext_warns) == 2
    assert any("doc_valid|blk_10|p.9" in w.message for w in ext_warns)
    assert any("doc_ghost|blk_1|p.2" in w.message for w in ext_warns)
    assert all(w.severity == "blocker" for w in ext_warns)

    assert len(run_warns) == 2
    assert any("Run-99" in w.message for w in run_warns)
    assert any("Run-88" in w.message for w in run_warns)
    assert all(w.severity == "warning" for w in run_warns)
    for future_code in ("Run-05", "Run-06", "Run-07", "Run-08", "Run-09", "Run-10"):
        assert not any(future_code in w.message for w in run_warns)


def test_audit_proposal_guardrails_p1_5_bypasses_and_table_exemption() -> None:
    snap = _sample_snapshot(redlines=[])
    refs = [
        ExternalLiteratureRef(
            doc_id="d_valid",
            block_id="b_valid",
            page_no=2,
            excerpt="Valid excerpt.",
        )
    ]

    # All 3 previously-bypassed external citation formats MUST be caught.
    ext_bypass_text = (
        "Bypass1 [外部文献 | d_fake1 | b_fake | p.9]\n"
        "Bypass2 [外部文献|d_fake2|b_fake|P.9]\n"
        "Bypass3 [外部文献|d_fake3|b_fake|p. 9]\n"
    )
    ext_warns = [
        w
        for w in audit_proposal_guardrails(ext_bypass_text, snap, literature_refs=refs)
        if w.code == "unknown_external_citation_warning"
    ]
    assert len(ext_warns) == 3
    assert any("d_fake1|b_fake|p.9" in w.message for w in ext_warns)
    assert any("d_fake2|b_fake|p.9" in w.message for w in ext_warns)
    assert any("d_fake3|b_fake|p.9" in w.message for w in ext_warns)

    # Multi-hop arrow chain, historical-cue bypasses, proposal table exemption,
    # non-recipe table heading, and post-bracket proposed label.
    run_text = (
        "## 2. 课题历史变量规律与避坑红线\n"
        "| [Run-94] | PA66 60% |\n"
        "## 3. 下一轮对照实验建议方案\n"
        "多跳箭头 [Run-01 -> Run-02 -> Run-99]\n"
        "方案 A：参考 [Run-98] 将阻燃剂减至 8 wt%\n"
        "建议参考 [Run-97] 的实测数据\n"
        "| [Run-05] | PA66 60% |\n"
        "| [Run-06] | 参考 [Run-96] |\n"
        "[Run-07]（建议新批次）\n"
        "[Run-08] 建议方案\n"
        "候选 [Run-09 (建议)]\n"
    )
    run_warns = [
        w
        for w in audit_proposal_guardrails(run_text, snap, literature_refs=refs)
        if w.code == "unknown_run_reference_warning"
    ]
    flagged = {w.message for w in run_warns}
    for bad_run in ("Run-94", "Run-99", "Run-98", "Run-97", "Run-96"):
        assert any(bad_run in msg for msg in flagged), f"Expected {bad_run} flagged, got {flagged}"
    for good_run in ("Run-05", "Run-06", "Run-07", "Run-08", "Run-09"):
        assert not any(good_run in msg for msg in flagged), (
            f"Unexpected warning for {good_run}: {flagged}"
        )


# ---------------------------------------------------------------------------
# 5. Architectural Invariants
# ---------------------------------------------------------------------------


def test_invariants_zero_io_healthz_15_paths_4_tools_and_no_awr_import() -> None:
    # Zero import awr in src/
    src_root = Path(__file__).resolve().parents[1] / "src"
    awr_import_re = re.compile(r"^\s*(?:import|from)\s+awr\b", re.MULTILINE)
    for py_file in src_root.rglob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        assert not awr_import_re.search(content), f"Forbidden awr import in {py_file}"

    # Zero-IO /healthz and exact 15 OpenAPI paths
    app = create_app(service=PolymerKBService(), enable_mcp_http=False)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
    assert len(app.openapi()["paths"]) == 15

    # FastMCP strictly 4 tools
    import asyncio

    from polymer_kb.mcp.server import create_mcp_server

    mcp = create_mcp_server(PolymerKBService())
    assert len(asyncio.run(mcp.list_tools())) == 4
