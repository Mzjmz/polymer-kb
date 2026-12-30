"""Offline tests for Wave 8 W8-03: bilingual highlights, service wiring, and invariants."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import polymer_kb.api.service as service_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.schemas import (
    AnswerRequest,
    EvidenceItemPayload,
)
from polymer_kb.api.service import PolymerKBService, build_default_retriever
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


# ---------------------------------------------------------------------------
# 2. Architectural Invariants
# ---------------------------------------------------------------------------


def test_invariants_zero_io_healthz_12_paths_4_tools_and_no_awr_import() -> None:
    # Zero import awr in src/
    src_root = Path(__file__).resolve().parents[1] / "src"
    awr_import_re = re.compile(r"^\s*(?:import|from)\s+awr\b", re.MULTILINE)
    for py_file in src_root.rglob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        assert not awr_import_re.search(content), f"Forbidden awr import in {py_file}"

    # Zero-IO /healthz and exact 12 OpenAPI paths (v2.0)
    app = create_app(service=PolymerKBService(), enable_mcp_http=False)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
    assert len(app.openapi()["paths"]) == 12

    # FastMCP strictly 4 tools
    import asyncio

    from polymer_kb.mcp.server import create_mcp_server

    mcp = create_mcp_server(PolymerKBService())
    assert len(asyncio.run(mcp.list_tools())) == 4
