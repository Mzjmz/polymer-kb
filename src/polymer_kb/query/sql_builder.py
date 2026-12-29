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
from polymer_kb.domain.properties import ul94_min_rating_set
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


_VIEW_COLUMNS_009 = (
    "condition_load_kg",
    "condition_direction",
)
_LOAD_KG_TOL = 0.05
_EXTRA_JSON_NUM_RE = (
    r"^[+-]?([0-9]{1,15}(\.[0-9]{0,15})?|\.[0-9]{1,15})([eE][+-]?[0-9]{1,2})?$"
)


@dataclass(frozen=True, slots=True)
class BuiltQuery:
    """SQL text plus the bound parameter mapping."""

    sql: str
    params: dict[str, Any]


def is_safe_property_disjunction(query: MultiPropertyFilterQuery) -> bool:
    """Return True only for single-grade pure property-lookup OR queries.

    Enforces a defense-in-depth double check against ``property_disjunction``:
    ``query.grade`` must be non-empty with a single target grade, at least two
    predicates must be present, and no predicate may carry numeric/enum filters.
    """

    if not query.property_disjunction:
        return False
    targets = _grade_targets(query)
    if not query.grade or not query.grade.strip() or len(targets) != 1:
        return False
    if len(query.predicates) < 2:
        return False
    for pred in query.predicates:
        if (
            pred.comparator is not None
            or pred.value_si is not None
            or pred.value_si_min is not None
            or pred.value_si_max is not None
            or pred.enum_value_std is not None
            or pred.enum_values_std
        ):
            return False
    return True


