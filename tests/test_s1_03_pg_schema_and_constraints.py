"""S1-03: PostgreSQL 16 schema, CHECK matrix, and ordinary searchable view."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import Connection

from polymer_kb.config import get_settings
from polymer_kb.db import apply_migrations as exported_apply_migrations
from polymer_kb.db.connection import connect, resolve_database_url
from polymer_kb.db.migrate import MigrationChecksumError, apply_migrations
from tests._pg_test_target import non_frozen_test_database_url

ROOT = Path(__file__).resolve().parents[1]
SQL_PATH = ROOT / "sql" / "001_init_schema.sql"
MIGRATION_VERSION = "001_init_schema.sql"

DOC_ID = "s103-doc"
GRADE_ID = "s103-grade"
BLOCK_ID = "s103-block"
SHA256 = "ab" * 32
CONTENT_HASH = "cd" * 32
PREFIX = "s103-%"

REQUIRED_TABLES = (
    "raw_documents",
    "parsed_blocks",
    "material_grades",
    "entity_aliases",
    "entity_relations",
    "material_properties",
    "milvus_sync_outbox",
    "review_queue",
    "eval_runs",
    "eval_traces",
    "schema_migrations",
)

REQUIRED_COLUMNS = {
    "raw_documents": {
        "doc_id",
        "sha256",
        "revision_group_key",
        "doc_revision",
        "is_latest_revision",
        "doc_type",
        "polymer_family",
        "manufacturer",
        "scope_tag",
        "parser_fingerprint",
        "parse_status",
        "milvus_synced_at",
        "source_url",
        "file_name",
        "created_at",
        "updated_at",
    },
    "parsed_blocks": {
        "block_id",
        "doc_id",
        "parser_run_id",
        "is_active_parse",
        "page_no",
        "page_span",
        "reading_order_idx",
        "block_type",
        "section_path",
        "bbox",
        "content_text",
        "content_html",
        "content_latex",
        "table_grid_json",
        "linked_footnote_ids",
        "linked_footnote_text",
        "is_cross_page_merged",
        "merge_audit_json",
        "content_hash",
        "created_at",
    },
    "material_grades": {
        "grade_id",
        "canonical_grade",
        "polymer_family",
        "manufacturer",
        "base_grade_code",
        "color_variant_code",
        "exact_tokens",
        "created_at",
    },
    "entity_aliases": {
        "alias_id",
        "grade_id",
        "alias_text",
        "alias_normalized",
        "alias_type",
        "approved",
        "created_at",
    },
    "entity_relations": {
        "relation_id",
        "source_grade_id",
        "target_grade_id",
        "relation_type",
        "doc_id",
        "metadata_json",
        "created_at",
    },
    "material_properties": {
        "prop_id",
        "doc_id",
        "block_id",
        "grade_id",
        "property_category",
        "property_name_std",
        "property_name_raw",
        "value_role",
        "raw_value_str",
        "raw_unit",
        "value_relation",
        "si_lower",
        "si_lower_inclusive",
        "si_upper",
        "si_upper_inclusive",
        "is_approximate",
        "si_unit",
        "enum_value_std",
        "test_standard_raw",
        "test_standard_family",
        "specimen_code",
        "condition_state",
        "condition_temp_c",
        "condition_humidity_pct",
        "condition_frequency_hz",
        "condition_thickness_mm",
        "condition_load_mpa",
        "condition_extra_json",
        "source_row_idx",
        "source_col_idx",
        "bound_col_header",
        "bound_footnote_markers",
        "condition_provenance_json",
        "evidence_quote",
        "evidence_page",
        "evidence_bbox",
        "trust_level",
        "review_status",
        "conflict_group_id",
        "is_latest_revision",
        "verifier_report_json",
        "llm_self_note",
        "extraction_meta_json",
        "created_at",
        "updated_at",
    },
    "milvus_sync_outbox": {
        "seq_id",
        "chunk_id",
        "chunk_kind",
        "doc_id",
        "grade_id",
        "op_type",
        "status",
        "retry_count",
        "last_error",
        "created_at",
        "processed_at",
    },
    "review_queue": {
        "review_id",
        "prop_id",
        "block_id",
        "doc_id",
        "reason_code",
        "is_safe_deferral",
        "status",
        "reviewer_note",
        "payload_json",
        "created_at",
        "resolved_at",
    },
    "eval_runs": {
        "run_id",
        "experiment_id",
        "git_commit_sha",
        "corpus_lock_sha256",
        "dataset_sha256",
        "metrics_json",
        "created_at",
    },
    "eval_traces": {
        "trace_id",
        "run_id",
        "item_id",
        "route_mode",
        "detail_json",
        "created_at",
    },
}

# index name -> fragment that pg_indexes.indexdef must contain
REQUIRED_INDEXES = {
    "idx_mp_grade_doc_property": "(grade_id, doc_id, property_name_std)",
    "idx_mp_doc_latest": "(doc_id, is_latest_revision)",
    "idx_mp_conflict_group": "WHERE (conflict_group_id IS NOT NULL)",
    "idx_mp_property_review": "(property_name_std, review_status)",
    "idx_outbox_chunk_seq": "(chunk_id, seq_id DESC)",
    "idx_outbox_status_seq": "(status, seq_id",
}

_PROP_SQL = """
INSERT INTO material_properties (
    prop_id, doc_id, block_id, grade_id,
    property_category, property_name_std, property_name_raw,
    value_role, raw_value_str, raw_unit, value_relation,
    si_lower, si_lower_inclusive, si_upper, si_upper_inclusive,
    is_approximate, si_unit, enum_value_std,
    condition_state, trust_level, review_status,
    conflict_group_id, is_latest_revision
) VALUES (
    %(prop_id)s, %(doc_id)s, %(block_id)s, %(grade_id)s,
    %(property_category)s, %(property_name_std)s, %(property_name_raw)s,
    %(value_role)s, %(raw_value_str)s, %(raw_unit)s, %(value_relation)s,
    %(si_lower)s, %(si_lower_inclusive)s, %(si_upper)s, %(si_upper_inclusive)s,
    %(is_approximate)s, %(si_unit)s, %(enum_value_std)s,
    %(condition_state)s, %(trust_level)s, %(review_status)s,
    %(conflict_group_id)s, %(is_latest_revision)s
)
"""

_EITHER_STATE_OR_VALUE = {
    "chk_mp_state_trust_matrix",
    "chk_mp_searchable_value_valid",
}


def _case(label: str, **overrides: Any) -> pytest.ParameterSet:
    return pytest.param(label, overrides, id=label)


@pytest.fixture(scope="session")
def database_url() -> str:
    return non_frozen_test_database_url()


@pytest.fixture(scope="session", autouse=True)
def migrated_schema(database_url: str) -> None:
    apply_migrations(database_url)


@pytest.fixture
def db(database_url: str) -> Any:
    """Parents for one test. Deletes every ``s103-`` row on the way out."""

    with connect(database_url) as conn:
        try:
            _purge(conn)
            _insert_parents(conn)
            conn.commit()
            yield conn
        finally:
            conn.rollback()
            _purge(conn)
            conn.commit()


def test_resolve_database_url_explicit_overrides_settings() -> None:
    explicit = "postgresql://polymer:secret@127.0.0.1:5432/polymer_kb"
    assert resolve_database_url(explicit) == explicit
    assert resolve_database_url(None) == get_settings().database_url
    assert exported_apply_migrations is apply_migrations


def test_schema_sql_is_an_ordinary_view() -> None:
    text = SQL_PATH.read_text(encoding="utf-8").lower()
    assert "materialized view" not in text
    assert "create or replace view v_searchable_properties" in text


def test_migrations_are_idempotent_and_catalog_is_complete(database_url: str) -> None:
    first = apply_migrations(database_url)
    second = apply_migrations(database_url)
    assert first == []
    assert second == []

    digest = hashlib.sha256(SQL_PATH.read_bytes()).hexdigest()
    with connect(database_url) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            )
        }
        missing = [name for name in REQUIRED_TABLES if name not in tables]
        assert missing == []

        for table, expected in REQUIRED_COLUMNS.items():
            found = _columns(conn, table)
            assert expected <= found, table

        indexes = {
            row[0]: row[1]
            for row in conn.execute(
                """
                SELECT indexname, indexdef
                FROM pg_indexes
                WHERE schemaname = 'public'
                """
            )
        }
        for name, fragment in REQUIRED_INDEXES.items():
            assert name in indexes, name
            assert fragment in indexes[name], indexes[name]
        status_def = indexes["idx_outbox_status_seq"]
        assert "seq_id DESC" not in status_def

        stored = conn.execute(
            "SELECT checksum FROM schema_migrations WHERE version = %s",
            (MIGRATION_VERSION,),
        ).fetchone()
        assert stored is not None
        assert str(stored[0]).strip() == digest


def test_view_relkind_is_ordinary_view(database_url: str) -> None:
    with connect(database_url) as conn:
        row = conn.execute(
            """
            SELECT c.relkind
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = 'v_searchable_properties'
            """
        ).fetchone()
        assert row is not None
        assert row[0] == "v"
        matview = conn.execute(
            """
            SELECT 1
            FROM pg_matviews
            WHERE schemaname = 'public' AND matviewname = 'v_searchable_properties'
            """
        ).fetchone()
        assert matview is None
        definition = conn.execute(
            "SELECT pg_get_viewdef('v_searchable_properties'::regclass, true)"
        ).fetchone()
        assert definition is not None
        _require_fragments(
            "v_searchable_properties",
            str(definition[0]),
            (
                "auto_approved",
                "approved",
                "conflict_group_id is null",
                "is_latest_revision",
                "unspecified",
                "scope_tag",
                "doc_revision",
                "canonical_grade",
                "polymer_family",
                "manufacturer",
            ),
        )


def test_prd_check_text_is_installed(database_url: str) -> None:
    with connect(database_url) as conn:
        rows = conn.execute(
            """
            SELECT conname, pg_get_constraintdef(oid)
            FROM pg_constraint
            WHERE conname IN (
                'chk_mp_si_bounds_order',
                'chk_mp_state_trust_matrix',
                'chk_mp_searchable_value_valid',
                'chk_pb_table_grid_required'
            )
            """
        ).fetchall()
    found = {name: definition for name, definition in rows}
    _require_fragments(
        "chk_mp_si_bounds_order",
        found["chk_mp_si_bounds_order"],
        ("si_lower is null or si_upper is null or si_lower <= si_upper",),
    )
    _require_fragments(
        "chk_mp_state_trust_matrix",
        found["chk_mp_state_trust_matrix"],
        (
            "review_status = 'auto_approved'",
            "trust_level in ('model_extracted', 'raw_fact')",
            "value_role <> 'unspecified'",
            "value_relation not in ('plus_minus_unsupported', 'bounded_open_unsupported')",
            "review_status = 'approved'",
            "trust_level = 'expert_verified'",
            "review_status = 'pending_review'",
            "trust_level = 'model_extracted'",
            "review_status = 'conflict'",
            "conflict_group_id is not null",
            "review_status = 'rejected'",
            "trust_level in ('model_extracted', 'expert_verified', 'raw_fact')",
            "review_status = 'superseded'",
            "conflict_group_id is null",
        ),
    )
    _require_fragments(
        "chk_mp_searchable_value_valid",
        found["chk_mp_searchable_value_valid"],
        (
            "review_status not in ('auto_approved', 'approved')",
            "value_relation = 'enum'",
            "enum_value_std is not null",
            "value_relation = 'exact'",
            "si_upper = si_lower",
            "si_lower_inclusive",
            "si_upper_inclusive",
            "value_relation = 'range_closed'",
            "value_relation = 'gt'",
            "not si_lower_inclusive",
            "value_relation = 'gte'",
            "value_relation = 'lt'",
            "not si_upper_inclusive",
            "value_relation = 'lte'",
            "value_relation = 'approx'",
            "is_approximate",
        ),
    )
    _require_fragments(
        "chk_pb_table_grid_required",
        found["chk_pb_table_grid_required"],
        ("block_type <> 'table'", "table_grid_json is not null"),
    )


def test_si_bounds_order_rejects_descending_interval(db: Connection[Any]) -> None:
    _expect_prop(
        db,
        "s103-bounds-desc",
        "chk_mp_si_bounds_order",
        review_status="pending_review",
        value_relation="range_closed",
        si_lower=200.0,
        si_upper=100.0,
        si_lower_inclusive=True,
        si_upper_inclusive=True,
    )


@pytest.mark.parametrize(
    ("label", "overrides"),
    [
        _case("auto-model", review_status="auto_approved", trust_level="model_extracted"),
        _case("auto-raw-fact", review_status="auto_approved", trust_level="raw_fact"),
        _case(
            "approved-expert",
            review_status="approved",
            trust_level="expert_verified",
        ),
        _case(
            "pending-model",
            review_status="pending_review",
            trust_level="model_extracted",
        ),
        _case(
            "conflict-grouped",
            review_status="conflict",
            trust_level="model_extracted",
            conflict_group_id="s103-cg",
        ),
        _case("rejected-model", review_status="rejected", trust_level="model_extracted"),
        _case(
            "rejected-expert",
            review_status="rejected",
            trust_level="expert_verified",
        ),
        _case("rejected-raw", review_status="rejected", trust_level="raw_fact"),
        _case(
            "superseded-clear",
            review_status="superseded",
            trust_level="model_extracted",
            conflict_group_id=None,
            is_latest_revision=False,
        ),
    ],
)
def test_state_trust_matrix_accepts(
    db: Connection[Any], label: str, overrides: dict[str, Any]
) -> None:
    _insert_prop(db, f"s103-ok-{label}", **overrides)
    found = db.execute(
        "SELECT prop_id FROM material_properties WHERE prop_id = %s",
        (f"s103-ok-{label}",),
    ).fetchone()
    assert found is not None


@pytest.mark.parametrize(
    ("label", "overrides", "constraint"),
    [
        pytest.param(
            "approved-model",
            {"review_status": "approved", "trust_level": "model_extracted"},
            "chk_mp_state_trust_matrix",
            id="approved-model",
        ),
        pytest.param(
            "auto-expert",
            {"review_status": "auto_approved", "trust_level": "expert_verified"},
            "chk_mp_state_trust_matrix",
            id="auto-expert",
        ),
        pytest.param(
            "auto-conflict-group",
            {
                "review_status": "auto_approved",
                "trust_level": "model_extracted",
                "conflict_group_id": "s103-cg",
            },
            "chk_mp_state_trust_matrix",
            id="auto-conflict-group",
        ),
        pytest.param(
            "auto-unspecified",
            {
                "review_status": "auto_approved",
                "trust_level": "model_extracted",
                "value_role": "unspecified",
            },
            "chk_mp_state_trust_matrix",
            id="auto-unspecified",
        ),
        pytest.param(
            "approved-unspecified",
            {
                "review_status": "approved",
                "trust_level": "expert_verified",
                "value_role": "unspecified",
            },
            "chk_mp_state_trust_matrix",
            id="approved-unspecified",
        ),
        pytest.param(
            "auto-plus-minus",
            {
                "review_status": "auto_approved",
                "trust_level": "model_extracted",
                "value_relation": "plus_minus_unsupported",
                "si_lower": None,
                "si_upper": None,
            },
            _EITHER_STATE_OR_VALUE,
            id="auto-plus-minus",
        ),
        pytest.param(
            "auto-bounded-open",
            {
                "review_status": "auto_approved",
                "trust_level": "model_extracted",
                "value_relation": "bounded_open_unsupported",
                "si_lower": None,
                "si_upper": None,
            },
            _EITHER_STATE_OR_VALUE,
            id="auto-bounded-open",
        ),
        pytest.param(
            "conflict-no-group",
            {
                "review_status": "conflict",
                "trust_level": "model_extracted",
                "conflict_group_id": None,
            },
            "chk_mp_state_trust_matrix",
            id="conflict-no-group",
        ),
        pytest.param(
            "conflict-expert",
            {
                "review_status": "conflict",
                "trust_level": "expert_verified",
                "conflict_group_id": "s103-cg",
            },
            "chk_mp_state_trust_matrix",
            id="conflict-expert",
        ),
        pytest.param(
            "superseded-with-group",
            {
                "review_status": "superseded",
                "trust_level": "model_extracted",
                "conflict_group_id": "s103-cg",
            },
            "chk_mp_state_trust_matrix",
            id="superseded-with-group",
        ),
    ],
)
def test_state_trust_matrix_rejects(
    db: Connection[Any],
    label: str,
    overrides: dict[str, Any],
    constraint: str | set[str],
) -> None:
    _expect_prop(db, f"s103-bad-{label}", constraint, **overrides)


@pytest.mark.parametrize(
    ("label", "overrides"),
    [
        _case(
            "enum",
            value_relation="enum",
            enum_value_std="V-0",
            si_lower=None,
            si_upper=None,
            si_unit="enum",
            property_name_std="ul94_rating",
            property_category="Flame",
            raw_value_str="V-0",
            raw_unit=None,
        ),
        _case(
            "exact",
            value_relation="exact",
            si_lower=185.0,
            si_upper=185.0,
            si_lower_inclusive=True,
            si_upper_inclusive=True,
            is_approximate=False,
        ),
        _case(
            "range-closed",
            value_relation="range_closed",
            si_lower=100.0,
            si_upper=200.0,
            si_lower_inclusive=True,
            si_upper_inclusive=True,
        ),
        _case(
            "gt",
            value_relation="gt",
            si_lower=100.0,
            si_lower_inclusive=False,
            si_upper=None,
        ),
        _case(
            "gte",
            value_relation="gte",
            si_lower=100.0,
            si_lower_inclusive=True,
            si_upper=None,
        ),
        _case(
            "lt",
            value_relation="lt",
            si_lower=None,
            si_upper=100.0,
            si_upper_inclusive=False,
        ),
        _case(
            "lte",
            value_relation="lte",
            si_lower=None,
            si_upper=100.0,
            si_upper_inclusive=True,
        ),
        _case(
            "approx",
            value_relation="approx",
            si_lower=185.0,
            si_upper=185.0,
            is_approximate=True,
        ),
    ],
)
def test_searchable_value_accepts(
    db: Connection[Any], label: str, overrides: dict[str, Any]
) -> None:
    _insert_prop(
        db,
        f"s103-val-{label}",
        review_status="auto_approved",
        trust_level="model_extracted",
        **overrides,
    )


@pytest.mark.parametrize(
    ("label", "overrides"),
    [
        _case(
            "exact-unequal",
            value_relation="exact",
            si_lower=100.0,
            si_upper=200.0,
            si_lower_inclusive=True,
            si_upper_inclusive=True,
        ),
        _case(
            "exact-open",
            value_relation="exact",
            si_lower=185.0,
            si_upper=185.0,
            si_lower_inclusive=False,
            si_upper_inclusive=True,
        ),
        _case(
            "enum-null",
            value_relation="enum",
            enum_value_std=None,
            si_lower=None,
            si_upper=None,
        ),
        _case(
            "enum-with-lower",
            value_relation="enum",
            enum_value_std="V-0",
            si_lower=1.0,
            si_upper=None,
        ),
        _case(
            "gt-closed",
            value_relation="gt",
            si_lower=100.0,
            si_lower_inclusive=True,
            si_upper=None,
        ),
        _case(
            "approx-not-flagged",
            value_relation="approx",
            si_lower=185.0,
            si_upper=185.0,
            is_approximate=False,
        ),
    ],
)
def test_searchable_value_rejects(
    db: Connection[Any], label: str, overrides: dict[str, Any]
) -> None:
    _expect_prop(
        db,
        f"s103-badval-{label}",
        "chk_mp_searchable_value_valid",
        review_status="auto_approved",
        trust_level="model_extracted",
        **overrides,
    )


@pytest.mark.parametrize(
    "relation",
    ["plus_minus_unsupported", "bounded_open_unsupported"],
)
def test_pending_review_stores_unsupported_null_intervals(
    db: Connection[Any], relation: str
) -> None:
    prop_id = f"s103-pending-{relation}"
    _insert_prop(
        db,
        prop_id,
        review_status="pending_review",
        trust_level="model_extracted",
        value_relation=relation,
        si_lower=None,
        si_upper=None,
        raw_value_str="185 ± 5" if relation.startswith("plus") else "(100, 200]",
    )
    stored = db.execute(
        """
        SELECT si_lower, si_upper, value_relation, review_status
        FROM material_properties
        WHERE prop_id = %s
        """,
        (prop_id,),
    ).fetchone()
    assert stored == (None, None, relation, "pending_review")
    db.execute(
        """
        INSERT INTO review_queue (prop_id, block_id, doc_id, reason_code)
        VALUES (%s, %s, %s, %s)
        """,
        (prop_id, BLOCK_ID, DOC_ID, relation),
    )
    queued = db.execute(
        """
        SELECT reason_code, is_safe_deferral
        FROM review_queue
        WHERE prop_id = %s
        """,
        (prop_id,),
    ).fetchone()
    assert queued == (relation, False)


def test_table_block_requires_grid_and_safe_deferral(db: Connection[Any]) -> None:
    parent = db.execute(
        "SELECT block_type, table_grid_json FROM parsed_blocks WHERE block_id = %s",
        (BLOCK_ID,),
    ).fetchone()
    assert parent == ("text", None)

    _expect_sql(
        db,
        """
        INSERT INTO parsed_blocks (
            block_id, doc_id, parser_run_id, page_no, reading_order_idx,
            block_type, content_hash
        ) VALUES (%s, %s, 's103-run', 1, 1, 'table', %s)
        """,
        ("s103-table-missing", DOC_ID, CONTENT_HASH),
        "chk_pb_table_grid_required",
    )

    db.execute(
        """
        INSERT INTO parsed_blocks (
            block_id, doc_id, parser_run_id, page_no, reading_order_idx,
            block_type, table_grid_json, content_hash
        ) VALUES (
            's103-table', %s, 's103-run', 2, 2, 'table',
            '{"has_valid_header": false, "cells": [], "footnote_map": {}}'::jsonb,
            %s
        )
        """,
        (DOC_ID, CONTENT_HASH),
    )
    db.execute(
        """
        INSERT INTO review_queue (
            block_id, doc_id, reason_code, is_safe_deferral
        ) VALUES ('s103-table', %s, 'headerless_table_unmerged', TRUE)
        """,
        (DOC_ID,),
    )
    queued = db.execute(
        """
        SELECT prop_id, is_safe_deferral, reason_code
        FROM review_queue
        WHERE block_id = 's103-table'
        """
    ).fetchone()
    assert queued == (None, True, "headerless_table_unmerged")
    _expect_sql(
        db,
        "INSERT INTO review_queue (doc_id, reason_code) VALUES (%s, 'orphan')",
        (DOC_ID,),
        "chk_rq_has_target",
    )


def test_outbox_and_eval_rows_round_trip(db: Connection[Any]) -> None:
    db.execute(
        """
        INSERT INTO milvus_sync_outbox (chunk_id, chunk_kind, doc_id, grade_id, op_type)
        VALUES ('s103-chunk', 'parsed_chunk', %s, %s, 'UPSERT')
        """,
        (DOC_ID, GRADE_ID),
    )
    db.execute(
        """
        INSERT INTO milvus_sync_outbox (chunk_id, chunk_kind, doc_id, op_type)
        VALUES ('card_s103-grade_s103-doc', 'property_card', %s, 'DELETE')
        """,
        (DOC_ID,),
    )
    kinds = db.execute(
        """
        SELECT chunk_kind, op_type, status
        FROM milvus_sync_outbox
        WHERE doc_id = %s
        ORDER BY seq_id
        """,
        (DOC_ID,),
    ).fetchall()
    assert kinds == [
        ("parsed_chunk", "UPSERT", "pending"),
        ("property_card", "DELETE", "pending"),
    ]
    _expect_sql(
        db,
        """
        INSERT INTO milvus_sync_outbox (chunk_id, chunk_kind, doc_id, op_type)
        VALUES ('s103-bad-kind', 'other', %s, 'UPSERT')
        """,
        (DOC_ID,),
        "chk_outbox_chunk_kind",
    )

    db.execute(
        """
        INSERT INTO eval_runs (
            run_id, experiment_id, git_commit_sha,
            corpus_lock_sha256, dataset_sha256, metrics_json
        ) VALUES (
            's103-run', 'E4b', %s, %s, %s, '{"recall_at_5": 0}'::jsonb
        )
        """,
        ("a" * 40, "e" * 64, "f" * 64),
    )
    db.execute(
        """
        INSERT INTO eval_traces (run_id, item_id, route_mode, detail_json)
        VALUES ('s103-run', 's103-q1', 'A', '{"refused": false}'::jsonb)
        """
    )
    trace = db.execute(
        """
        SELECT item_id, route_mode
        FROM eval_traces
        WHERE run_id = 's103-run'
        """
    ).fetchone()
    assert trace == ("s103-q1", "A")


def test_view_is_visible_immediately_after_commit(
    db: Connection[Any],
    database_url: str,
) -> None:
    visible = {
        "s103-vis-auto": {"value_role": "typical"},
        "s103-vis-approved": {
            "value_role": "nominal",
            "review_status": "approved",
            "trust_level": "expert_verified",
        },
        "s103-vis-min": {"value_role": "min"},
    }
    hidden = {
        "s103-vis-pending": {
            "review_status": "pending_review",
            "trust_level": "model_extracted",
        },
        "s103-vis-conflict": {
            "review_status": "conflict",
            "trust_level": "model_extracted",
            "conflict_group_id": "s103-cg",
        },
        "s103-vis-rejected": {
            "review_status": "rejected",
            "trust_level": "model_extracted",
        },
        "s103-vis-superseded": {
            "review_status": "superseded",
            "trust_level": "model_extracted",
            "is_latest_revision": False,
        },
        "s103-vis-old": {"is_latest_revision": False},
        "s103-vis-unspecified": {
            "review_status": "pending_review",
            "trust_level": "model_extracted",
            "value_role": "unspecified",
        },
    }
    for prop_id, overrides in {**visible, **hidden}.items():
        _insert_prop(db, prop_id, **overrides)
    db.commit()

    with connect(database_url) as other:
        rows = other.execute(
            """
            SELECT prop_id, scope_tag, doc_revision, canonical_grade,
                   polymer_family, manufacturer, value_role
            FROM v_searchable_properties
            WHERE prop_id LIKE %s
            ORDER BY prop_id
            """,
            (PREFIX,),
        ).fetchall()

    found = {row[0]: row[1:] for row in rows}
    assert set(found) == set(visible)
    assert found["s103-vis-auto"] == (
        "public",
        "2024-03",
        "s103-Zytel 70G33L",
        "PA66",
        "DuPont",
        "typical",
    )
    assert found["s103-vis-approved"][5] == "nominal"
    assert found["s103-vis-min"][5] == "min"
    for prop_id in hidden:
        assert prop_id not in found


def test_checksum_drift_is_rejected(database_url: str) -> None:
    with connect(database_url) as conn:
        row = conn.execute(
            "SELECT checksum FROM schema_migrations WHERE version = %s",
            (MIGRATION_VERSION,),
        ).fetchone()
        assert row is not None
        original = str(row[0]).strip()
    try:
        with connect(database_url) as conn:
            conn.execute(
                "UPDATE schema_migrations SET checksum = %s WHERE version = %s",
                ("0" * 64, MIGRATION_VERSION),
            )
            conn.commit()
        with pytest.raises(MigrationChecksumError) as caught:
            apply_migrations(database_url)
        assert MIGRATION_VERSION in str(caught.value)
    finally:
        with connect(database_url) as conn:
            conn.execute(
                "UPDATE schema_migrations SET checksum = %s WHERE version = %s",
                (original, MIGRATION_VERSION),
            )
            conn.commit()


def _require_fragments(label: str, definition: str, fragments: tuple[str, ...]) -> None:
    """Match constraint text after PostgreSQL pretty-prints CHECK expressions.

    ``pg_get_constraintdef`` adds parentheses and casts, and prints ``IN`` /
    ``NOT IN`` as ``= ANY (ARRAY[...])`` / ``<> ALL (ARRAY[...])``.
    """

    def normalize(text: str) -> str:
        flattened = text.lower()
        for cast in ("::character varying", "::text[]", "::text"):
            flattened = flattened.replace(cast, " ")
        for char in "()[]":
            flattened = flattened.replace(char, " ")
        flattened = " ".join(flattened.split())
        flattened = flattened.replace("= any array", " in ")
        flattened = flattened.replace("<> all array", " not in ")
        flattened = re.sub(r"\s*,\s*", ", ", flattened)
        return " ".join(flattened.split())

    normalized = normalize(definition)
    missing = [
        fragment for fragment in fragments if normalize(fragment) not in normalized
    ]
    assert not missing, f"{label} missing {missing}: {normalized}"


def _columns(conn: Connection[Any], table: str) -> set[str]:
    rows = conn.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s
        """,
        (table,),
    ).fetchall()
    return {row[0] for row in rows}


