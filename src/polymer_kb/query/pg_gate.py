"""Execute the parameterized hard gate and assemble the structured result.

An empty intersection abstains immediately. Fact rows, citations, and
condition echoes are copied from the gated SQL rows only.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

from psycopg.rows import dict_row

from polymer_kb.contracts.authority import AUTHORITY_TIER_RANK, derive_authority_tier
from polymer_kb.contracts.taxonomy import resolve_taxonomy_analogies
from polymer_kb.db.connection import connect
from polymer_kb.domain.conditions import TestCondition, conditions_equal, value_role_bucket
from polymer_kb.domain.properties import UL94_ORDER, ul94_min_rating_set
from polymer_kb.query.models import (
    CellCitation,
    ConditionBucketGroup,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)
from polymer_kb.query.sql_builder import (
    BuiltQuery,
    _is_explicit_project_scope,
    _scope_targets,
    _shared_clauses,
    build_multi_property_query,
    is_safe_property_disjunction,
)

logger = logging.getLogger(__name__)
_NEAR_MISS_REL_TOL = 0.10
_NEAR_MISS_MAX_CANDIDATES = 5
_NEAR_MISS_ROW_LIMIT = 5000
_EA_SCOPE_COL_SQL = """
SELECT EXISTS (
    SELECT 1
    FROM information_schema.columns
    WHERE table_schema = current_schema()
      AND table_name = 'entity_aliases'
      AND column_name = 'scope_tag'
) AS has_col
"""
_V_SEARCHABLE_009_COLS_SQL = """
SELECT COUNT(DISTINCT column_name) AS col_count
FROM information_schema.columns
WHERE table_schema = current_schema()
  AND table_name = 'v_searchable_properties'
  AND column_name IN ('condition_load_kg', 'condition_direction')
"""
_COMBINED_009_PROBE_SQL = """
SELECT
    EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'entity_aliases'
          AND column_name = 'scope_tag'
    ) AS has_col,
    (
        SELECT COUNT(DISTINCT column_name)
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'v_searchable_properties'
          AND column_name IN ('condition_load_kg', 'condition_direction')
    ) AS v_009_count
