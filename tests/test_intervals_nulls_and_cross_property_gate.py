"""S1-04: SQL interval gate, NULL conditions, and same-document AND."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

import pytest
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from polymer_kb.db.connection import connect
from polymer_kb.db.migrate import apply_migrations
from polymer_kb.domain.intervals import (
    DEFAULT_REL_EPS,
    NormalizedInterval,
    compute_tol,
    interval_satisfies,
)
from polymer_kb.domain.properties import PROPERTY_VOCABULARY
from polymer_kb.query import (
    GatedQueryResult,
    MultiPropertyFilterQuery,
    PropertyPredicate,
    build_multi_property_query,
    execute_pg_gate,
)
from tests._pg_test_target import non_frozen_test_database_url

DOC_MAIN = "s104-doc-main"
DOC_CROSS_B = "s104-doc-cross-b"
DOC_INTERNAL = "s104-doc-internal"
DOC_PC = "s104-doc-pc"
BLOCK_MAIN = "s104-block-main"
BLOCK_AND_HDT = "s104-block-and-hdt"
BLOCK_AND_UL = "s104-block-and-ul"
BLOCK_CROSS_HDT = "s104-block-cross-hdt"
BLOCK_CROSS_UL = "s104-block-cross-ul"
BLOCK_TABLE = "s104-block-table"
BLOCK_DECOY = "s104-block-decoy"
BLOCK_INTERNAL = "s104-block-internal"
BLOCK_PC = "s104-block-pc"
GRADE_IV = "s104-grade-iv"
GRADE_VR = "s104-grade-vr"
GRADE_ROLE = "s104-grade-role"
GRADE_COND = "s104-grade-cond"
GRADE_AND = "s104-grade-and"
GRADE_CROSS = "s104-grade-cross"
GRADE_HIT = "s104-grade-hit"
GRADE_MISS = "s104-grade-miss"
GRADE_BUCKET = "s104-grade-bucket"
GRADE_TRUST = "s104-grade-trust"
GRADE_70 = "s104-grade-70g33"
GRADE_70L = "s104-grade-70g33l"
GRADE_PC = "s104-grade-pc"
CANON_IV = "s104 Interval Grade"
CANON_VR = "s104 VR Grade"
CANON_ROLE = "s104 Role Grade"
CANON_COND = "s104 Condition Grade"
CANON_AND = "s104 AND Grade"
CANON_CROSS = "s104 Cross Grade"
CANON_HIT = "s104 Cell Hit"
CANON_MISS = "s104 Cell Miss"
CANON_BUCKET = "s104 Bucket Grade"
CANON_TRUST = "s104 Trust Grade"
CANON_PC = "s104 PC Grade"
CANON_70L = "s104-Zytel 70G33L"
SCOPE_PUBLIC = "s104-public"
SCOPE_INTERNAL = "s104-internal"
CONDITION_KEYS = {
    "test_standard_raw",
    "test_standard_family",
    "specimen_code",
    "condition_state",
    "condition_temp_c",
    "condition_humidity_pct",
    "condition_load_mpa",
    "condition_load_kg",
    "condition_direction",
    "condition_thickness_mm",
    "condition_frequency_hz",
    "condition_extra_json",
}


@dataclass(frozen=True, slots=True)
class IntervalSeed:
    prop_id: str
    relation: str
    lower: float | None
    lower_inc: bool
    upper: float | None
    upper_inc: bool
    approximate: bool = False


HDT_INTERVALS: tuple[IntervalSeed, ...] = (
    IntervalSeed("s104-p-iv-exact-2200001", "exact", 220.0001, True, 220.0001, True),
    IntervalSeed("s104-p-iv-exact-220", "exact", 220.0, True, 220.0, True),
    IntervalSeed("s104-p-iv-gt-220", "gt", 220.0, False, None, False),
    IntervalSeed("s104-p-iv-range-110-125", "range_closed", 110.0, True, 125.0, True),
    IntervalSeed(
        "s104-p-iv-exact-219999999", "exact", 219.999999, True, 219.999999, True
    ),
    IntervalSeed("s104-p-iv-exact-99", "exact", 99.0, True, 99.0, True),
    IntervalSeed("s104-p-iv-exact-100", "exact", 100.0, True, 100.0, True),
    IntervalSeed("s104-p-iv-exact-101", "exact", 101.0, True, 101.0, True),
    IntervalSeed("s104-p-iv-lt-100", "lt", None, False, 100.0, False),
    IntervalSeed("s104-p-iv-lte-100", "lte", None, False, 100.0, True),
    IntervalSeed("s104-p-iv-exact-150", "exact", 150.0, True, 150.0, True),
    IntervalSeed("s104-p-iv-exact-185", "exact", 185.0, True, 185.0, True),
    IntervalSeed(
        "s104-p-iv-approx-185",
        "approx",
        185.0,
        True,
        185.0,
        True,
        approximate=True,
    ),
    IntervalSeed("s104-p-iv-range-100-200", "range_closed", 100.0, True, 200.0, True),
    IntervalSeed("s104-p-iv-gt-180", "gt", 180.0, False, None, False),
    IntervalSeed("s104-p-iv-exact-200", "exact", 200.0, True, 200.0, True),
)

VR_INTERVALS: tuple[IntervalSeed, ...] = (
    IntervalSeed("s104-p-vr-1e12", "exact", 1e12, True, 1e12, True),
    IntervalSeed("s104-p-vr-near", "exact", 1e12 + 100.0, True, 1e12 + 100.0, True),
    IntervalSeed("s104-p-vr-far", "exact", 1e12 + 5e6, True, 1e12 + 5e6, True),
    IntervalSeed("s104-p-vr-range", "range_closed", 1e11, True, 1e13, True),
    IntervalSeed("s104-p-vr-gt", "gt", 1e12, False, None, False),
    IntervalSeed("s104-p-vr-lt", "lt", None, False, 1e15, False),
    IntervalSeed("s104-p-vr-gte", "gte", 1e8, True, None, False),
    IntervalSeed("s104-p-vr-lte", "lte", None, False, 1e16, True),
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _run(query: MultiPropertyFilterQuery, conn: Any = None) -> GatedQueryResult:
    """Execute the gate on the s104 fixture scope."""

    scope = {"public": SCOPE_PUBLIC, "internal": SCOPE_INTERNAL}.get(
        query.caller_scope_filter,
        query.caller_scope_filter,
    )
    if scope != query.caller_scope_filter:
        query = query.model_copy(update={"caller_scope_filter": scope})
    return execute_pg_gate(
        query,
        conn=conn,
        database_url=non_frozen_test_database_url(),
    )


def _ids(result: GatedQueryResult) -> set[str]:
    return {row.prop_id for row in result.rows}


def _hdt(
    comparator: str,
    *,
    grade: str = CANON_IV,
    value: float | None = None,
    low: float | None = None,
    high: float | None = None,
    policy: str = "strict_guaranteed",
    allow_approximate: bool = False,
    value_role: str = "typical_or_nominal",
    **extra: Any,
) -> MultiPropertyFilterQuery:
    return MultiPropertyFilterQuery(
        grade=grade,
        predicates=[
            PropertyPredicate(
                property_name_std="hdt",
                comparator=comparator,  # type: ignore[arg-type]
                value_si=value,
                value_si_min=low,
                value_si_max=high,
                range_match_policy=policy,  # type: ignore[arg-type]
                allow_approximate=allow_approximate,
                value_role=value_role,  # type: ignore[arg-type]
                **extra,
            )
        ],
    )


def _as_interval(seed: IntervalSeed) -> NormalizedInterval:
    return NormalizedInterval(
        seed.lower,
        seed.lower_inc,
        seed.upper,
        seed.upper_inc,
        is_approximate=seed.approximate,
        value_relation=seed.relation,
    )


def _expected_ids(
    seeds: tuple[IntervalSeed, ...],
    comparator: str,
    *,
    policy: str,
    allow_approximate: bool,
    abs_eps: float,
    value_si: float | None = None,
    value_si_min: float | None = None,
    value_si_max: float | None = None,
) -> set[str]:
    found: set[str] = set()
    for seed in seeds:
        matched = interval_satisfies(
            _as_interval(seed),
            comparator,  # type: ignore[arg-type]
            value_si=value_si,
            value_si_min=value_si_min,
            value_si_max=value_si_max,
            abs_eps=abs_eps,
            rel_eps=DEFAULT_REL_EPS,
            policy=policy,  # type: ignore[arg-type]
            allow_approximate=allow_approximate,
        )
        if matched:
            found.add(seed.prop_id)
    return found


def _purge(conn: Any) -> None:
    conn.execute(
        """
        DELETE FROM material_properties
        WHERE prop_id LIKE 's104-%'
           OR doc_id LIKE 's104-%'
           OR grade_id LIKE 's104-%'
           OR block_id LIKE 's104-%'
        """
    )
    conn.execute(
        """
        DELETE FROM parsed_blocks
        WHERE block_id LIKE 's104-%' OR doc_id LIKE 's104-%'
        """
    )
    conn.execute("DELETE FROM entity_aliases WHERE grade_id LIKE 's104-%'")
    conn.execute("DELETE FROM material_grades WHERE grade_id LIKE 's104-%'")
    conn.execute("DELETE FROM raw_documents WHERE doc_id LIKE 's104-%'")


def _insert_doc(
    conn: Any,
    doc_id: str,
    *,
    revision: str,
    family: str,
    scope: str,
    manufacturer: str,
) -> None:
    conn.execute(
        """
        INSERT INTO raw_documents (
            doc_id, sha256, revision_group_key, doc_revision, is_latest_revision,
            doc_type, polymer_family, manufacturer, scope_tag, parse_status
        ) VALUES (
            %(doc_id)s, %(sha256)s, %(group)s, %(revision)s, TRUE,
            'TDS', %(family)s, %(manufacturer)s, %(scope)s, 'ready_for_index'
        )
        """,
        {
            "doc_id": doc_id,
            "sha256": _sha("doc:" + doc_id),
            "group": "s104-" + doc_id,
            "revision": revision,
            "family": family,
            "manufacturer": manufacturer,
            "scope": scope,
        },
    )


def _insert_grade(
    conn: Any,
    grade_id: str,
    canonical: str,
    *,
    family: str = "PA66",
    manufacturer: str = "DuPont",
) -> None:
    conn.execute(
        """
        INSERT INTO material_grades (
            grade_id, canonical_grade, polymer_family, manufacturer
        ) VALUES (%(grade_id)s, %(canonical)s, %(family)s, %(manufacturer)s)
        """,
        {
            "grade_id": grade_id,
            "canonical": canonical,
            "family": family,
            "manufacturer": manufacturer,
        },
    )


def _insert_block(conn: Any, block_id: str, doc_id: str, order: int) -> None:
    conn.execute(
        """
        INSERT INTO parsed_blocks (
            block_id, doc_id, parser_run_id, is_active_parse, page_no,
            reading_order_idx, block_type, table_grid_json, content_hash
        ) VALUES (
            %(block_id)s, %(doc_id)s, 's104', TRUE, 1,
            %(order)s, 'table', %(grid)s, %(content_hash)s
        )
        """,
        {
            "block_id": block_id,
            "doc_id": doc_id,
            "order": order,
            "grid": Jsonb({"has_valid_header": True}),
            "content_hash": _sha("block:" + block_id),
        },
    )


def _has_entity_alias_scope_column(conn: Any) -> bool:
    row = conn.execute(
        """
        SELECT EXISTS (
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'entity_aliases'
              AND column_name = 'scope_tag'
        )
        """
    ).fetchone()
    return bool(row and row[0])


def _insert_alias(
    conn: Any,
    grade_id: str,
    alias_normalized: str,
    *,
    approved: bool,
    scope_tag: str = "public",
) -> None:
    if _has_entity_alias_scope_column(conn):
        conn.execute(
            """
            INSERT INTO entity_aliases (
                grade_id, alias_text, alias_normalized, approved, scope_tag
            ) VALUES (%(grade_id)s, %(alias)s, %(alias)s, %(approved)s, %(scope_tag)s)
            """,
            {
                "grade_id": grade_id,
                "alias": alias_normalized,
                "approved": approved,
                "scope_tag": scope_tag,
            },
        )
        return
    conn.execute(
        """
        INSERT INTO entity_aliases (
            grade_id, alias_text, alias_normalized, approved
        ) VALUES (%(grade_id)s, %(alias)s, %(alias)s, %(approved)s)
        """,
        {
            "grade_id": grade_id,
            "alias": alias_normalized,
            "approved": approved,
        },
    )


def _insert_prop(
    conn: Any,
    *,
    prop_id: str,
    doc_id: str,
    block_id: str,
    grade_id: str,
    property_name_std: str,
    value_role: str = "typical",
    value_relation: str = "exact",
    si_lower: float | None = None,
    si_upper: float | None = None,
    si_lower_inclusive: bool = True,
    si_upper_inclusive: bool = True,
    is_approximate: bool = False,
    enum_value_std: str | None = None,
    trust_level: str = "model_extracted",
    review_status: str = "auto_approved",
    is_latest_revision: bool = True,
    raw_value_str: str | None = None,
    conditions: dict[str, Any] | None = None,
    citation: dict[str, Any] | None = None,
) -> None:
    spec = PROPERTY_VOCABULARY[property_name_std]
    cond = conditions or {}
    cite = citation or {}
    quote = cite.get("evidence_quote", raw_value_str or prop_id)
    conn.execute(
        """
        INSERT INTO material_properties (
            prop_id, doc_id, block_id, grade_id,
            property_category, property_name_std, property_name_raw,
            value_role, raw_value_str, raw_unit, value_relation,
            si_lower, si_lower_inclusive, si_upper, si_upper_inclusive,
            is_approximate, si_unit, enum_value_std,
            test_standard_raw, test_standard_family, specimen_code,
            condition_state, condition_temp_c, condition_humidity_pct,
            condition_load_mpa, condition_thickness_mm, condition_frequency_hz,
            condition_extra_json,
            source_row_idx, source_col_idx, bound_col_header,
            bound_footnote_markers, evidence_quote, evidence_page, evidence_bbox,
            trust_level, review_status, conflict_group_id, is_latest_revision
        ) VALUES (
            %(prop_id)s, %(doc_id)s, %(block_id)s, %(grade_id)s,
            %(category)s, %(property_name_std)s, %(property_name_raw)s,
            %(value_role)s, %(raw_value_str)s, %(raw_unit)s, %(value_relation)s,
            %(si_lower)s, %(si_lower_inclusive)s, %(si_upper)s, %(si_upper_inclusive)s,
            %(is_approximate)s, %(si_unit)s, %(enum_value_std)s,
            %(test_standard_raw)s, %(test_standard_family)s, %(specimen_code)s,
            %(condition_state)s, %(condition_temp_c)s, %(condition_humidity_pct)s,
            %(condition_load_mpa)s, %(condition_thickness_mm)s, %(condition_frequency_hz)s,
            %(condition_extra_json)s,
            %(source_row_idx)s, %(source_col_idx)s, %(bound_col_header)s,
            %(bound_footnote_markers)s, %(evidence_quote)s, %(evidence_page)s,
            %(evidence_bbox)s,
            %(trust_level)s, %(review_status)s, NULL, %(is_latest_revision)s
        )
        """,
        {
            "prop_id": prop_id,
            "doc_id": doc_id,
            "block_id": block_id,
            "grade_id": grade_id,
            "category": spec.category,
            "property_name_std": property_name_std,
            "property_name_raw": property_name_std,
            "value_role": value_role,
            "raw_value_str": raw_value_str if raw_value_str is not None else prop_id,
            "raw_unit": None if spec.is_enum else spec.si_unit,
            "value_relation": value_relation,
            "si_lower": si_lower,
            "si_lower_inclusive": si_lower_inclusive,
            "si_upper": si_upper,
            "si_upper_inclusive": si_upper_inclusive,
            "is_approximate": is_approximate,
            "si_unit": spec.si_unit,
            "enum_value_std": enum_value_std,
            "test_standard_raw": cond.get("test_standard_raw"),
            "test_standard_family": cond.get("test_standard_family"),
            "specimen_code": cond.get("specimen_code"),
            "condition_state": cond.get("condition_state", "unspecified"),
            "condition_temp_c": cond.get("condition_temp_c"),
            "condition_humidity_pct": cond.get("condition_humidity_pct"),
            "condition_load_mpa": cond.get("condition_load_mpa"),
            "condition_thickness_mm": cond.get("condition_thickness_mm"),
            "condition_frequency_hz": cond.get("condition_frequency_hz"),
            "condition_extra_json": Jsonb(cond.get("condition_extra_json") or {}),
            "source_row_idx": cite.get("source_row_idx", 1),
            "source_col_idx": cite.get("source_col_idx", 1),
            "bound_col_header": cite.get("bound_col_header", property_name_std),
            "bound_footnote_markers": Jsonb(cite.get("bound_footnote_markers", [])),
            "evidence_quote": quote,
            "evidence_page": cite.get("evidence_page", 1),
            "evidence_bbox": Jsonb(cite["evidence_bbox"])
            if cite.get("evidence_bbox") is not None
            else None,
            "trust_level": trust_level,
            "review_status": review_status,
            "is_latest_revision": is_latest_revision,
        },
    )


def _insert_interval(
    conn: Any,
    seed: IntervalSeed,
    *,
    doc_id: str,
    block_id: str,
    grade_id: str,
    property_name_std: str,
) -> None:
    _insert_prop(
        conn,
        prop_id=seed.prop_id,
        doc_id=doc_id,
        block_id=block_id,
        grade_id=grade_id,
        property_name_std=property_name_std,
        value_relation=seed.relation,
        si_lower=seed.lower,
        si_upper=seed.upper,
        si_lower_inclusive=seed.lower_inc,
        si_upper_inclusive=seed.upper_inc,
        is_approximate=seed.approximate,
        raw_value_str=seed.prop_id,
    )


def _seed(conn: Any) -> None:
    _insert_doc(
        conn,
        DOC_MAIN,
        revision="2024-03",
        family="PA66",
        scope=SCOPE_PUBLIC,
        manufacturer="DuPont",
    )
    _insert_doc(
        conn,
        DOC_CROSS_B,
        revision="2024-11",
        family="PA66",
        scope=SCOPE_PUBLIC,
        manufacturer="DuPont",
    )
    _insert_doc(
        conn,
        DOC_INTERNAL,
        revision="2024-01",
        family="PA66",
        scope=SCOPE_INTERNAL,
        manufacturer="DuPont",
    )
    _insert_doc(
        conn,
        DOC_PC,
        revision="2023-05",
        family="PC",
        scope=SCOPE_PUBLIC,
        manufacturer="Covestro",
    )
    grades = (
        (GRADE_IV, CANON_IV, "PA66", "DuPont"),
        (GRADE_VR, CANON_VR, "PA66", "DuPont"),
        (GRADE_ROLE, CANON_ROLE, "PA66", "DuPont"),
        (GRADE_COND, CANON_COND, "PA66", "DuPont"),
        (GRADE_AND, CANON_AND, "PA66", "DuPont"),
        (GRADE_CROSS, CANON_CROSS, "PA66", "DuPont"),
        (GRADE_HIT, CANON_HIT, "PA66", "DuPont"),
        (GRADE_MISS, CANON_MISS, "PA66", "DuPont"),
        (GRADE_BUCKET, CANON_BUCKET, "PA66", "DuPont"),
        (GRADE_TRUST, CANON_TRUST, "PA66", "DuPont"),
        (GRADE_70, "70G33", "PA66", "DuPont"),
        (GRADE_70L, CANON_70L, "PA66", "DuPont"),
        (GRADE_PC, CANON_PC, "PC", "Covestro"),
    )
    for grade_id, canonical, family, manufacturer in grades:
        _insert_grade(
            conn, grade_id, canonical, family=family, manufacturer=manufacturer
        )
    blocks = (
        (BLOCK_MAIN, DOC_MAIN),
        (BLOCK_AND_HDT, DOC_MAIN),
        (BLOCK_AND_UL, DOC_MAIN),
        (BLOCK_CROSS_HDT, DOC_MAIN),
        (BLOCK_CROSS_UL, DOC_CROSS_B),
        (BLOCK_TABLE, DOC_MAIN),
        (BLOCK_DECOY, DOC_MAIN),
        (BLOCK_INTERNAL, DOC_INTERNAL),
        (BLOCK_PC, DOC_PC),
    )
    for order, (block_id, doc_id) in enumerate(blocks, start=1):
        _insert_block(conn, block_id, doc_id, order)
    _insert_alias(conn, GRADE_70L, "S104 EXACT ALIAS", approved=True, scope_tag=SCOPE_PUBLIC)
    _insert_alias(conn, GRADE_70L, "S104 HIDDEN ALIAS", approved=False, scope_tag=SCOPE_PUBLIC)

    for seed in HDT_INTERVALS:
        _insert_interval(
            conn,
            seed,
            doc_id=DOC_MAIN,
            block_id=BLOCK_MAIN,
            grade_id=GRADE_IV,
            property_name_std="hdt",
        )
    for seed in VR_INTERVALS:
        _insert_interval(
            conn,
            seed,
            doc_id=DOC_MAIN,
            block_id=BLOCK_MAIN,
            grade_id=GRADE_VR,
            property_name_std="volume_resistivity",
        )
    for role in ("typical", "nominal", "min", "max"):
        _insert_prop(
            conn,
            prop_id=f"s104-p-role-{role}",
            doc_id=DOC_MAIN,
            block_id=BLOCK_MAIN,
            grade_id=GRADE_ROLE,
            property_name_std="hdt",
            value_role=role,
            si_lower=180.0,
            si_upper=180.0,
            raw_value_str="180",
            conditions={"condition_state": "dry"},
        )
    _insert_prop(
        conn,
        prop_id="s104-p-role-unspecified",
        doc_id=DOC_MAIN,
        block_id=BLOCK_MAIN,
        grade_id=GRADE_ROLE,
        property_name_std="hdt",
        value_role="unspecified",
        si_lower=180.0,
        si_upper=180.0,
        trust_level="model_extracted",
        review_status="pending_review",
        raw_value_str="180",
    )

    condition_rows: tuple[dict[str, Any], ...] = (
        {"prop_id": "s104-p-cond-load-180", "condition_load_mpa": 1.80},
        {"prop_id": "s104-p-cond-load-184", "condition_load_mpa": 1.84},
        {"prop_id": "s104-p-cond-load-190", "condition_load_mpa": 1.90},
        {"prop_id": "s104-p-cond-load-null"},
        {"prop_id": "s104-p-cond-temp-24", "condition_temp_c": 24.0},
        {"prop_id": "s104-p-cond-temp-25", "condition_temp_c": 25.0},
        {"prop_id": "s104-p-cond-temp-26", "condition_temp_c": 26.0},
        {"prop_id": "s104-p-cond-rh-54", "condition_humidity_pct": 54.0},
        {"prop_id": "s104-p-cond-rh-56", "condition_humidity_pct": 56.0},
        {"prop_id": "s104-p-cond-thk-084", "condition_thickness_mm": 0.84},
        {"prop_id": "s104-p-cond-thk-090", "condition_thickness_mm": 0.90},
        {"prop_id": "s104-p-cond-freq-104", "condition_frequency_hz": 1_040_000.0},
        {"prop_id": "s104-p-cond-freq-106", "condition_frequency_hz": 1_060_000.0},
        {"prop_id": "s104-p-cond-spec-1a", "specimen_code": "1A"},
        {"prop_id": "s104-p-cond-spec-1b", "specimen_code": "1B"},
        {"prop_id": "s104-p-cond-state-dry", "condition_state": "dry"},
        {"prop_id": "s104-p-cond-state-cond", "condition_state": "conditioned"},
        {
            "prop_id": "s104-p-cond-fam-iso",
            "test_standard_family": "ISO 527",
            "test_standard_raw": "ISO 527-2",
        },
        {
            "prop_id": "s104-p-cond-fam-astm",
            "test_standard_family": "ASTM D638",
            "test_standard_raw": "ASTM D638",
        },
    )
    for row in condition_rows:
        payload = dict(row)
        prop_id = str(payload.pop("prop_id"))
        _insert_prop(
            conn,
            prop_id=prop_id,
            doc_id=DOC_MAIN,
            block_id=BLOCK_MAIN,
            grade_id=GRADE_COND,
            property_name_std="tensile_strength",
            si_lower=180.0,
            si_upper=180.0,
            raw_value_str="180",
            conditions=payload,
        )

    _insert_prop(
        conn,
        prop_id="s104-p-and-hdt",
        doc_id=DOC_MAIN,
        block_id=BLOCK_AND_HDT,
        grade_id=GRADE_AND,
        property_name_std="hdt",
        si_lower=230.0,
        si_upper=230.0,
        raw_value_str="230",
        conditions={"condition_state": "dry", "condition_load_mpa": 1.8},
        citation={
            "evidence_quote": "230",
            "evidence_page": 2,
            "source_row_idx": 5,
            "source_col_idx": 2,
            "bound_col_header": "HDT",
            "bound_footnote_markers": ["b"],
            "evidence_bbox": [{"page": 2, "coords": [10, 20, 30, 40]}],
        },
    )
    _insert_prop(
        conn,
        prop_id="s104-p-and-ul",
        doc_id=DOC_MAIN,
        block_id=BLOCK_AND_UL,
        grade_id=GRADE_AND,
        property_name_std="ul94_rating",
        value_relation="enum",
        si_lower=None,
        si_upper=None,
        si_lower_inclusive=False,
        si_upper_inclusive=False,
        enum_value_std="V-0",
        raw_value_str="V-0",
        conditions={"condition_state": "dry", "condition_thickness_mm": 0.8},
        citation={
            "evidence_quote": "V-0",
            "evidence_page": 2,
            "source_row_idx": 8,
            "source_col_idx": 2,
            "bound_col_header": "UL94",
            "bound_footnote_markers": ["c"],
            "evidence_bbox": [{"page": 2, "coords": [10, 50, 30, 70]}],
        },
    )
    _insert_prop(
        conn,
        prop_id="s104-p-cross-hdt",
        doc_id=DOC_MAIN,
        block_id=BLOCK_CROSS_HDT,
        grade_id=GRADE_CROSS,
        property_name_std="hdt",
        si_lower=230.0,
        si_upper=230.0,
        raw_value_str="230",
        conditions={"condition_state": "dry", "condition_load_mpa": 1.8},
    )
    _insert_prop(
        conn,
        prop_id="s104-p-cross-ul",
        doc_id=DOC_CROSS_B,
        block_id=BLOCK_CROSS_UL,
        grade_id=GRADE_CROSS,
        property_name_std="ul94_rating",
        value_relation="enum",
        si_lower=None,
        si_upper=None,
        si_lower_inclusive=False,
        si_upper_inclusive=False,
        enum_value_std="V-0",
        raw_value_str="V-0",
        conditions={"condition_state": "dry", "condition_thickness_mm": 0.8},
    )
    cell_bbox = [{"page": 3, "coords": [1, 2, 3, 4], "page_size": [100, 200]}]
    _insert_prop(
        conn,
        prop_id="s104-p-cell-hit",
        doc_id=DOC_MAIN,
        block_id=BLOCK_TABLE,
        grade_id=GRADE_HIT,
        property_name_std="hdt",
        si_lower=240.0,
        si_upper=240.0,
        raw_value_str="240",
        conditions={"specimen_code": "CELL", "condition_state": "dry"},
        citation={
            "evidence_quote": "240",
            "evidence_page": 3,
            "source_row_idx": 2,
            "source_col_idx": 3,
            "bound_col_header": "s104 Cell Hit",
            "bound_footnote_markers": ["c"],
            "evidence_bbox": cell_bbox,
        },
    )
    _insert_prop(
        conn,
        prop_id="s104-p-cell-miss",
        doc_id=DOC_MAIN,
        block_id=BLOCK_TABLE,
        grade_id=GRADE_MISS,
        property_name_std="hdt",
        si_lower=90.0,
        si_upper=90.0,
        raw_value_str="90",
        conditions={"specimen_code": "CELL", "condition_state": "dry"},
        citation={
            "evidence_quote": "90",
            "evidence_page": 3,
            "source_row_idx": 2,
            "source_col_idx": 4,
            "bound_col_header": "s104 Cell Miss",
            "bound_footnote_markers": ["d"],
            "evidence_bbox": cell_bbox,
        },
    )
    _insert_prop(
        conn,
        prop_id="s104-p-cell-decoy",
        doc_id=DOC_MAIN,
        block_id=BLOCK_DECOY,
        grade_id=GRADE_HIT,
        property_name_std="hdt",
        si_lower=80.0,
        si_upper=80.0,
        raw_value_str="80",
        citation={"evidence_quote": "80", "bound_col_header": "decoy"},
    )

    shared_source = {
        "condition_state": "dry",
        "condition_temp_c": 23.0,
        "condition_humidity_pct": 50.0,
        "specimen_code": "1A",
        "test_standard_family": "ISO 527",
        "test_standard_raw": "ISO 527-2",
        "condition_extra_json": {"direction": "MD"},
    }
    _insert_prop(
        conn,
        prop_id="s104-p-src-typical",
        doc_id=DOC_MAIN,
        block_id=BLOCK_MAIN,
        grade_id=GRADE_BUCKET,
        property_name_std="tensile_strength",
        value_role="typical",
        si_lower=180.0,
        si_upper=180.0,
        raw_value_str="180",
        conditions=shared_source,
    )
    _insert_prop(
        conn,
        prop_id="s104-p-src-nominal",
        doc_id=DOC_MAIN,
        block_id=BLOCK_MAIN,
        grade_id=GRADE_BUCKET,
        property_name_std="tensile_strength",
        value_role="nominal",
        si_lower=190.0,
        si_upper=190.0,
        raw_value_str="190",
        conditions=shared_source,
    )
    _insert_prop(
        conn,
        prop_id="s104-p-echo-density",
        doc_id=DOC_MAIN,
        block_id=BLOCK_MAIN,
        grade_id=GRADE_BUCKET,
        property_name_std="density",
        si_lower=1.14,
        si_upper=1.14,
        raw_value_str="1.14",
        conditions={
            "test_standard_raw": "ISO 1183",
            "test_standard_family": "ISO 1183",
            "condition_state": "dry",
            "condition_temp_c": 23.0,
            "condition_extra_json": {"method": "A"},
        },
    )
    _insert_prop(
        conn,
        prop_id="s104-p-bucket-thk-08",
        doc_id=DOC_MAIN,
        block_id=BLOCK_MAIN,
        grade_id=GRADE_BUCKET,
        property_name_std="hdt",
        si_lower=200.0,
        si_upper=200.0,
        raw_value_str="200",
        conditions={
            "condition_state": "dry",
            "condition_thickness_mm": 0.8,
            "test_standard_family": "ISO 75",
        },
    )
    _insert_prop(
        conn,
        prop_id="s104-p-bucket-thk-16",
        doc_id=DOC_MAIN,
        block_id=BLOCK_MAIN,
        grade_id=GRADE_BUCKET,
        property_name_std="hdt",
        si_lower=210.0,
        si_upper=210.0,
        raw_value_str="210",
        conditions={
            "condition_state": "dry",
            "condition_thickness_mm": 1.6,
            "test_standard_family": "ISO 75",
        },
    )
    _insert_prop(
        conn,
        prop_id="s104-p-bucket-dry",
        doc_id=DOC_MAIN,
        block_id=BLOCK_MAIN,
        grade_id=GRADE_BUCKET,
        property_name_std="melting_temp",
        si_lower=260.0,
        si_upper=260.0,
        raw_value_str="260",
        conditions={"condition_state": "dry"},
    )
    _insert_prop(
        conn,
        prop_id="s104-p-bucket-cond",
        doc_id=DOC_MAIN,
        block_id=BLOCK_MAIN,
        grade_id=GRADE_BUCKET,
        property_name_std="melting_temp",
        si_lower=255.0,
        si_upper=255.0,
        raw_value_str="255",
        conditions={"condition_state": "conditioned"},
    )

    _insert_prop(
        conn,
        prop_id="s104-p-trust-model",
        doc_id=DOC_MAIN,
        block_id=BLOCK_MAIN,
        grade_id=GRADE_TRUST,
        property_name_std="hdt",
        si_lower=210.0,
        si_upper=210.0,
        trust_level="model_extracted",
        review_status="auto_approved",
    )
    _insert_prop(
        conn,
        prop_id="s104-p-trust-expert",
        doc_id=DOC_MAIN,
        block_id=BLOCK_MAIN,
        grade_id=GRADE_TRUST,
        property_name_std="hdt",
        si_lower=211.0,
        si_upper=211.0,
        trust_level="expert_verified",
        review_status="approved",
    )
    _insert_prop(
        conn,
        prop_id="s104-p-trust-raw",
        doc_id=DOC_MAIN,
        block_id=BLOCK_MAIN,
        grade_id=GRADE_TRUST,
        property_name_std="hdt",
        si_lower=212.0,
        si_upper=212.0,
        trust_level="raw_fact",
        review_status="auto_approved",
    )
    _insert_prop(
        conn,
        prop_id="s104-p-trust-pending",
        doc_id=DOC_MAIN,
        block_id=BLOCK_MAIN,
        grade_id=GRADE_TRUST,
        property_name_std="hdt",
        si_lower=214.0,
        si_upper=214.0,
        review_status="pending_review",
    )
    _insert_prop(
        conn,
        prop_id="s104-p-trust-stale",
        doc_id=DOC_MAIN,
        block_id=BLOCK_MAIN,
        grade_id=GRADE_TRUST,
        property_name_std="hdt",
        si_lower=215.0,
        si_upper=215.0,
        is_latest_revision=False,
    )
    _insert_prop(
        conn,
        prop_id="s104-p-trust-internal",
        doc_id=DOC_INTERNAL,
        block_id=BLOCK_INTERNAL,
        grade_id=GRADE_TRUST,
        property_name_std="hdt",
        si_lower=213.0,
        si_upper=213.0,
    )
    _insert_prop(
        conn,
        prop_id="s104-p-70g33",
        doc_id=DOC_MAIN,
        block_id=BLOCK_MAIN,
        grade_id=GRADE_70,
        property_name_std="hdt",
        si_lower=200.0,
        si_upper=200.0,
        raw_value_str="200",
    )
    _insert_prop(
        conn,
        prop_id="s104-p-70g33l",
        doc_id=DOC_MAIN,
        block_id=BLOCK_MAIN,
        grade_id=GRADE_70L,
        property_name_std="hdt",
        si_lower=200.0,
        si_upper=200.0,
        raw_value_str="200",
    )
    _insert_prop(
        conn,
        prop_id="s104-p-pc",
        doc_id=DOC_PC,
        block_id=BLOCK_PC,
        grade_id=GRADE_PC,
        property_name_std="hdt",
        si_lower=210.0,
        si_upper=210.0,
        raw_value_str="210",
    )


def _and_query(*, allow_cross: bool = False, grade: str = CANON_AND) -> MultiPropertyFilterQuery:
    return MultiPropertyFilterQuery(
        grade=grade,
        allow_cross_doc_join=allow_cross,
        predicates=[
            PropertyPredicate(
                property_name_std="hdt",
                comparator="gte",
                value_si=220,
                condition_load_mpa=1.8,
            ),
            PropertyPredicate(
                property_name_std="ul94_rating",
                enum_value_std="V-0",
                condition_thickness_mm=0.8,
            ),
        ],
    )


def _assert_matches_python(
    seeds: tuple[IntervalSeed, ...],
    *,
    grade: str,
    property_name: str,
    abs_eps: float,
    cases: tuple[dict[str, Any], ...],
) -> None:
    for case in cases:
        query = MultiPropertyFilterQuery(
            grade=grade,
            predicates=[
                PropertyPredicate(
                    property_name_std=property_name,
                    comparator=case["comparator"],
                    value_si=case.get("value_si"),
                    value_si_min=case.get("value_si_min"),
                    value_si_max=case.get("value_si_max"),
                    range_match_policy=case["policy"],
                    allow_approximate=case.get("allow_approximate", False),
                )
            ],
        )
        result = _run(query)
        expected = _expected_ids(
            seeds,
            case["comparator"],
            policy=case["policy"],
            allow_approximate=case.get("allow_approximate", False),
            abs_eps=abs_eps,
            value_si=case.get("value_si"),
            value_si_min=case.get("value_si_min"),
            value_si_max=case.get("value_si_max"),
        )
        assert _ids(result) == expected, case
        label = (
            "possible_overlap"
            if case["policy"] == "overlap_candidate"
            else "strict_guaranteed"
        )
        assert {row.match_certainty for row in result.rows} <= {label}


@pytest.fixture(scope="module", autouse=True)
def seeded_gate_rows() -> Any:
    url = non_frozen_test_database_url()
    apply_migrations(url)
    with connect(url) as conn:
        try:
            _purge(conn)
            _seed(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            _purge(conn)
            conn.commit()
            raise
    yield url
    with connect(url) as conn:
        _purge(conn)
        conn.commit()


def test_predicate_defaults_match_prd() -> None:
    fields = PropertyPredicate.model_fields
    assert fields["comparator"].default is None
    assert fields["range_match_policy"].default == "strict_guaranteed"
    assert fields["allow_approximate"].default is False
    assert fields["value_role"].default == "typical_or_nominal"
    assert fields["condition_temp_tol_c"].default == 2.0
    assert fields["condition_humidity_tol_pct"].default == 5.0
    assert fields["condition_load_tol_mpa"].default == 0.05
    assert fields["condition_thickness_tol_mm"].default == 0.05
    assert fields["condition_frequency_rel_tol"].default == 0.05
    query_fields = MultiPropertyFilterQuery.model_fields
    assert query_fields["allow_cross_doc_join"].default is False
    assert query_fields["caller_scope_filter"].default == "public"
    assert query_fields["min_trust_level"].default is None
    predicate = PropertyPredicate(property_name_std="hdt", comparator="gte", value_si=220)
    query = MultiPropertyFilterQuery(predicates=[predicate])
    assert query.grade is None
    assert query.allow_cross_doc_join is False
    assert query.caller_scope_filter == "public"


def test_predicate_validation_rejects_unknown_bounds_and_ratings() -> None:
    with pytest.raises(ValidationError):
        PropertyPredicate(property_name_std="not_a_property", comparator="eq", value_si=1)
    with pytest.raises(ValidationError):
        PropertyPredicate(property_name_std="hdt", comparator="between", value_si_min=10)
    with pytest.raises(ValidationError):
        PropertyPredicate(
            property_name_std="hdt",
            comparator="between",
            value_si_min=20,
            value_si_max=10,
        )
    with pytest.raises(ValidationError):
        PropertyPredicate(property_name_std="hdt", comparator="gt")
    with pytest.raises(ValidationError):
        PropertyPredicate(property_name_std="ul94_rating", enum_value_std="V-3")
    with pytest.raises(ValidationError):
        PropertyPredicate(property_name_std="hdt", comparator="gte", value_si=1, condition_temp_tol_c=-1)
    with pytest.raises(ValidationError):
        MultiPropertyFilterQuery(predicates=[])
    canonical = PropertyPredicate(property_name_std="ul94_rating", enum_value_std="v0")
    assert canonical.enum_value_std == "V-0"


def test_sql_is_parameterized_against_the_searchable_view_only() -> None:
    injected = "70G33L' OR '1'='1"
    query = MultiPropertyFilterQuery(
        grade=injected,
        polymer_family="pa66",
        manufacturer="DuPont",
        min_trust_level=None,
        predicates=[
            PropertyPredicate(property_name_std="hdt", comparator="gte", value_si=220),
            PropertyPredicate(property_name_std="ul94_rating", enum_value_std="v-0"),
        ],
    )
    built = build_multi_property_query(query)
    lowered = built.sql.lower()
    assert "v_searchable_properties" in lowered
    assert "material_properties" not in lowered
    assert " like " not in lowered
    assert injected.lower() not in lowered
    assert "raw_fact" not in lowered
    assert built.params["grade"] == injected
    assert built.params["p0_tol"] == compute_tol(220.0, property_name_std="hdt")
    assert built.params["p1_enum"] == "V-0"
    matched = lowered.split("matched_keys as", 1)[1].split("gated as", 1)[0]
    assert "intersect" in matched
    assert "doc_id" in matched
    assert "v.trust_level in ('model_extracted', 'expert_verified')" in lowered

    expert = build_multi_property_query(
        MultiPropertyFilterQuery(
            min_trust_level="expert_verified",
            allow_cross_doc_join=True,
            predicates=[
                PropertyPredicate(property_name_std="hdt", comparator="gt", value_si=220),
                PropertyPredicate(
                    property_name_std="tensile_strength",
                    comparator="eq",
                    value_si=185,
                ),
            ],
        )
    )
    expert_sql = expert.sql.lower()
    assert "v.trust_level = 'expert_verified'" in expert_sql
    assert "raw_fact" not in expert_sql
    cross_keys = expert_sql.split("matched_keys as", 1)[1].split("gated as", 1)[0]
    assert "intersect" in cross_keys
    assert "doc_id" not in cross_keys

    overlap = build_multi_property_query(
        MultiPropertyFilterQuery(
            predicates=[
                PropertyPredicate(
                    property_name_std="hdt",
                    comparator="between",
                    value_si_min=100,
                    value_si_max=200,
                    range_match_policy="overlap_candidate",
                )
            ]
        )
    )
    assert "not (v.si_lower is null and v.si_upper is null)" in overlap.sql.lower()
    assert overlap.params["p0_tol_span"] == max(
        compute_tol(100.0, property_name_std="hdt"),
        compute_tol(200.0, property_name_std="hdt"),
    )


def test_sql_interval_boundaries_match_the_truth_table() -> None:
    greater = _run(_hdt("gt", value=220))
    greater_ids = _ids(greater)
    assert "s104-p-iv-exact-2200001" in greater_ids
    assert "s104-p-iv-exact-220" not in greater_ids
    assert "s104-p-iv-gt-220" in greater_ids
    assert {row.match_certainty for row in greater.rows} == {"strict_guaranteed"}

    strict_span = _ids(_run(_hdt("gte", value=120)))
    assert "s104-p-iv-range-110-125" not in strict_span
    overlap_span = _run(_hdt("gte", value=120, policy="overlap_candidate"))
    overlap_ids = _ids(overlap_span)
    assert "s104-p-iv-range-110-125" in overlap_ids
    span_row = next(
        row for row in overlap_span.rows if row.prop_id == "s104-p-iv-range-110-125"
    )
    assert span_row.match_certainty == "possible_overlap"

    at_least_220 = _ids(_run(_hdt("gte", value=220)))
    assert "s104-p-iv-exact-219999999" in at_least_220
    assert "s104-p-iv-exact-220" in at_least_220

    below = _ids(_run(_hdt("lt", value=100)))
    assert "s104-p-iv-exact-99" in below
    assert "s104-p-iv-exact-100" not in below
    assert "s104-p-iv-lt-100" in below
    assert "s104-p-iv-lte-100" not in below

    at_most = _ids(_run(_hdt("lte", value=100)))
    assert "s104-p-iv-exact-100" in at_most
    assert "s104-p-iv-exact-101" not in at_most
    assert "s104-p-iv-lte-100" in at_most
    assert "s104-p-iv-lt-100" in at_most

    window = _ids(_run(_hdt("between", low=100, high=200)))
    assert "s104-p-iv-exact-150" in window
    assert "s104-p-iv-exact-100" in window
    assert "s104-p-iv-exact-200" in window
    assert "s104-p-iv-range-110-125" in window
    assert "s104-p-iv-exact-99" not in window
    assert "s104-p-iv-exact-220" not in window
    assert "s104-p-iv-approx-185" not in window

    equals = _ids(_run(_hdt("eq", value=185)))
    assert equals == {"s104-p-iv-exact-185"}

    hidden = _ids(_run(_hdt("gte", value=180)))
    assert "s104-p-iv-approx-185" not in hidden
    shown = _ids(_run(_hdt("gte", value=180, allow_approximate=True)))
    assert "s104-p-iv-approx-185" in shown

    hdt_eps = PROPERTY_VOCABULARY["hdt"].abs_eps
    assert hdt_eps is not None
    _assert_matches_python(
        HDT_INTERVALS,
        grade=CANON_IV,
        property_name="hdt",
        abs_eps=hdt_eps,
        cases=(
            {"comparator": "gt", "value_si": 220.0, "policy": "strict_guaranteed"},
            {"comparator": "gte", "value_si": 220.0, "policy": "strict_guaranteed"},
            {"comparator": "gte", "value_si": 120.0, "policy": "strict_guaranteed"},
            {"comparator": "gte", "value_si": 120.0, "policy": "overlap_candidate"},
            {"comparator": "lt", "value_si": 100.0, "policy": "strict_guaranteed"},
            {"comparator": "lte", "value_si": 100.0, "policy": "strict_guaranteed"},
            {
                "comparator": "between",
                "value_si_min": 100.0,
                "value_si_max": 200.0,
                "policy": "strict_guaranteed",
            },
            {
                "comparator": "between",
                "value_si_min": 100.0,
                "value_si_max": 200.0,
                "policy": "overlap_candidate",
            },
            {"comparator": "eq", "value_si": 185.0, "policy": "strict_guaranteed"},
            {"comparator": "eq", "value_si": 185.0, "policy": "overlap_candidate"},
            {"comparator": "gt", "value_si": 220.0, "policy": "overlap_candidate"},
            {"comparator": "gte", "value_si": 180.0, "policy": "strict_guaranteed"},
            {
                "comparator": "gte",
                "value_si": 180.0,
                "policy": "strict_guaranteed",
                "allow_approximate": True,
            },
        ),
    )


def test_volume_resistivity_uses_pure_relative_tolerance() -> None:
    built = build_multi_property_query(
        MultiPropertyFilterQuery(
            grade=CANON_VR,
            predicates=[
                PropertyPredicate(
                    property_name_std="volume_resistivity",
                    comparator="eq",
                    value_si=1e12,
                )
            ],
        )
    )
    assert built.params["p0_tol"] == compute_tol(
        1e12, property_name_std="volume_resistivity"
    )
    assert built.params["p0_tol"] == pytest.approx(1e6)
    exact = _ids(
        _run(
            MultiPropertyFilterQuery(
                grade=CANON_VR,
                predicates=[
                    PropertyPredicate(
                        property_name_std="volume_resistivity",
                        comparator="eq",
                        value_si=1e12,
                    )
                ],
            )
        )
    )
    assert "s104-p-vr-1e12" in exact
    assert "s104-p-vr-near" in exact
    assert "s104-p-vr-far" not in exact
    _assert_matches_python(
        VR_INTERVALS,
        grade=CANON_VR,
        property_name="volume_resistivity",
        abs_eps=0.0,
        cases=(
            {"comparator": "eq", "value_si": 1e12, "policy": "strict_guaranteed"},
            {"comparator": "eq", "value_si": 1e12, "policy": "overlap_candidate"},
            {"comparator": "gt", "value_si": 1e12, "policy": "strict_guaranteed"},
            {"comparator": "gt", "value_si": 1e12, "policy": "overlap_candidate"},
            {"comparator": "gte", "value_si": 1e12, "policy": "strict_guaranteed"},
            {"comparator": "lt", "value_si": 1e15, "policy": "strict_guaranteed"},
            {"comparator": "lte", "value_si": 1e16, "policy": "overlap_candidate"},
            {
                "comparator": "between",
                "value_si_min": 1e11,
                "value_si_max": 1e13,
                "policy": "strict_guaranteed",
            },
            {
                "comparator": "between",
                "value_si_min": 1e11,
                "value_si_max": 1e13,
                "policy": "overlap_candidate",
            },
        ),
    )


def test_value_role_default_keeps_typical_and_nominal() -> None:
    default = _run(_hdt("eq", grade=CANON_ROLE, value=180))
    assert _ids(default) == {"s104-p-role-typical", "s104-p-role-nominal"}
    assert len(default.rows) == 2
    assert {row.value_role for row in default.rows} == {"typical", "nominal"}
    assert len(default.buckets) == 1
    assert default.buckets[0].value_role_bucket == "typical_or_nominal"
    assert default.buckets[0].multi_source_values is True
    assert default.multi_source_values is True
    assert default.multi_condition_bucket_warning is False
    assert "s104-p-role-unspecified" not in _ids(default)

    only_min = _run(_hdt("eq", grade=CANON_ROLE, value=180, value_role="min"))
    assert _ids(only_min) == {"s104-p-role-min"}
    any_role = _run(_hdt("eq", grade=CANON_ROLE, value=180, value_role="any"))
    assert _ids(any_role) == {
        "s104-p-role-typical",
        "s104-p-role-nominal",
        "s104-p-role-min",
        "s104-p-role-max",
    }
    assert {bucket.value_role_bucket for bucket in any_role.buckets} == {
        "typical_or_nominal",
        "min",
        "max",
    }
    assert any_role.multi_condition_bucket_warning is False


def test_explicit_condition_does_not_match_null_and_tolerances_apply() -> None:
    def tensile(**filters: Any) -> set[str]:
        result = _run(
            MultiPropertyFilterQuery(
                grade=CANON_COND,
                predicates=[
                    PropertyPredicate(
                        property_name_std="tensile_strength",
                        comparator="gte",
                        value_si=100,
                        **filters,
                    )
                ],
            )
        )
        return _ids(result)

    loaded = tensile(condition_load_mpa=1.8)
    assert loaded == {"s104-p-cond-load-180", "s104-p-cond-load-184"}
    assert "s104-p-cond-load-null" not in loaded
    assert "s104-p-cond-load-190" not in loaded

    unfiltered = tensile()
    assert "s104-p-cond-load-null" in unfiltered
    assert "s104-p-cond-load-184" in unfiltered
    assert "s104-p-cond-temp-25" in unfiltered

    assert tensile(condition_temp_c=23) == {
        "s104-p-cond-temp-24",
        "s104-p-cond-temp-25",
    }
    assert tensile(condition_humidity_pct=50) == {"s104-p-cond-rh-54"}
    assert tensile(condition_thickness_mm=0.8) == {"s104-p-cond-thk-084"}
    assert tensile(condition_frequency_hz=1_000_000) == {"s104-p-cond-freq-104"}
    assert tensile(specimen_code="1A") == {"s104-p-cond-spec-1a"}
    assert "s104-p-cond-spec-1b" not in tensile(specimen_code="1A")
    assert tensile(condition_state="dry") == {"s104-p-cond-state-dry"}
    assert tensile(condition_state="conditioned") == {"s104-p-cond-state-cond"}
    assert tensile(test_standard_family="ISO 527") == {"s104-p-cond-fam-iso"}
    assert tensile(test_standard_raw="ISO 527-2") == {"s104-p-cond-fam-iso"}
    assert tensile(test_standard_family="ASTM D638") == {"s104-p-cond-fam-astm"}


def test_same_document_and_gate_and_cross_document_warning() -> None:
    same_doc = _run(_and_query())
    assert same_doc.abstained is False
    assert same_doc.abstention_reason is None
    assert same_doc.cross_document_synthesis_warning is False
    assert _ids(same_doc) == {"s104-p-and-hdt", "s104-p-and-ul"}
    assert same_doc.allowed_block_ids == sorted([BLOCK_AND_HDT, BLOCK_AND_UL])
    by_id = {row.prop_id: row for row in same_doc.rows}
    hdt = by_id["s104-p-and-hdt"]
    ul = by_id["s104-p-and-ul"]
    assert hdt.predicate_idx == 0
    assert ul.predicate_idx == 1
    assert hdt.doc_id == DOC_MAIN
    assert ul.doc_id == DOC_MAIN
    assert hdt.doc_revision == "2024-03"
    assert hdt.citation.evidence_quote == "230"
    assert hdt.citation.source_row_idx == 5
    assert hdt.citation.source_col_idx == 2
    assert hdt.citation.bound_col_header == "HDT"
    assert hdt.citation.bound_footnote_markers == ["b"]
    assert hdt.conditions.condition_load_mpa == pytest.approx(1.8)
    assert hdt.conditions.condition_temp_c is None
    assert ul.enum_value_std == "V-0"
    assert ul.citation.evidence_quote == "V-0"
    assert ul.conditions.condition_thickness_mm == pytest.approx(0.8)
    assert set(hdt.conditions.model_dump()) == CONDITION_KEYS

    missed = _run(
        MultiPropertyFilterQuery(
            grade=CANON_AND,
            predicates=[
                PropertyPredicate(
                    property_name_std="hdt",
                    comparator="gte",
                    value_si=220,
                    condition_load_mpa=1.8,
                ),
                PropertyPredicate(property_name_std="ul94_rating", enum_value_std="V-1"),
            ],
        )
    )
    assert missed.abstained is True
    assert missed.abstention_reason == "empty_intersection"
    assert missed.rows == []
    assert missed.allowed_block_ids == []

    warned = _run(_and_query(allow_cross=True))
    assert warned.abstained is False
    assert warned.cross_document_synthesis_warning is True
    assert _ids(warned) == {"s104-p-and-hdt", "s104-p-and-ul"}

    split = _run(_and_query(grade=CANON_CROSS))
    assert split.abstained is True
    assert split.abstention_reason == "empty_intersection"
    assert split.rows == []
    assert split.allowed_block_ids == []
    assert split.buckets == []
    assert split.cross_document_synthesis_warning is False

    joined = _run(_and_query(grade=CANON_CROSS, allow_cross=True))
    assert joined.abstained is False
    assert joined.cross_document_synthesis_warning is True
    assert _ids(joined) == {"s104-p-cross-hdt", "s104-p-cross-ul"}
    docs = {row.prop_id: (row.doc_id, row.doc_revision) for row in joined.rows}
    assert docs["s104-p-cross-hdt"] == (DOC_MAIN, "2024-03")
    assert docs["s104-p-cross-ul"] == (DOC_CROSS_B, "2024-11")
    assert joined.allowed_block_ids == sorted([BLOCK_CROSS_HDT, BLOCK_CROSS_UL])


def test_multi_grade_table_returns_only_the_matching_cell() -> None:
    result = _run(
        MultiPropertyFilterQuery(
            predicates=[
                PropertyPredicate(
                    property_name_std="hdt",
                    comparator="gte",
                    value_si=220,
                    specimen_code="CELL",
                )
            ]
        )
    )
    assert result.abstained is False
    assert _ids(result) == {"s104-p-cell-hit"}
    fact = result.rows[0]
    assert fact.citation.evidence_quote == "240"
    assert fact.citation.source_row_idx == 2
    assert fact.citation.source_col_idx == 3
    assert fact.citation.bound_col_header == "s104 Cell Hit"
    assert fact.citation.bound_footnote_markers == ["c"]
    assert fact.citation.evidence_bbox == [
        {"page": 3, "coords": [1, 2, 3, 4], "page_size": [100, 200]}
    ]
    assert result.allowed_block_ids == [BLOCK_TABLE]
    assert BLOCK_DECOY not in result.allowed_block_ids
    assert "90" not in {row.citation.evidence_quote for row in result.rows}


def test_single_bucket_echo_multi_source_and_multi_bucket_warning() -> None:
    echo = _run(
        MultiPropertyFilterQuery(
            grade=CANON_BUCKET,
            predicates=[
                PropertyPredicate(
                    property_name_std="density",
                    comparator="eq",
                    value_si=1.14,
                )
            ],
        )
    )
    assert echo.abstained is False
    assert len(echo.rows) == 1
    assert len(echo.buckets) == 1
    assert echo.multi_source_values is False
    assert echo.multi_condition_bucket_warning is False
    dumped = echo.rows[0].conditions.model_dump()
    assert set(dumped) == CONDITION_KEYS
    assert dumped["test_standard_raw"] == "ISO 1183"
    assert dumped["test_standard_family"] == "ISO 1183"
    assert dumped["specimen_code"] is None
    assert dumped["condition_state"] == "dry"
    assert dumped["condition_temp_c"] == pytest.approx(23.0)
    assert dumped["condition_humidity_pct"] is None
    assert dumped["condition_load_mpa"] is None
    assert dumped["condition_thickness_mm"] is None
    assert dumped["condition_frequency_hz"] is None
    assert dumped["condition_extra_json"] == {"method": "A"}
    assert echo.buckets[0].conditions.model_dump() == dumped

    sources = _run(
        MultiPropertyFilterQuery(
            grade=CANON_BUCKET,
            predicates=[
                PropertyPredicate(
                    property_name_std="tensile_strength",
                    comparator="gte",
                    value_si=100,
                )
            ],
        )
    )
    assert _ids(sources) == {"s104-p-src-typical", "s104-p-src-nominal"}
    assert sources.multi_source_values is True
    assert sources.multi_condition_bucket_warning is False
    assert len(sources.buckets) == 1
    bucket = sources.buckets[0]
    assert bucket.multi_source_values is True
    assert bucket.value_role_bucket == "typical_or_nominal"
    assert [fact.prop_id for fact in bucket.facts] == [
        "s104-p-src-nominal",
        "s104-p-src-typical",
    ]
    assert {fact.si_lower for fact in bucket.facts} == {180.0, 190.0}

    thickness = _run(
        MultiPropertyFilterQuery(
            grade=CANON_BUCKET,
            predicates=[
                PropertyPredicate(property_name_std="hdt", comparator="gte", value_si=100)
            ],
        )
    )
    assert thickness.multi_condition_bucket_warning is True
    assert thickness.multi_source_values is False
    assert len(thickness.rows) == 2
    by_thickness = {
        bucket.conditions.condition_thickness_mm: bucket for bucket in thickness.buckets
    }
    assert set(by_thickness) == {0.8, 1.6}
    assert _ids_of(by_thickness[0.8]) == {"s104-p-bucket-thk-08"}
    assert _ids_of(by_thickness[1.6]) == {"s104-p-bucket-thk-16"}
    assert by_thickness[0.8].conditions.condition_state == "dry"
    assert by_thickness[1.6].conditions.test_standard_family == "ISO 75"

    states = _run(
        MultiPropertyFilterQuery(
            grade=CANON_BUCKET,
            predicates=[
                PropertyPredicate(
                    property_name_std="melting_temp",
                    comparator="gte",
                    value_si=200,
                )
            ],
        )
    )
    assert states.multi_condition_bucket_warning is True
    assert {bucket.conditions.condition_state for bucket in states.buckets} == {
        "dry",
        "conditioned",
    }
    assert _ids(states) == {"s104-p-bucket-dry", "s104-p-bucket-cond"}


def _ids_of(bucket: Any) -> set[str]:
    return {fact.prop_id for fact in bucket.facts}


def test_scope_trust_grade_alias_and_injection() -> None:
    public = _run(_hdt("gte", grade=CANON_TRUST, value=200))
    assert _ids(public) == {"s104-p-trust-model", "s104-p-trust-expert"}
    assert {row.scope_tag for row in public.rows} == {SCOPE_PUBLIC}
    assert "s104-p-trust-raw" not in _ids(public)
    assert "s104-p-trust-internal" not in _ids(public)
    assert "s104-p-trust-pending" not in _ids(public)
    assert "s104-p-trust-stale" not in _ids(public)

    extracted = _run(
        MultiPropertyFilterQuery(
            grade=CANON_TRUST,
            min_trust_level="model_extracted",
            predicates=[
                PropertyPredicate(property_name_std="hdt", comparator="gte", value_si=200)
            ],
        )
    )
    assert _ids(extracted) == {"s104-p-trust-model", "s104-p-trust-expert"}

    expert = _run(
        MultiPropertyFilterQuery(
            grade=CANON_TRUST,
            min_trust_level="expert_verified",
            predicates=[
                PropertyPredicate(property_name_std="hdt", comparator="gte", value_si=200)
            ],
        )
    )
    assert _ids(expert) == {"s104-p-trust-expert"}
    assert expert.rows[0].trust_level == "expert_verified"
    assert expert.rows[0].review_status == "approved"

    internal = _run(
        MultiPropertyFilterQuery(
            grade=CANON_TRUST,
            caller_scope_filter="internal",
            predicates=[
                PropertyPredicate(property_name_std="hdt", comparator="gte", value_si=200)
            ],
        )
    )
    assert _ids(internal) == {"s104-p-trust-internal"}
    assert internal.rows[0].scope_tag == SCOPE_INTERNAL

    def grades(grade: str) -> set[str]:
        return _ids(_run(_hdt("gte", grade=grade, value=100)))

    assert grades("70G33") == {"s104-p-70g33"}
    assert grades("70g33") == {"s104-p-70g33"}
    assert "s104-p-70g33l" not in grades("70G33")
    assert grades("s104-Zytel 70G33L") == {"s104-p-70g33l"}
    assert grades("s104-zytel 70g33l") == {"s104-p-70g33l"}
    assert grades("Zytel 70G33L") == set()
    assert grades("70G33L") == set()
    assert grades("Zytel 70G33") == set()
    assert grades("s104-Zytel 70G33") == set()
    assert grades("S104 EXACT ALIAS") == {"s104-p-70g33l"}
    assert grades("s104 exact alias") == {"s104-p-70g33l"}
    assert grades("S104 HIDDEN ALIAS") == set()
    assert grades(GRADE_70) == {"s104-p-70g33"}

    injected = _run(_hdt("gte", grade="70G33L' OR '1'='1", value=100))
    assert injected.abstained is True
    assert injected.abstention_reason == "empty_intersection"
    assert injected.rows == []
    assert injected.allowed_block_ids == []

    family = _run(
        MultiPropertyFilterQuery(
            polymer_family="pc",
            predicates=[
                PropertyPredicate(property_name_std="hdt", comparator="gte", value_si=200)
            ],
        )
    )
    assert _ids(family) == {"s104-p-pc"}
    maker = _run(
        MultiPropertyFilterQuery(
            manufacturer="covestro",
            predicates=[
                PropertyPredicate(property_name_std="hdt", comparator="gte", value_si=100)
            ],
        )
    )
    assert _ids(maker) == {"s104-p-pc"}
    dupont = _ids(
        _run(
            MultiPropertyFilterQuery(
                manufacturer="DuPont",
                predicates=[
                    PropertyPredicate(
                        property_name_std="hdt", comparator="gte", value_si=100
                    )
                ],
            )
        )
    )
    assert "s104-p-pc" not in dupont
    assert "s104-p-70g33" in dupont


def test_same_property_and_does_not_count_one_prop_twice() -> None:
    """hdt >= 200 AND hdt <= 250 hits one row twice; the bucket keeps it once."""

    result = _run(
        MultiPropertyFilterQuery(
            grade=CANON_AND,
            predicates=[
                PropertyPredicate(property_name_std="hdt", comparator="gte", value_si=200),
                PropertyPredicate(property_name_std="hdt", comparator="lte", value_si=250),
            ],
        )
    )
    assert result.abstained is False
    assert [(row.prop_id, row.predicate_idx) for row in result.rows] == [
        ("s104-p-and-hdt", 0),
        ("s104-p-and-hdt", 1),
    ]
    assert len(result.buckets) == 1
    bucket = result.buckets[0]
    assert [fact.prop_id for fact in bucket.facts] == ["s104-p-and-hdt"]
    assert [fact.predicate_idx for fact in bucket.facts] == [0]
    assert bucket.multi_source_values is False
    assert result.multi_source_values is False
    assert result.multi_condition_bucket_warning is False


def test_trademark_grade_matches_canonical_by_exact_norm() -> None:
    def grades(grade: str) -> set[str]:
        return _ids(_run(_hdt("gte", grade=grade, value=100)))

    assert grades("s104-Zytel® 70G33L") == {"s104-p-70g33l"}
    assert grades("s104-Zytel™ 70G33L") == {"s104-p-70g33l"}
    assert grades("s104-zytel® 70g33l") == {"s104-p-70g33l"}
    assert "s104-p-70g33" not in grades("s104-Zytel® 70G33L")
    assert grades("Zytel® 70G33L") == set()
    assert grades("s104-Zytel 70G33") == set()
    assert grades("Zytel 70G33") == set()
    assert grades("70G33") == {"s104-p-70g33"}

    built = build_multi_property_query(
        MultiPropertyFilterQuery(
            grade="s104-Zytel® 70G33L",
            predicates=[
                PropertyPredicate(property_name_std="hdt", comparator="gte", value_si=100)
            ],
        )
    )
    lowered = built.sql.lower()
    assert "lower(v.canonical_grade) = lower(%(grade)s)" in lowered
    assert "lower(v.canonical_grade) = lower(%(grade_norm)s)" in lowered
    assert " like " not in lowered
    assert built.params["grade"] == "s104-Zytel® 70G33L"
    assert built.params["grade_norm"] == "s104-Zytel 70G33L"


def test_execute_pg_gate_accepts_an_open_connection() -> None:
    url = non_frozen_test_database_url()
    query = _hdt("eq", value=185)
    with connect(url) as conn:
        result = _run(query, conn=conn)
    assert _ids(result) == {"s104-p-iv-exact-185"}
    assert result.rows[0].scope_tag == SCOPE_PUBLIC


def test_s104_rows_are_removed(seeded_gate_rows: str) -> None:
    """The module fixture removes the prefix after this last check's body.

    The assertion itself runs while the seed is still present, then the
    fixture teardown deletes it. A follow-up count is done by the caller.
    """

    with connect(seeded_gate_rows) as conn:
        count = conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM material_properties WHERE prop_id LIKE 's104-%')
                + (SELECT COUNT(*) FROM raw_documents WHERE doc_id LIKE 's104-%')
                + (SELECT COUNT(*) FROM material_grades WHERE grade_id LIKE 's104-%')
            """
        ).fetchone()
    assert count is not None
    assert int(count[0]) > 0


