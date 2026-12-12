"""Execute the parameterized hard gate and assemble the structured result.

An empty intersection abstains immediately. Fact rows, citations, and
condition echoes are copied from the gated SQL rows only.
"""

from __future__ import annotations

import json
from typing import Any

from psycopg.rows import dict_row

from polymer_kb.db.connection import connect
from polymer_kb.domain.conditions import TestCondition, conditions_equal, value_role_bucket
from polymer_kb.query.models import (
    CellCitation,
    ConditionBucketGroup,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
    MultiPropertyFilterQuery,
)
from polymer_kb.query.sql_builder import BuiltQuery, build_multi_property_query


def execute_pg_gate(
    query: MultiPropertyFilterQuery,
    *,
    conn: Any = None,
    database_url: str | None = None,
) -> GatedQueryResult:
    """Run the hard gate. ``conn`` is used as-is when the caller passes one."""

    built = build_multi_property_query(query)
    if conn is not None:
        records = _fetch(conn, built)
    else:
        with connect(database_url) as owned:
            records = _fetch(owned, built)
    if not records:
        return _empty_result(query)
    facts = [_fact_from_row(row) for row in records]
    buckets = _bucket_facts(facts)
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
    )


def _empty_result(query: MultiPropertyFilterQuery) -> GatedQueryResult:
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
    )


def _fetch(conn: Any, built: BuiltQuery) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(built.sql, built.params)
        return list(cursor.fetchall())


def _fact_from_row(row: dict[str, Any]) -> GatedPropertyFact:
    conditions = ConditionEcho(
        test_standard_raw=row["test_standard_raw"],
        test_standard_family=row["test_standard_family"],
        specimen_code=row["specimen_code"],
        condition_state=row["condition_state"],
        condition_temp_c=row["condition_temp_c"],
        condition_humidity_pct=row["condition_humidity_pct"],
        condition_load_mpa=row["condition_load_mpa"],
        condition_thickness_mm=row["condition_thickness_mm"],
        condition_frequency_hz=row["condition_frequency_hz"],
        condition_extra_json=_as_object(row["condition_extra_json"]),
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


def _bucket_facts(facts: list[GatedPropertyFact]) -> list[ConditionBucketGroup]:
    """Group by grade, property, role bucket, and ``conditions_equal``.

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
        buckets.append(
            ConditionBucketGroup(
                grade_id=head.grade_id,
                canonical_grade=head.canonical_grade,
                property_name_std=head.property_name_std,
                value_role_bucket=value_role_bucket(head.value_role),
                conditions=head.conditions,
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
        distinct: list[TestCondition] = []
        for bucket in group:
            current = _test_condition_echo(bucket.conditions)
            if any(conditions_equal(current, previous) for previous in distinct):
                continue
            distinct.append(current)
        if len(distinct) >= 2:
            return True
    return False


def _test_condition(fact: GatedPropertyFact) -> TestCondition:
    return _test_condition_echo(fact.conditions)


def _test_condition_echo(echo: ConditionEcho) -> TestCondition:
    state = echo.condition_state if echo.condition_state is not None else "unspecified"
    return TestCondition(
        condition_state=state,
        condition_temp_c=echo.condition_temp_c,
        condition_humidity_pct=echo.condition_humidity_pct,
        condition_thickness_mm=echo.condition_thickness_mm,
        condition_load_mpa=echo.condition_load_mpa,
        condition_frequency_hz=echo.condition_frequency_hz,
        specimen_code=echo.specimen_code,
        test_standard_family=echo.test_standard_family,
    )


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
