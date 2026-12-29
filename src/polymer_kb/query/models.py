"""Strongly typed query and gate-result contracts (PRD §4.5).

Field names, types, and defaults of ``PropertyPredicate`` and
``MultiPropertyFilterQuery`` match the specification one to one.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from polymer_kb.domain.properties import (
    PROPERTY_VOCABULARY,
    canonicalize_ul94_rating,
    ul94_min_rating_set,
)

_NUMERIC_COMPARATORS = frozenset({"eq", "gt", "gte", "lt", "lte"})
_TOLERANCE_FIELDS = (
    "condition_temp_tol_c",
    "condition_humidity_tol_pct",
    "condition_load_tol_mpa",
    "condition_thickness_tol_mm",
    "condition_frequency_rel_tol",
)
UL94_RATINGS = frozenset({"V-0", "V-1", "V-2", "HB", "5VA", "5VB"})


class PropertyPredicate(BaseModel):
    """One property comparison, including optional test-condition filters."""

    property_name_std: str
    comparator: Literal["eq", "gt", "gte", "lt", "lte", "between"] | None = None
    value_si: float | None = Field(default=None, allow_inf_nan=False)
    value_si_min: float | None = Field(default=None, allow_inf_nan=False)
    value_si_max: float | None = Field(default=None, allow_inf_nan=False)
    enum_value_std: str | None = None
    enum_values_std: list[str] | None = None
    ul94_at_least: bool = False
    thickness_envelope_max: bool = False
    range_match_policy: Literal["strict_guaranteed", "overlap_candidate"] = (
        "strict_guaranteed"
    )
    allow_approximate: bool = False
    value_role: Literal["typical_or_nominal", "typical", "nominal", "min", "max", "any"] = (
        "typical_or_nominal"
    )
    test_standard_family: str | None = None
    test_standard_raw: str | None = None
    specimen_code: str | None = None
    condition_state: Literal["dry", "conditioned", "unspecified"] | None = None
    condition_temp_c: float | None = Field(default=None, allow_inf_nan=False)
    condition_temp_tol_c: float = Field(default=2.0, allow_inf_nan=False)
    condition_humidity_pct: float | None = Field(default=None, allow_inf_nan=False)
    condition_humidity_tol_pct: float = Field(default=5.0, allow_inf_nan=False)
    condition_load_mpa: float | None = Field(default=None, allow_inf_nan=False)
    condition_load_tol_mpa: float = Field(default=0.05, allow_inf_nan=False)
    condition_load_kg: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    condition_direction: Literal["MD", "TD", "ISO", "IN_PLANE", "THROUGH_PLANE"] | None = None
    condition_thickness_mm: float | None = Field(default=None, allow_inf_nan=False)
    condition_thickness_tol_mm: float = Field(default=0.05, allow_inf_nan=False)
    condition_frequency_hz: float | None = Field(default=None, allow_inf_nan=False)
    condition_frequency_rel_tol: float = Field(default=0.05, allow_inf_nan=False)

    @model_validator(mode="after")
    def _validate_predicate(self) -> PropertyPredicate:
        if self.property_name_std not in PROPERTY_VOCABULARY:
            raise ValueError(
                f"property_name_std {self.property_name_std!r} "
                "is not in PROPERTY_VOCABULARY"
            )
        if self.comparator == "between":
            if self.value_si_min is None or self.value_si_max is None:
                raise ValueError("between requires value_si_min and value_si_max")
            if self.value_si_min > self.value_si_max:
                raise ValueError("value_si_min must be <= value_si_max")
        elif self.comparator in _NUMERIC_COMPARATORS and self.value_si is None:
            raise ValueError(f"{self.comparator} requires value_si")
        if self.ul94_at_least and self.property_name_std != "ul94_rating":
            raise ValueError("ul94_at_least is only valid for ul94_rating")
        if self.property_name_std == "ul94_rating":
            if self.enum_value_std is not None:
                canonical = canonicalize_ul94_rating(self.enum_value_std)
                if canonical is None or canonical not in UL94_RATINGS:
                    raise ValueError(
                        f"enum_value_std {self.enum_value_std!r} is not a UL94 rating"
                    )
                self.enum_value_std = canonical
            if self.enum_values_std is not None:
                cleaned_enums: list[str] = []
                seen_enums: set[str] = set()
                for item in self.enum_values_std:
                    canonical_item = canonicalize_ul94_rating(item)
                    if canonical_item is None or canonical_item not in UL94_RATINGS:
                        raise ValueError(
                            f"enum_values_std item {item!r} is not a UL94 rating"
                        )
                    if canonical_item not in seen_enums:
                        seen_enums.add(canonical_item)
                        cleaned_enums.append(canonical_item)
                if not cleaned_enums:
                    raise ValueError("enum_values_std must not be empty")
                self.enum_values_std = cleaned_enums
            if self.ul94_at_least:
                if self.enum_value_std is None:
                    raise ValueError("ul94_at_least requires enum_value_std")
                expanded = list(ul94_min_rating_set(self.enum_value_std))
                if self.enum_values_std is None:
                    self.enum_values_std = expanded
                else:
                    merged = list(expanded)
                    for item in self.enum_values_std:
                        if item not in merged:
                            merged.append(item)
                    self.enum_values_std = merged
        for name in _TOLERANCE_FIELDS:
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be >= 0")
        return self


class MultiPropertyFilterQuery(BaseModel):
    """Cross-property AND query. Default intersection is one document."""

    grade: str | None = None
    grades: list[str] | None = None
    polymer_family: str | None = None
    polymer_families: list[str] | None = None
    manufacturer: str | None = None
    predicates: list[PropertyPredicate] = Field(default_factory=list)
    allow_cross_doc_join: bool = False  # 默认同文档 (grade_id, doc_id) 交集
    caller_scope_filter: str = "public"  # 调用方传入过滤条件（非鉴权）
    extra_scope_filters: list[str] | None = None
    min_trust_level: Literal["model_extracted", "expert_verified"] | None = None
    allow_partial_grade_comparison: bool = False
    sort_by: str | None = None
    sort_direction: Literal["asc", "desc"] = "desc"
    top_n: int | None = None
    compute_pareto: bool = False
    enable_near_miss: bool = True
    property_disjunction: bool = False
    include_conflicts: bool = False

    @model_validator(mode="after")
    def _normalize_grades(self) -> MultiPropertyFilterQuery:
        if self.grades is not None:
            cleaned: list[str] = []
            seen: set[str] = set()
            for item in self.grades:
                text = item.strip()
                if not text or text in seen:
                    continue
                seen.add(text)
                cleaned.append(text)
            self.grades = cleaned or None
        if self.polymer_families is not None:
            fams: list[str] = []
            seen_fams: set[str] = set()
            for item in self.polymer_families:
                text = item.strip().upper()
                if not text or text in seen_fams:
                    continue
                seen_fams.add(text)
                fams.append(text)
            self.polymer_families = fams or None
        if self.extra_scope_filters is not None:
            scopes: list[str] = []
            seen_scopes: set[str] = set()
            for item in self.extra_scope_filters:
                if not isinstance(item, str) or not item:
                    raise ValueError("extra_scope_filters items must be non-empty strings")
                if item != item.strip() or any(ord(ch) < 32 or ch.isspace() for ch in item):
                    raise ValueError(
                        f"extra_scope_filters item {item!r} must not contain whitespace or control characters"
                    )
                if "*" in item:
                    raise ValueError(
                        f"extra_scope_filters item {item!r} must not contain wildcards"
                    )
                if item in seen_scopes:
                    continue
                seen_scopes.add(item)
                scopes.append(item)
            self.extra_scope_filters = scopes or None
        if self.top_n is not None and self.top_n < 1:
            raise ValueError("top_n must be >= 1")
        if not self.predicates and not self.grade and not self.grades:
            raise ValueError(
                "predicates must be non-empty unless grade or grades is specified"
            )
        return self


class CellCitation(BaseModel):
    """Cell-level citation taken from a gated property row."""

    doc_id: str
    block_id: str
    evidence_quote: str | None = None
    evidence_page: int | None = None
    evidence_bbox: Any = None
    source_row_idx: int | None = None
    source_col_idx: int | None = None
    bound_col_header: str | None = None
    bound_footnote_markers: list[Any] = Field(default_factory=list)


class ConditionEcho(BaseModel):
    """Full test-condition echo. Null columns stay present."""

    test_standard_raw: str | None = None
    test_standard_family: str | None = None
    specimen_code: str | None = None
    condition_state: Literal["dry", "conditioned", "unspecified"] | None = None
    condition_temp_c: float | None = None
    condition_humidity_pct: float | None = None
    condition_load_mpa: float | None = None
    condition_load_kg: float | None = None
    condition_direction: str | None = None
    condition_thickness_mm: float | None = None
    condition_frequency_hz: float | None = None
    condition_extra_json: dict[str, Any] = Field(default_factory=dict)


class GatedPropertyFact(BaseModel):
    """One searchable fact rendered only from a gated SQL row."""

    prop_id: str
    doc_id: str
    doc_revision: str
    block_id: str
    grade_id: str
    canonical_grade: str
    polymer_family: str
    manufacturer: str | None = None
    property_category: str
    property_name_std: str
    property_name_raw: str | None = None
    value_role: str
    raw_value_str: str | None = None
    raw_unit: str | None = None
    value_relation: str
    si_lower: float | None = None
    si_lower_inclusive: bool
    si_upper: float | None = None
    si_upper_inclusive: bool
    is_approximate: bool
    si_unit: str | None = None
    enum_value_std: str | None = None
    enum_values_std: list[str] | None = None
    ul94_at_least: bool = False
    thickness_envelope_max: bool = False
    trust_level: str
    review_status: str
    scope_tag: str
    doc_type: str | None = None
    authority_tier: str | None = None
    match_certainty: Literal["strict_guaranteed", "possible_overlap"]
    predicate_idx: int
    conditions: ConditionEcho
    citation: CellCitation


class ConditionBucketGroup(BaseModel):
    """Facts that share a grade, property, role bucket, and condition key."""

    grade_id: str
    canonical_grade: str
    property_name_std: str
    value_role_bucket: str
    conditions: ConditionEcho
    facts: list[GatedPropertyFact]
    multi_source_values: bool


class GatedQueryResult(BaseModel):
    """Structured hard-gate result. An empty intersection abstains."""

    abstained: bool
    abstention_reason: str | None
    allow_cross_doc_join: bool
    cross_document_synthesis_warning: bool
    multi_source_values: bool
    multi_condition_bucket_warning: bool
    rows: list[GatedPropertyFact]
    allowed_block_ids: list[str]
    buckets: list[ConditionBucketGroup]
    near_miss_candidates: list[dict[str, Any]] = Field(default_factory=list)
    pareto_grade_ids: list[str] = Field(default_factory=list)
    conflict_alternatives: list[GatedPropertyFact] = Field(default_factory=list)
    fallback_mode: str | None = None
    analogy_suggestions: list[dict[str, Any]] = Field(default_factory=list)