def build_multi_property_query(
    query: MultiPropertyFilterQuery,
    *,
    alias_scope_column: bool = False,
    condition_009_columns: bool = False,
) -> BuiltQuery:
    """Build a same-document, or explicit cross-document, AND query.

    Each predicate is its own CTE. ``allow_cross_doc_join`` is false by
    default, so the intersection key is ``(grade_id, doc_id)``. When
    ``is_safe_property_disjunction(query)`` is true, the single target grade
    returns any requested property row via ``UNION`` instead of requiring
    same-document intersection across all predicates. When
    ``alias_scope_column`` is true (post-``sql/009`` schema), approved alias
    lookups are strictly bound to ``ea.scope_tag = v.scope_tag``. When
    ``condition_009_columns`` is true (post-``sql/009`` view), SELECT projects
    and filters ``v.condition_load_kg`` / ``v.condition_direction`` directly;
    otherwise pre-009 queries fall back to ``v.condition_extra_json``.
    """

    params: dict[str, Any] = {}
    shared = _shared_clauses(query, params, alias_scope_column=alias_scope_column)
    view_cols = (
        (*_VIEW_COLUMNS, *_VIEW_COLUMNS_009)
        if condition_009_columns
        else _VIEW_COLUMNS
    )
    if not query.predicates:
        columns = ",\n    ".join(f"v.{name}" for name in view_cols)
        where = "\n  AND ".join(shared)
        sql = (
            "SELECT\n"
            f"    {columns},\n"
            "    0 AS predicate_idx,\n"
            "    'strict_guaranteed' AS match_certainty\n"
            "FROM v_searchable_properties v\n"
            f"WHERE {where}\n"
            "ORDER BY grade_id, doc_id, property_category, property_name_std, prop_id"
        )
        return BuiltQuery(sql=sql, params=params)
    ctes = [
        _predicate_cte(
            index,
            predicate,
            shared,
            params,
            condition_009_columns=condition_009_columns,
        )
        for index, predicate in enumerate(query.predicates)
    ]
    count = len(query.predicates)
    cross = query.allow_cross_doc_join
    partial_compare = bool(
        is_safe_property_disjunction(query)
        or (query.allow_partial_grade_comparison and _grade_targets(query))
    )
    parts = ctes + [
        "matched_keys AS (\n" + _matched_keys_sql(count, cross, partial_compare=partial_compare) + "\n)",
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


def _one_grade_clause(
    grade_name: str,
    norm_name: str,
    *,
    alias_scope_column: bool = False,
) -> str:
    """One grade match. ``grade`` / ``grade_norm`` keep the single-grade SQL."""

    alias_scope_sql = " AND ea.scope_tag = v.scope_tag" if alias_scope_column else ""
    return (
        "("
        f"v.grade_id = %({grade_name})s"
        f" OR LOWER(v.canonical_grade) = LOWER(%({grade_name})s)"
        f" OR LOWER(v.canonical_grade) = LOWER(%({norm_name})s)"
        " OR EXISTS ("
        "SELECT 1 FROM entity_aliases ea"
        " WHERE ea.grade_id = v.grade_id"
        " AND ea.approved = TRUE"
        f"{alias_scope_sql}"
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


def _scope_targets(query: MultiPropertyFilterQuery) -> list[str]:
    """Primary scope (raw, unstripped!) plus optional ``extra_scope_filters``."""

    raw = [query.caller_scope_filter]
    if query.extra_scope_filters:
        raw.extend(query.extra_scope_filters)
    out: list[str] = []
    seen: set[str] = set()
    for scope in raw:
        if not scope or scope in seen:
            continue
        seen.add(scope)
        out.append(scope)
    return out or [query.caller_scope_filter]


def _family_targets(query: MultiPropertyFilterQuery) -> list[str]:
    """``polymer_family`` plus ``polymer_families``, deduped case-insensitively."""

    raw: list[str] = []
    if query.polymer_family is not None:
        raw.append(query.polymer_family)
    if query.polymer_families:
        raw.extend(query.polymer_families)
    out: list[str] = []
    seen: set[str] = set()
    for family in raw:
        text = family.strip()
        if not text:
            continue
        key = text.upper()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def _shared_clauses(
    query: MultiPropertyFilterQuery,
    params: dict[str, Any],
    *,
    alias_scope_column: bool = False,
) -> list[str]:
    scopes = _scope_targets(query)
    if len(scopes) == 1:
        params["caller_scope_filter"] = scopes[0]
        clauses = ["v.scope_tag = %(caller_scope_filter)s"]
        if query.min_trust_level == "expert_verified":
            clauses.append("v.trust_level = 'expert_verified'")
        elif query.min_trust_level == "model_extracted":
            clauses.append("v.trust_level IN ('model_extracted', 'expert_verified')")
        elif _is_explicit_project_scope(scopes[0]):
            # PRD §3.2 keeps raw_fact out of public/internal and invalid/wildcard
            # routes; only an exact project:<code> scope admits auto-approved
            # LAB_EXPERIMENT raw_fact rows.
            clauses.append(
                "v.trust_level IN ('raw_fact', 'model_extracted', 'expert_verified')"
            )
        else:
            # raw_fact stays out of public, internal, and invalid/wildcard routes (PRD §3.2).
            clauses.append("v.trust_level IN ('model_extracted', 'expert_verified')")
    else:
        # Multi-scope comparison: enforce raw_fact isolation PER scope tag so
        # raw_fact rows on public/internal scopes can NEVER leak even when
        # compared alongside an authorized project:<code> scope.
        scope_parts: list[str] = []
        for idx, scope in enumerate(scopes):
            param_name = "caller_scope_filter" if idx == 0 else f"extra_scope_{idx - 1}"
            params[param_name] = scope
            if query.min_trust_level == "expert_verified":
                trust_clause = "v.trust_level = 'expert_verified'"
            elif query.min_trust_level == "model_extracted":
                trust_clause = "v.trust_level IN ('model_extracted', 'expert_verified')"
            elif _is_explicit_project_scope(scope):
                trust_clause = (
                    "v.trust_level IN ('raw_fact', 'model_extracted', 'expert_verified')"
                )
            else:
                trust_clause = "v.trust_level IN ('model_extracted', 'expert_verified')"
            scope_parts.append(f"(v.scope_tag = %({param_name})s AND {trust_clause})")
        clauses = ["(" + " OR ".join(scope_parts) + ")"]
    families = _family_targets(query)
    if len(families) == 1:
        params["polymer_family"] = families[0]
        clauses.append("UPPER(v.polymer_family) = UPPER(%(polymer_family)s)")
    elif len(families) >= 2:
        fam_placeholders: list[str] = []
        for idx, family in enumerate(families):
            name = f"polymer_family_{idx}"
            params[name] = family
            fam_placeholders.append(f"UPPER(%({name})s)")
        clauses.append(f"UPPER(v.polymer_family) IN ({', '.join(fam_placeholders)})")
    if query.manufacturer is not None:
        params["manufacturer"] = query.manufacturer
        clauses.append("LOWER(v.manufacturer) = LOWER(%(manufacturer)s)")
    targets = _grade_targets(query)
    if len(targets) == 1:
        params["grade"] = targets[0]
        params["grade_norm"] = _grade_norm(targets[0])
        clauses.append(
            _one_grade_clause(
                "grade",
                "grade_norm",
                alias_scope_column=alias_scope_column,
            )
        )
    elif len(targets) >= 2:
        parts: list[str] = []
        for index, target in enumerate(targets):
            grade_name = f"grade_{index}"
            norm_name = f"grade_norm_{index}"
            params[grade_name] = target
            params[norm_name] = _grade_norm(target)
            parts.append(
                _one_grade_clause(
                    grade_name,
                    norm_name,
                    alias_scope_column=alias_scope_column,
                )
            )
        clauses.append("(" + " OR ".join(parts) + ")")
    return clauses


def _predicate_cte(
    index: int,
    predicate: PropertyPredicate,
    shared: list[str],
    params: dict[str, Any],
    *,
    condition_009_columns: bool = False,
) -> str:
    certainty = _CERTAINTY[predicate.range_match_policy]
    if not re.fullmatch(r"[a-z_]+", certainty):
        raise ValueError(f"refusing to embed match certainty {certainty!r}")
    clauses = list(shared)
    clauses.extend(
        _predicate_clauses(
            index,
            predicate,
            params,
            condition_009_columns=condition_009_columns,
        )
    )
    view_cols = (
        (*_VIEW_COLUMNS, *_VIEW_COLUMNS_009)
        if condition_009_columns
        else _VIEW_COLUMNS
    )
    columns = ",\n        ".join(f"v.{name}" for name in view_cols)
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
    *,
    condition_009_columns: bool = False,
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
    effective_enums: list[str] = []
    if predicate.enum_values_std:
        effective_enums = list(predicate.enum_values_std)
    elif (
        predicate.ul94_at_least
        and predicate.enum_value_std is not None
        and predicate.property_name_std == "ul94_rating"
    ):
        effective_enums = list(ul94_min_rating_set(predicate.enum_value_std))
    elif predicate.enum_value_std is not None:
        effective_enums = [predicate.enum_value_std]
    if len(effective_enums) == 1:
        params[f"{prefix}_enum"] = effective_enums[0]
        clauses.append(
            "("
            "v.value_relation = 'enum'"
            f" AND v.enum_value_std = %({prefix}_enum)s"
            ")"
        )
    elif len(effective_enums) >= 2:
        enum_placeholders: list[str] = []
        for enum_idx, val in enumerate(effective_enums):
            name = f"{prefix}_enum_{enum_idx}"
            params[name] = val
            enum_placeholders.append(f"%({name})s")
        clauses.append(
            "("
            "v.value_relation = 'enum'"
            f" AND v.enum_value_std IN ({', '.join(enum_placeholders)})"
            ")"
        )
    numeric = _numeric_clause(index, predicate, params)
    if numeric is not None:
        clauses.append(numeric)
    clauses.extend(
        _condition_clauses(
            index,
            predicate,
            params,
            condition_009_columns=condition_009_columns,
        )
    )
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
        return (
            "("
            "v.si_upper IS NULL"
            f" OR (v.si_upper_inclusive AND v.si_upper >= %({target})s - %({tol})s)"
            f" OR ((NOT v.si_upper_inclusive) AND v.si_upper > %({target})s)"
            ")"
        )
    if comparator == "gt":
        return f"(v.si_upper IS NULL OR v.si_upper > %({target})s)"
    if comparator == "lte":
        return (
            "("
            "v.si_lower IS NULL"
            f" OR (v.si_lower_inclusive AND v.si_lower <= %({target})s + %({tol})s)"
            f" OR ((NOT v.si_lower_inclusive) AND v.si_lower < %({target})s)"
            ")"
        )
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
    *,
    condition_009_columns: bool = False,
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
    if predicate.condition_thickness_mm is not None:
        target = f"{prefix}_thk"
        tol = f"{prefix}_thk_tol"
        params[target] = predicate.condition_thickness_mm
        params[tol] = predicate.condition_thickness_tol_mm
        if predicate.thickness_envelope_max:
            # One-sided UL94/flame thickness envelope: passing at <= T is strictly
            # harder than passing at T (e.g., 0.8 mm satisfies <= 1.6 mm).
            clauses.append(
                "("
                "v.condition_thickness_mm IS NOT NULL"
                f" AND v.condition_thickness_mm <= %({target})s + %({tol})s"
                ")"
            )
        else:
            clauses.append(
                "("
                "v.condition_thickness_mm IS NOT NULL"
                f" AND ABS(v.condition_thickness_mm - %({target})s) <= %({tol})s"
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
    if predicate.condition_load_kg is not None:
        lo_name = f"{prefix}_load_kg_lo"
        hi_name = f"{prefix}_load_kg_hi"
        params[lo_name] = float(predicate.condition_load_kg) - _LOAD_KG_TOL
        params[hi_name] = float(predicate.condition_load_kg) + _LOAD_KG_TOL
        if condition_009_columns:
            clauses.append(
                "("
                "v.condition_load_kg IS NOT NULL"
                f" AND v.condition_load_kg BETWEEN %({lo_name})s AND %({hi_name})s"
                ")"
            )
        else:
            clauses.append(
                "("
                "v.condition_extra_json->>'load_kg' IS NOT NULL"
                f" AND (CASE WHEN v.condition_extra_json->>'load_kg' ~ '{_EXTRA_JSON_NUM_RE}'"
                " THEN (v.condition_extra_json->>'load_kg')::double precision END)"
                f" BETWEEN %({lo_name})s AND %({hi_name})s"
                ")"
            )
    if predicate.condition_direction is not None:
        dir_name = f"{prefix}_direction"
        params[dir_name] = predicate.condition_direction
        if condition_009_columns:
            clauses.append(
                "("
                "v.condition_direction IS NOT NULL"
                f" AND UPPER(v.condition_direction) = UPPER(%({dir_name})s)"
                ")"
            )
        else:
            clauses.append(
                "("
                "v.condition_extra_json->>'direction' IS NOT NULL"
                f" AND UPPER(v.condition_extra_json->>'direction') = UPPER(%({dir_name})s)"
                ")"
            )
    return clauses


def _matched_keys_sql(
    count: int,
    cross_doc: bool,
    *,
    partial_compare: bool = False,
) -> str:
    columns = "grade_id" if cross_doc else "grade_id, doc_id"
    # DISTINCT keeps the join from repeating every fact once per sibling row.
    set_op = "\n    UNION\n" if partial_compare else "\n    INTERSECT\n"
    parts = [
        f"    SELECT DISTINCT {columns} FROM pred_{index}" for index in range(count)
    ]
    return set_op.join(parts)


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