def _purge(conn: Connection[Any]) -> None:
    """Remove this module's rows. Documents go before grades (grade FK is RESTRICT)."""

    conn.execute("DELETE FROM eval_runs WHERE run_id LIKE %s", (PREFIX,))
    conn.execute("DELETE FROM raw_documents WHERE doc_id LIKE %s", (PREFIX,))
    conn.execute("DELETE FROM material_grades WHERE grade_id LIKE %s", (PREFIX,))
    conn.execute(
        """
        DELETE FROM milvus_sync_outbox
        WHERE chunk_id LIKE %s OR doc_id LIKE %s
        """,
        (PREFIX, PREFIX),
    )


def _insert_parents(conn: Connection[Any]) -> None:
    conn.execute(
        """
        INSERT INTO raw_documents (
            doc_id, sha256, revision_group_key, doc_revision, doc_type,
            polymer_family, manufacturer, scope_tag, file_name
        ) VALUES (
            %s, %s, 's103-group', '2024-03', 'TDS',
            'MULTI', 'Doc Source', 'public', 's103-synthetic.pdf'
        )
        """,
        (DOC_ID, SHA256),
    )
    conn.execute(
        """
        INSERT INTO material_grades (
            grade_id, canonical_grade, polymer_family, manufacturer,
            base_grade_code, exact_tokens
        ) VALUES (%s, 's103-Zytel 70G33L', 'PA66', 'DuPont', '70G33L', 'ZYTEL 70G33L')
        """,
        (GRADE_ID,),
    )
    conn.execute(
        """
        INSERT INTO parsed_blocks (
            block_id, doc_id, parser_run_id, page_no, reading_order_idx,
            block_type, content_text, content_hash
        ) VALUES (%s, %s, 's103-run', 1, 0, 'text', 'synthetic block', %s)
        """,
        (BLOCK_ID, DOC_ID, CONTENT_HASH),
    )