"""
_DOC_TYPE_BATCH_SQL = """
SELECT doc_id, doc_type
FROM raw_documents
WHERE doc_id = ANY(%(doc_ids)s)
"""
_LOAD_KG_TOL = 0.05
_COMPARATOR_SYM = {
    "eq": "=",
    "gt": ">",
    "gte": ">=",
    "lt": "<",
    "lte": "<=",
    "between": "between",
}


def _probe_009_metadata(conn: Any, sql: str, sp_name: str) -> Any:
    """Run a metadata probe safely on IDLE/INTRANS connections without leaking transactions."""

    if not callable(getattr(conn, "execute", None)):
        return None
    info = getattr(conn, "info", None)
    tx_status = getattr(info, "transaction_status", None)
    autocommit = bool(getattr(conn, "autocommit", False))
    if isinstance(tx_status, int) and not isinstance(tx_status, bool):
        was_idle = tx_status == 0
        use_sp = tx_status == 2
    else:
        status_name = (
            str(getattr(tx_status, "name", tx_status)).upper()
            if tx_status is not None
            else ""
        )
        was_idle = status_name == "IDLE"
        use_sp = status_name == "INTRANS"
    try:
        if use_sp:
            conn.execute(f"SAVEPOINT {sp_name}")
        cur = conn.execute(sql)
        row = cur.fetchone() if cur is not None and callable(getattr(cur, "fetchone", None)) else None
        if use_sp:
            with suppress(Exception):
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        elif was_idle and not autocommit:
            with suppress(Exception):
                conn.rollback()
        return row
    except Exception:  # noqa: BLE001 - safe fallback to pre-009 compatibility
        if use_sp:
            with suppress(Exception):
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        elif was_idle and not autocommit:
            with suppress(Exception):
                conn.rollback()
        return None


def _has_entity_alias_scope_column(conn: Any) -> bool:
    """Safely detect ``entity_aliases.scope_tag`` without leaving IDLE connections open."""

    row = _probe_009_metadata(conn, _EA_SCOPE_COL_SQL, "_polymer_kb_ea_scope_sp")
    raw: Any = None
    if isinstance(row, Mapping):
        if "has_col" in row:
            raw = row["has_col"]
        elif "exists" in row:
            raw = row["exists"]
    elif isinstance(row, (tuple, list)) and row:
        raw = row[0]
    return raw if isinstance(raw, bool) else False


def _has_v_searchable_009_columns(conn: Any) -> bool:
    """Safely detect ``condition_load_kg`` and ``condition_direction`` on ``v_searchable_properties``."""

    row = _probe_009_metadata(conn, _V_SEARCHABLE_009_COLS_SQL, "_polymer_kb_v_009_cols_sp")
    raw: Any = None
    if isinstance(row, Mapping):
        if "col_count" in row:
            raw = row["col_count"]
        elif "count" in row:
            raw = row["count"]
    elif isinstance(row, (tuple, list)) and row:
        raw = row[0]
    if isinstance(raw, bool) or not isinstance(raw, int):
        return False
    return raw >= 2


def _probe_009_schema(conn: Any) -> tuple[bool, bool]:
    """Detect ``entity_aliases.scope_tag`` and 009 view columns in ONE round-trip/rollback."""

    row = _probe_009_metadata(conn, _COMBINED_009_PROBE_SQL, "_polymer_kb_009_probe_sp")
    has_alias_scope = False
    has_v_009_cols = False
    if isinstance(row, Mapping):
        raw_alias: Any = row.get("has_col") if "has_col" in row else row.get("exists")
        has_alias_scope = raw_alias if isinstance(raw_alias, bool) else False
        raw_count: Any = row.get("v_009_count")
        if not isinstance(raw_count, bool) and isinstance(raw_count, int):
            has_v_009_cols = raw_count >= 2
    elif isinstance(row, (tuple, list)):
        if len(row) >= 1 and isinstance(row[0], bool):
            has_alias_scope = row[0]
        if len(row) >= 2 and not isinstance(row[1], bool) and isinstance(row[1], int):
            has_v_009_cols = row[1] >= 2
    return has_alias_scope, has_v_009_cols


def execute_pg_gate(
    query: MultiPropertyFilterQuery,
    *,
    conn: Any = None,
    database_url: str | None = None,
    raw_query: str | None = None,
) -> GatedQueryResult:
    """Run the hard gate. ``conn`` is used as-is when the caller passes one."""

    if conn is not None:
        return _execute_with_conn(query, conn, raw_query=raw_query)
    with connect(database_url) as owned:
        return _execute_with_conn(query, owned, raw_query=raw_query)


def _execute_with_conn(
    query: MultiPropertyFilterQuery,
    conn: Any,
    *,
    raw_query: str | None = None,
) -> GatedQueryResult:
    has_alias_scope, has_009_cond = _probe_009_schema(conn)
    built = build_multi_property_query(
        query,
        alias_scope_column=has_alias_scope,
        condition_009_columns=has_009_cond,
    )
    records = _fetch(conn, built)
    if not records:
        near_miss = (
            _diagnose_near_miss(
                query,
                conn,
                alias_scope_column=has_alias_scope,
                condition_009_columns=has_009_cond,
            )
            if query.enable_near_miss and query.predicates
            else []
        )
        return _empty_result(
            query,
            near_miss_candidates=near_miss,
            raw_query=raw_query,
        )
    facts = [_fact_from_row(row) for row in records]
    doc_ids = sorted({fact.doc_id for fact in facts if fact.doc_id})
    doc_types = _batch_fetch_doc_types(conn, doc_ids)
    facts = _enrich_authority(facts, doc_types)
    pareto_ids = _compute_pareto_grade_ids(facts, query)
    facts = _apply_sort_and_top_n(facts, query)
    buckets = _bucket_facts(facts)
    conflict_alternatives: list[GatedPropertyFact] = []
    if query.include_conflicts and facts:
        conflict_alternatives = _fetch_conflict_alternatives(
            query,
            conn,
            grade_ids=sorted({fact.grade_id for fact in facts}),
            property_names=sorted({fact.property_name_std for fact in facts}),
            condition_009_columns=has_009_cond,
        )
    return GatedQueryResult(
        abstained=False,
        abstention_reason=None,
        allow_cross_doc_join=query.allow_cross_doc_join,
        cross_document_synthesis_warning=query.allow_cross_doc_join,
        multi_source_values=any(bucket.multi_source_values for bucket in buckets),
        multi_condition_bucket_warning=_multi_condition_warning(buckets),
        rows=facts,
        allowed_block_ids=sorted({fact.block_id for fact in facts}),
        buckets=buckets,
        near_miss_candidates=[],
        pareto_grade_ids=pareto_ids,
        conflict_alternatives=conflict_alternatives,
    )


def _authority_rank(fact: GatedPropertyFact) -> int:
    tier = fact.authority_tier or derive_authority_tier(
        fact.doc_type,
        fact.trust_level,
        fact.scope_tag,
    )
    return AUTHORITY_TIER_RANK.get(tier, AUTHORITY_TIER_RANK["unverified_other"])


def _execute_fetchall_safe(
    conn: Any,
    sql: str,
    params: dict[str, Any],
) -> list[dict[str, Any]]:
    tx_factory = getattr(conn, "transaction", None)
    if callable(tx_factory):
        with tx_factory(), conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(sql, params)
            return list(cursor.fetchall())
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(sql, params)
        return list(cursor.fetchall())


def _batch_fetch_doc_types(conn: Any, doc_ids: list[str]) -> dict[str, str]:
    """Single PK batch lookup for ``raw_documents.doc_type`` (< 0.3 ms)."""

    if not doc_ids:
        return {}
    try:
        rows = _execute_fetchall_safe(conn, _DOC_TYPE_BATCH_SQL, {"doc_ids": doc_ids})
    except Exception as exc:  # noqa: BLE001 - optional metadata lookup must not break gate
        logger.debug("doc_type batch lookup skipped: %s", exc)
        return {}
    return {
        str(row["doc_id"]): str(row["doc_type"])
        for row in rows
        if row.get("doc_id") and row.get("doc_type")
    }


def _enrich_authority(
    facts: list[GatedPropertyFact],
    doc_types: Mapping[str, str],
) -> list[GatedPropertyFact]:
    enriched: list[GatedPropertyFact] = []
    for fact in facts:
        dt = doc_types.get(fact.doc_id, fact.doc_type)
        tier = derive_authority_tier(dt, fact.trust_level, fact.scope_tag)
        enriched.append(
            fact.model_copy(update={"doc_type": dt, "authority_tier": tier})
        )
    return enriched


def _conflict_scope_trust_clause(
    query: MultiPropertyFilterQuery,
    params: dict[str, Any],
) -> str:
    scopes = _scope_targets(query)
    parts: list[str] = []
    for idx, scope in enumerate(scopes):
        param_name = "scope" if idx == 0 else f"conflict_extra_scope_{idx - 1}"
        params[param_name] = scope
        if query.min_trust_level == "expert_verified":
            trust_sql = "mp.trust_level = 'expert_verified'"
        elif query.min_trust_level == "model_extracted":
            trust_sql = "mp.trust_level IN ('model_extracted', 'expert_verified')"
        elif _is_explicit_project_scope(scope):
            trust_sql = (
                "mp.trust_level IN ('raw_fact', 'model_extracted', 'expert_verified')"
            )
        else:
            trust_sql = "mp.trust_level IN ('model_extracted', 'expert_verified')"
        parts.append(f"(rd.scope_tag = %({param_name})s AND {trust_sql})")
    return parts[0] if len(parts) == 1 else "(" + " OR ".join(parts) + ")"


def _fetch_conflict_alternatives(
    query: MultiPropertyFilterQuery,
    conn: Any,
    *,
    grade_ids: list[str],
    property_names: list[str],
    condition_009_columns: bool = False,
) -> list[GatedPropertyFact]:
    """Read-only opt-in fetch of conflicting rows via ``idx_mp_grade_doc_property``."""

    if not grade_ids or not property_names:
        return []
    params: dict[str, Any] = {
        "conflict_grade_ids": grade_ids,
        "conflict_prop_names": property_names,
    }
    scope_clause = _conflict_scope_trust_clause(query, params)
    extra_009_select = (
        ",\n        mp.condition_load_kg,\n        mp.condition_direction"
        if condition_009_columns
        else ""
    )
    sql = (
        "SELECT\n"
        "        mp.prop_id,\n"
        "        mp.doc_id,\n"
        "        rd.doc_revision,\n"
        "        rd.doc_type,\n"
        "        mp.block_id,\n"
        "        mp.grade_id,\n"
        "        mg.canonical_grade,\n"
        "        mg.polymer_family,\n"
        "        mg.manufacturer,\n"
        "        mp.property_category,\n"
        "        mp.property_name_std,\n"
        "        mp.property_name_raw,\n"
        "        mp.value_role,\n"
        "        mp.raw_value_str,\n"
        "        mp.raw_unit,\n"
        "        mp.value_relation,\n"
        "        mp.si_lower,\n"
        "        mp.si_lower_inclusive,\n"
        "        mp.si_upper,\n"
        "        mp.si_upper_inclusive,\n"
        "        mp.is_approximate,\n"
        "        mp.si_unit,\n"
        "        mp.enum_value_std,\n"
        "        mp.trust_level,\n"
        "        mp.review_status,\n"
        "        rd.scope_tag,\n"
        "        mp.test_standard_raw,\n"
        "        mp.test_standard_family,\n"
        "        mp.specimen_code,\n"
        "        mp.condition_state,\n"
        "        mp.condition_temp_c,\n"
        "        mp.condition_humidity_pct,\n"
        "        mp.condition_load_mpa,\n"
        "        mp.condition_thickness_mm,\n"
        "        mp.condition_frequency_hz,\n"
        "        mp.condition_extra_json,\n"
        "        mp.evidence_quote,\n"
        "        mp.evidence_page,\n"
        "        mp.evidence_bbox,\n"
        "        mp.source_row_idx,\n"
        "        mp.source_col_idx,\n"
        "        mp.bound_col_header,\n"
        "        mp.bound_footnote_markers"
        f"{extra_009_select}\n"
        "    FROM material_properties mp\n"
        "    JOIN raw_documents rd ON rd.doc_id = mp.doc_id\n"
        "    JOIN material_grades mg ON mg.grade_id = mp.grade_id\n"
        f"    WHERE {scope_clause}\n"
        "      AND rd.is_latest_revision IS TRUE\n"
        "      AND mp.review_status = 'conflict'\n"
        "      AND mp.conflict_group_id IS NOT NULL\n"
        "      AND mp.grade_id = ANY(%(conflict_grade_ids)s)\n"
        "      AND mp.property_name_std = ANY(%(conflict_prop_names)s)\n"
        "    ORDER BY mp.grade_id, mp.property_name_std, mp.doc_id, mp.prop_id"
    )
    try:
        rows = _execute_fetchall_safe(conn, sql, params)
    except Exception as exc:  # noqa: BLE001 - optional conflict lookup must not break gate
        logger.debug("conflict alternatives lookup skipped: %s", exc)
        return []
    alternatives: list[GatedPropertyFact] = []
    for row in rows:
        enriched_row = dict(row)
        enriched_row.setdefault("match_certainty", "possible_overlap")
        enriched_row.setdefault("predicate_idx", -1)
        fact = _fact_from_row(enriched_row)
        doc_type = str(row["doc_type"]) if row.get("doc_type") else fact.doc_type
        tier = derive_authority_tier(doc_type, fact.trust_level, fact.scope_tag)
        alternatives.append(
            fact.model_copy(update={"doc_type": doc_type, "authority_tier": tier})
        )
    alternatives.sort(
        key=lambda f: (
            f.grade_id,
            f.property_name_std,
            _authority_rank(f),
            f.doc_id,
            f.prop_id,
        )
    )
    return alternatives


def _empty_result(
    query: MultiPropertyFilterQuery,
    *,
    near_miss_candidates: list[dict[str, Any]] | None = None,
    raw_query: str | None = None,
) -> GatedQueryResult:
    suggestions: list[dict[str, Any]] = []
    fallback_mode: str | None = None
    if raw_query and raw_query.strip():
        suggestions = resolve_taxonomy_analogies(raw_query)
        if suggestions:
            fallback_mode = "taxonomy_analogy"
    return GatedQueryResult(
        abstained=True,
        abstention_reason="empty_intersection",
        allow_cross_doc_join=query.allow_cross_doc_join,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[],
        allowed_block_ids=[],
        buckets=[],
        near_miss_candidates=list(near_miss_candidates or []),
        pareto_grade_ids=[],
        conflict_alternatives=[],
        fallback_mode=fallback_mode,
        analogy_suggestions=suggestions,
    )


def _fetch(conn: Any, built: BuiltQuery) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(built.sql, built.params)
        return list(cursor.fetchall())


def _fact_from_row(row: dict[str, Any]) -> GatedPropertyFact:
    # Dual-DB safe (v1 without sql/009 vs v2 with sql/009): prefer top-level
    # condition_load_kg / condition_direction columns when present, falling back
    # to condition_extra_json["load_kg"] / ["direction"].
    # Note: entity_aliases.scope_tag (added by sql/009) is reserved for Wave 14-C
    # multi-tenant alias query filtering.
    extra = _as_object(row["condition_extra_json"])
    raw_load_kg = row.get("condition_load_kg")
    if raw_load_kg is not None and not isinstance(raw_load_kg, bool):
        with suppress(TypeError, ValueError):
            parsed_raw_load = float(raw_load_kg)
            if (
                math.isfinite(parsed_raw_load)
                and parsed_raw_load > 0
                and "load_kg" not in extra
            ):
                extra["load_kg"] = parsed_raw_load
    raw_direction = row.get("condition_direction")
    if raw_direction is not None and "direction" not in extra:
        extra["direction"] = str(raw_direction).strip().upper()
    load_kg_val: float | None = None
    candidate_load_kg = raw_load_kg if raw_load_kg is not None else extra.get("load_kg")
    if candidate_load_kg is not None and not isinstance(candidate_load_kg, bool):
        with suppress(TypeError, ValueError):
            parsed_load_kg = float(candidate_load_kg)
            if math.isfinite(parsed_load_kg) and parsed_load_kg > 0:
                load_kg_val = parsed_load_kg
    direction_val: str | None = None
    candidate_dir = raw_direction if raw_direction is not None else extra.get("direction")
    if candidate_dir is not None:
        dir_text = str(candidate_dir).strip().upper()
        if dir_text:
            direction_val = dir_text
    conditions = ConditionEcho(
        test_standard_raw=row["test_standard_raw"],
        test_standard_family=row["test_standard_family"],
        specimen_code=row["specimen_code"],
        condition_state=row["condition_state"],
        condition_temp_c=row["condition_temp_c"],
        condition_humidity_pct=row["condition_humidity_pct"],
        condition_load_mpa=row["condition_load_mpa"],
        condition_load_kg=load_kg_val,
        condition_direction=direction_val,
        condition_thickness_mm=row["condition_thickness_mm"],
        condition_frequency_hz=row["condition_frequency_hz"],
        condition_extra_json=extra,
    )
    citation = CellCitation(
        doc_id=row["doc_id"],
        block_id=row["block_id"],
        evidence_quote=row["evidence_quote"],
        evidence_page=row["evidence_page"],
        evidence_bbox=_parse_json(row["evidence_bbox"]),
        source_row_idx=row["source_row_idx"],
        source_col_idx=row["source_col_idx"],
        bound_col_header=row["bound_col_header"],
        bound_footnote_markers=_as_list(row["bound_footnote_markers"]),
    )
    return GatedPropertyFact(
        prop_id=row["prop_id"],
        doc_id=row["doc_id"],
        doc_revision=row["doc_revision"],
        block_id=row["block_id"],
        grade_id=row["grade_id"],
        canonical_grade=row["canonical_grade"],
        polymer_family=row["polymer_family"],
        manufacturer=row["manufacturer"],
        property_category=row["property_category"],
        property_name_std=row["property_name_std"],
        property_name_raw=row["property_name_raw"],
        value_role=row["value_role"],
        raw_value_str=row["raw_value_str"],
        raw_unit=row["raw_unit"],
        value_relation=row["value_relation"],
        si_lower=row["si_lower"],
        si_lower_inclusive=row["si_lower_inclusive"],
        si_upper=row["si_upper"],
        si_upper_inclusive=row["si_upper_inclusive"],
        is_approximate=row["is_approximate"],
        si_unit=row["si_unit"],
        enum_value_std=row["enum_value_std"],
        trust_level=row["trust_level"],
        review_status=row["review_status"],
        scope_tag=row["scope_tag"],
        match_certainty=row["match_certainty"],
        predicate_idx=row["predicate_idx"],
        conditions=conditions,
        citation=citation,
    )


def _extract_direction(echo: ConditionEcho) -> str | None:
    raw = (
        echo.condition_direction
        if echo.condition_direction is not None
        else (echo.condition_extra_json.get("direction") if echo.condition_extra_json else None)
    )
    if raw is None:
        return None
    text = str(raw).strip().upper()
    return text if text in {"MD", "TD", "ISO", "IN_PLANE", "THROUGH_PLANE"} else (text or None)


def _extract_load_kg(echo: ConditionEcho) -> float | None:
    raw = (
        echo.condition_load_kg
        if echo.condition_load_kg is not None
        else (echo.condition_extra_json.get("load_kg") if echo.condition_extra_json else None)
    )
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) and val > 0 else None


def _test_condition_echo(echo: ConditionEcho) -> TestCondition:
    state = echo.condition_state if echo.condition_state is not None else "unspecified"
    direction = _extract_direction(echo)
    safe_direction = (
        direction if direction in {"MD", "TD", "ISO", "IN_PLANE", "THROUGH_PLANE"} else None
    )
    return TestCondition(
        condition_state=state,
        condition_temp_c=echo.condition_temp_c,
        condition_humidity_pct=echo.condition_humidity_pct,
        condition_thickness_mm=echo.condition_thickness_mm,
        condition_load_mpa=echo.condition_load_mpa,
        condition_load_kg=_extract_load_kg(echo),
        condition_frequency_hz=echo.condition_frequency_hz,
        condition_direction=safe_direction,
        specimen_code=echo.specimen_code,
        test_standard_family=echo.test_standard_family,
    )


def _directions_compatible(a: ConditionEcho, b: ConditionEcho) -> bool:
    da = _extract_direction(a)
    db = _extract_direction(b)
    if da is None and db is None:
        return True
    if (da is None) != (db is None):
        return False
    return da == db


def _bucket_facts(facts: list[GatedPropertyFact]) -> list[ConditionBucketGroup]:
    """Group by grade, property, role bucket, ``conditions_equal``, and direction.

    Two predicates on one property emit the same ``prop_id`` twice through
    ``UNION ALL``. Buckets keep the first sighting, in encounter order.
    ``multi_source_values`` counts those unique ids. ``rows`` is not deduped.
    """

    groups: list[list[GatedPropertyFact]] = []
    for fact in facts:
        placed = False
        for group in groups:
            head = group[0]
            if (
                fact.grade_id == head.grade_id
                and fact.property_name_std == head.property_name_std
                and value_role_bucket(fact.value_role) == value_role_bucket(head.value_role)
                and conditions_equal(_test_condition(fact), _test_condition(head))
                and _directions_compatible(fact.conditions, head.conditions)
            ):
                group.append(fact)
                placed = True
                break
        if not placed:
            groups.append([fact])
    buckets: list[ConditionBucketGroup] = []
    for group in groups:
        head = group[0]
        unique = _unique_by_prop_id(group)
        unique.sort(key=_authority_rank)
        buckets.append(
            ConditionBucketGroup(
                grade_id=head.grade_id,
                canonical_grade=head.canonical_grade,
                property_name_std=head.property_name_std,
                value_role_bucket=value_role_bucket(head.value_role),
                conditions=unique[0].conditions,
                facts=unique,
                multi_source_values=len(unique) >= 2,
            )
        )
    return buckets


def _unique_by_prop_id(facts: list[GatedPropertyFact]) -> list[GatedPropertyFact]:
    seen: set[str] = set()
    unique: list[GatedPropertyFact] = []
    for fact in facts:
        if fact.prop_id in seen:
            continue
        seen.add(fact.prop_id)
        unique.append(fact)
    return unique


def _multi_condition_warning(buckets: list[ConditionBucketGroup]) -> bool:
    """True when one grade and property hits two unequal condition keys.

    Role-only splits stay separate buckets and do not raise this warning.
    ``0.8 mm`` versus ``1.6 mm``, or ``dry`` versus ``conditioned``, does.
    """

    by_property: dict[tuple[str, str], list[ConditionBucketGroup]] = {}
    for bucket in buckets:
        key = (bucket.grade_id, bucket.property_name_std)
        by_property.setdefault(key, []).append(bucket)
    for group in by_property.values():
        distinct: list[ConditionEcho] = []
        for bucket in group:
            current_echo = bucket.conditions
            current = _test_condition_echo(current_echo)
            if any(
                conditions_equal(current, _test_condition_echo(previous))
                and _directions_compatible(current_echo, previous)
                for previous in distinct
            ):
                continue
            distinct.append(current_echo)
        if len(distinct) >= 2:
            return True
    return False


def _test_condition(fact: GatedPropertyFact) -> TestCondition:
    return _test_condition_echo(fact.conditions)


_MIN_IS_BETTER_PROPS: frozenset[str] = frozenset(
    {
        "density",
        "water_absorption_24h",
        "mold_shrinkage",
        "cte",
        "dielectric_constant",
        "dissipation_factor",
    }
)


def _pareto_condition_key(fact: GatedPropertyFact) -> tuple[Any, ...]:
    cond = fact.conditions
    extra_dir = _extract_direction(cond)
    temp = (
        round(float(cond.condition_temp_c), 2)
        if cond.condition_temp_c is not None
        else None
    )
    humidity = (
        round(float(cond.condition_humidity_pct), 2)
        if cond.condition_humidity_pct is not None
        else None
    )
    thick = (
        round(float(cond.condition_thickness_mm), 2)
        if cond.condition_thickness_mm is not None
        else None
    )
    load = (
        round(float(cond.condition_load_mpa), 2)
        if cond.condition_load_mpa is not None
        else None
    )
    load_kg_val = _extract_load_kg(cond)
    load_kg = round(load_kg_val, 3) if load_kg_val is not None else None
    freq = (
        round(float(cond.condition_frequency_hz), 4)
        if cond.condition_frequency_hz is not None
        else None
    )
    specimen = (
        cond.specimen_code.strip()
        if isinstance(cond.specimen_code, str) and cond.specimen_code.strip()
        else None
    )
    return (
        cond.condition_state,
        cond.test_standard_family,
        temp,
        humidity,
        thick,
        load,
        load_kg,
        freq,
        specimen,
        extra_dir,
    )


def _apply_sort_and_top_n(
    facts: list[GatedPropertyFact],
    query: MultiPropertyFilterQuery,
) -> list[GatedPropertyFact]:
    """Sort passed ``(grade_id, doc_id)`` groups by ``sort_by`` and slice to ``top_n``."""

    if not facts:
        return facts
    if query.sort_by is None and query.top_n is None:
        if is_safe_property_disjunction(query):
            return sorted(
                facts,
                key=lambda f: (
                    f.grade_id,
                    f.property_name_std,
                    _authority_rank(f),
                    f.doc_id,
                    f.prop_id,
                ),
            )
        return facts

    def _group_key(fact: GatedPropertyFact) -> tuple[str, str]:
        return (fact.grade_id, "" if query.allow_cross_doc_join else fact.doc_id)

    grouped: dict[tuple[str, str], list[GatedPropertyFact]] = {}
    for fact in facts:
        grouped.setdefault(_group_key(fact), []).append(fact)

    descending = query.sort_direction == "desc"
    sort_prop = query.sort_by

    def _metric(group_facts: list[GatedPropertyFact]) -> float | None:
        if sort_prop is None:
            return None
        vals: list[float] = []
        for f in group_facts:
            if f.property_name_std != sort_prop:
                continue
            # Conservative endpoints consistent with Pareto dominance:
            # NEVER fall back to si_upper for desc (max) or si_lower for asc (min)
            # so half-bounded "< 80" never outranks "= 75".
            val = f.si_lower if descending else f.si_upper
            if val is not None:
                vals.append(float(val))
        if not vals:
            return None
        # Conservative worst-case across multiple condition buckets within the same group.
        return min(vals) if descending else max(vals)

    def _best_auth(group_facts: list[GatedPropertyFact]) -> int:
        return min(
            (_authority_rank(f) for f in group_facts),
            default=AUTHORITY_TIER_RANK["unverified_other"],
        )

    keys_with_metric = [
        (gk, _metric(gfacts), _best_auth(gfacts)) for gk, gfacts in grouped.items()
    ]
    if sort_prop is not None:
        keys_with_metric.sort(
            key=lambda item: (
                item[1] is None,
                -(item[1] or 0.0) if descending else (item[1] or 0.0),
                item[2],
                item[0][0],
                item[0][1],
            )
        )
    if query.top_n is not None:
        # Slice by distinct grade_id while keeping document-group ordering.
        kept_keys: list[tuple[tuple[str, str], float | None, int]] = []
        seen_grades: set[str] = set()
        for item in keys_with_metric:
            gid = item[0][0]
            if gid not in seen_grades:
                if len(seen_grades) >= query.top_n:
                    continue
                seen_grades.add(gid)
            kept_keys.append(item)
        keys_with_metric = kept_keys
    ordered: list[GatedPropertyFact] = []
    for gk, _m, _auth in keys_with_metric:
        ordered.extend(grouped[gk])
    return ordered


def _compute_pareto_grade_ids(
    facts: list[GatedPropertyFact],
    query: MultiPropertyFilterQuery,
) -> list[str]:
    """Compute deterministic Skyline Pareto frontier across numeric predicates.

    Respects each predicate's direction: ``gt``/``gte`` maximize; ``lt``/``lte``
    minimize. When ``allow_cross_doc_join`` is False, compares ``(grade_id, doc_id)``
    entities without pooling facts across documents, and compares objective values
    only within compatible ``(condition_state, test_standard_family, temp, humidity,
    thickness, load, frequency, specimen_code, direction)`` buckets. Never hides
    non-Pareto rows from ``result.rows``.
    """

    objectives: list[tuple[str, str]] = []
    seen_obj: set[tuple[str, str]] = set()
    for pred in query.predicates:
        if pred.comparator in {"gt", "gte"}:
            obj = (pred.property_name_std, "max")
        elif pred.comparator in {"lt", "lte"}:
            obj = (pred.property_name_std, "min")
        else:
            continue
        if obj not in seen_obj:
            seen_obj.add(obj)
            objectives.append(obj)

    if query.compute_pareto:
        seen_props = {prop_name for prop_name, _dir in objectives}
        for pred in query.predicates:
            if pred.property_name_std == "ul94_rating":
                continue
            if pred.property_name_std in seen_props:
                continue
            if pred.comparator is not None:
                continue
            direction = "min" if pred.property_name_std in _MIN_IS_BETTER_PROPS else "max"
            obj = (pred.property_name_std, direction)
            if obj not in seen_obj:
                seen_obj.add(obj)
                seen_props.add(pred.property_name_std)
                objectives.append(obj)

    def _entity_key(fact: GatedPropertyFact) -> tuple[str, str]:
        return (fact.grade_id, "" if query.allow_cross_doc_join else fact.doc_id)

    entities = sorted({_entity_key(f) for f in facts})
    if len(entities) < 2:
        return sorted({ek[0] for ek in entities}) if (query.compute_pareto and entities) else []
    if len(objectives) == 0:
        return []
    if len(objectives) == 1 and not query.compute_pareto:
        return []

    dir_by_prop = dict(objectives)
    # Group facts per entity, then per (prop_name, direction, condition_key) bucket.
    # Higher utility value is always better; conservative worst-case within a bucket.
    vectors: dict[tuple[str, str], dict[tuple[Any, ...], float]] = {ek: {} for ek in entities}
    bucket_vals: dict[tuple[tuple[str, str], tuple[Any, ...]], list[float]] = {}
    for f in facts:
        direction = dir_by_prop.get(f.property_name_std)
        if direction is None:
            continue
        ek = _entity_key(f)
        cond_key = _pareto_condition_key(f)
        obj_key = (f.property_name_std, direction, cond_key)
        if direction == "max":
            raw = f.si_lower
            if raw is not None:
                bucket_vals.setdefault((ek, obj_key), []).append(float(raw))
        else:
            raw = f.si_upper
            if raw is not None:
                bucket_vals.setdefault((ek, obj_key), []).append(-float(raw))
    for (ek, obj_key), vals in bucket_vals.items():
        if vals:
            vectors[ek][obj_key] = min(vals)

    if len(objectives) == 1 and query.compute_pareto:
        prop_name, direction = objectives[0]
        scored_by_bucket: dict[tuple[Any, ...], list[tuple[tuple[str, str], float]]] = {}
        for ek in entities:
            for obj_key, val in vectors[ek].items():
                if obj_key[0] == prop_name and obj_key[1] == direction:
                    scored_by_bucket.setdefault(obj_key[2], []).append((ek, val))
        if not scored_by_bucket:
            return []
        winners: set[str] = set()
        for bucket_scores in scored_by_bucket.values():
            best = max(val for _ek, val in bucket_scores)
            winners.update(ek[0] for ek, val in bucket_scores if abs(val - best) <= 1e-9)
        return sorted(winners)

    pareto_grades: set[str] = set()
    eps = 1e-9
    for ek in entities:
        vb = vectors[ek]
        if not vb:
            continue
        dominated = False
        for other_ek in entities:
            if other_ek == ek:
                continue
            va = vectors[other_ek]
            # Dominance requires other_ek to cover all (property, direction, condition) keys present on ek.
            if not set(vb.keys()).issubset(va.keys()):
                continue
            all_ge = all(va[k] >= vb[k] - eps for k in vb)
            strict_gt = any(va[k] > vb[k] + eps for k in vb)
            if all_ge and strict_gt:
                dominated = True
                break
        if not dominated:
            pareto_grades.add(ek[0])
    return sorted(pareto_grades)


def _diagnose_near_miss(
    query: MultiPropertyFilterQuery,
    conn: Any,
    *,
    alias_scope_column: bool = False,
    condition_009_columns: bool = False,
) -> list[dict[str, Any]]:
    """Read-only diagnostic ranking closest grades when hard gate returns 0 rows.

    Uses the exact same scope/trust/family/manufacturer/grade filters as the
    hard gate so no unauthorized or ``raw_fact`` data can ever leak.
    """

    prop_names = sorted({p.property_name_std for p in query.predicates})
    params: dict[str, Any] = {}
    clauses = _shared_clauses(query, params, alias_scope_column=alias_scope_column)
    placeholders: list[str] = []
    for idx, prop in enumerate(prop_names):
        name = f"nm_prop_{idx}"
        params[name] = prop
        placeholders.append(f"%({name})s")
    clauses.append(f"v.property_name_std IN ({', '.join(placeholders)})")
    extra_009_select = (
        "v.condition_load_kg, v.condition_direction, "
        if condition_009_columns
        else ""
    )
    sql = (
        "SELECT v.grade_id, v.canonical_grade, v.polymer_family, v.doc_id, "
        "v.property_name_std, v.value_role, v.value_relation, "
        "v.si_lower, v.si_upper, v.si_unit, v.enum_value_std, v.is_approximate, "
        "v.condition_state, v.condition_temp_c, v.condition_humidity_pct, "
        "v.condition_thickness_mm, v.condition_load_mpa, v.condition_frequency_hz, "
        f"{extra_009_select}v.condition_extra_json, "
        "v.test_standard_family, v.test_standard_raw, v.specimen_code "
        "FROM v_searchable_properties v "
        f"WHERE {' AND '.join(clauses)} "
        "ORDER BY v.grade_id, v.doc_id, v.property_name_std "
        f"LIMIT {_NEAR_MISS_ROW_LIMIT}"
    )
    try:
        tx_factory = getattr(conn, "transaction", None)
        if callable(tx_factory):
            with tx_factory(), conn.cursor(row_factory=dict_row) as cursor:
                cursor.execute(sql, params)
                rows = list(cursor.fetchall())
        else:
            with conn.cursor(row_factory=dict_row) as cursor:
                cursor.execute(sql, params)
                rows = list(cursor.fetchall())
    except Exception as exc:  # noqa: BLE001 - diagnostic must never break abstention
        logger.debug("near-miss diagnostic skipped: %s", exc)
        return []

    if not rows:
        return []

    # Respect allow_cross_doc_join=False: evaluate per (grade_id, doc_id), then
    # keep the single best doc entry per grade_id.
    grouped_rows: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        gid = str(row["grade_id"])
        did = "" if query.allow_cross_doc_join else str(row.get("doc_id") or "")
        entry = grouped_rows.setdefault(
            (gid, did),
            {
                "grade_id": gid,
                "canonical_grade": str(row["canonical_grade"]),
                "polymer_family": str(row["polymer_family"]),
                "rows": [],
            },
        )
        entry["rows"].append(row)

    best_by_grade: dict[str, tuple[tuple[int, int, int, float, str], dict[str, Any]]] = {}
    total_preds = len(query.predicates)
    for (gid, _did), entry in grouped_rows.items():
        grade_rows = entry["rows"]
        satisfied_count = 0
        within_10pct_count = 0
        cond_mismatch_count = 0
        rel_gaps: list[float] = []
        gaps: list[str] = []
        for pred in query.predicates:
            outcome = _eval_predicate_near_miss(pred, grade_rows)
            status = outcome["status"]
            if status == "satisfied":
                satisfied_count += 1
            elif status == "near_miss":
                within_10pct_count += 1
                rel_gaps.append(outcome["rel_gap"])
                gaps.append(outcome["gap_text"])
            elif status == "condition_mismatch":
                cond_mismatch_count += 1
                rel_gaps.append(outcome["rel_gap"])
                gaps.append(outcome["gap_text"])
            else:
                if outcome["rel_gap"] is not None:
                    rel_gaps.append(outcome["rel_gap"])
                gaps.append(outcome["gap_text"])
        if satisfied_count == 0 and within_10pct_count == 0 and cond_mismatch_count == 0:
            continue
        avg_gap = sum(rel_gaps) / len(rel_gaps) if rel_gaps else 0.0
        sort_key = (
            -satisfied_count,
            -within_10pct_count,
            -cond_mismatch_count,
            avg_gap,
            gid,
        )
        candidate = {
            "grade_id": gid,
            "canonical_grade": entry["canonical_grade"],
            "polymer_family": entry["polymer_family"],
            "satisfied_count": satisfied_count,
            "total_predicates": total_preds,
            "predicate_gaps": gaps,
        }
        prev = best_by_grade.get(gid)
        if prev is None or sort_key < prev[0]:
            best_by_grade[gid] = (sort_key, candidate)

    scored = sorted(best_by_grade.values(), key=lambda item: item[0])
    return [item[1] for item in scored[:_NEAR_MISS_MAX_CANDIDATES]]


def _role_matches(pred: PropertyPredicate, row_role: str | None) -> bool:
    if pred.value_role == "any":
        return True
    if pred.value_role == "typical_or_nominal":
        return row_role in {"typical", "nominal"}
    return row_role == pred.value_role


def _fmt_num(val: float) -> str:
    return f"{val:g}"


def _condition_mismatch_reasons(pred: PropertyPredicate, row: dict[str, Any]) -> list[str]:
    """Return human-readable condition/standard mismatches between ``pred`` and ``row``."""

    reasons: list[str] = []
    for col, required in (
        ("condition_state", pred.condition_state),
        ("test_standard_family", pred.test_standard_family),
        ("test_standard_raw", pred.test_standard_raw),
        ("specimen_code", pred.specimen_code),
    ):
        if required is None:
            continue
        actual = row.get(col)
        if actual is None or str(actual) != str(required):
            reasons.append(f"{col} {actual!r} vs required {required!r}")

    for col, required, tol, unit in (
        ("condition_temp_c", pred.condition_temp_c, pred.condition_temp_tol_c, "°C"),
        ("condition_humidity_pct", pred.condition_humidity_pct, pred.condition_humidity_tol_pct, "%"),
        ("condition_load_mpa", pred.condition_load_mpa, pred.condition_load_tol_mpa, "MPa"),
    ):
        if required is None:
            continue
        actual = row.get(col)
        if actual is None:
            reasons.append(f"{col} missing vs required {_fmt_num(required)} {unit}")
        elif abs(float(actual) - float(required)) > float(tol) + 1e-9:
            reasons.append(f"{col} {_fmt_num(float(actual))} {unit} vs required {_fmt_num(required)} {unit}")

    if pred.condition_thickness_mm is not None:
        actual = row.get("condition_thickness_mm")
        req = float(pred.condition_thickness_mm)
        tol = float(pred.condition_thickness_tol_mm)
        if actual is None:
            op = "<= " if pred.thickness_envelope_max else ""
            reasons.append(f"condition_thickness_mm missing vs required {op}{_fmt_num(req)} mm")
        else:
            aval = float(actual)
            if pred.thickness_envelope_max:
                if aval > req + tol + 1e-9:
                    reasons.append(f"condition_thickness_mm {_fmt_num(aval)} mm vs required <= {_fmt_num(req)} mm")
            elif abs(aval - req) > tol + 1e-9:
                reasons.append(f"condition_thickness_mm {_fmt_num(aval)} mm vs required {_fmt_num(req)} mm")

    if pred.condition_frequency_hz is not None:
        actual = row.get("condition_frequency_hz")
        req = float(pred.condition_frequency_hz)
        if actual is None:
            reasons.append(f"condition_frequency_hz missing vs required {_fmt_num(req)} Hz")
        else:
            aval = float(actual)
            scale = max(abs(aval), abs(req))
            if abs(aval - req) > float(pred.condition_frequency_rel_tol) * scale + 1e-12:
                reasons.append(f"condition_frequency_hz {_fmt_num(aval)} Hz vs required {_fmt_num(req)} Hz")

    extra = _as_object(row.get("condition_extra_json")) if row.get("condition_extra_json") is not None else {}
    if pred.condition_load_kg is not None:
        actual = row.get("condition_load_kg")
        if actual is None:
            actual = extra.get("load_kg")
        req = float(pred.condition_load_kg)
        if actual is None:
            reasons.append(f"condition_load_kg missing vs required {_fmt_num(req)} kg")
        else:
            try:
                aval = float(actual)
            except (TypeError, ValueError):
                reasons.append(f"condition_load_kg {actual!r} vs required {_fmt_num(req)} kg")
            else:
                if not math.isfinite(aval) or aval <= 0:
                    reasons.append(f"condition_load_kg {actual!r} vs required {_fmt_num(req)} kg")
                elif abs(aval - req) > _LOAD_KG_TOL + 1e-9:
                    reasons.append(f"condition_load_kg {_fmt_num(aval)} kg vs required {_fmt_num(req)} kg")

    if pred.condition_direction is not None:
        actual_dir = row.get("condition_direction")
        if actual_dir is None:
            actual_dir = extra.get("direction")
        if actual_dir is None or str(actual_dir).strip().upper() != pred.condition_direction.upper():
            reasons.append(f"condition_direction {actual_dir!r} vs required {pred.condition_direction!r}")
    return reasons


def _format_gap_delta(actual: float, target: float, unit: str) -> str:
    delta = actual - target
    if abs(target) < 1e-6:
        suffix = f" {unit}" if unit else ""
        return f"({delta:+g}{suffix})"
    pct = (delta / abs(target)) * 100.0
    return f"({pct:+.1f}%)"


def _rel_gap(actual: float, target: float) -> float:
    if abs(target) < 1e-6:
        return abs(actual - target)
    return abs(actual - target) / abs(target)


def _eval_predicate_near_miss(
    pred: PropertyPredicate,
    grade_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    candidates = [
        r
        for r in grade_rows
        if r["property_name_std"] == pred.property_name_std
        and _role_matches(pred, r.get("value_role"))
        and (pred.allow_approximate or not r.get("is_approximate"))
    ]
    if not candidates:
        req = _format_predicate_requirement(pred)
        return {
            "status": "missing",
            "rel_gap": None,
            "gap_text": f"{pred.property_name_std}: missing (required {req})",
        }

    # Enum predicate
    effective_enums: list[str] = []
    if pred.enum_values_std:
        effective_enums = list(pred.enum_values_std)
    elif pred.ul94_at_least and pred.enum_value_std and pred.property_name_std == "ul94_rating":
        effective_enums = list(ul94_min_rating_set(pred.enum_value_std))
    elif pred.enum_value_std is not None:
        effective_enums = [pred.enum_value_std]
    if effective_enums:
        enum_set = set(effective_enums)
        cond_mismatch_outcome: dict[str, Any] | None = None
        for r in candidates:
            if r.get("enum_value_std") in enum_set:
                mismatches = _condition_mismatch_reasons(pred, r)
                if not mismatches:
                    return {"status": "satisfied", "rel_gap": 0.0, "gap_text": ""}
                if cond_mismatch_outcome is None:
                    cond_mismatch_outcome = {
                        "status": "condition_mismatch",
                        "rel_gap": 0.15,
                        "gap_text": (
                            f"{pred.property_name_std}: {r.get('enum_value_std')} "
                            f"(condition mismatch: {'; '.join(mismatches)})"
                        ),
                    }
        if cond_mismatch_outcome is not None:
            return cond_mismatch_outcome
        best_actual = max(
            (str(r.get("enum_value_std") or "") for r in candidates),
            key=lambda s: UL94_ORDER.get(s, -1),
        )
        req = f">= {pred.enum_value_std}" if pred.ul94_at_least else " or ".join(effective_enums)
        return {
            "status": "miss",
            "rel_gap": 1.0,
            "gap_text": f"{pred.property_name_std}: {best_actual or 'unknown'} vs required {req}",
        }

    # Numeric predicate
    comp = pred.comparator
    if comp is None:
        cond_mismatch_outcome = None
        for r in candidates:
            mismatches = _condition_mismatch_reasons(pred, r)
            if not mismatches:
                return {"status": "satisfied", "rel_gap": 0.0, "gap_text": ""}
            if cond_mismatch_outcome is None:
                cond_mismatch_outcome = {
                    "status": "condition_mismatch",
                    "rel_gap": 0.15,
                    "gap_text": (
                        f"{pred.property_name_std}: condition mismatch ({'; '.join(mismatches)})"
                    ),
                }
        return cond_mismatch_outcome or {"status": "satisfied", "rel_gap": 0.0, "gap_text": ""}

    cond_mismatch_outcome = None
    best_outcome: dict[str, Any] | None = None
    best_rel = float("inf")
    for r in candidates:
        lo = r.get("si_lower")
        hi = r.get("si_upper")
        unit = str(r.get("si_unit") or "")
        mismatches = _condition_mismatch_reasons(pred, r)
        if comp in {"gte", "gt"} and pred.value_si is not None:
            if lo is None:
                # Upper-bounded only (e.g. "< 80"): CANNOT satisfy >= / >.
                if best_outcome is None:
                    req = _format_predicate_requirement(pred)
                    bound_txt = f"< {_fmt_num(float(hi))} {unit}" if hi is not None else "missing lower bound"
                    best_outcome = {
                        "status": "unbounded_lower",
                        "rel_gap": None,
                        "gap_text": f"{pred.property_name_std}: {bound_txt} vs required {req}",
                    }
                continue
            actual = float(lo)
            target = float(pred.value_si)
            passed = actual >= target if comp == "gte" else actual > target
            if passed:
                if not mismatches:
                    return {"status": "satisfied", "rel_gap": 0.0, "gap_text": ""}
                if cond_mismatch_outcome is None:
                    cond_mismatch_outcome = {
                        "status": "condition_mismatch",
                        "rel_gap": 0.15,
                        "gap_text": (
                            f"{pred.property_name_std}: {_fmt_num(actual)} {unit} "
                            f"(condition mismatch: {'; '.join(mismatches)})"
                        ),
                    }
                continue
            rel = _rel_gap(actual, target)
            status = "near_miss" if (abs(target) >= 1e-6 and rel <= _NEAR_MISS_REL_TOL) else "miss"
            text = (
                f"{pred.property_name_std}: {_fmt_num(actual)} {unit} vs required "
                f"{_COMPARATOR_SYM[comp]} {_fmt_num(target)} {unit} {_format_gap_delta(actual, target, unit)}"
            )
            if rel < best_rel:
                best_rel = rel
                best_outcome = {"status": status, "rel_gap": rel, "gap_text": text}
        elif comp in {"lte", "lt"} and pred.value_si is not None:
            if hi is None:
                # Lower-bounded only (e.g. "> 100"): CANNOT satisfy <= / <.
                if best_outcome is None:
                    req = _format_predicate_requirement(pred)
                    bound_txt = f"> {_fmt_num(float(lo))} {unit}" if lo is not None else "missing upper bound"
                    best_outcome = {
                        "status": "unbounded_upper",
                        "rel_gap": None,
                        "gap_text": f"{pred.property_name_std}: {bound_txt} vs required {req}",
                    }
                continue
            actual = float(hi)
            target = float(pred.value_si)
            passed = actual <= target if comp == "lte" else actual < target
            if passed:
                if not mismatches:
                    return {"status": "satisfied", "rel_gap": 0.0, "gap_text": ""}
                if cond_mismatch_outcome is None:
                    cond_mismatch_outcome = {
                        "status": "condition_mismatch",
                        "rel_gap": 0.15,
                        "gap_text": (
                            f"{pred.property_name_std}: {_fmt_num(actual)} {unit} "
                            f"(condition mismatch: {'; '.join(mismatches)})"
                        ),
                    }
                continue
            rel = _rel_gap(actual, target)
            status = "near_miss" if (abs(target) >= 1e-6 and rel <= _NEAR_MISS_REL_TOL) else "miss"
            text = (
                f"{pred.property_name_std}: {_fmt_num(actual)} {unit} vs required "
                f"{_COMPARATOR_SYM[comp]} {_fmt_num(target)} {unit} {_format_gap_delta(actual, target, unit)}"
            )
            if rel < best_rel:
                best_rel = rel
                best_outcome = {"status": status, "rel_gap": rel, "gap_text": text}
        elif comp == "between" and pred.value_si_min is not None and pred.value_si_max is not None:
            lo_t, hi_t = float(pred.value_si_min), float(pred.value_si_max)
            if lo is None or hi is None:
                # Half-bounded interval (e.g. "> 100" or "< 110") cannot satisfy between.
                if best_outcome is None:
                    req = _format_predicate_requirement(pred)
                    if lo is not None:
                        bound_txt = f"> {_fmt_num(float(lo))} {unit}"
                    elif hi is not None:
                        bound_txt = f"< {_fmt_num(float(hi))} {unit}"
                    else:
                        bound_txt = "missing numeric bounds"
                    best_outcome = {
                        "status": "miss",
                        "rel_gap": None,
                        "gap_text": f"{pred.property_name_std}: {bound_txt} vs required {req}",
                    }
                continue
            actual = float(lo)
            actual_hi = float(hi)
            if actual >= lo_t and actual_hi <= hi_t:
                if not mismatches:
                    return {"status": "satisfied", "rel_gap": 0.0, "gap_text": ""}
                if cond_mismatch_outcome is None:
                    cond_mismatch_outcome = {
                        "status": "condition_mismatch",
                        "rel_gap": 0.15,
                        "gap_text": (
                            f"{pred.property_name_std}: {_fmt_num(actual)} {unit} "
                            f"(condition mismatch: {'; '.join(mismatches)})"
                        ),
                    }
                continue
            if actual < lo_t:
                rel = _rel_gap(actual, lo_t)
                delta_str = _format_gap_delta(actual, lo_t, unit)
                val_show = actual
                ref_t = lo_t
            else:
                rel = _rel_gap(actual_hi, hi_t)
                delta_str = _format_gap_delta(actual_hi, hi_t, unit)
                val_show = actual_hi
                ref_t = hi_t
            status = "near_miss" if (abs(ref_t) >= 1e-6 and rel <= _NEAR_MISS_REL_TOL) else "miss"
            text = (
                f"{pred.property_name_std}: {_fmt_num(val_show)} {unit} vs required "
                f"between {_fmt_num(lo_t)} and {_fmt_num(hi_t)} {unit} {delta_str}"
            )
            if rel < best_rel:
                best_rel = rel
                best_outcome = {"status": status, "rel_gap": rel, "gap_text": text}
        elif comp == "eq" and pred.value_si is not None:
            if lo is None and hi is None:
                continue
            target = float(pred.value_si)
            is_exact_rel = r.get("value_relation") == "exact"
            lo_matches = lo is not None and (
                (abs(float(lo) - target) <= 1e-6)
                if abs(target) < 1e-6
                else (_rel_gap(float(lo), target) <= 1e-6)
            )
            hi_matches = hi is not None and (
                (abs(float(hi) - target) <= 1e-6)
                if abs(target) < 1e-6
                else (_rel_gap(float(hi), target) <= 1e-6)
            )
            if lo is not None and hi is not None:
                passed = lo_matches and hi_matches
            else:
                passed = bool(is_exact_rel and (lo_matches if lo is not None else hi_matches))
            actual = float(lo) if lo is not None else float(hi)  # type: ignore[arg-type]
            rel = _rel_gap(actual, target)
            if passed:
                if not mismatches:
                    return {"status": "satisfied", "rel_gap": 0.0, "gap_text": ""}
                if cond_mismatch_outcome is None:
                    cond_mismatch_outcome = {
                        "status": "condition_mismatch",
                        "rel_gap": 0.15,
                        "gap_text": (
                            f"{pred.property_name_std}: {_fmt_num(actual)} {unit} "
                            f"(condition mismatch: {'; '.join(mismatches)})"
                        ),
                    }
                continue
            if lo is not None and hi is not None:
                lo_rel = _rel_gap(float(lo), target)
                hi_rel = _rel_gap(float(hi), target)
                rel = max(lo_rel, hi_rel)
                worst_val = float(hi) if hi_rel >= lo_rel else float(lo)
                range_txt = f"[{_fmt_num(float(lo))}, {_fmt_num(float(hi))}] {unit}"
                if abs(float(hi) - float(lo)) > 1e-9:
                    text = (
                        f"{pred.property_name_std}: {range_txt} vs required "
                        f"= {_fmt_num(target)} {unit} {_format_gap_delta(worst_val, target, unit)}"
                    )
                else:
                    text = (
                        f"{pred.property_name_std}: {_fmt_num(actual)} {unit} vs required "
                        f"= {_fmt_num(target)} {unit} {_format_gap_delta(actual, target, unit)}"
                    )
            else:
                text = (
                    f"{pred.property_name_std}: {_fmt_num(actual)} {unit} vs required "
                    f"= {_fmt_num(target)} {unit} {_format_gap_delta(actual, target, unit)}"
                )
            status = "near_miss" if (abs(target) >= 1e-6 and rel <= _NEAR_MISS_REL_TOL) else "miss"
            if rel < best_rel:
                best_rel = rel
                best_outcome = {"status": status, "rel_gap": rel, "gap_text": text}
    if cond_mismatch_outcome is not None:
        return cond_mismatch_outcome
    if best_outcome is not None:
        return best_outcome
    req = _format_predicate_requirement(pred)
    return {
        "status": "missing",
        "rel_gap": None,
        "gap_text": f"{pred.property_name_std}: missing numeric bounds (required {req})",
    }


def _format_predicate_requirement(pred: PropertyPredicate) -> str:
    if pred.ul94_at_least and pred.enum_value_std:
        return f">= {pred.enum_value_std}"
    if pred.enum_values_std:
        return " or ".join(pred.enum_values_std)
    if pred.enum_value_std:
        return pred.enum_value_std
    if pred.comparator == "between" and pred.value_si_min is not None and pred.value_si_max is not None:
        return f"between {_fmt_num(pred.value_si_min)} and {_fmt_num(pred.value_si_max)}"
    if pred.comparator and pred.value_si is not None:
        return f"{_COMPARATOR_SYM[pred.comparator]} {_fmt_num(pred.value_si)}"
    return pred.property_name_std


def _parse_json(value: Any) -> Any:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        return json.loads(text)
    return value


def _as_object(value: Any) -> dict[str, Any]:
    parsed = _parse_json(value)
    if parsed is None:
        return {}
    if isinstance(parsed, dict):
        return parsed
    raise TypeError(f"expected a JSON object, got {type(parsed).__name__}")


def _as_list(value: Any) -> list[Any]:
    parsed = _parse_json(value)
    if parsed is None:
        return []
    if isinstance(parsed, list):
        return parsed
    raise TypeError(f"expected a JSON list, got {type(parsed).__name__}")
