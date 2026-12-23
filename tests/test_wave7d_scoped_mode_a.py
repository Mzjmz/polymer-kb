"""Offline unit tests for Wave 7D Track 2 (scoped Mode A raw_fact whitelist & stress100 latest-revision SQL)."""

from __future__ import annotations

import re
from typing import Any

import pytest
from eval import stress100

from polymer_kb.query.models import MultiPropertyFilterQuery, PropertyPredicate
from polymer_kb.query.sql_builder import _is_explicit_project_scope, build_multi_property_query


def _base_predicates() -> list[PropertyPredicate]:
    return [PropertyPredicate(property_name_std="tensile_strength", comparator="gte", value_si=100)]


@pytest.mark.parametrize(
    "scope_tag",
    [
        "public",
        "internal",
        "project:*",
        "project:",
        "project:BAD CASE",
        "project:UpperCase",
        "project:pa66\x00",
        "project:pa66\n",
        "project:pa66;DROP",
        "project:_leading_underscore",
        "project:-leading-dash",
        "project:pa66/extra",
        "project:" + "a" * 57,
        "other:pa66_fr_demo",
        "",
    ],
)
def test_non_explicit_or_invalid_scopes_never_admit_raw_fact(scope_tag: str) -> None:
    assert _is_explicit_project_scope(scope_tag) is False
    query = MultiPropertyFilterQuery(
        caller_scope_filter=scope_tag,
        min_trust_level=None,
        predicates=_base_predicates(),
    )
    built = build_multi_property_query(query)
    lowered = built.sql.lower()
    assert "raw_fact" not in lowered
    assert "v.trust_level in ('model_extracted', 'expert_verified')" in lowered
    assert "v.scope_tag = %(caller_scope_filter)s" in lowered
    assert built.params["caller_scope_filter"] == scope_tag


def test_explicit_project_scope_admits_raw_fact_only_when_min_trust_unset() -> None:
    valid_max_len = "project:" + "a" * 56
    assert len(valid_max_len) == 64
    assert _is_explicit_project_scope(valid_max_len) is True
    assert _is_explicit_project_scope("project:pa66_fr_demo") is True
    assert _is_explicit_project_scope("project:p") is True
    assert _is_explicit_project_scope("project:0-test_99") is True

    default_trust = build_multi_property_query(
        MultiPropertyFilterQuery(
            caller_scope_filter="project:pa66_fr_demo",
            min_trust_level=None,
            predicates=_base_predicates(),
        )
    )
    lowered_default = default_trust.sql.lower()
    assert (
        "v.trust_level in ('raw_fact', 'model_extracted', 'expert_verified')"
        in lowered_default
    )
    assert "v.scope_tag = %(caller_scope_filter)s" in lowered_default
    assert default_trust.params["caller_scope_filter"] == "project:pa66_fr_demo"

    model_only = build_multi_property_query(
        MultiPropertyFilterQuery(
            caller_scope_filter="project:pa66_fr_demo",
            min_trust_level="model_extracted",
            predicates=_base_predicates(),
        )
    )
    lowered_model = model_only.sql.lower()
    assert "raw_fact" not in lowered_model
    assert "v.trust_level in ('model_extracted', 'expert_verified')" in lowered_model
    assert model_only.params["caller_scope_filter"] == "project:pa66_fr_demo"

    expert_only = build_multi_property_query(
        MultiPropertyFilterQuery(
            caller_scope_filter="project:pa66_fr_demo",
            min_trust_level="expert_verified",
            predicates=_base_predicates(),
        )
    )
    lowered_expert = expert_only.sql.lower()
    assert "raw_fact" not in lowered_expert
    assert "v.trust_level = 'expert_verified'" in lowered_expert
    assert expert_only.params["caller_scope_filter"] == "project:pa66_fr_demo"


