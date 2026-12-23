"""Parameterized PostgreSQL hard-gate SQL for multi-property AND queries.

Every caller-supplied value is bound with a psycopg named placeholder.
The only relation read for property facts is ``v_searchable_properties``.
Approved grade aliases are an exact lookup on ``entity_aliases``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from polymer_kb.domain.intervals import compute_tol
from polymer_kb.query.models import MultiPropertyFilterQuery, PropertyPredicate

_GRADE_MARKS = ("®", "™", "©")
_EXPLICIT_PROJECT_SCOPE_RE = re.compile(
    r"project:[a-z0-9][a-z0-9_-]{0,55}",
    re.ASCII,
)
_CERTAINTY = {
    "strict_guaranteed": "strict_guaranteed",
    "overlap_candidate": "possible_overlap",
}
_VIEW_COLUMNS = (
    "prop_id",
    "doc_id",
    "doc_revision",
    "block_id",
    "grade_id",
    "canonical_grade",
    "polymer_family",
    "manufacturer",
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
    "trust_level",
    "review_status",
    "scope_tag",
    "test_standard_raw",
    "test_standard_family",
    "specimen_code",
    "condition_state",
    "condition_temp_c",
    "condition_humidity_pct",
    "condition_load_mpa",
    "condition_thickness_mm",
    "condition_frequency_hz",
    "condition_extra_json",
    "evidence_quote",
    "evidence_page",
    "evidence_bbox",
    "source_row_idx",
    "source_col_idx",
    "bound_col_header",
    "bound_footnote_markers",
)


@dataclass(frozen=True, slots=True)
class BuiltQuery:
    """SQL text plus the bound parameter mapping."""

    sql: str
    params: dict[str, Any]


def build_multi_property_query(query: MultiPropertyFilterQuery) -> BuiltQuery:
    """Build a same-document, or explicit cross-document, AND query.

    Each predicate is its own CTE. ``allow_cross_doc_join`` is false by
    default, so the intersection key is ``(grade_id, doc_id)``.
    """

    params: dict[str, Any] = {}
    shared = _shared_clauses(query, params)
    ctes = [
        _predicate_cte(index, predicate, shared, params)
        for index, predicate in enumerate(query.predicates)
    ]
    count = len(query.predicates)
    cross = query.allow_cross_doc_join
    parts = ctes + [
        "matched_keys AS (\n" + _matched_keys_sql(count, cross) + "\n)",
        "gated AS (\n" + _union_sql(count, cross) + "\n)",
    ]
    sql = (
        "WITH "
        + ",\n".join(parts)
        + "\nSELECT * FROM gated\n"
        + "ORDER BY grade_id, doc_id, predicate_idx, property_name_std, prop_id"
    )
    return BuiltQuery(sql=sql, params=params)


def _grade_norm(grade: str) -> str:
    """Strip marks and collapse whitespace. Case is folded in SQL."""

    cleaned = grade
    for mark in _GRADE_MARKS:
        cleaned = cleaned.replace(mark, "")
    return " ".join(cleaned.split())


def _one_grade_clause(grade_name: str, norm_name: str) -> str:
    """One grade match. ``grade`` / ``grade_norm`` keep the single-grade SQL."""

    return (
        "("
        f"v.grade_id = %({grade_name})s"
        f" OR LOWER(v.canonical_grade) = LOWER(%({grade_name})s)"
        f" OR LOWER(v.canonical_grade) = LOWER(%({norm_name})s)"
        " OR EXISTS ("
        "SELECT 1 FROM entity_aliases ea"
        " WHERE ea.grade_id = v.grade_id"
        " AND ea.approved = TRUE"
        f" AND LOWER(ea.alias_normalized) = LOWER(%({norm_name})s)"
        ")"
        ")"
    )


def _grade_targets(query: MultiPropertyFilterQuery) -> list[str]:
    """``grade`` then ``grades``, de-duplicated by casefold, first surface kept."""

    raw: list[str] = []
    if query.grade is not None:
        raw.append(query.grade)
    if query.grades:
        raw.extend(query.grades)
    targets: list[str] = []
    seen: set[str] = set()
    for grade in raw:
        key = grade.casefold()
        if key in seen:
            continue
        seen.add(key)
        targets.append(grade)
    return targets


def _is_explicit_project_scope(scope_tag: str) -> bool:
    """Return True only for an exact lowercase ``project:<code>`` scope tag."""

    return (
        isinstance(scope_tag, str)
        and len(scope_tag) <= 64
        and _EXPLICIT_PROJECT_SCOPE_RE.fullmatch(scope_tag) is not None
    )


def _shared_clauses(
    query: MultiPropertyFilterQuery,
    params: dict[str, Any],
) -> list[str]:
    params["caller_scope_filter"] = query.caller_scope_filter
    clauses = ["v.scope_tag = %(caller_scope_filter)s"]
    if query.min_trust_level == "expert_verified":
        clauses.append("v.trust_level = 'expert_verified'")
    elif query.min_trust_level == "model_extracted":
        clauses.append("v.trust_level IN ('model_extracted', 'expert_verified')")
    elif _is_explicit_project_scope(query.caller_scope_filter):
        # PRD §3.2 keeps raw_fact out of public/internal and invalid/wildcard
        # routes; only an exact project:<code> scope admits auto-approved
        # LAB_EXPERIMENT raw_fact rows.
        clauses.append(
            "v.trust_level IN ('raw_fact', 'model_extracted', 'expert_verified')"
        )
    else:
        # raw_fact stays out of public, internal, and invalid/wildcard routes (PRD §3.2).
        clauses.append("v.trust_level IN ('model_extracted', 'expert_verified')")
    if query.polymer_family is not None:
        params["polymer_family"] = query.polymer_family
        clauses.append("UPPER(v.polymer_family) = UPPER(%(polymer_family)s)")
    if query.manufacturer is not None:
        params["manufacturer"] = query.manufacturer
        clauses.append("LOWER(v.manufacturer) = LOWER(%(manufacturer)s)")
    targets = _grade_targets(query)
    if len(targets) == 1:
        params["grade"] = targets[0]
        params["grade_norm"] = _grade_norm(targets[0])
        clauses.append(_one_grade_clause("grade", "grade_norm"))
    elif len(targets) >= 2:
        parts: list[str] = []
        for index, target in enumerate(targets):
            grade_name = f"grade_{index}"
            norm_name = f"grade_norm_{index}"
            params[grade_name] = target
            params[norm_name] = _grade_norm(target)
            parts.append(_one_grade_clause(grade_name, norm_name))
        clauses.append("(" + " OR ".join(parts) + ")")
    return clauses


def _predicate_cte(
    index: int,
    predicate: PropertyPredicate,
    shared: list[str],
    params: dict[str, Any],
) -> str:
    certainty = _CERTAINTY[predicate.range_match_policy]
    if not re.fullmatch(r"[a-z_]+", certainty):
        raise ValueError(f"refusing to embed match certainty {certainty!r}")
    clauses = list(shared)
    clauses.extend(_predicate_clauses(index, predicate, params))
    columns = ",\n        ".join(f"v.{name}" for name in _VIEW_COLUMNS)
    where = "\n      AND ".join(clauses)
    return (
        f"pred_{index} AS (\n"
        f"    SELECT\n"
        f"        {columns},\n"
        f"        {index} AS predicate_idx,\n"
        f"        '{certainty}' AS match_certainty\n"
        f"    FROM v_searchable_properties v\n"
        f"    WHERE {where}\n"
        f")"
    )


def _predicate_clauses(
    index: int,
    predicate: PropertyPredicate,
    params: dict[str, Any],
) -> list[str]:
    prefix = f"p{index}"
    params[f"{prefix}_prop"] = predicate.property_name_std
    clauses = [f"v.property_name_std = %({prefix}_prop)s"]
    if predicate.value_role == "typical_or_nominal":
        clauses.append("v.value_role IN ('typical', 'nominal')")
    elif predicate.value_role == "any":
        pass
    else:
        params[f"{prefix}_role"] = predicate.value_role
        clauses.append(f"v.value_role = %({prefix}_role)s")
    if not predicate.allow_approximate:
        clauses.append("v.is_approximate = FALSE")
    if predicate.enum_value_std is not None:
        params[f"{prefix}_enum"] = predicate.enum_value_std
        clauses.append(
            "("
            "v.value_relation = 'enum'"
            f" AND v.enum_value_std = %({prefix}_enum)s"
            ")"
        )
    numeric = _numeric_clause(index, predicate, params)
    if numeric is not None:
        clauses.append(numeric)
    clauses.extend(_condition_clauses(index, predicate, params))
    return clauses


def _numeric_clause(
    index: int,
    predicate: PropertyPredicate,
    params: dict[str, Any],
) -> str | None:
    comparator = predicate.comparator
    if comparator is None:
        return None
    prefix = f"p{index}"
    if comparator == "between":
        assert predicate.value_si_min is not None
        assert predicate.value_si_max is not None
        low = predicate.value_si_min
        high = predicate.value_si_max
        params[f"{prefix}_a"] = low
        params[f"{prefix}_b"] = high
        if predicate.range_match_policy == "strict_guaranteed":
            params[f"{prefix}_tol_a"] = compute_tol(
                low, property_name_std=predicate.property_name_std
            )
            params[f"{prefix}_tol_b"] = compute_tol(
                high, property_name_std=predicate.property_name_std
            )
            return (
                "("
                + _strict_gte(f"{prefix}_a", f"{prefix}_tol_a")
                + " AND "
                + _strict_lte(f"{prefix}_b", f"{prefix}_tol_b")
                + ")"
            )
        params[f"{prefix}_tol_span"] = max(
            compute_tol(low, property_name_std=predicate.property_name_std),
            compute_tol(high, property_name_std=predicate.property_name_std),
        )
        return _overlap(
            _overlap_closed_span(f"{prefix}_a", f"{prefix}_b", f"{prefix}_tol_span")
        )

    assert predicate.value_si is not None
    target = predicate.value_si
    params[f"{prefix}_t"] = target
    needs_tol = not (
        predicate.range_match_policy == "overlap_candidate"
        and comparator in {"gt", "lt"}
    )
    tol_name = f"{prefix}_tol"
    if needs_tol:
        params[tol_name] = compute_tol(
            target, property_name_std=predicate.property_name_std
        )
    if predicate.range_match_policy == "strict_guaranteed":
        return _strict_comparator(comparator, f"{prefix}_t", tol_name)
    return _overlap(_overlap_comparator(comparator, f"{prefix}_t", tol_name))


def _strict_comparator(comparator: str, target: str, tol: str) -> str:
    if comparator == "gte":
        return _strict_gte(target, tol)
    if comparator == "gt":
        return _strict_gt(target, tol)
    if comparator == "lte":
        return _strict_lte(target, tol)
    if comparator == "lt":
        return _strict_lt(target, tol)
    if comparator == "eq":
        return (
            "("
            "v.value_relation = 'exact'"
            " AND v.si_lower IS NOT NULL"
            f" AND ABS(v.si_lower - %({target})s) <= %({tol})s"
            ")"
        )
    raise ValueError(f"unsupported comparator: {comparator}")


def _strict_gte(target: str, tol: str) -> str:
    return (
        "("
        "v.si_lower IS NOT NULL"
        f" AND v.si_lower >= %({target})s - %({tol})s"
        ")"
    )


def _strict_gt(target: str, tol: str) -> str:
    return (
        "("
        "v.si_lower IS NOT NULL AND ("
        f"v.si_lower > %({target})s"
        " OR ("
        f"ABS(v.si_lower - %({target})s) <= %({tol})s"
        " AND v.si_lower_inclusive = FALSE"
        ")"
        ")"
        ")"
    )


def _strict_lte(target: str, tol: str) -> str:
    return (
        "("
        "v.si_upper IS NOT NULL"
        f" AND v.si_upper <= %({target})s + %({tol})s"
        ")"
    )


def _strict_lt(target: str, tol: str) -> str:
    return (
        "("
        "v.si_upper IS NOT NULL AND ("
        f"v.si_upper < %({target})s"
        " OR ("
        f"ABS(v.si_upper - %({target})s) <= %({tol})s"
        " AND v.si_upper_inclusive = FALSE"
        ")"
        ")"
        ")"
    )


def _overlap(body: str) -> str:
    return f"(NOT (v.si_lower IS NULL AND v.si_upper IS NULL) AND {body})"


def _overlap_comparator(comparator: str, target: str, tol: str) -> str:
    if comparator == "gte":
        return f"(v.si_upper IS NULL OR v.si_upper >= %({target})s - %({tol})s)"
    if comparator == "gt":
        return f"(v.si_upper IS NULL OR v.si_upper > %({target})s)"
    if comparator == "lte":
        return f"(v.si_lower IS NULL OR v.si_lower <= %({target})s + %({tol})s)"
    if comparator == "lt":
        return f"(v.si_lower IS NULL OR v.si_lower < %({target})s)"
    if comparator == "eq":
        return _overlap_closed_span(target, target, tol)
    raise ValueError(f"unsupported comparator: {comparator}")


def _overlap_closed_span(low: str, high: str, tol: str) -> str:
    """Intersect the row with closed ``[low, high]`` using one tolerance.

    This is ``intervals_intersect`` against a closed query interval.
    A missing bound is infinity. Closed endpoints may touch within ``tol``;
    an open endpoint touches only when the value lies strictly inside.
    """

    return (
        "("
        "NOT ("
        "("
        "v.si_upper IS NOT NULL AND ("
        f"(v.si_upper_inclusive AND v.si_upper < %({low})s - %({tol})s)"
        " OR ("
        "(NOT v.si_upper_inclusive)"
        f" AND v.si_upper <= %({low})s"
        ")"
        ")"
        ")"
        " OR ("
        "v.si_lower IS NOT NULL AND ("
        f"(v.si_lower_inclusive AND %({high})s < v.si_lower - %({tol})s)"
        " OR ("
        "(NOT v.si_lower_inclusive)"
        f" AND %({high})s <= v.si_lower"
        ")"
        ")"
        ")"
        ")"
        ")"
    )


def _condition_clauses(
    index: int,
    predicate: PropertyPredicate,
    params: dict[str, Any],
) -> list[str]:
    prefix = f"p{index}"
    clauses: list[str] = []
    text_filters = (
        ("condition_state", predicate.condition_state, "state"),
        ("test_standard_family", predicate.test_standard_family, "family"),
        ("test_standard_raw", predicate.test_standard_raw, "raw_std"),
        ("specimen_code", predicate.specimen_code, "specimen"),
    )
    for column, value, suffix in text_filters:
        if value is None:
            continue
        name = f"{prefix}_{suffix}"
        params[name] = value
        clauses.append(f"(v.{column} IS NOT NULL AND v.{column} = %({name})s)")
    absolute_filters = (
        (
            "condition_temp_c",
            predicate.condition_temp_c,
            predicate.condition_temp_tol_c,
            "temp",
        ),
        (
            "condition_humidity_pct",
            predicate.condition_humidity_pct,
            predicate.condition_humidity_tol_pct,
            "rh",
        ),
        (
            "condition_load_mpa",
            predicate.condition_load_mpa,
            predicate.condition_load_tol_mpa,
            "load",
        ),
        (
            "condition_thickness_mm",
            predicate.condition_thickness_mm,
            predicate.condition_thickness_tol_mm,
            "thk",
        ),
    )
    for column, value, tolerance, suffix in absolute_filters:
        if value is None:
            continue
        target = f"{prefix}_{suffix}"
        tol = f"{prefix}_{suffix}_tol"
        params[target] = value
        params[tol] = tolerance
        clauses.append(
            "("
            f"v.{column} IS NOT NULL"
            f" AND ABS(v.{column} - %({target})s) <= %({tol})s"
            ")"
        )
    if predicate.condition_frequency_hz is not None:
        target = f"{prefix}_freq"
        tol = f"{prefix}_freq_tol"
        params[target] = predicate.condition_frequency_hz
        params[tol] = predicate.condition_frequency_rel_tol
        clauses.append(
            "("
            "v.condition_frequency_hz IS NOT NULL"
            f" AND ABS(v.condition_frequency_hz - %({target})s) <= ("
            f"%({tol})s * GREATEST("
            "ABS(v.condition_frequency_hz),"
            f" ABS(%({target})s)"
            ") + 1e-12)"
            ")"
        )
    return clauses


def _matched_keys_sql(count: int, cross_doc: bool) -> str:
    columns = "grade_id" if cross_doc else "grade_id, doc_id"
    # DISTINCT keeps the join from repeating every fact once per sibling row.
    parts = [
        f"    SELECT DISTINCT {columns} FROM pred_{index}" for index in range(count)
    ]
    return "\n    INTERSECT\n".join(parts)


def _union_sql(count: int, cross_doc: bool) -> str:
    if cross_doc:
        join = "p.grade_id = k.grade_id"
    else:
        join = "p.grade_id = k.grade_id AND p.doc_id = k.doc_id"
    parts = [
        f"    SELECT p.* FROM pred_{index} p"
        f" INNER JOIN matched_keys k ON {join}"
        for index in range(count)
    ]
    return "\n    UNION ALL\n".join(parts)
