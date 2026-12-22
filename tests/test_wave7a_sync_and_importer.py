"""Wave 7A Track 1 regression tests: sync worker, Milvus thread safety, importer, template, MCP."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from polymer_kb.experiments.importer import import_experiment_workbook, parse_experiment_workbook
from polymer_kb.experiments.models import (
    ExperimentRunInput,
    ExperimentWorkbook,
    FormulationComponentInput,
    OutcomeNoteInput,
    ProjectSpecInput,
    deterministic_exp_block_id,
    deterministic_exp_doc_id,
)
from polymer_kb.experiments.spreadsheet import (
    SHEET_FORMULATION,
    SHEET_HEADERS,
    SHEET_OUTCOMES,
    SHEET_PROCESS,
    SHEET_PROJECT,
    SHEET_RESULTS,
    SHEET_RUNS,
    SHEET_TARGETS,
    read_xlsx_sheets,
    write_experiment_template_xlsx,
    write_xlsx_sheets,
)
from polymer_kb.mcp import server as mcp_server
from polymer_kb.sync import milvus_store as milvus_store_mod
from polymer_kb.sync import pg_fallback as pg_fallback_mod
from polymer_kb.sync.property_card import (
    FIELD_BYTE_LIMITS,
    build_parsed_chunk,
    prepare_chunk_document,
)


@dataclass
class _Stmt:
    sql: str
    params: dict[str, Any]


class _Cursor:
    def __init__(self, rows: list[tuple[Any, ...]] | None = None) -> None:
        self._rows = list(rows or [])

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class _OutcomeAwareConn:
    """Offline fake connection returning pre-existing outcome block IDs."""

    def __init__(self, existing_blocks_by_doc: dict[str, list[str]] | None = None) -> None:
        self.statements: list[_Stmt] = []
        self.existing_blocks_by_doc = {
            doc_id: list(blocks) for doc_id, blocks in (existing_blocks_by_doc or {}).items()
        }

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> _Cursor:
        bound = dict(params or {})
        flat_sql = " ".join(sql.split())
        self.statements.append(_Stmt(sql=flat_sql, params=bound))
        lowered = flat_sql.lower()
        if lowered.startswith("select block_id from parsed_blocks"):
            doc_id = str(bound.get("doc_id", ""))
            pattern = str(bound.get("pattern", ""))
            prefix = pattern.removesuffix("%")
            matched = [
                (bid,)
                for bid in self.existing_blocks_by_doc.get(doc_id, [])
                if bid.startswith(prefix)
            ]
            return _Cursor(matched)
        return _Cursor()

    def inserts_into(self, table: str) -> list[_Stmt]:
        prefix = f"INSERT INTO {table} "
        return [s for s in self.statements if s.sql.startswith(prefix)]


@pytest.mark.parametrize("doc_type", ["LAB_EXPERIMENT", "PROJECT_REPORT"])
def test_build_and_prepare_experiment_doc_types_with_long_scope_tag(doc_type: str) -> None:
    scope_tag = "project:pa66_flame_retardant_2026_long_code"
    assert len(scope_tag.encode("utf-8")) > 32
    assert FIELD_BYTE_LIMITS["scope_tag"] == 64

    chunk = build_parsed_chunk(
        {
            "block_id": f"blk_{doc_type.lower()}_01",
            "block_type": "text",
            "page_no": 1,
            "section_path": "pa66_fr/Run-01/summary",
            "content_text": "UL94 V-0 achieved with 15 wt% ADP and 5 wt% toughener.",
            "bbox": [],
        },
        {
            "doc_id": f"doc_{doc_type.lower()}_01",
            "doc_type": doc_type,
            "polymer_family": "PA66",
            "scope_tag": scope_tag,
        },
    )
    prepared = prepare_chunk_document(chunk)
    assert prepared.doc_type == doc_type
    assert prepared.scope_tag == scope_tag

    # Exact 64-byte boundary succeeds; 65-byte scope_tag is rejected.
    max_scope = "p" * 64
    ok_chunk = build_parsed_chunk(
        {
            "block_id": "blk_scope_64",
            "block_type": "text",
            "page_no": 1,
            "content_text": "boundary check",
            "bbox": [],
        },
        {
            "doc_id": "doc_scope_64",
            "doc_type": doc_type,
            "polymer_family": "PA66",
            "scope_tag": max_scope,
        },
    )
    assert prepare_chunk_document(ok_chunk).scope_tag == max_scope

    with pytest.raises(ValueError, match="scope_tag"):
        build_parsed_chunk(
            {
                "block_id": "blk_scope_65",
                "block_type": "text",
                "page_no": 1,
                "content_text": "too long",
                "bbox": [],
            },
            {
                "doc_id": "doc_scope_65",
                "doc_type": doc_type,
                "polymer_family": "PA66",
                "scope_tag": "p" * 65,
            },
        )


def test_milvus_schema_scope_tag_64_and_pg_fallback_widening() -> None:
    schema = milvus_store_mod._collection_schema()
    scope_field = next(f for f in schema.fields if f.name == "scope_tag")
    assert int(scope_field.params["max_length"]) == 64

    assert "scope_tag VARCHAR(64) NOT NULL" in pg_fallback_mod._CREATE_TABLE
    assert "ALTER TABLE pg_fallback_chunks ALTER COLUMN scope_tag TYPE VARCHAR(64)" in pg_fallback_mod._WIDEN_SCOPE_TAG


def test_milvus_ensure_ready_is_thread_safe_and_loads_once() -> None:
    class _FakeMilvusClient:
        def __init__(self) -> None:
            self.has_calls = 0
            self.create_calls = 0
            self.load_calls = 0
            self.active_loads = 0
            self.max_concurrent_loads = 0
            self._meta_lock = threading.Lock()

        def has_collection(self, _name: str) -> bool:
            with self._meta_lock:
                self.has_calls += 1
            time.sleep(0.02)
            return False

        def prepare_index_params(self) -> Any:
            class _Params:
                def add_index(self, **_kwargs: Any) -> None:
                    return None

            return _Params()

        def create_collection(self, **_kwargs: Any) -> None:
            with self._meta_lock:
                self.create_calls += 1
            time.sleep(0.02)

        def load_collection(self, _name: str, **_kwargs: Any) -> None:
            with self._meta_lock:
                self.load_calls += 1
                self.active_loads += 1
                self.max_concurrent_loads = max(self.max_concurrent_loads, self.active_loads)
            try:
                time.sleep(0.03)
            finally:
                with self._meta_lock:
                    self.active_loads -= 1

        def close(self) -> None:
            return None

    store = milvus_store_mod.MilvusIndexStore.__new__(milvus_store_mod.MilvusIndexStore)
    store.collection_name = "polymer_knowledge_chunks"
    store.dense_dim = milvus_store_mod.DENSE_DIM
    store._timeout = 30
    store._ready = False
    store._ready_lock = threading.RLock()
    fake = _FakeMilvusClient()
    store._client = fake  # type: ignore[assignment]

    barrier = threading.Barrier(12)

    def _worker() -> None:
        barrier.wait()
        store.ensure_ready()

    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = [pool.submit(_worker) for _ in range(12)]
        for fut in futures:
            fut.result()

    assert fake.has_calls == 1
    assert fake.create_calls == 1
    assert fake.load_calls == 1
    assert fake.max_concurrent_loads == 1
    assert store._ready is True

    # Calling close clears state and closes client cleanly under lock.
    store.close()
    assert store._ready is False


def test_reimport_with_fewer_outcomes_enqueues_orphan_delete_and_preserves_targets() -> None:
    project_code = "pa66_fr_orphan_test"
    doc_id = deterministic_exp_doc_id(project_code, "Run-01")
    outcome_1 = deterministic_exp_block_id(doc_id, "outcome_1")
    outcome_2 = deterministic_exp_block_id(doc_id, "outcome_2")
    outcome_3 = deterministic_exp_block_id(doc_id, "outcome_3")
    summary_id = deterministic_exp_block_id(doc_id, "summary")

    workbook = ExperimentWorkbook(
        project=ProjectSpecInput(
            project_code=project_code,
            title="PA66 Partial Reimport",
            polymer_family="PA66",
            target_spec=[],
            constraints={},
        ),
        runs=[
            ExperimentRunInput(
                run_code="Run-01",
                overall_status="partial",
                formulation=[
                    FormulationComponentInput(
                        component_role="matrix",
                        material_name="PA66",
                        amount_value=100.0,
                        amount_unit="wt%",
                    )
                ],
                outcomes=[
                    OutcomeNoteInput(
                        outcome_type="observation",
                        severity="info",
                        summary_text="Only outcome 1 remains.",
                    )
                ],
            )
        ],
    )

    conn = _OutcomeAwareConn(existing_blocks_by_doc={doc_id: [outcome_1, outcome_2, outcome_3]})
    result = import_experiment_workbook(workbook, conn=conn, enqueue_outbox=True)

    assert result.valid is True
    assert result.runs_imported == 1
    assert result.outcomes_imported == 1
    # 2 DELETEs (outcome_2, outcome_3) + 2 UPSERTs (summary, outcome_1)
    assert result.outbox_enqueued == 4

    outbox_stmts = conn.inserts_into("milvus_sync_outbox")
    delete_ids = {s.params["chunk_id"] for s in outbox_stmts if "'DELETE'" in s.sql}
    upsert_ids = {s.params["chunk_id"] for s in outbox_stmts if "'UPSERT'" in s.sql}
    assert delete_ids == {outcome_2, outcome_3}
    assert upsert_ids == {summary_id, outcome_1}
    assert all("'parsed_chunk'" in s.sql and "'pending'" in s.sql for s in outbox_stmts)

    # research_projects upsert must guard both target_spec_json and constraints_json against empty wipe.
    proj_stmt = conn.inserts_into("research_projects")[0]
    assert "CASE WHEN jsonb_array_length(EXCLUDED.target_spec_json) > 0" in proj_stmt.sql
    assert "ELSE research_projects.target_spec_json END" in proj_stmt.sql
    assert "CASE WHEN EXCLUDED.constraints_json <> '{}'::jsonb" in proj_stmt.sql
    assert "ELSE research_projects.constraints_json END" in proj_stmt.sql


def test_demo_template_uses_canonical_enums_and_legacy_aliases_still_parse(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "canonical_demo.xlsx"
    write_experiment_template_xlsx(xlsx_path, include_sample=True)
    tables = read_xlsx_sheets(xlsx_path)

    target_props = {r["property_name_std"] for r in tables[SHEET_TARGETS]}
    assert "notched_impact_kj_m2" in target_props
    assert "hdt" in target_props
    assert "charpy_notched_impact" not in target_props
    assert "hdt_1_8mpa" not in target_props

    ul94_target = next(r for r in tables[SHEET_TARGETS] if r["property_name_std"] == "ul94_rating")
    assert ul94_target["op"] == "=="
    assert ul94_target["condition_state"] == "unspecified"
    assert all(r["condition_state"] in {"dry", "unspecified"} for r in tables[SHEET_TARGETS])

    formulation_roles = {r["component_role"] for r in tables[SHEET_FORMULATION]}
    assert "matrix" in formulation_roles
    assert "base_resin" not in formulation_roles

    result_props = {r["property_name_std"] for r in tables[SHEET_RESULTS]}
    assert {"notched_impact_kj_m2", "hdt"} <= result_props
    assert {"charpy_notched_impact", "hdt_1_8mpa"}.isdisjoint(result_props)
    assert {r["condition_state"] for r in tables[SHEET_RESULTS]} == {"dry", "unspecified"}
    assert {r["value_role"] for r in tables[SHEET_RESULTS]} == {"typical", "nominal"}
    hdt_rows = [r for r in tables[SHEET_RESULTS] if r["property_name_std"] == "hdt"]
    assert all(r["condition_load_mpa"] == "1.8" for r in hdt_rows)

    outcome_types = {r["outcome_type"] for r in tables[SHEET_OUTCOMES]}
    severities = {r["severity"] for r in tables[SHEET_OUTCOMES]}
    assert "failure_mode" in outcome_types
    assert "failure" not in outcome_types
    assert {"info", "blocker"} == severities
    assert "minor" not in severities

    # Legacy alias sheets must continue to parse into canonical values.
    legacy_path = tmp_path / "legacy_aliases.xlsx"
    write_xlsx_sheets(
        legacy_path,
        {
            SHEET_PROJECT: [
                list(SHEET_HEADERS[SHEET_PROJECT]),
                ["project_code", "legacy_alias_demo", ""],
                ["title", "Legacy Alias Test", ""],
                ["polymer_family", "PA66", ""],
            ],
            SHEET_TARGETS: [
                list(SHEET_HEADERS[SHEET_TARGETS]),
                ["charpy_notched_impact", ">=", 10, "", "kJ/m^2", "", "DAM", "must", ""],
                ["hdt_1_8mpa", ">=", 230, "", "C", "", "DAM", "should", ""],
                ["ul94_rating", "eq", "", "", "", "V-0", "as_molded", "must", ""],
            ],
            SHEET_RUNS: [
                list(SHEET_HEADERS[SHEET_RUNS]),
                ["Run-01", "", "2026-03-01", "QA", "partial", "Alias check", ""],
            ],
            SHEET_FORMULATION: [
                list(SHEET_HEADERS[SHEET_FORMULATION]),
                ["Run-01", "base_resin", "PA66", 100.0, "wt%", "", "", ""],
            ],
            SHEET_PROCESS: [list(SHEET_HEADERS[SHEET_PROCESS])],
            SHEET_RESULTS: [
                list(SHEET_HEADERS[SHEET_RESULTS]),
                ["Run-01", "charpy_notched_impact", "11.0", "kJ/m^2", "DAM", "ISO 179", "", 23, 50, "", 4.0, "mean"],
                ["Run-01", "hdt_1_8mpa", "240", "C", "DAM", "ISO 75-2", "", "", "", "", 4.0, "mean"],
                ["Run-01", "ul94_rating", "V-0", "", "as_molded", "UL 94", "", "", "", "", 1.6, "rating"],
            ],
            SHEET_OUTCOMES: [
                list(SHEET_HEADERS[SHEET_OUTCOMES]),
                ["Run-01", "failure", "minor", "", "Legacy alias outcome."],
            ],
        },
    )
    wb = parse_experiment_workbook(legacy_path)
    assert [t.property_name_std for t in wb.project.target_spec] == [
        "notched_impact_kj_m2",
        "hdt",
        "ul94_rating",
    ]
    assert wb.project.target_spec[2].op == "=="
    assert wb.project.target_spec[0].condition_state == "dry"
    assert wb.project.target_spec[2].condition_state == "unspecified"
    assert wb.runs[0].formulation[0].component_role == "matrix"
    assert wb.runs[0].test_results[0].value_role == "typical"
    assert wb.runs[0].test_results[1].condition_load_mpa == 1.8
    assert wb.runs[0].test_results[2].value_role == "nominal"
    assert wb.runs[0].outcomes[0].outcome_type == "failure_mode"
    assert wb.runs[0].outcomes[0].severity == "info"


def test_mcp_keeps_four_tools_and_accepts_experiment_doc_types() -> None:
    assert set(mcp_server.DocTypeName.__args__) == {
        "TDS",
        "PAPER",
        "PATENT",
        "LAB_EXPERIMENT",
        "PROJECT_REPORT",
    }
    tools = asyncio.run(mcp_server.mcp.list_tools())
    assert len(tools) == 4
    assert {t.name for t in tools} == {
        "resolve_material_entity",
        "query_structured_properties",
        "search_literature_evidence",
        "get_evidence_source",
    }


def test_existing_milvus_collection_scope_tag_32_guard() -> None:
    from dataclasses import replace

    class _LegacyMilvusClient:
        def __init__(self) -> None:
            self.upserted: list[dict[str, Any]] = []

        def has_collection(self, _name: str) -> bool:
            return True

        def describe_collection(self, _name: str) -> dict[str, Any]:
            return {
                "fields": [
                    {"name": "chunk_id", "params": {"max_length": 110}},
                    {"name": "scope_tag", "params": {"max_length": 32}},
                ]
            }

        def load_collection(self, _name: str, **_kwargs: Any) -> None:
            return None

        def upsert(self, _name: str, rows: list[dict[str, Any]], **_kwargs: Any) -> None:
            self.upserted.extend(rows)

        def close(self) -> None:
            return None

    store = milvus_store_mod.MilvusIndexStore.__new__(milvus_store_mod.MilvusIndexStore)
    store.collection_name = "polymer_knowledge_chunks_legacy"
    store.dense_dim = milvus_store_mod.DENSE_DIM
    store._timeout = 30
    store._ready = False
    store._ready_lock = threading.RLock()
    store._scope_tag_max_length = 64
    fake = _LegacyMilvusClient()
    store._client = fake  # type: ignore[assignment]

    def _make_chunk(scope_tag: str, chunk_suffix: str) -> Any:
        chunk = build_parsed_chunk(
            {
                "block_id": f"blk_legacy_{chunk_suffix}",
                "block_type": "text",
                "page_no": 1,
                "content_text": "legacy collection guard check",
                "bbox": [],
            },
            {
                "doc_id": f"doc_legacy_{chunk_suffix}",
                "doc_type": "LAB_EXPERIMENT",
                "polymer_family": "PA66",
                "scope_tag": scope_tag,
            },
        )
        return replace(chunk, dense_vector=[0.0] * milvus_store_mod.DENSE_DIM)

    short_scope = "project:pa66_fr_demo"
    assert len(short_scope.encode("utf-8")) == 20
    store.upsert_chunks([_make_chunk(short_scope, "ok")])
    assert store._scope_tag_max_length == 32
    assert len(fake.upserted) == 1
    assert fake.upserted[0]["scope_tag"] == short_scope

    long_scope = "project:" + "a" * 37
    assert len(long_scope.encode("utf-8")) == 45
    with pytest.raises(ValueError, match=r"max_length=32.*recreate"):
        store.upsert_chunks([_make_chunk(long_scope, "too_long")])
    assert len(fake.upserted) == 1
