"""W9-02 ingestion fidelity, unit consistency, truncation, and sync tests."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, Self

import pytest
from psycopg.types.json import Jsonb

from polymer_kb.clients.dashscope import EmbeddingResponse
from polymer_kb.ingestion.block_builder import ParsedBlockDraft
from polymer_kb.ingestion.conflicts import (
    _INSERT_COLUMNS,
    _insert_params,
    _snapshot_from_draft,
    _snapshot_from_record,
)
from polymer_kb.ingestion.extractor import (
    BlockExtractionResult,
    ExtractedPropertyCandidate,
    _row_chunk_plan,
    extract_block_properties,
)
from polymer_kb.ingestion.grade_resolver import DocumentGradeContext, GradeStore
from polymer_kb.ingestion.pipeline import (
    DocumentMetadata,
    _ingest_mineru_payload,
    _retire_reparsed_document,
    _table_grid_payload,
    _upsert_block,
)
from polymer_kb.ingestion.verifier import VerifiedPropertyDraft, verify_extracted_candidate
from polymer_kb.sync.property_card import ChunkDocument, _table_header_context
from polymer_kb.sync.worker import (
    MilvusSyncWorker,
    dashscope_embedder,
    retire_document_for_deletion,
)


def _table_block(
    *,
    col_headers: list[str],
    row_headers: list[str],
    cell_text: str,
    footnote_markers: list[str] | None = None,
    footnote_map: dict[str, str] | None = None,
    row_metadata: list[tuple[str, str]] | None = None,
    caption: str | None = None,
    bbox: list[dict[str, Any]] | None = None,
    cell_bbox: list[dict[str, Any]] | None = None,
) -> ParsedBlockDraft:
    header_cells = [{"text": h} for h in col_headers]
    value_col = 1
    data_row: list[dict[str, Any]] = [
        {"text": row_headers[0] if row_headers else "Property"},
        {
            "text": cell_text,
            "row_headers": list(row_headers),
            "col_headers": list(col_headers[value_col : value_col + 1]),
            "footnote_markers": list(footnote_markers or []),
            **({"bbox": cell_bbox} if cell_bbox is not None else {}),
        },
    ]
    for label, text in row_metadata or ():
        header_cells.append({"text": label})
        data_row.append(
            {
                "text": text,
                "row_headers": list(row_headers),
                "col_headers": [label],
                "footnote_markers": [],
            }
        )
    return ParsedBlockDraft(
        doc_id="doc-w9",
        parser_run_id="run-w9",
        block_type="table",
        page_no=2,
        block_id="blk-tbl-1",
        caption=caption,
        bbox=bbox if bbox is not None else [{"page": 2, "coords": [1, 2, 3, 4]}],
        content_hash="a" * 64,
        content_text=cell_text,
        table_grid_json={
            "has_valid_header": True,
            "header_row_count": 1,
            "header_row_indices": [0],
            "num_rows": 2,
            "num_cols": len(header_cells),
            "cells": [header_cells, data_row],
            "footnote_map": dict(footnote_map or {}),
        },
    )


def _grade_store() -> tuple[DocumentGradeContext, GradeStore]:
    store = GradeStore()
    record = store.register_grade(
        canonical_grade="PA66-GF30",
        polymer_family="PA66",
        manufacturer="Acme",
    )
    ctx = DocumentGradeContext(
        primary_grade_id=record.grade_id,
        primary_canonical_grade=record.canonical_grade,
        is_single_grade_table=True,
        polymer_family="PA66",
        manufacturer="Acme",
        doc_id="doc-w9",
    )
    return ctx, store


class _RecordingCursor:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> _RecordingCursor:
        self._conn.executed.append((sql, params))
        handler = self._conn.handler
        if handler is not None:
            self._rows = handler(sql, params)
        else:
            self._rows = []
        return self

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None


class _FakeConn:
    def __init__(self, handler: Any = None) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.handler = handler

    def execute(self, sql: str, params: Any = None) -> _RecordingCursor:
        cur = _RecordingCursor(self)
        cur.execute(sql, params)
        return cur

    def cursor(self, row_factory: Any = None) -> _RecordingCursor:
        return _RecordingCursor(self)


# ---------------------------------------------------------------------------
# 1. conflicts.py: condition_provenance_json and evidence_bbox persistence
# ---------------------------------------------------------------------------


def test_conflicts_insert_columns_include_provenance_and_bbox() -> None:
    assert "condition_provenance_json" in _INSERT_COLUMNS
    assert "evidence_bbox" in _INSERT_COLUMNS

    bbox = [{"page": 2, "coords": [10, 20, 30, 40]}]
    draft = VerifiedPropertyDraft(
        doc_id="doc-1",
        block_id="blk-1",
        grade_id="gr-1",
        property_category="Mechanical",
        property_name_std="tensile_strength",
        value_role="typical",
        raw_value_str="85",
        raw_unit="MPa",
        value_relation="exact",
        si_lower=85.0,
        si_upper=85.0,
        si_unit="MPa",
        condition_provenance_json={"condition_state": "col_header"},
        evidence_bbox=bbox,
        review_status="auto_approved",
    )
    snap = _snapshot_from_draft(draft)
    assert snap.condition_provenance_json == {"condition_state": "col_header"}
    assert snap.evidence_bbox == bbox

    params = _insert_params(snap)
    assert isinstance(params["condition_provenance_json"], Jsonb)
    assert params["condition_provenance_json"].obj == {"condition_state": "col_header"}
    assert isinstance(params["evidence_bbox"], Jsonb)
    assert params["evidence_bbox"].obj == bbox

    # Default empty provenance & null bbox
    bare = VerifiedPropertyDraft(
        doc_id="doc-1",
        block_id="blk-1",
        grade_id="gr-1",
        property_category="Mechanical",
        property_name_std="tensile_strength",
        value_role="typical",
        raw_value_str="85",
        raw_unit="MPa",
        value_relation="exact",
        si_lower=85.0,
        si_upper=85.0,
        si_unit="MPa",
        review_status="auto_approved",
    )
    bare_params = _insert_params(_snapshot_from_draft(bare))
    assert isinstance(bare_params["condition_provenance_json"], Jsonb)
    assert bare_params["condition_provenance_json"].obj == {}
    assert bare_params["evidence_bbox"] is None

    # Round-trip from DB dict record
    rec = {
        "prop_id": "mp-1",
        "doc_id": "doc-1",
        "block_id": "blk-1",
        "grade_id": "gr-1",
        "property_category": "Mechanical",
        "property_name_std": "tensile_strength",
        "value_role": "typical",
        "value_relation": "exact",
        "trust_level": "model_extracted",
        "review_status": "auto_approved",
        "condition_provenance_json": {"condition_temp_c": "footnote:a"},
        "evidence_bbox": bbox,
    }
    rec_snap = _snapshot_from_record(rec)
    assert rec_snap.condition_provenance_json == {"condition_temp_c": "footnote:a"}
    assert rec_snap.evidence_bbox == bbox


def test_verifier_propagates_cell_or_block_bbox() -> None:
    ctx, store = _grade_store()
    cell_bbox = [{"page": 2, "coords": [5, 6, 7, 8]}]
    block = _table_block(
        col_headers=["Property", "PA66-GF30"],
        row_headers=["Tensile Strength (MPa)"],
        cell_text="85",
        cell_bbox=cell_bbox,
    )
    cand = ExtractedPropertyCandidate(
        property_name_std="tensile_strength",
        raw_value_str="85",
        raw_unit="MPa",
        source_row_idx=1,
        source_col_idx=1,
    )
    draft = verify_extracted_candidate(cand, block, ctx, store)
    assert draft.evidence_bbox == cell_bbox


# ---------------------------------------------------------------------------
# 2. pipeline.py: table caption persistence, expert preservation, touched_cards
# ---------------------------------------------------------------------------


def test_table_grid_payload_persists_caption_without_mutating_caller() -> None:
    original_grid = {"has_valid_header": True, "cells": [[{"text": "H"}]]}
    block = ParsedBlockDraft(
        doc_id="doc-cap",
        parser_run_id="run-cap",
        block_type="table",
        page_no=1,
        block_id="blk-cap",
        caption="Table 1. Mechanical Properties",
        content_hash="b" * 64,
        table_grid_json=original_grid,
    )
    payload = _table_grid_payload(block)
    assert payload["caption"] == "Table 1. Mechanical Properties"
    assert "caption" not in original_grid  # caller dict not mutated

    # Verify property_card reads the caption seamlessly
    header_ctx = _table_header_context(
        {"section_path": "Sec 2", "table_grid_json": payload}
    )
    assert "Table 1. Mechanical Properties" in header_ctx

    # List representation handled cleanly
    list_block = ParsedBlockDraft(
        doc_id="doc-cap2",
        parser_run_id="run-cap",
        block_type="table",
        page_no=1,
        block_id="blk-cap2",
        caption="Table 2. Thermal Data",
        content_hash="c" * 64,
        table_grid_json=[[{"text": "H"}]],  # type: ignore[arg-type]
    )
    list_payload = _table_grid_payload(list_block)
    assert list_payload == {"cells": [[{"text": "H"}]], "caption": "Table 2. Thermal Data"}

    # _upsert_block sends the caption inside table_grid_json Jsonb
    conn = _FakeConn()
    _upsert_block(conn, block)
    _sql, params = conn.executed[0]
    assert isinstance(params["table_grid_json"], Jsonb)
    assert params["table_grid_json"].obj["caption"] == "Table 1. Mechanical Properties"


def test_retire_reparsed_preserves_expert_and_enqueues_touched_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        {
            "prop_id": "mp-expert",
            "grade_id": "gr-1",
            "property_name_std": "tensile_strength",
            "trust_level": "expert_verified",
            "review_status": "approved",
        },
        {
            "prop_id": "mp-model",
            "grade_id": "gr-1",
            "property_name_std": "tensile_strength",
            "trust_level": "model_extracted",
            "review_status": "auto_approved",
        },
    ]

    def handler(sql: str, params: Any) -> list[Any]:
        if "FROM material_properties" in sql:
            return rows
        if "FROM review_queue" in sql:
            return [{"review_id": 10, "prop_id": "mp-model"}]
        return []

    conn = _FakeConn(handler=handler)
    reconciled_calls: list[Any] = []
    outbox_calls: list[tuple[str, str, str]] = []

    def fake_reconcile(_conn: Any, partitions: Any) -> SimpleNamespace:
        reconciled_calls.append(set(partitions))
        return SimpleNamespace(touched_cards=(("gr-1", "doc-peer"), ("gr-1", "doc-self")))

    def fake_enqueue(_conn: Any, grade_id: str, doc_id: str, op_type: str) -> int:
        outbox_calls.append((grade_id, doc_id, op_type))
        return 1

    monkeypatch.setattr(
        "polymer_kb.ingestion.pipeline.reconcile_conflict_groups_and_partition",
        fake_reconcile,
    )
    monkeypatch.setattr(
        "polymer_kb.ingestion.pipeline.enqueue_property_card_outbox",
        fake_enqueue,
    )

    touched = _retire_reparsed_document(conn, "doc-self")
    update_mp = [p for s, p in conn.executed if "UPDATE material_properties" in s]
    assert len(update_mp) == 1
    assert update_mp[0]["retired_ids"] == ["mp-model"]
    assert "mp-expert" not in update_mp[0]["retired_ids"]
    assert reconciled_calls == [{("gr-1", "tensile_strength")}]
    assert ("gr-1", "doc-peer", "UPSERT") in outbox_calls
    assert ("gr-1", "doc-self", "UPSERT") in outbox_calls
    assert touched == [("gr-1", "doc-peer"), ("gr-1", "doc-self")]

    # With force_supersede_expert=True, both rows are retired
    conn2 = _FakeConn(handler=handler)
    outbox_calls.clear()
    _retire_reparsed_document(conn2, "doc-self", force_supersede_expert=True)
    update_mp2 = [p for s, p in conn2.executed if "UPDATE material_properties" in s]
    assert update_mp2[0]["retired_ids"] == ["mp-expert", "mp-model"]


# ---------------------------------------------------------------------------
# 3. verifier.py: deterministic source-unit consistency verification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("prop", "raw_val", "source_header", "source_cell", "cand_unit"),
    [
        ("tensile_strength", "85", "Tensile Strength (MPa)", "85", "GPa"),
        ("tensile_strength", "85", "PA66-GF30", "85 MPa", "GPa"),
        ("notched_impact_kj_m2", "50", "Charpy Notched Impact (J/m²)", "50", "kJ/m²"),
        ("notched_impact_j_m", "50", "Izod Impact (J/m)", "50", "kJ/m"),
        ("hdt", "180", "HDT (°C)", "180", "°F"),
        ("hdt", "180", "HDT (°C)", "180", "K"),
        ("density", "1.35", "Density (g/cm³)", "1.35", "kg/m³"),
        ("water_absorption_24h", "1.5", "Water Absorption (wt%)", "1.5", "vol%"),
    ],
)
def test_verifier_downgrades_source_unit_mismatch(
    prop: str,
    raw_val: str,
    source_header: str,
    source_cell: str,
    cand_unit: str,
) -> None:
    ctx, store = _grade_store()
    block = _table_block(
        col_headers=["Property", source_header],
        row_headers=[source_header],
        cell_text=source_cell,
    )
    cand = ExtractedPropertyCandidate(
        property_name_std=prop,
        raw_value_str=raw_val,
        raw_unit=cand_unit,
        condition_load_mpa=1.8 if prop == "hdt" else None,
        source_row_idx=1,
        source_col_idx=1,
    )
    draft = verify_extracted_candidate(cand, block, ctx, store)
    assert draft.review_status == "pending_review"
    assert "unit_mismatch_with_source" in draft.reason_codes
    assert "unit_mismatch_with_source" in draft.verifier_report_json["checks"]["2"]["reasons"]


def test_verifier_passes_valid_unit_equivalents_dual_units_and_dimensionless() -> None:
    ctx, store = _grade_store()

    # Spelling equivalence: kJ·m⁻² vs kJ/m2
    b_impact = _table_block(
        col_headers=["Property", "PA66-GF30"],
        row_headers=["Charpy Impact (kJ·m⁻²)"],
        cell_text="12.5",
    )
    d_impact = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="notched_impact_kj_m2",
            raw_value_str="12.5",
            raw_unit="kJ/m2",
            source_row_idx=1,
            source_col_idx=1,
        ),
        b_impact,
        ctx,
        store,
    )
    assert "unit_mismatch_with_source" not in d_impact.reason_codes
    assert d_impact.review_status == "auto_approved"

    # Spelling equivalence: ℃ vs degC
    b_temp = _table_block(
        col_headers=["Property", "PA66-GF30"],
        row_headers=["Melting Temp (℃)"],
        cell_text="260",
    )
    d_temp = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="melting_temp",
            raw_value_str="260",
            raw_unit="degC",
            source_row_idx=1,
            source_col_idx=1,
        ),
        b_temp,
        ctx,
        store,
    )
    assert "unit_mismatch_with_source" not in d_temp.reason_codes
    assert d_temp.review_status == "auto_approved"

    # Dual units: MPa (psi) — both accepted, GPa rejected
    b_dual = _table_block(
        col_headers=["Property", "PA66-GF30"],
        row_headers=["Tensile Strength, MPa (psi)"],
        cell_text="85",
    )
    for ok_unit in ("MPa", "psi"):
        d_ok = verify_extracted_candidate(
            ExtractedPropertyCandidate(
                property_name_std="tensile_strength",
                raw_value_str="85",
                raw_unit=ok_unit,
                source_row_idx=1,
                source_col_idx=1,
            ),
            b_dual,
            ctx,
            store,
        )
        assert "unit_mismatch_with_source" not in d_ok.reason_codes
    d_bad = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="tensile_strength",
            raw_value_str="85",
            raw_unit="GPa",
            source_row_idx=1,
            source_col_idx=1,
        ),
        b_dual,
        ctx,
        store,
    )
    assert "unit_mismatch_with_source" in d_bad.reason_codes

    # Dimensionless property (dielectric_constant, ul94_rating) never flagged
    b_dim = _table_block(
        col_headers=["Property", "PA66-GF30 (1 MHz)"],
        row_headers=["Dielectric Constant"],
        cell_text="3.8",
    )
    d_dim = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="dielectric_constant",
            raw_value_str="3.8",
            raw_unit="dimensionless",
            condition_frequency_hz=1e6,
            source_row_idx=1,
            source_col_idx=1,
        ),
        b_dim,
        ctx,
        store,
    )
    assert "unit_mismatch_with_source" not in d_dim.reason_codes
    assert d_dim.review_status == "auto_approved"


# ---------------------------------------------------------------------------
# 4. extractor.py & pipeline.py: parse_failed, truncation, prompt-size batching
# ---------------------------------------------------------------------------


def test_extractor_flags_truncated_and_malformed_json() -> None:
    ctx, _store = _grade_store()
    block = _table_block(
        col_headers=["Property", "PA66-GF30"],
        row_headers=["Tensile Strength (MPa)"],
        cell_text="85",
    )

    class _TruncClient:
        def extract_structured(self, **_kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(
                parsed_json=None,
                content='{"candidates":[{"property_name_std":"tensile_strength","raw_val',
                from_cache=False,
                cache_key="d" * 64,
                finish_reason="length",
            )

    res_trunc = extract_block_properties(block, ctx, _TruncClient())  # type: ignore[arg-type]
    assert res_trunc.parse_failed is True
    assert res_trunc.error_reason == "llm_output_truncated"
    assert res_trunc.candidates == []

    class _BadClient:
        def extract_structured(self, **_kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(
                parsed_json=None,
                content="not valid json at all",
                from_cache=False,
                cache_key="e" * 64,
            )

    res_bad = extract_block_properties(block, ctx, _BadClient())  # type: ignore[arg-type]
    assert res_bad.parse_failed is True
    assert res_bad.error_reason == "llm_json_parse_failed"


def test_extractor_splits_large_prompt_table_and_propagates_parse_failed() -> None:
    ctx, _store = _grade_store()
    long_text = "x" * 2800
    header = [{"text": "Property"}, {"text": "PA66-GF30"}]
    cells = [header] + [[{"text": f"row{i} {long_text}"}, {"text": str(80 + i)}] for i in range(1, 9)]
    block = ParsedBlockDraft(
        doc_id="doc-big",
        parser_run_id="run-big",
        block_type="table",
        page_no=1,
        block_id="blk-big",
        caption="Table Big",
        content_hash="f" * 64,
        content_text="big table",
        table_grid_json={
            "has_valid_header": True,
            "header_row_count": 1,
            "header_row_indices": [0],
            "num_rows": len(cells),
            "num_cols": 2,
            "cells": cells,
            "footnote_map": {"a": "dry"},
        },
    )
    calls: list[dict[str, Any]] = []

    class _BigClient:
        def extract_structured(self, **kwargs: Any) -> SimpleNamespace:
            idx = len(calls)
            calls.append(kwargs)
            payload = json.loads(kwargs["messages"][1]["content"])
            assert payload["caption"] == "Table Big"
            assert payload["footnote_map"] == {"a": "dry"}
            if idx == 1:
                return SimpleNamespace(
                    parsed_json=None,
                    content='{"candidates":[',
                    from_cache=False,
                    cache_key="1" * 64,
                )
            return SimpleNamespace(
                parsed_json={
                    "candidates": [
                        {
                            "property_name_std": "tensile_strength",
                            "raw_value_str": str(80 + idx),
                            "raw_unit": "MPa",
                            "source_row_idx": 1,
                            "source_col_idx": 1,
                        }
                    ]
                },
                content="{}",
                from_cache=False,
                cache_key="2" * 64,
            )

    result = extract_block_properties(block, ctx, _BigClient())  # type: ignore[arg-type]
    assert len(calls) >= 2
    assert result.parse_failed is True
    assert result.error_reason == "llm_output_truncated"
    assert len(result.candidates) >= 1


def test_pipeline_records_parse_failure_and_opens_review_queue() -> None:
    conn = _FakeConn()
    block = _table_block(
        col_headers=["Property", "PA66-GF30"],
        row_headers=["Tensile Strength (MPa)"],
        cell_text="85",
    )
    meta = DocumentMetadata(
        doc_id="doc-pf",
        polymer_family="PA66",
        doc_type="TDS",
        primary_canonical_grade="PA66-GF30",
    )
    failure = {
        "block_id": block.block_id,
        "reason_code": "extraction_json_parse_failed",
        "error_reason": "llm_output_truncated",
        "extraction_meta_json": {"parse_error": "response_not_json"},
    }
    res = _ingest_mineru_payload(
        conn,
        meta,
        sha="0" * 64,
        doc_id="doc-pf",
        group="doc-pf",
        revision="v1",
        fingerprint=None,
        blocks=[block],
        store=GradeStore(),
        drafts=[],
        extracted=1,
        candidates=0,
        parse_failures=[failure],
    )
    assert res.extraction_parse_failures == 1
    rq_inserts = [p for s, p in conn.executed if "INSERT INTO review_queue" in s]
    assert any(p.get("reason") == "extraction_json_parse_failed" for p in rq_inserts)
    assert BlockExtractionResult(block_id="b", content_hash="h").parse_failed is False


# ---------------------------------------------------------------------------
# 5. worker.py: qwen3 batch=20, split-brain warning, retire_document_for_deletion
# ---------------------------------------------------------------------------


def test_dashscope_embedder_allows_20_for_qwen3_and_keeps_10_for_v3() -> None:
    class _FakeClient:
        def __init__(self) -> None:
            self.batches: list[int] = []

        def embed_texts(
            self,
            texts: Sequence[str],
            model_id: str = "text-embedding-v3",
            dimensions: int = 1024,
        ) -> EmbeddingResponse:
            self.batches.append(len(texts))
            return EmbeddingResponse(
                vectors=[[0.1] * dimensions for _ in texts],
                model_id=model_id,
                dimensions=dimensions,
                cache_hits=0,
                cache_misses=len(texts),
            )

    texts = [f"t{i}" for i in range(45)]
    c_v3 = _FakeClient()
    embed_v3 = dashscope_embedder(c_v3, model_id="text-embedding-v3", batch_size=20)
    assert len(embed_v3(texts)) == 45
    assert c_v3.batches == [10, 10, 10, 10, 5]

    c_qwen3 = _FakeClient()
    embed_qwen3 = dashscope_embedder(c_qwen3, model_id="qwen3.7-text-embedding", batch_size=20)
    assert len(embed_qwen3(texts)) == 45
    assert c_qwen3.batches == [20, 20, 5]


def test_worker_logs_split_brain_warning_when_pg_fails_after_milvus_apply(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeIndex:
        def __init__(self) -> None:
            self.upserted: list[str] = []

        def upsert_chunks(self, chunks: Sequence[ChunkDocument]) -> None:
            self.upserted.extend(c.chunk_id for c in chunks)

        def delete_chunks(self, ids: Sequence[str]) -> None:
            return None

    fake_chunk = ChunkDocument(
        chunk_id="blk-sb-1",
        chunk_kind="parsed_chunk",
        block_type="text",
        doc_id="doc-sb",
        block_id="blk-sb-1",
        doc_type="TDS",
        polymer_family="PA66",
        canonical_grade="PA66-GF30",
        page_no=1,
        bbox_json="[]",
        trust_level="raw_fact",
        is_searchable=True,
        scope_tag="public",
        header_context="",
        body_text="hello",
        footnote_text="",
        searchable_text="hello",
        exact_tokens="",
        dense_vector=[0.1] * 1024,
    )
    index = _FakeIndex()
    worker = MilvusSyncWorker(
        "postgresql://unused/db",
        index,  # type: ignore[arg-type]
        lambda texts: [[0.1] * 1024 for _ in texts],
        embed_batch_size=2,
    )
    conn = _FakeConn()
    monkeypatch.setattr(
        worker,
        "_lock_pending",
        lambda _c, cid: [
            {
                "seq_id": 1,
                "chunk_id": cid,
                "chunk_kind": "parsed_chunk",
                "doc_id": "doc-sb",
                "grade_id": None,
                "op_type": "UPSERT",
                "retry_count": 0,
                "status": "pending",
            }
        ],
    )
    monkeypatch.setattr(
        worker,
        "_plan_from_rows",
        lambda _c, _rows, _reg: SimpleNamespace(
            action="upsert_parsed",
            folded=1,
            chunk_id="blk-sb-1",
            doc_id="doc-sb",
            max_seq=1,
            seq_ids=(1,),
            chunk=fake_chunk,
        ),
    )

    def _boom(_c: Any, _plan: Any) -> None:
        raise RuntimeError("pg commit lost")

    monkeypatch.setattr("polymer_kb.sync.worker._finish_plan", _boom)

    applied_ids: list[str] = []
    with pytest.raises(RuntimeError, match="pg commit lost"):
        worker._apply_batch(conn, ["blk-sb-1"], {}, applied_ids=applied_ids)
    assert applied_ids == ["blk-sb-1"]
    assert index.upserted == ["blk-sb-1"]

    # Also verify warning emitted in _apply_each
    class _TxConn(_FakeConn):
        def transaction(self) -> Any:
            class _Tx:
                def __enter__(self) -> None:
                    return None

                def __exit__(self, *args: object) -> bool:
                    return False

            return _Tx()

    monkeypatch.setattr("polymer_kb.sync.worker._bump_retry", lambda *a, **k: None)
    monkeypatch.setattr(
        worker,
        "_load_pending_unlocked",
        lambda _c, cid: [
            {
                "seq_id": 1,
                "chunk_id": cid,
                "chunk_kind": "parsed_chunk",
                "doc_id": "doc-sb",
                "grade_id": None,
                "op_type": "UPSERT",
                "retry_count": 0,
                "status": "pending",
            }
        ],
    )
    monkeypatch.setattr(
        "polymer_kb.sync.worker._fetchone",
        lambda _c, sql, _p=None: (
            {"locked": True}
            if "pg_try_advisory_lock" in sql
            else ({"parse_status": "ready_for_index"} if "FROM raw_documents" in sql else None)
        ),
    )
    caplog.set_level(logging.WARNING, logger="polymer_kb.sync.worker")
    from polymer_kb.sync.worker import SyncBatchSummary

    summary = SyncBatchSummary()
    worker._apply_each(_TxConn(), ["blk-sb-1"], {}, summary)
    assert summary.failed_chunks == 1
    assert any("split-brain" in rec.message and "blk-sb-1" in rec.message for rec in caplog.records)


def test_retire_document_for_deletion_enqueues_deletes_without_cascade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(sql: str, params: Any) -> list[Any]:
        if "FROM raw_documents" in sql:
            return [{"doc_id": "doc-del", "parse_status": "pending"}]
        if "FROM parsed_blocks" in sql:
            return [{"block_id": "blk-1"}, {"block_id": "blk-2"}]
        if "FROM material_properties" in sql:
            return [
                {
                    "prop_id": "mp-1",
                    "grade_id": "gr-1",
                    "property_name_std": "tensile_strength",
                    "trust_level": "model_extracted",
                    "review_status": "auto_approved",
                    "is_latest_revision": True,
                }
            ]
        return []

    conn = _FakeConn(handler=handler)
    card_events: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "polymer_kb.ingestion.conflicts.enqueue_property_card_outbox",
        lambda _c, g, d, op: card_events.append((g, d, op)) or 1,
    )
    monkeypatch.setattr(
        "polymer_kb.ingestion.conflicts.reconcile_conflict_groups_and_partition",
        lambda _c, _p: SimpleNamespace(touched_cards=(("gr-1", "doc-peer"), ("gr-1", "doc-del"))),
    )

    result = retire_document_for_deletion(conn, "doc-del")
    assert result["retired_blocks"] == 2
    assert result["superseded_properties"] == 1
    assert result["deleted_parsed_chunk_events"] == 2
    assert result["deleted_property_card_events"] == 1
    assert result["touched_peer_cards"] == [("gr-1", "doc-peer")]

    # Never DELETE FROM raw_documents and never set parse_status='deleted'
    assert not any("DELETE FROM raw_documents" in sql for sql, _ in conn.executed)
    rd_updates = [p for sql, p in conn.executed if "UPDATE raw_documents" in sql]
    assert rd_updates[0]["parse_status"] == "failed"  # valid CHECK value & not deferred

    # Both parsed_chunks enqueued as DELETE
    parsed_deletes = [
        p["chunk_id"]
        for sql, p in conn.executed
        if "INSERT INTO milvus_sync_outbox" in sql and "'parsed_chunk'" in sql and "'DELETE'" in sql
    ]
    assert parsed_deletes == ["blk-1", "blk-2"]
    assert ("gr-1", "doc-del", "DELETE") in card_events
    assert ("gr-1", "doc-peer", "UPSERT") in card_events


# ---------------------------------------------------------------------------
# 6. Adversarial review regression tests
# ---------------------------------------------------------------------------


def test_extractor_small_table_with_large_overhead_is_not_split() -> None:
    header = [{"text": "Property"}, {"text": "Dry"}, {"text": "Cond"}, {"text": "Unit"}]
    rows = [
        [{"text": "Tensile Strength"}, {"text": "185"}, {"text": "120"}, {"text": "MPa"}],
        [{"text": "Tensile Modulus"}, {"text": "9500"}, {"text": "6800"}, {"text": "MPa"}],
        [{"text": "HDT"}, {"text": "250"}, {"text": "250"}, {"text": "°C"}],
        [{"text": "Flammability"}, {"text": "HB"}, {"text": "HB"}, {"text": "0.8 mm"}],
    ]
    block = ParsedBlockDraft(
        doc_id="doc-e2e-shape",
        parser_run_id="run-1",
        block_type="table",
        page_no=1,
        block_id="blk-e2e",
        caption="Table 1. " + ("overview " * 1200),
        content_hash="9" * 64,
        content_text="mechanical grid",
        table_grid_json={
            "has_valid_header": True,
            "header_row_count": 1,
            "header_row_indices": [0],
            "num_rows": 5,
            "num_cols": 4,
            "cells": [header, *rows],
            "footnote_map": {"a": "note " * 1500},
        },
    )
    assert _row_chunk_plan(block, 10, 30) is None


def test_extractor_partial_chunk_failure_and_finish_reason_length() -> None:
    from polymer_kb.clients.dashscope import DashScopeError

    ctx, _store = _grade_store()
    header = [{"text": f"H{i}"} for i in range(5)]
    cells = [header] + [[{"text": f"r{r}c{c}"} for c in range(5)] for r in range(1, 13)]
    block = ParsedBlockDraft(
        doc_id="doc-pf-chunk",
        parser_run_id="run-1",
        block_type="table",
        page_no=1,
        block_id="blk-pf-chunk",
        content_hash="7" * 64,
        content_text="wide table",
        table_grid_json={
            "has_valid_header": True,
            "header_row_count": 1,
            "header_row_indices": [0],
            "num_rows": len(cells),
            "num_cols": 5,
            "cells": cells,
            "footnote_map": {},
        },
    )
    call_idx = 0

    class _PartialFailClient:
        def extract_structured(self, **_kwargs: Any) -> SimpleNamespace:
            nonlocal call_idx
            idx = call_idx
            call_idx += 1
            if idx == 1:
                raise DashScopeError("transient error")
            return SimpleNamespace(
                parsed_json={
                    "candidates": [
                        {
                            "property_name_std": "tensile_strength",
                            "raw_value_str": "85",
                            "raw_unit": "MPa",
                            "source_row_idx": 1,
                            "source_col_idx": 1,
                        }
                    ]
                },
                content="{}",
                from_cache=False,
                cache_key="3" * 64,
            )

    res = extract_block_properties(block, ctx, _PartialFailClient())  # type: ignore[arg-type]
    assert res.parse_failed is True
    assert res.error_reason == "partial_chunk_failure"
    assert len(res.candidates) == 1

    # finish_reason == "length" checked even when parse_error is response_has_no_candidates
    small = _table_block(
        col_headers=["Property", "PA66-GF30"],
        row_headers=["Tensile Strength (MPa)"],
        cell_text="85",
    )

    class _LengthNoCandidatesClient:
        def extract_structured(self, **_kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(
                parsed_json=123,
                content="123",
                from_cache=False,
                cache_key="4" * 64,
                finish_reason="length",
            )

    res_len = extract_block_properties(small, ctx, _LengthNoCandidatesClient())  # type: ignore[arg-type]
    assert res_len.parse_failed is True
    assert res_len.error_reason == "llm_output_truncated"


def test_verifier_adversarial_unit_consistency_cases() -> None:
    ctx, store = _grade_store()

    # 1. Viscosity unit (Pa·s) must NOT trigger mismatch against MPa tensile strength
    b_visc = _table_block(
        col_headers=["Property", "PA66-GF30 (100 Pa·s)"],
        row_headers=["Tensile Strength"],
        cell_text="50 MPa",
    )
    d_visc = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="tensile_strength",
            raw_value_str="50",
            raw_unit="MPa",
            source_row_idx=1,
            source_col_idx=1,
        ),
        b_visc,
        ctx,
        store,
    )
    assert "unit_mismatch_with_source" not in d_visc.reason_codes

    # 2. Resistivity SI prefix guards: 5 MΩ·cm vs 5 Ω·cm (and mΩ·cm vs MΩ·cm)
    b_res = _table_block(
        col_headers=["Property", "PA66-GF30"],
        row_headers=["Volume Resistivity (MΩ·cm)"],
        cell_text="5",
    )
    d_res_bad = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="volume_resistivity",
            raw_value_str="5",
            raw_unit="Ω·cm",
            source_row_idx=1,
            source_col_idx=1,
        ),
        b_res,
        ctx,
        store,
    )
    assert "unit_mismatch_with_source" in d_res_bad.reason_codes

    d_res_case_bad = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="volume_resistivity",
            raw_value_str="5",
            raw_unit="mΩ·cm",
            source_row_idx=1,
            source_col_idx=1,
        ),
        b_res,
        ctx,
        store,
    )
    assert "unit_mismatch_with_source" in d_res_case_bad.reason_codes

    d_res_ok = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="volume_resistivity",
            raw_value_str="5",
            raw_unit="Mohm·cm",
            source_row_idx=1,
            source_col_idx=1,
        ),
        b_res,
        ctx,
        store,
    )
    assert "unit_mismatch_with_source" not in d_res_ok.reason_codes

    # 3. Space-separated impact notation: kJ m⁻²
    b_space = _table_block(
        col_headers=["Property", "PA66-GF30"],
        row_headers=["Charpy Impact (kJ m⁻²)"],
        cell_text="12",
    )
    d_space_ok = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="notched_impact_kj_m2",
            raw_value_str="12",
            raw_unit="kJ/m2",
            source_row_idx=1,
            source_col_idx=1,
        ),
        b_space,
        ctx,
        store,
    )
    assert "unit_mismatch_with_source" not in d_space_ok.reason_codes
    d_space_bad = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="notched_impact_kj_m2",
            raw_value_str="12",
            raw_unit="J/m2",
            source_row_idx=1,
            source_col_idx=1,
        ),
        b_space,
        ctx,
        store,
    )
    assert "unit_mismatch_with_source" in d_space_bad.reason_codes

    # 4. Caption fallback when cell/header/row/footnote lack units
    b_cap = _table_block(
        col_headers=["Property", "PA66-GF30"],
        row_headers=["Tensile Modulus"],
        cell_text="2.5",
        caption="Table 1 (Unit: MPa)",
    )
    d_cap_bad = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="tensile_modulus",
            raw_value_str="2.5",
            raw_unit="GPa",
            source_row_idx=1,
            source_col_idx=1,
        ),
        b_cap,
        ctx,
        store,
    )
    assert "unit_mismatch_with_source" in d_cap_bad.reason_codes

    # 5. Text-block tight clause window
    b_text = ParsedBlockDraft(
        doc_id="doc-w9",
        parser_run_id="run-w9",
        block_type="text",
        page_no=1,
        block_id="blk-txt-1",
        content_hash="8" * 64,
        content_text="The flexural modulus was 2.5 MPa and tensile modulus was 3.2 GPa.",
    )
    d_txt_bad = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="flexural_modulus",
            raw_value_str="2.5",
            raw_unit="GPa",
            evidence_quote="2.5 MPa",
        ),
        b_text,
        ctx,
        store,
    )
    assert "unit_mismatch_with_source" in d_txt_bad.reason_codes
    d_txt_ok = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="tensile_modulus",
            raw_value_str="3.2",
            raw_unit="GPa",
            evidence_quote="3.2 GPa",
        ),
        b_text,
        ctx,
        store,
    )
    assert "unit_mismatch_with_source" not in d_txt_ok.reason_codes

    # 5b. Prefer evidence_quote anchor over earlier duplicate raw_value_str in prose
    b_dup_num = ParsedBlockDraft(
        doc_id="doc-w9",
        parser_run_id="run-w9",
        block_type="text",
        page_no=1,
        block_id="blk-txt-dup",
        content_hash="9" * 64,
        content_text="Section 2.5 GPa summary: the flexural modulus was 2.5 MPa.",
    )
    d_dup_bad = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="flexural_modulus",
            raw_value_str="2.5",
            raw_unit="GPa",
            evidence_quote="flexural modulus was 2.5 MPa",
        ),
        b_dup_num,
        ctx,
        store,
    )
    assert "unit_mismatch_with_source" in d_dup_bad.reason_codes

    # 6. Filler "30 wt% GF" in grade col_header must NOT trigger mismatch on vol%
    b_filler = _table_block(
        col_headers=["Property", "PA66 30 wt% GF"],
        row_headers=["Additive Content"],
        cell_text="1.5",
    )
    d_filler = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="water_absorption_24h",
            raw_value_str="1.5",
            raw_unit="vol%",
            source_row_idx=1,
            source_col_idx=1,
        ),
        b_filler,
        ctx,
        store,
    )
    assert "unit_mismatch_with_source" not in d_filler.reason_codes


def test_retire_document_for_deletion_fails_closed_on_expert_rows() -> None:
    def handler(sql: str, params: Any) -> list[Any]:
        if "FROM raw_documents" in sql:
            return [{"doc_id": "doc-exp", "parse_status": "ready_for_index"}]
        if "FROM material_properties" in sql:
            return [
                {
                    "prop_id": "mp-exp-1",
                    "grade_id": "gr-1",
                    "property_name_std": "tensile_strength",
                    "trust_level": "expert_verified",
                    "review_status": "approved",
                    "is_latest_revision": True,
                }
            ]
        return []

    conn = _FakeConn(handler=handler)
    with pytest.raises(ValueError, match="mp-exp-1"):
        retire_document_for_deletion(conn, "doc-exp", force_supersede_expert=False)

    # Zero mutations or outbox inserts occurred!
    assert not any(sql.lstrip().startswith(("UPDATE ", "INSERT ", "DELETE ")) for sql, _ in conn.executed)


def test_pipeline_folds_reparse_touched_cards_into_result_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _FakeConn()
    block = _table_block(
        col_headers=["Property", "PA66-GF30"],
        row_headers=["Tensile Strength (MPa)"],
        cell_text="85",
    )
    meta = DocumentMetadata(
        doc_id="doc-reparse-cnt",
        polymer_family="PA66",
        doc_type="TDS",
        primary_canonical_grade="PA66-GF30",
    )
    monkeypatch.setattr(
        "polymer_kb.ingestion.pipeline._retire_reparsed_document",
        lambda _c, _d: [("gr-1", "doc-peer"), ("gr-1", "doc-reparse-cnt")],
    )
    monkeypatch.setattr(
        "polymer_kb.ingestion.pipeline._enqueue_current_outbox",
        lambda _c, _d: (1, 1),
    )
    res = _ingest_mineru_payload(
        conn,
        meta,
        sha="5" * 64,
        doc_id="doc-reparse-cnt",
        group="doc-reparse-cnt",
        revision="v1",
        fingerprint=None,
        blocks=[block],
        store=GradeStore(),
        drafts=[],
        extracted=1,
        candidates=0,
    )
    assert res.outbox_property_card_count == 3
