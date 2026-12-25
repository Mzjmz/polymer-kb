"""Tests for W10.5-02: V2-aware sync & reconcile, body_text PUA cleanup, figure #c0 priority, and card citation verification."""

from __future__ import annotations

import importlib.util
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Self
from unittest.mock import patch

import pytest
from eval import eval_v2_suite

from polymer_kb.sync.property_card import (
    ChunkDocument,
    build_v2_parsed_chunks,
    build_v2_property_card_chunks,
    format_figure_summary_text,
)
from polymer_kb.sync.reconcile import check_reconcile, repair_reconcile
from polymer_kb.sync.worker import (
    MilvusSyncWorker,
    _ChunkPlan,
    retire_document_for_deletion,
)

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "enrich_figure_summaries.py"
_SPEC = importlib.util.spec_from_file_location("enrich_figure_summaries_w105", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_ENRICH = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _ENRICH
_SPEC.loader.exec_module(_ENRICH)


# ---------------------------------------------------------------------------
# Helpers: fake in-memory index store & fake PG cursor/connection
# ---------------------------------------------------------------------------


@dataclass
class _FakeIndexStore:
    is_v2_schema: bool = True
    chunks: dict[str, ChunkDocument] = field(default_factory=dict)
    upsert_calls: list[list[str]] = field(default_factory=list)
    delete_calls: list[list[str]] = field(default_factory=list)
    delete_by_parent_calls: list[list[str]] = field(default_factory=list)
    delete_by_doc_calls: list[str] = field(default_factory=list)
    use_parent_delete_hook: bool = False
    use_doc_delete_hook: bool = False

    def ensure_ready(self) -> None:
        return None

    def upsert_chunks(self, chunks: list[ChunkDocument]) -> None:
        self.upsert_calls.append([c.chunk_id for c in chunks])
        for c in chunks:
            self.chunks[c.chunk_id] = c

    def delete_chunks(self, chunk_ids: list[str]) -> None:
        self.delete_calls.append(list(chunk_ids))
        for cid in chunk_ids:
            self.chunks.pop(cid, None)

    def get_chunks(self, chunk_ids: list[str]) -> list[ChunkDocument]:
        return [self.chunks[cid] for cid in chunk_ids if cid in self.chunks]

    def list_chunk_ids(
        self,
        retrieval_filter: Any = None,
        *,
        chunk_kind: str | None = None,
    ) -> list[str]:
        del retrieval_filter
        return sorted(
            cid
            for cid, ch in self.chunks.items()
            if chunk_kind is None or ch.chunk_kind == chunk_kind
        )

    def __getattr__(self, name: str) -> Any:
        if name == "delete_chunks_by_parent_ids" and self.use_parent_delete_hook:
            def _del_by_parent(parent_ids: list[str]) -> int:
                self.delete_by_parent_calls.append(list(parent_ids))
                p_set = set(parent_ids)
                prefixes = tuple(f"{pid}#" for pid in p_set)
                drop = [
                    cid
                    for cid, ch in self.chunks.items()
                    if ch.parent_block_id in p_set or cid in p_set or cid.startswith(prefixes)
                ]
                for cid in drop:
                    self.chunks.pop(cid, None)
                return len(drop)

            return _del_by_parent
        if name == "delete_chunks_by_doc_id" and self.use_doc_delete_hook:
            def _del_by_doc(doc_id: str) -> None:
                self.delete_by_doc_calls.append(doc_id)
                drop = [cid for cid, ch in self.chunks.items() if ch.doc_id == doc_id]
                for cid in drop:
                    self.chunks.pop(cid, None)

            return _del_by_doc
        raise AttributeError(name)


def _dummy_embedder(texts: list[str]) -> list[list[float]]:
    return [[0.01] * 1024 for _ in texts]


def _make_long_text_block(block_id: str = "doc_p_p1_text_aaa111222333", repeat: int = 120) -> dict[str, Any]:
    sentence = "Reinforced polyamide 66 exhibits high tensile modulus and thermal stability. "
    return {
        "block_id": block_id,
        "doc_id": "doc_p",
        "block_type": "text",
        "page_no": 1,
        "section_path": "3. Results",
        "bbox": [{"page": 1, "coords": [1.0, 2.0, 3.0, 4.0]}],
        "content_text": sentence * repeat,
        "merge_audit_json": None,
        "is_active_parse": True,
    }


def _make_doc(doc_id: str = "doc_p") -> dict[str, Any]:
    return {
        "doc_id": doc_id,
        "doc_type": "PAPER",
        "polymer_family": "PA66",
        "manufacturer": None,
        "scope_tag": "public",
        "parse_status": "ready_for_index",
        "is_latest_revision": True,
        "file_name": "pa66_paper.pdf",
    }


def _make_prop_rows(doc_id: str = "doc_p", grade_id: str = "grade_1234") -> list[dict[str, Any]]:
    return [
        {
            "prop_id": "p1",
            "doc_id": doc_id,
            "grade_id": grade_id,
            "property_category": "Mechanical",
            "property_name_std": "tensile_strength",
            "value_role": "typical",
            "review_status": "auto_approved",
            "conflict_group_id": None,
            "is_latest_revision": True,
            "raw_value_str": "185",
            "raw_unit": "MPa",
            "value_relation": "exact",
            "si_lower": 185.0,
            "si_upper": 185.0,
            "si_unit": "MPa",
            "evidence_page": 2,
            "trust_level": "model_extracted",
        },
        {
            "prop_id": "p2",
            "doc_id": doc_id,
            "grade_id": grade_id,
            "property_category": "Flame",
            "property_name_std": "ul94_rating",
            "value_role": "typical",
            "review_status": "auto_approved",
            "conflict_group_id": None,
            "is_latest_revision": True,
            "raw_value_str": "V-0",
            "raw_unit": "",
            "value_relation": "enum",
            "enum_value_std": "V-0",
            "si_unit": "enum",
            "evidence_page": 3,
            "trust_level": "model_extracted",
        },
    ]


# ---------------------------------------------------------------------------
# 1. PUA cleanup in body_text while preserving LaTeX formulas
# ---------------------------------------------------------------------------


def test_build_v2_parsed_chunks_cleans_pua_and_preserves_latex() -> None:
    doc = _make_doc()
    text_block = {
        "block_id": "doc_p_p2_text_pua000111222",
        "doc_id": "doc_p",
        "block_type": "text",
        "page_no": 2,
        "section_path": "2. Con<sup>\ue103</sup>rmation & \uf02aNote",
        "bbox": [],
        "content_text": (
            "The <sup>\ue104</sup>ammable composite shows con\ue103rmed dra\ue09d stability\uf02a "
            "governed by $\\sigma = E \\cdot \\varepsilon + \\frac{1}{2}a^{2}$ "
            "and $$T_{g} = 10^{-3} \\cdot K$$."
        ),
        "merge_audit_json": None,
    }
    chunks = build_v2_parsed_chunks(text_block, doc)
    assert len(chunks) == 1
    body = chunks[0].body_text
    assert "flammable" in body
    assert "confirmed" in body
    assert "draft" in body
    assert "stability*" in body
    for pua in ("\ue103", "\ue104", "\ue09d", "\uf02a"):
        assert pua not in body
        assert pua not in chunks[0].header_context
    # Inline and display LaTeX math preserved verbatim
    assert r"$\sigma = E \cdot \varepsilon + \frac{1}{2}a^{2}$" in body
    assert r"$$T_{g} = 10^{-3} \cdot K$$" in body

    # Table PUA cleanup
    tbl_block = {
        "block_id": "doc_p_p3_tbl_pua000111222",
        "doc_id": "doc_p",
        "block_type": "table",
        "page_no": 3,
        "section_path": "3. Tables",
        "caption": "Table 1. <sup>\ue104</sup>ame retardant pro\ue103le",
        "bbox": [],
        "content_text": "",
        "table_grid_json": {
            "header_row_count": 1,
            "cells": [
                [{"text": "Sample"}, {"text": "<sup>\ue104</sup>exural (MPa)"}],
                [{"text": "PA66-FR"}, {"text": "260\uf02a"}],
            ],
        },
        "linked_footnote_text": "<sup>\ue103</sup>Tested at 23 C.",
    }
    t_chunks = build_v2_parsed_chunks(tbl_block, doc)
    assert len(t_chunks) == 1
    assert "flame retardant profile" in t_chunks[0].body_text
    assert "flexural (MPa)" in t_chunks[0].body_text
    assert "260*" in t_chunks[0].body_text
    for pua in ("\ue103", "\ue104", "\uf02a"):
        assert pua not in t_chunks[0].body_text
        assert pua not in t_chunks[0].footnote_text

    # Raw formula block keeps un-delimited LaTeX escapes like \* while removing PUA
    formula_block = {
        "block_id": "doc_p_p4_eq_000111222",
        "doc_id": "doc_p",
        "block_type": "formula",
        "page_no": 4,
        "section_path": "2. Model",
        "bbox": [],
        "content_latex": "\\sigma\\* = \\frac{F}{A} + \\text{con\ue103rmed}",
    }
    f_chunks = build_v2_parsed_chunks(formula_block, doc)
    assert len(f_chunks) == 1
    assert r"\*" in f_chunks[0].body_text
    assert "\ue103" not in f_chunks[0].body_text
    assert "confirmed" in f_chunks[0].body_text


# ---------------------------------------------------------------------------
# 2. Figure summary #c0 ALWAYS carries Summary + Key Trends + Peaks
# ---------------------------------------------------------------------------


def test_figure_summary_c0_priority_and_caption_trim() -> None:
    long_caption = (
        "Figure 3. Oscillatory rheology of hydrogels showing (a) G' and (b) G'' across strain amplitudes. "
        + "Detail of unrelated panel. " * 40
        + "Figure 4. TGA thermograms of PVDF composites under nitrogen showing onset at 420 C "
        + "and char yield of 18 wt% across (a)-(m) panels. "
        + "Extra multi-panel crosstalk text. " * 40
    )
    assert len(long_caption) > 1800
    summary = {
        "figure_type": "TGA curve",
        "x_axis": "Temperature (C)",
        "y_axis": "Weight (%)",
        "curves": ["PVDF", "PVDF-FR"],
        "key_trends": ["FR additive increases char residue from 6 wt% to 18 wt%."],
        "peak_values": ["Td5 = 420 C", "Max DTG peak = 468 C"],
        "summary": "Figure 4 shows TGA degradation curves confirming improved thermal stability.",
    }

    # Test format_figure_summary_text puts Summary/Key Trends/Peaks FIRST
    formatted = format_figure_summary_text(summary, caption=long_caption)
    assert formatted.index("Summary:") < formatted.index("Key Trends:") < formatted.index("Peaks/Notable Values:") < formatted.index("Caption:")

    # Even legacy body_text where Caption: comes first is reordered in build_v2_parsed_chunks!
    legacy_body = (
        f"[Figure Summary]\n[Context Only — Not Hard-Gated Structured Fact]\n"
        f"Caption: {long_caption}\n"
        f"Type: TGA curve\n"
        f"Key Trends: FR additive increases char residue.\n"
        f"Peaks/Notable Values: Td5 = 420 C\n"
        f"Summary: Figure 4 shows <sup>\ue104</sup>ame-retardant TGA degradation."
    )
    block_row = {
        "block_id": "doc_fig_p5_fig_abc123def456",
        "doc_id": "doc_fig",
        "block_type": "text",
        "page_no": 5,
        "section_path": "Figure p.5",
        "bbox": [],
        "content_text": legacy_body,
        "merge_audit_json": {"kind": "figure_summary", "evidence_role": "raw_figure_context"},
    }
    doc_row = {
        "doc_id": "doc_fig",
        "doc_type": "PAPER",
        "polymer_family": "PVDF",
        "scope_tag": "public",
        "file_name": "pvdf.pdf",
    }
    chunks = build_v2_parsed_chunks(block_row, doc_row)
    assert len(chunks) >= 2
    assert chunks[0].chunk_id.endswith("#c0")
    assert "Summary:" in chunks[0].body_text
    assert "Key Trends:" in chunks[0].body_text
    assert "Peaks/Notable Values:" in chunks[0].body_text
    assert "flame-retardant" in chunks[0].body_text
    assert "\ue104" not in chunks[0].body_text
    assert chunks[0].is_noise is False

    # trim_figure_caption selects matching Figure 4 and caps at <= 320 chars
    trimmed = _ENRICH.trim_figure_caption(long_caption, summary, max_chars=320)
    assert trimmed.startswith("Figure 4.")
    assert "Figure 3." not in trimmed
    assert len(trimmed) <= 320

    # Frozen DB refusal on _persist_figure_blocks_pg
    with pytest.raises(ValueError, match="polymer_kb"):
        _ENRICH._persist_figure_blocks_pg(
            dsn="postgresql://u:p@127.0.0.1:5432/polymer_kb",
            collection_name="polymer_knowledge_chunks_stress100_v2",
            entries=[],
        )


# ---------------------------------------------------------------------------
# 3. V2-aware worker.py: child upsert, stale cleanup, cascade DELETE, V1 intact
# ---------------------------------------------------------------------------


def test_worker_v2_upsert_reupsert_and_cascade_delete() -> None:
    store = _FakeIndexStore(is_v2_schema=True, use_parent_delete_hook=True)
    worker = MilvusSyncWorker("postgresql://u:p@localhost/db", store, _dummy_embedder)
    doc = _make_doc()
    long_block = _make_long_text_block()
    prop_rows = _make_prop_rows()
    card_id = "card_grade_1234_doc_p"

    # Seed stale extra child chunks that MUST be cleaned up on re-upsert
    stale_c9 = build_v2_parsed_chunks(long_block, doc)[0]
    store.chunks[f"{long_block['block_id']}#c9"] = replace(
        stale_c9, chunk_id=f"{long_block['block_id']}#c9"
    )
    stale_cat = build_v2_property_card_chunks(
        prop_rows,
        grade_id="grade_1234",
        doc_id="doc_p",
        canonical_grade="PA66-G",
        polymer_family="PA66",
    )[0]
    store.chunks[f"{card_id}#cat_other"] = replace(
        stale_cat, chunk_id=f"{card_id}#cat_other"
    )

    def _fake_fetchone(_conn: Any, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if "FROM raw_documents" in sql:
            return doc
        if "FROM material_grades" in sql:
            return {"grade_id": "grade_1234", "canonical_grade": "PA66-G", "polymer_family": "PA66", "manufacturer": None}
        if "FROM parsed_blocks" in sql:
            return long_block if (params or {}).get("block_id") == long_block["block_id"] else None
        return None

    def _fake_fetchall(_conn: Any, sql: str, _params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if "FROM v_searchable_properties" in sql:
            return prop_rows
        return []

    with (
        patch("polymer_kb.sync.worker._fetchone", side_effect=_fake_fetchone),
        patch("polymer_kb.sync.worker._fetchall", side_effect=_fake_fetchall),
        patch("polymer_kb.sync.worker._finish_plan"),
    ):
        plan_parsed = worker._plan_from_rows(
            None,  # type: ignore[arg-type]
            [{"seq_id": 1, "chunk_id": long_block["block_id"], "chunk_kind": "parsed_chunk", "doc_id": "doc_p", "grade_id": None}],
            {},
        )
        plan_card = worker._plan_from_rows(
            None,  # type: ignore[arg-type]
            [{"seq_id": 2, "chunk_id": card_id, "chunk_kind": "property_card", "doc_id": "doc_p", "grade_id": "grade_1234"}],
            {},
        )
        assert len(plan_parsed.chunks) >= 2
        assert all("#c" in c.chunk_id for c in plan_parsed.chunks)
        assert len(plan_card.chunks) == 2
        assert {c.chunk_id for c in plan_card.chunks} == {f"{card_id}#cat_mechanical", f"{card_id}#cat_flame"}

        worker._commit_plan(None, plan_parsed)  # type: ignore[arg-type]
        worker._commit_plan(None, plan_card)  # type: ignore[arg-type]

    # Stale child chunks removed!
    assert f"{long_block['block_id']}#c9" not in store.chunks
    assert f"{card_id}#cat_other" not in store.chunks
    assert f"{card_id}#cat_mechanical" in store.chunks
    assert f"{card_id}#cat_flame" in store.chunks

    # Now DELETE both via worker (simulate deactivated block & empty properties)
    with (
        patch("polymer_kb.sync.worker._fetchone", side_effect=lambda _c, sql, _p=None: doc if "raw_documents" in sql else None),
        patch("polymer_kb.sync.worker._fetchall", return_value=[]),
        patch("polymer_kb.sync.worker._finish_plan"),
    ):
        del_parsed = worker._plan_from_rows(
            None,  # type: ignore[arg-type]
            [{"seq_id": 3, "chunk_id": long_block["block_id"], "chunk_kind": "parsed_chunk", "doc_id": "doc_p", "grade_id": None}],
            {},
        )
        del_card = worker._plan_from_rows(
            None,  # type: ignore[arg-type]
            [{"seq_id": 4, "chunk_id": card_id, "chunk_kind": "property_card", "doc_id": "doc_p", "grade_id": "grade_1234"}],
            {},
        )
        worker._commit_plan(None, del_parsed)  # type: ignore[arg-type]
        worker._commit_plan(None, del_card)  # type: ignore[arg-type]

    # ZERO ghost child vectors remaining!
    assert store.chunks == {}
    assert store.delete_by_parent_calls == [[long_block["block_id"]], [card_id]]


def test_worker_v1_preserves_legacy_behavior() -> None:
    store = _FakeIndexStore(is_v2_schema=False)
    worker = MilvusSyncWorker("postgresql://u:p@localhost/db", store, _dummy_embedder)
    doc = _make_doc()
    long_block = _make_long_text_block()

    with (
        patch("polymer_kb.sync.worker._fetchone", side_effect=lambda _c, sql, _p=None: doc if "raw_documents" in sql else long_block),
        patch("polymer_kb.sync.worker._finish_plan"),
    ):
        plan = worker._plan_from_rows(
            None,  # type: ignore[arg-type]
            [{"seq_id": 1, "chunk_id": long_block["block_id"], "chunk_kind": "parsed_chunk", "doc_id": "doc_p", "grade_id": None}],
            {},
        )
        assert len(plan.chunks) == 1
        assert plan.chunks[0].chunk_id == long_block["block_id"]
        assert "#" not in plan.chunks[0].chunk_id


def test_retire_document_v2_cascade_cleanup() -> None:
    store = _FakeIndexStore(is_v2_schema=True, use_doc_delete_hook=True)
    doc = _make_doc()
    long_block = _make_long_text_block()
    for ch in build_v2_parsed_chunks(long_block, doc):
        store.chunks[ch.chunk_id] = ch
    for ch in build_v2_property_card_chunks(
        _make_prop_rows(),
        grade_id="grade_1234",
        doc_id="doc_p",
        canonical_grade="PA66-G",
        polymer_family="PA66",
    ):
        store.chunks[ch.chunk_id] = ch

    class _FakeConn:
        def execute(self, *_a: Any, **_kw: Any) -> None:
            return None

    def _fake_fetchall(_c: Any, sql: str, _p: Any = None) -> list[dict[str, Any]]:
        if "FROM material_properties" in sql:
            return [{"prop_id": "p1", "grade_id": "grade_1234", "property_name_std": "tensile_strength", "trust_level": "model_extracted", "review_status": "auto_approved", "is_latest_revision": True}]
        if "FROM parsed_blocks" in sql:
            return [{"block_id": long_block["block_id"]}]
        return []

    with (
        patch("polymer_kb.sync.worker._fetchone", return_value={"doc_id": "doc_p", "parse_status": "ready_for_index"}),
        patch("polymer_kb.sync.worker._fetchall", side_effect=_fake_fetchall),
        patch("polymer_kb.ingestion.conflicts.enqueue_property_card_outbox"),
        patch(
            "polymer_kb.ingestion.conflicts.reconcile_conflict_groups_and_partition",
            return_value=type("_S", (), {"touched_cards": set()})(),
        ),
    ):
        res = retire_document_for_deletion(_FakeConn(), "doc_p", index_store=store)  # type: ignore[arg-type]

    assert res["doc_id"] == "doc_p"
    assert res["immediate_deleted_v2_chunks"] == 0
    # Pre-commit retirement must NEVER mutate Milvus before PG commits.
    assert store.delete_by_doc_calls == []
    assert store.chunks != {}

    # Post-commit outbox DELETE events cascade to V2 parent & child chunks.
    del_worker = MilvusSyncWorker("postgresql://u:p@localhost/db", store, _dummy_embedder)
    del_worker._cached_is_v2 = True
    del_worker._execute_plans_remote(
        [
            _ChunkPlan(
                action="delete_parsed",
                folded=1,
                chunk_id=long_block["block_id"],
                doc_id="doc_p",
                max_seq=1,
                seq_ids=(1,),
                chunk=None,
            ),
            _ChunkPlan(
                action="delete_card",
                folded=1,
                chunk_id="card_grade_1234_doc_p",
                doc_id="doc_p",
                max_seq=2,
                seq_ids=(2,),
                chunk=None,
            ),
        ]
    )
    assert store.chunks == {}


# ---------------------------------------------------------------------------
# 4. V2-aware reconcile.py: check & repair without false-flagging child chunks
# ---------------------------------------------------------------------------


def test_reconcile_v2_check_and_repair() -> None:
    doc = _make_doc()
    long_block = _make_long_text_block()
    prop_rows = _make_prop_rows()
    expected_parsed = build_v2_parsed_chunks(long_block, doc)
    expected_cards = build_v2_property_card_chunks(
        prop_rows,
        grade_id="grade_1234",
        doc_id="doc_p",
        canonical_grade="PA66-G",
        polymer_family="PA66",
    )
    store = _FakeIndexStore(is_v2_schema=True)
    for ch in [*expected_parsed, *expected_cards]:
        store.chunks[ch.chunk_id] = ch

    def _fake_fetchall(_conn: Any, sql: str, _params: Any = None) -> list[dict[str, Any]]:
        if "FROM parsed_blocks" in sql:
            return [{**long_block, **doc}]
        if "FROM v_searchable_properties" in sql:
            return [
                {
                    **r,
                    "_rd_doc_type": "PAPER",
                    "_rd_scope_tag": "public",
                    "_mg_canonical_grade": "PA66-G",
                    "_mg_polymer_family": "PA66",
                    "_mg_manufacturer": None,
                }
                for r in prop_rows
            ]
        return []

    with (
        patch("polymer_kb.sync.reconcile.load_approved_alias_registry", return_value={}),
        patch("polymer_kb.sync.reconcile._fetchall", side_effect=_fake_fetchall),
    ):
        clean_report = check_reconcile(None, store)  # type: ignore[arg-type]
        assert clean_report.total_diff == 0
        assert clean_report.expected_parsed_chunks == len(expected_parsed)
        assert clean_report.expected_property_cards == len(expected_cards)

        # Remove one child chunk & one category card; inject one ghost chunk
        missing_child = expected_parsed[-1].chunk_id
        missing_card = expected_cards[-1].chunk_id
        store.chunks.pop(missing_child)
        store.chunks.pop(missing_card)
        ghost = replace(expected_parsed[0], chunk_id="ghost_orphan#c9")
        store.chunks[ghost.chunk_id] = ghost

        drift = check_reconcile(None, store)  # type: ignore[arg-type]
        assert drift.missing_parsed_chunks == [missing_child]
        assert drift.extra_parsed_chunks == ["ghost_orphan#c9"]
        assert drift.missing_property_cards == [missing_card]
        assert drift.total_diff == 3

        repaired = repair_reconcile(None, store, _dummy_embedder)  # type: ignore[arg-type]
        assert repaired.total_diff == 0
        assert repaired.repaired_deletes == 1
        assert repaired.repaired_upserts == 2
        assert "ghost_orphan#c9" not in store.chunks
        assert missing_child in store.chunks
        assert missing_card in store.chunks


# ---------------------------------------------------------------------------
# 5. eval_v2_suite.verify_citations_with_index property card verification
# ---------------------------------------------------------------------------


def test_eval_v2_verify_citations_property_cards_strict() -> None:
    block_idx = {("doc_a", "blk_a"): (2, "public")}
    card_idx = {
        ("doc_a", "card_grade_1234_doc_a"): (frozenset({2, 4}), "public"),
        ("doc_exp_1", "card_grd_exp_99_doc_exp_1"): (frozenset({1}), "project:pa66_fr_demo"),
    }
    citations = [
        # Valid parsed block citation
        {"doc_id": "doc_a", "block_id": "blk_a", "page_no": 2},
        # Valid V2 category property card citation
        {"doc_id": "doc_a", "block_id": "card_grade_1234_doc_a#cat_mechanical", "page_no": 4},
        # Valid bare property card citation
        {"doc_id": "doc_a", "block_id": "card_grade_1234_doc_a", "page_no": 2},
        # Valid experiment property card citation
        {"doc_id": "doc_exp_1", "block_id": "card_grd_exp_99_doc_exp_1#cat_thermal", "page_no": 1},
        # Rejected: fake grade ID
        {"doc_id": "doc_a", "block_id": "card_grade_fake_doc_a#cat_mechanical", "page_no": 2},
        # Rejected: wrong page number
        {"doc_id": "doc_a", "block_id": "card_grade_1234_doc_a#cat_mechanical", "page_no": 9},
        # Rejected: page_no == 0 / bool / float
        {"doc_id": "doc_a", "block_id": "card_grade_1234_doc_a#cat_mechanical", "page_no": 0},
        {"doc_id": "doc_a", "block_id": "card_grade_1234_doc_a#cat_mechanical", "page_no": True},
        {"doc_id": "doc_a", "block_id": "card_grade_1234_doc_a#cat_mechanical", "page_no": 2.0},
    ]
    res = eval_v2_suite.verify_citations_with_index(
        citations,
        block_idx,
        property_card_index=card_idx,
    )
    assert res["total"] == 9
    assert res["parsed_block_verified"] == 1
    assert res["property_card_verified"] == 3
    assert res["verified"] == 4
    assert res["rate"] == round(4 / 9, 4)

    # Scope guard enforced on property cards too
    res_pub = eval_v2_suite.verify_citations_with_index(
        [{"doc_id": "doc_exp_1", "block_id": "card_grd_exp_99_doc_exp_1#cat_thermal", "page_no": 1}],
        block_idx,
        property_card_index=card_idx,
        required_scope="public",
    )
    assert res_pub["verified"] == 0
    assert any("scope_mismatch" in r for r in res_pub["unverified_reasons"])


# ---------------------------------------------------------------------------
# 6. Adversarial review fixes: legacy .chunk, exact prefix, reconcile model, preload
# ---------------------------------------------------------------------------


def test_worker_apply_batch_legacy_singular_plan_chunk() -> None:
    from types import SimpleNamespace

    store = _FakeIndexStore(is_v2_schema=False)
    worker = MilvusSyncWorker("postgresql://u:p@localhost/db", store, _dummy_embedder)
    doc = _make_doc()
    blk = _make_long_text_block(repeat=2)
    chunk = build_v2_parsed_chunks(blk, doc)[0]
    legacy_plan = SimpleNamespace(
        action="upsert_parsed",
        folded=1,
        chunk_id=chunk.chunk_id,
        doc_id="doc_p",
        max_seq=1,
        seq_ids=(1,),
        chunk=chunk,
    )
    with (
        patch.object(worker, "_lock_pending", return_value=[{"seq_id": 1}]),
        patch.object(worker, "_plan_from_rows", return_value=legacy_plan),
        patch("polymer_kb.sync.worker._finish_plan"),
    ):
        outcomes = worker._apply_batch(None, [chunk.chunk_id], {})  # type: ignore[arg-type]
    assert len(outcomes) == 1
    assert chunk.chunk_id in store.chunks


def test_worker_parent_prefixes_exact_and_no_redundant_delete_scan() -> None:
    from polymer_kb.sync.worker import _delete_v2_parents_and_children, _parent_match_prefixes

    long_a = "doc_long_" + ("a" * 95) + "_1"
    long_b = "doc_long_" + ("a" * 95) + "_2"
    assert long_a[:96] == long_b[:96]
    exact, prefixes = _parent_match_prefixes([long_a])
    assert exact == {long_a}
    assert prefixes == (f"{long_a}#",)
    assert not f"{long_b}#c0".startswith(prefixes)

    # When delete_chunks_by_parent_ids hook exists, list_chunk_ids must NOT be called
    store = _FakeIndexStore(is_v2_schema=True, use_parent_delete_hook=True)
    with patch.object(store, "list_chunk_ids", side_effect=AssertionError("redundant scan!")):
        _delete_v2_parents_and_children(store, ["blk_1"])
    assert store.delete_by_parent_calls == [["blk_1"]]


def test_reconcile_forwards_embedding_model_to_store_and_embedder() -> None:
    import argparse
    from contextlib import nullcontext

    from polymer_kb.sync import reconcile as rec_mod

    captured: dict[str, Any] = {}
    fake_store = _FakeIndexStore(is_v2_schema=True)
    fake_store.close = lambda: None  # type: ignore[attr-defined]

    def _fake_create_store(_settings: Any, **kwargs: Any) -> Any:
        captured["store_kwargs"] = kwargs
        return fake_store

    class _FakeClient:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            return None

        def close(self) -> None:
            return None

    def _fake_embedder(_client: Any, **kwargs: Any) -> Any:
        captured["embedder_kwargs"] = kwargs
        return _dummy_embedder

    args = argparse.Namespace(
        check=False,
        repair=True,
        collection_name="polymer_knowledge_chunks_stress100_v2",
        database_url="postgresql://u:p@localhost/polymer_kb_stress100",
        embedding_model="qwen3.7-text-embedding",
        doc_id=None,
    )
    with (
        patch("polymer_kb.sync.create_index_store", side_effect=_fake_create_store),
        patch("polymer_kb.sync.reconcile.connect", return_value=nullcontext(None)),
        patch("polymer_kb.sync.reconcile.DashScopeClient", _FakeClient),
        patch("polymer_kb.sync.reconcile.dashscope_embedder", side_effect=_fake_embedder),
        patch("polymer_kb.sync.reconcile.repair_reconcile", return_value=None),
    ):
        rec_mod._run_cli(args)

    assert captured["store_kwargs"]["expected_embedding_model"] == "qwen3.7-text-embedding"
    assert captured["embedder_kwargs"]["model_id"] == "qwen3.7-text-embedding"


def test_eval_v2_card_index_sql_filters_and_preload_once() -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    seen_sql: list[str] = []

    class _FakeCursor:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows

        def fetchall(self) -> list[dict[str, Any]]:
            return self._rows

    class _FakeConn:
        def execute(self, sql: str, _params: Any = None) -> _FakeCursor:
            seen_sql.append(sql)
            if "FROM v_searchable_properties" in sql:
                return _FakeCursor(
                    [{"grade_id": "grade_1", "doc_id": "doc_1", "evidence_page": 2, "scope_tag": "public"}]
                )
            return _FakeCursor([])

    with patch("eval.eval_v2_suite.psycopg.connect", return_value=nullcontext(_FakeConn())):
        idx = eval_v2_suite.load_active_property_card_index(
            "postgresql://u:p@localhost/polymer_kb_stress100",
            None,
        )
    assert ("doc_1", "card_grade_1_doc_1") in idx
    prop_sql = next(s for s in seen_sql if "FROM v_searchable_properties" in s)
    assert "v.value_role IN ('typical', 'nominal')" in prop_sql
    assert "rd.parse_status = 'ready_for_index'" in prop_sql
    assert "rd.is_latest_revision IS TRUE" in prop_sql

    # Verify _run_profile calls load_active_property_card_index ONCE for multiple questions
    preload_calls = 0

    def _fake_preload(*_a: Any, **_kw: Any) -> dict[Any, Any]:
        nonlocal preload_calls
        preload_calls += 1
        return {("doc_1", "card_grade_1_doc_1"): (frozenset({2}), "public")}

    fake_handle = SimpleNamespace(
        service=SimpleNamespace(clear_answer_cache=lambda: None),
        close=lambda: None,
    )
    dataset = [
        {"id": "q1", "mode": "B", "category": "mode_b_zh_to_en", "language": "zh", "query": "q1"},
        {"id": "q2", "mode": "B", "category": "mode_b_zh_to_en", "language": "zh", "query": "q2"},
    ]
    fake_row = {
        "id": "q1",
        "mode_expected": "B",
        "mode_observed": "B",
        "category": "mode_b_zh_to_en",
        "language": "zh",
        "query": "q1",
        "expect_abstain": False,
        "expect_near_miss": False,
        "abstained": False,
        "abstention_reason": None,
        "warnings": [],
        "verification_status": "verified_pass",
        "admitted_rows": 0,
        "admitted_grades": [],
        "near_miss_count": 0,
        "mechanism_count": 1,
        "top5_doc_ids": ["doc_1"],
        "citations_summary": {"verified": 1, "parsed_block_verified": 0, "property_card_verified": 1, "total": 1, "rate": 1.0, "unverified_reasons": []},
        "mode_d_info": None,
        "elapsed_ms": 10.0,
        "telemetry": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost_rmb": 0.0, "cost_usd": 0.0, "api_usage_calls": 0, "estimated_from_cache_calls": 0, "live_api_calls": 0, "cache_hits": 0, "by_kind": {}, "by_model": {}},
        "checks": {"passed": True, "route_ok": True, "retrieval_comparable_ok": True},
        "passed": True,
        "answer_excerpt": "ok",
        "error_type": None,
        "error_msg": None,
    }
    captured_cache_arg: list[Any] = []

    def _fake_eval_one(_svc: Any, _spec: Any, **kwargs: Any) -> dict[str, Any]:
        captured_cache_arg.append(kwargs.get("property_card_index_cache"))
        return dict(fake_row)

    with (
        patch("eval.eval_v2_suite.build_production_service", return_value=fake_handle),
        patch("eval.eval_v2_suite.load_active_property_card_index", side_effect=_fake_preload),
        patch("eval.eval_v2_suite._eval_one_question", side_effect=_fake_eval_one),
    ):
        eval_v2_suite._run_profile(
            "full_verified",
            dataset,
            db_url="postgresql://u:p@localhost/polymer_kb_stress100",
            collection="polymer_stress100_active",
            workers=1,
            direct=False,
            allow_frozen_readonly=False,
            isolate_profile_cache=False,
        )
    assert preload_calls == 1
    assert len(captured_cache_arg) == 2
    assert all(c is not None and ("doc_1", "card_grade_1_doc_1") in c for c in captured_cache_arg)


def test_eval_v2_build_production_service_defaults_stress100_v2() -> None:
    from types import SimpleNamespace

    captured: dict[str, Any] = {}

    def _fake_build_runtime(target: Any, **kwargs: Any) -> Any:
        captured["target"] = target
        captured["settings"] = kwargs.get("settings")
        captured["embedding_model"] = kwargs.get("embedding_model")
        return SimpleNamespace(service=SimpleNamespace(), close=lambda: None)

    with patch("eval.eval_v2_suite.build_runtime", side_effect=_fake_build_runtime):
        eval_v2_suite.build_production_service(
            "postgresql://u:p@localhost/polymer_kb_stress100",
            "polymer_stress100_active",
        )
    assert captured["target"].profile == "stress100_v2"
    assert captured["target"].embedding_model == "qwen3.7-text-embedding"
    assert captured["settings"].embedding_model == "qwen3.7-text-embedding"
    assert captured["embedding_model"] == "qwen3.7-text-embedding"


def test_worker_milvus_like_prefix_no_underscore_escape_and_post_filter() -> None:
    from polymer_kb.sync.worker import _find_matching_v2_chunk_ids, _milvus_like_prefix

    expr = _milvus_like_prefix("card_grade_1#")
    assert r"\_" not in expr and r"\%" not in expr
    assert expr == '"card_grade_1#%"'

    class _FakeIter:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._pages = [rows, []]
            self.closed = False

        def next(self) -> list[dict[str, Any]]:
            return self._pages.pop(0) if self._pages else []

        def close(self) -> None:
            self.closed = True

    fake_rows = [
        {"chunk_id": "card_grade_1#cat_mech", "parent_block_id": ""},
        {"chunk_id": "cardXgrade_1#cat_mech", "parent_block_id": ""},
        {"chunk_id": "blk_1#c0", "parent_block_id": "blk_1"},
    ]
    fake_iter = _FakeIter(fake_rows)
    seen_filters: list[str] = []

    class _FakeClient:
        def query_iterator(self, **kwargs: Any) -> _FakeIter:
            seen_filters.append(str(kwargs["filter"]))
            return fake_iter

    class _FakeMilvusStore:
        collection_name = "polymer_knowledge_chunks_stress100_v2"
        client = _FakeClient()

        def ensure_ready(self) -> None:
            return None

    matched = _find_matching_v2_chunk_ids(_FakeMilvusStore(), ["card_grade_1", "blk_1"])
    assert matched == ["blk_1#c0", "card_grade_1#cat_mech"]
    assert "cardXgrade_1#cat_mech" not in matched
    assert fake_iter.closed is True
    assert all(r"\_" not in f and r"\%" not in f for f in seen_filters)


# ---------------------------------------------------------------------------
# 7. W12-04 regression: lazy index store must call ensure_ready() before V2 check
# ---------------------------------------------------------------------------


class _LazyV2IndexStore:
    """Mimics MilvusIndexStore: is_v2_schema starts False until ensure_ready()."""

    def __init__(
        self,
        chunks: dict[str, ChunkDocument] | None = None,
        *,
        collection_name: str = "generic_alias",
        resolved_model: str = "qwen3.7-text-embedding",
    ) -> None:
        self.collection_name = collection_name
        self._ready = False
        self._is_v2_schema = False
        self._resolved_model = resolved_model
        self.collection_embedding_model: str | None = None
        self.ensure_ready_calls = 0
        self.chunks: dict[str, ChunkDocument] = dict(chunks or {})
        self.upsert_calls: list[list[str]] = []
        self.delete_calls: list[list[str]] = []

    @property
    def is_v2_schema(self) -> bool:
        return self._is_v2_schema

    def ensure_ready(self) -> None:
        self.ensure_ready_calls += 1
        if not self._ready:
            self._ready = True
            self._is_v2_schema = True
            self.collection_embedding_model = self._resolved_model

    def upsert_chunks(self, chunks: list[ChunkDocument]) -> None:
        self.ensure_ready()
        self.upsert_calls.append([c.chunk_id for c in chunks])
        for c in chunks:
            self.chunks[c.chunk_id] = c

    def delete_chunks(self, chunk_ids: list[str]) -> None:
        self.ensure_ready()
        self.delete_calls.append(list(chunk_ids))
        for cid in chunk_ids:
            self.chunks.pop(cid, None)

    def get_chunks(self, chunk_ids: list[str]) -> list[ChunkDocument]:
        self.ensure_ready()
        return [self.chunks[cid] for cid in chunk_ids if cid in self.chunks]

    def list_chunk_ids(
        self,
        retrieval_filter: Any = None,
        *,
        chunk_kind: str | None = None,
    ) -> list[str]:
        del retrieval_filter
        self.ensure_ready()
        return sorted(
            cid
            for cid, ch in self.chunks.items()
            if chunk_kind is None or ch.chunk_kind == chunk_kind
        )


def test_reconcile_check_and_repair_initialize_lazy_v2_store_before_branching() -> None:
    doc = _make_doc()
    long_block = _make_long_text_block()
    prop_rows = _make_prop_rows()
    expected_parsed = build_v2_parsed_chunks(long_block, doc)
    expected_cards = build_v2_property_card_chunks(
        prop_rows,
        grade_id="grade_1234",
        doc_id="doc_p",
        canonical_grade="PA66-G",
        polymer_family="PA66",
    )
    seeded = {ch.chunk_id: ch for ch in [*expected_parsed, *expected_cards]}
    assert any(cid.endswith("#c0") for cid in seeded)
    assert any("#cat_" in cid for cid in seeded)

    def _fake_fetchall(_conn: Any, sql: str, _params: Any = None) -> list[dict[str, Any]]:
        if "FROM parsed_blocks" in sql:
            return [{**long_block, **doc}]
        if "FROM v_searchable_properties" in sql:
            return [
                {
                    **r,
                    "_rd_doc_type": "PAPER",
                    "_rd_scope_tag": "public",
                    "_mg_canonical_grade": "PA66-G",
                    "_mg_polymer_family": "PA66",
                    "_mg_manufacturer": None,
                }
                for r in prop_rows
            ]
        return []

    check_store = _LazyV2IndexStore(seeded)
    assert check_store.is_v2_schema is False
    repair_store = _LazyV2IndexStore(seeded)
    assert repair_store.is_v2_schema is False

    with (
        patch("polymer_kb.sync.reconcile.load_approved_alias_registry", return_value={}),
        patch("polymer_kb.sync.reconcile._fetchall", side_effect=_fake_fetchall),
    ):
        report = check_reconcile(None, check_store)  # type: ignore[arg-type]
        assert check_store.ensure_ready_calls >= 1
        assert check_store.is_v2_schema is True
        assert report.total_diff == 0
        assert report.expected_parsed_chunks == len(expected_parsed)
        assert report.expected_property_cards == len(expected_cards)

        repaired = repair_reconcile(None, repair_store, _dummy_embedder)  # type: ignore[arg-type]
        assert repair_store.ensure_ready_calls >= 1
        assert repair_store.is_v2_schema is True
        assert repaired.total_diff == 0
        assert repaired.repaired_deletes == 0
        assert repaired.repaired_upserts == 0
        assert repair_store.delete_calls == []
        assert repair_store.upsert_calls == []
        assert set(repair_store.chunks) == set(seeded)


def test_worker_and_resolve_model_initialize_lazy_v2_store_before_branching() -> None:
    from types import SimpleNamespace

    from polymer_kb.sync.worker import resolve_embedding_model_for_store

    # 1. resolve_embedding_model_for_store must call ensure_ready() before reading
    # is_v2_schema and collection_embedding_model.
    meta_store = _LazyV2IndexStore(
        collection_name="generic_alias",
        resolved_model="qwen3.7-text-embedding",
    )
    assert meta_store.is_v2_schema is False
    assert meta_store.collection_embedding_model is None
    default_settings = SimpleNamespace(
        embedding_model="text-embedding-v3",
        model_fields_set=frozenset(),
    )
    resolved = resolve_embedding_model_for_store(
        meta_store,
        default_settings,
        explicit_cli_model=None,
        collection_name_hint="generic_alias",
    )
    assert meta_store.ensure_ready_calls == 1
    assert meta_store.is_v2_schema is True
    assert resolved == "qwen3.7-text-embedding"

    # 2. MilvusSyncWorker must call ensure_ready() before choosing V2 vs V1 path.
    doc = _make_doc()
    long_block = _make_long_text_block()
    prop_rows = _make_prop_rows()
    card_id = "card_grade_1234_doc_p"
    seeded_parsed = build_v2_parsed_chunks(long_block, doc)
    seeded_cards = build_v2_property_card_chunks(
        prop_rows,
        grade_id="grade_1234",
        doc_id="doc_p",
        canonical_grade="PA66-G",
        polymer_family="PA66",
    )
    worker_store = _LazyV2IndexStore(
        {
            f"{long_block['block_id']}#c9": replace(
                seeded_parsed[0], chunk_id=f"{long_block['block_id']}#c9"
            ),
            f"{card_id}#cat_other": replace(
                seeded_cards[0], chunk_id=f"{card_id}#cat_other"
            ),
        }
    )
    assert worker_store.is_v2_schema is False
    worker = MilvusSyncWorker("postgresql://u:p@localhost/db", worker_store, _dummy_embedder)

    def _fake_fetchone(_conn: Any, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if "FROM raw_documents" in sql:
            return doc
        if "FROM material_grades" in sql:
            return {"grade_id": "grade_1234", "canonical_grade": "PA66-G", "polymer_family": "PA66", "manufacturer": None}
        if "FROM parsed_blocks" in sql:
            return long_block if (params or {}).get("block_id") == long_block["block_id"] else None
        return None

    def _fake_fetchall(_conn: Any, sql: str, _params: Any = None) -> list[dict[str, Any]]:
        if "FROM v_searchable_properties" in sql:
            return prop_rows
        return []

    with (
        patch("polymer_kb.sync.worker._fetchone", side_effect=_fake_fetchone),
        patch("polymer_kb.sync.worker._fetchall", side_effect=_fake_fetchall),
        patch("polymer_kb.sync.worker._finish_plan"),
    ):
        plan_parsed = worker._plan_from_rows(
            None,  # type: ignore[arg-type]
            [{"seq_id": 1, "chunk_id": long_block["block_id"], "chunk_kind": "parsed_chunk", "doc_id": "doc_p", "grade_id": None}],
            {},
        )
        assert worker_store.ensure_ready_calls >= 1
        assert worker_store.is_v2_schema is True
        assert all("#c" in ch.chunk_id for ch in plan_parsed.chunks)

        plan_card = worker._plan_from_rows(
            None,  # type: ignore[arg-type]
            [{"seq_id": 2, "chunk_id": card_id, "chunk_kind": "property_card", "doc_id": "doc_p", "grade_id": "grade_1234"}],
            {},
        )
        assert {ch.chunk_id for ch in plan_card.chunks} == {
            f"{card_id}#cat_mechanical",
            f"{card_id}#cat_flame",
        }
        worker._commit_plan(None, plan_parsed)  # type: ignore[arg-type]
        worker._commit_plan(None, plan_card)  # type: ignore[arg-type]

    assert f"{long_block['block_id']}#c9" not in worker_store.chunks
    assert f"{card_id}#cat_other" not in worker_store.chunks
    assert f"{long_block['block_id']}#c0" in worker_store.chunks
    assert f"{card_id}#cat_mechanical" in worker_store.chunks
    assert f"{card_id}#cat_flame" in worker_store.chunks

    # 3. retire_document_for_deletion with a lazy V2 store cascades deletion.
    retire_store = _LazyV2IndexStore(dict(worker_store.chunks))
    assert retire_store.is_v2_schema is False

    class _FakeConn:
        def execute(self, *_a: Any, **_kw: Any) -> None:
            return None

    def _retire_fetchall(_c: Any, sql: str, _p: Any = None) -> list[dict[str, Any]]:
        if "FROM material_properties" in sql:
            return [{"prop_id": "p1", "grade_id": "grade_1234", "property_name_std": "tensile_strength", "trust_level": "model_extracted", "review_status": "auto_approved", "is_latest_revision": True}]
        if "FROM parsed_blocks" in sql:
            return [{"block_id": long_block["block_id"]}]
        return []

    with (
        patch("polymer_kb.sync.worker._fetchone", return_value={"doc_id": "doc_p", "parse_status": "ready_for_index"}),
        patch("polymer_kb.sync.worker._fetchall", side_effect=_retire_fetchall),
        patch("polymer_kb.ingestion.conflicts.enqueue_property_card_outbox"),
        patch(
            "polymer_kb.ingestion.conflicts.reconcile_conflict_groups_and_partition",
            return_value=type("_S", (), {"touched_cards": set()})(),
        ),
    ):
        res = retire_document_for_deletion(_FakeConn(), "doc_p", index_store=retire_store)  # type: ignore[arg-type]

    assert res["immediate_deleted_v2_chunks"] == 0
    # Pre-commit retirement must NOT touch Milvus before PG commits.
    assert retire_store.ensure_ready_calls == 0
    assert retire_store.chunks != {}

    # Post-commit outbox drain cascades deletion to every V2 parent & child chunk.
    del_worker = MilvusSyncWorker("postgresql://u:p@localhost/db", retire_store, _dummy_embedder)
    del_worker._execute_plans_remote(
        [
            _ChunkPlan(
                action="delete_parsed",
                folded=1,
                chunk_id=long_block["block_id"],
                doc_id="doc_p",
                max_seq=1,
                seq_ids=(1,),
                chunk=None,
            ),
            _ChunkPlan(
                action="delete_card",
                folded=1,
                chunk_id=card_id,
                doc_id="doc_p",
                max_seq=2,
                seq_ids=(2,),
                chunk=None,
            ),
        ]
    )
    assert retire_store.ensure_ready_calls >= 1
    assert retire_store.is_v2_schema is True
    assert retire_store.chunks == {}


def test_retriever_cold_start_calls_ensure_ready_before_exclude_noise() -> None:
    from polymer_kb.query.retriever import HybridRetriever, RetrievalConfig
    from polymer_kb.sync.filter_builder import RetrievalFilter

    class _ColdStartV2Store(_LazyV2IndexStore):
        def __init__(self) -> None:
            super().__init__()
            self.channel_calls: list[dict[str, Any]] = []
            self.hybrid_calls: list[dict[str, Any]] = []

        def channel_search(self, query_text: str, **kwargs: Any) -> dict[str, list[Any]]:
            self.channel_calls.append({"query_text": query_text, **kwargs})
            return {"dense": [], "bm25": [], "exact": []}

        def hybrid_search(self, query_text: str, **kwargs: Any) -> list[Any]:
            self.hybrid_calls.append({"query_text": query_text, **kwargs})
            return []

    store = _ColdStartV2Store()
    assert store.is_v2_schema is False
    retriever = HybridRetriever(index_store=store, embed_fn=_dummy_embedder)  # type: ignore[arg-type]
    cfg = RetrievalConfig(filter_literature_noise=True, experiment_id="E4b")

    retriever._search("PA66 tensile strength", RetrievalFilter(), cfg, alias_registry=None)
    assert store.ensure_ready_calls == 1
    assert store.is_v2_schema is True
    assert len(store.channel_calls) == 1
    assert store.channel_calls[0].get("exclude_noise") is True

    # E0/E1 must NOT call ensure_ready() or channel_search() on the cold-start guard
    for exp_id in ("E0", "E1"):
        exp_store = _ColdStartV2Store()
        exp_retriever = HybridRetriever(index_store=exp_store, embed_fn=_dummy_embedder)  # type: ignore[arg-type]
        exp_cfg = RetrievalConfig(filter_literature_noise=True, experiment_id=exp_id)
        exp_retriever._search("PA66 tensile strength", RetrievalFilter(), exp_cfg, alias_registry=None)
        assert exp_store.ensure_ready_calls == 0
        assert exp_store.channel_calls == []
        assert len(exp_store.hybrid_calls) == 1

    # Fake store without ensure_ready still works cleanly
    class _NoEnsureStore:
        is_v2_schema = True

        def __init__(self) -> None:
            self.channel_calls: list[dict[str, Any]] = []

        def channel_search(self, query_text: str, **kwargs: Any) -> dict[str, list[Any]]:
            self.channel_calls.append({"query_text": query_text, **kwargs})
            return {"dense": [], "bm25": [], "exact": []}

    no_ensure = _NoEnsureStore()
    HybridRetriever(index_store=no_ensure, embed_fn=_dummy_embedder)._search(  # type: ignore[arg-type]
        "PA66", RetrievalFilter(), cfg, alias_registry=None
    )
    assert len(no_ensure.channel_calls) == 1
    assert no_ensure.channel_calls[0].get("exclude_noise") is True

    # filter_literature_noise=False must NOT trigger ensure_ready() probing
    no_noise_store = _ColdStartV2Store()
    no_noise_cfg = RetrievalConfig(filter_literature_noise=False, experiment_id="E4b")
    HybridRetriever(index_store=no_noise_store, embed_fn=_dummy_embedder)._search(  # type: ignore[arg-type]
        "PA66", RetrievalFilter(), no_noise_cfg, alias_registry=None
    )
    assert no_noise_store.ensure_ready_calls == 0

    # Connection error from ensure_ready() propagates instead of being swallowed
    class _FailingEnsureStore(_ColdStartV2Store):
        def ensure_ready(self) -> None:
            raise ConnectionError("milvus unreachable")

    with pytest.raises(ConnectionError, match="milvus unreachable"):
        HybridRetriever(index_store=_FailingEnsureStore(), embed_fn=_dummy_embedder)._search(  # type: ignore[arg-type]
            "PA66", RetrievalFilter(), cfg, alias_registry=None
        )


def test_pg_fallback_ensure_ready_runs_ddl_once_and_skips_v2_probe() -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from polymer_kb.sync.pg_fallback import PgLocalFallbackStore
    from polymer_kb.sync.worker import _is_v2_store

    connect_calls = 0
    connect_lock = threading.Lock()
    executed_sql: list[str] = []

    class _FakeConn:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def execute(self, sql: str, *_a: Any) -> None:
            executed_sql.append(sql)

        def commit(self) -> None:
            return None

    def _fake_connect(_url: str) -> _FakeConn:
        nonlocal connect_calls
        with connect_lock:
            connect_calls += 1
        return _FakeConn()

    store = PgLocalFallbackStore("postgresql://u:p@localhost/db")
    with patch("polymer_kb.sync.pg_fallback.connect", side_effect=_fake_connect):
        # _is_v2_store skips ensure_ready() entirely for PgLocalFallbackStore
        assert _is_v2_store(store) is False
        assert connect_calls == 0

        # Concurrent + repeated ensure_ready() connects and executes DDL exactly once
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda _: store.ensure_ready(), range(12)))
        store.ensure_ready()
        assert connect_calls == 1
        assert len(executed_sql) == 3


def test_worker_apply_batch_empty_or_all_defer_skips_ensure_ready() -> None:
    store = _LazyV2IndexStore()
    worker = MilvusSyncWorker("postgresql://u:p@localhost/db", store, _dummy_embedder)

    # Empty batch -> zero ensure_ready calls
    outcomes_empty = worker._apply_batch(None, [], {})  # type: ignore[arg-type]
    assert outcomes_empty == []
    assert store.ensure_ready_calls == 0

    # All-defer (Branch 0) batch -> zero ensure_ready calls
    pending_doc = {**_make_doc(), "parse_status": "parsed"}
    with (
        patch.object(
            worker,
            "_lock_pending",
            return_value=[
                {
                    "seq_id": 1,
                    "chunk_id": "blk_pending",
                    "chunk_kind": "parsed_chunk",
                    "doc_id": "doc_p",
                    "grade_id": None,
                }
            ],
        ),
        patch("polymer_kb.sync.worker._fetchone", return_value=pending_doc),
        patch("polymer_kb.sync.worker._finish_plan"),
    ):
        outcomes_defer = worker._apply_batch(None, ["blk_pending"], {})  # type: ignore[arg-type]

    assert len(outcomes_defer) == 1
    assert outcomes_defer[0].action == "defer"
    assert store.ensure_ready_calls == 0