def _prop(prop_id: str, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "prop_id": prop_id,
        "doc_id": DOC_ID,
        "block_id": BLOCK_ID,
        "grade_id": GRADE_ID,
        "property_category": "Mechanical",
        "property_name_std": "tensile_strength",
        "property_name_raw": "Tensile Strength",
        "value_role": "typical",
        "raw_value_str": "185",
        "raw_unit": "MPa",
        "value_relation": "exact",
        "si_lower": 185.0,
        "si_lower_inclusive": True,
        "si_upper": 185.0,
        "si_upper_inclusive": True,
        "is_approximate": False,
        "si_unit": "MPa",
        "enum_value_std": None,
        "condition_state": "dry",
        "trust_level": "model_extracted",
        "review_status": "auto_approved",
        "conflict_group_id": None,
        "is_latest_revision": True,
    }
    row.update(overrides)
    return row


def _insert_prop(conn: Connection[Any], prop_id: str, **overrides: Any) -> None:
    conn.execute(_PROP_SQL, _prop(prop_id, **overrides))


def _expect_sql(
    conn: Connection[Any],
    sql: str,
    params: Any,
    constraint: str | set[str],
) -> None:
    with pytest.raises(psycopg.errors.CheckViolation) as caught, conn.transaction():
        conn.execute(sql, params)
    actual = caught.value.diag.constraint_name
    if isinstance(constraint, set):
        assert actual in constraint
    else:
        assert actual == constraint


def _expect_prop(
    conn: Connection[Any],
    prop_id: str,
    constraint: str | set[str],
    **overrides: Any,
) -> None:
    _expect_sql(conn, _PROP_SQL, _prop(prop_id, **overrides), constraint)