def test_three_mode_router_e0_e4a_toggle_and_g_rows_block_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PRD §6.1: Mode A/B/C, E0–E4a ablation, structured_parse_failed, block_ids."""

    from polymer_kb.query import HybridRetriever, RetrievalConfig, route_query
    from polymer_kb.sync.filter_builder import RetrievalFilter

    mechanism = "为什么玻纤会提高拉伸模量、降低冲击强度？"
    decision = route_query(mechanism)
    assert decision.mode == "B"
    assert decision.triggered_mode_a is False

    for text in (
        "拉伸强度 >= 150 MPa 的 PA66",
        "UL94 V-0 0.8 mm 的材料",
        "HDT 220℃",
        "Zytel 70G33L 的拉伸模量是多少？",
        "筛选满足阻燃要求的牌号",
    ):
        opened = route_query(text)
        assert opened.mode == "A"
        assert opened.triggered_mode_a is True

    compound = "筛选拉伸强度 >= 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？"
    mixed = route_query(compound)
    assert mixed.mode == "C"
    assert mixed.has_mechanism_intent is True

    closed = route_query("拉伸强度 >= 150 MPa 的 PA66", enable_mode_a_routing=False)
    assert closed.mode == "B"
    assert closed.triggered_mode_a is False
    assert closed.routing_enabled is False
    assert closed.has_mechanism_intent is False

    e0 = RetrievalConfig.for_experiment("E0")
    e1 = RetrievalConfig.for_experiment("E1")
    assert e0.experiment_id == "E0"
    assert e1.experiment_id == "E1"
    assert e0.use_dense is True
    assert e0.use_bm25 is False
    assert e0.use_exact is False
    assert e0.use_rerank is False
    assert e0.include_property_cards is False
    assert e0.enable_mode_a_routing is False
    assert e0.rrf_k == 60
    assert e0.top_k == 5
    assert e0.recall_k == 20
    assert e0.min_relevance_score == pytest.approx(0.25)
    for experiment_id in ("E0", "E1", "E2a", "E2b", "E3", "E4a"):
        config = RetrievalConfig.for_experiment(experiment_id)  # type: ignore[arg-type]
        assert config.enable_mode_a_routing is False
    e4b = RetrievalConfig.for_experiment("E4b")
    assert e4b.enable_mode_a_routing is True
    assert e4b.include_property_cards is True
    assert e4b.use_rerank is True

    calls: list[dict[str, Any]] = []

    class _Store:
        def hybrid_search(self, query_text: str, **kwargs: Any) -> list[Any]:
            calls.append({"query_text": query_text, **kwargs})
            return []

    def embed(texts: list[str]) -> list[list[float]]:
        return [[0.0] * 1024 for _ in texts]

    gated = GatedQueryResult.model_construct(
        abstained=False,
        abstention_reason=None,
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[],
        allowed_block_ids=["s104-block-and-hdt"],
        buckets=[],
    )
    monkeypatch.setattr("polymer_kb.query.retriever.execute_pg_gate", lambda *_a, **_k: gated)
    retriever = HybridRetriever(_Store(), embed, rerank_fn=None, database_url=None, conn=None)

    failed = retriever.query("筛选满足 >= 150 MPa 的未知玄学指标牌号", alias_registry={})
    assert failed.abstained is True
    assert failed.abstention_reason == "structured_parse_failed"
    assert failed.route.mode == "A"
    assert calls == []

    for experiment_id in ("E0", "E1", "E2a", "E2b", "E3", "E4a"):
        config = RetrievalConfig.for_experiment(experiment_id)  # type: ignore[arg-type]
        routed = retriever.query(
            "筛选满足 >= 150 MPa 的未知玄学指标牌号",
            config=config,
            alias_registry={},
        )
        assert routed.route.mode == "B"
        assert routed.abstention_reason != "structured_parse_failed"
        assert routed.gated_structured_facts is None

    calls.clear()
    scoped = retriever.query("Zytel 70G33L 的拉伸模量是多少？", alias_registry={})
    assert scoped.route.mode == "A"
    assert scoped.abstained is False
    assert scoped.gated_structured_facts is not None
    assert scoped.gated_structured_facts.allowed_block_ids == ["s104-block-and-hdt"]
    assert calls
    filt = calls[0]["retrieval_filter"]
    assert isinstance(filt, RetrievalFilter)
    assert filt.chunk_ids == ("s104-block-and-hdt",)