class _FakeRecordingConn:
    """Captures executed SQL queries for offline stress100 forensic SQL assertions."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    def record(self, sql: str) -> None:
        self.queries.append(" ".join(sql.split()))


def _patch_fake_sql(monkeypatch: pytest.MonkeyPatch, conn: _FakeRecordingConn) -> None:
    def fake_fetchall(_conn: Any, sql: str, params: Any = None) -> list[dict[str, Any]]:
        del params
        conn.record(sql)
        return []

    def fake_fetchone(_conn: Any, sql: str, params: Any = None) -> dict[str, Any]:
        del params
        conn.record(sql)
        return {"n": 0, "tables": 0, "valid_header": 0, "invalid_header": 0, "cross_page_merged": 0, "linked_footnote": 0, "continuation_unmerged": 0}

    monkeypatch.setattr(stress100, "_fetchall", fake_fetchall)
    monkeypatch.setattr(stress100, "_fetchone", fake_fetchone)


def test_stress100_corpus_forensics_filters_latest_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _FakeRecordingConn()
    _patch_fake_sql(monkeypatch, conn)

    stress100._corpus_forensics(conn)
    assert len(conn.queries) == 3

    block_sql, doc_sql, overflow_sql = conn.queries
    assert "JOIN raw_documents rd ON rd.doc_id = pb.doc_id" in block_sql
    assert "pb.is_active_parse AND rd.is_latest_revision IS TRUE" in block_sql

    assert "FROM raw_documents WHERE is_latest_revision IS TRUE" in doc_sql

    assert "JOIN raw_documents rd ON rd.doc_id = pb.doc_id" in overflow_sql
    assert "pb.is_active_parse AND rd.is_latest_revision IS TRUE" in overflow_sql


def test_stress100_table_forensics_filters_latest_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _FakeRecordingConn()
    _patch_fake_sql(monkeypatch, conn)

    stress100._table_forensics(conn)
    assert len(conn.queries) == 3

    totals_sql, footnote_sql, markers_sql = conn.queries
    assert "JOIN raw_documents rd ON rd.doc_id = pb.doc_id" in totals_sql
    assert "pb.is_active_parse AND rd.is_latest_revision IS TRUE" in totals_sql

    assert "JOIN raw_documents rd ON rd.doc_id = pb.doc_id" in footnote_sql
    assert "rd.is_latest_revision IS TRUE" in footnote_sql

    assert "FROM material_properties WHERE is_latest_revision IS TRUE" in markers_sql


def test_stress100_extraction_forensics_and_helpers_filter_latest_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _FakeRecordingConn()
    _patch_fake_sql(monkeypatch, conn)

    result = stress100._extraction_forensics(conn)
    assert result["historical_superseded_count"] == 0

    by_label = {
        "grade_rows": conn.queries[0],
        "groups": conn.queries[1],
        "sample_rows": conn.queries[2],
        "superseded": conn.queries[3],
        "by_review_status": conn.queries[4],
        "by_value_relation": conn.queries[5],
        "by_value_role": conn.queries[6],
        "by_property_name_std": conn.queries[7],
        "reason_codes": conn.queries[8],
    }
    assert len(conn.queries) == 9

    assert "LEFT JOIN material_properties mp ON mp.grade_id = mg.grade_id AND mp.is_latest_revision IS TRUE" in by_label["grade_rows"]
    assert "mp.conflict_group_id IS NOT NULL AND mp.is_latest_revision IS TRUE" in by_label["groups"]
    assert "rd.is_latest_revision IS TRUE" in by_label["sample_rows"]
    assert "mp.is_latest_revision IS TRUE" in by_label["sample_rows"]
    assert "WHERE is_latest_revision IS FALSE" in by_label["superseded"]

    for col_key in (
        "by_review_status",
        "by_value_relation",
        "by_value_role",
        "by_property_name_std",
    ):
        assert "FROM material_properties WHERE is_latest_revision IS TRUE GROUP BY" in by_label[col_key]

    reason_sql = by_label["reason_codes"]
    assert re.search(
        r"WHERE mp\.is_latest_revision IS TRUE AND \(\s*mp\.review_status IN .*? OR .*? OR .*?\)",
        reason_sql,
    )


def test_stress100_count_column_and_reason_codes_direct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _FakeRecordingConn()
    _patch_fake_sql(monkeypatch, conn)

    stress100._count_column(conn, "review_status")
    stress100._reason_codes(conn)
    assert len(conn.queries) == 2

    assert "WHERE is_latest_revision IS TRUE" in conn.queries[0]
    assert "WHERE mp.is_latest_revision IS TRUE AND (" in conn.queries[1]
    assert conn.queries[1].count(" OR ") == 2
    assert "COALESCE(mp.verifier_report_json->>'passed', 'true') = 'false' )" in conn.queries[1]


def test_stress100_noise_forensics_filters_latest_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _FakeRecordingConn()
    _patch_fake_sql(monkeypatch, conn)

    stress100._noise_forensics(conn)
    assert len(conn.queries) == 1
    noise_sql = conn.queries[0]
    assert "JOIN raw_documents rd ON rd.doc_id = pb.doc_id" in noise_sql
    assert "pb.is_active_parse AND rd.is_latest_revision IS TRUE" in noise_sql


def test_stress100_render_markdown_includes_historical_superseded_count() -> None:
    payload = {
        "generated_at": "2026-12-23T00:00:00+00:00",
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
            "by_review_status": {"auto_approved": 10},
            "by_value_relation": {},
            "by_value_role": {},
            "historical_superseded_count": 915,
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
        "quality": {
            "doc_hit_at_5": {"hit": 0, "n": 0, "rate": 0.0},
            "top5_noise_questions": 0,
            "citations": {"verified": 0, "total": 0, "rate": 0.0},
            "judge_counts": {},
            "abstain_accuracy": {"ok": 0, "n": 0, "rate": 0.0},
            "in_corpus": [],
            "traps": [],
        },
        "concurrency": {"ok_count": 0, "error_count": 0, "p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0},
        "latency_ms": {
            "mode_A": {"n": 0, "p50_ms": None, "p95_ms": None, "max_ms": None},
            "mode_B": {"n": 0, "p50_ms": None, "p95_ms": None, "max_ms": None},
            "mode_C": {"n": 0, "p50_ms": None, "p95_ms": None, "max_ms": None},
            "answer": {"n": 0, "p50_ms": None, "p95_ms": None, "max_ms": None},
        },
    }
    markdown = stress100._render_markdown(payload)
    assert "Historical superseded rows (excluded): 915." in markdown
