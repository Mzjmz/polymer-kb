"""Frozen shared contracts for L5 project experiments (Wave 6)."""

from __future__ import annotations

import hashlib
import math
import re
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field

from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.domain.properties import (
    PROPERTY_VOCABULARY,
    UnknownPropertyError,
    UnsupportedUnitError,
    canonicalize_ul94_rating,
    normalize_property_value,
)

COMPONENT_ROLES: tuple[str, ...] = (
    "matrix",
    "filler",
    "flame_retardant",
    "toughener",
    "compatibilizer",
    "antioxidant",
    "lubricant",
    "curing_agent",
    "catalyst",
    "nucleating_agent",
    "other",
)

AMOUNT_UNITS: tuple[str, ...] = ("wt%", "phr", "mol%", "vol%", "g")

PROCESS_STAGES: tuple[str, ...] = (
    "drying",
    "compounding",
    "injection",
    "molding",
    "annealing",
    "curing",
    "post_curing",
    "other",
)

PROJECT_STATUSES: tuple[str, ...] = ("active", "completed", "archived")

RUN_STATUSES: tuple[str, ...] = (
    "passed",
    "partial",
    "failed",
    "aborted",
    "pending_test",
    "completed",
)

OUTCOME_TYPES: tuple[str, ...] = (
    "observation",
    "failure_mode",
    "characterization_note",
    "next_step_note",
)

OUTCOME_SEVERITIES: tuple[str, ...] = ("info", "warning", "blocker")

FAILURE_CATEGORIES: tuple[str, ...] = (
    "dispersion_poor",
    "thermal_degradation",
    "blooming_migration",
    "process_instability",
    "brittle_fracture",
    "warpage_shrinkage",
    "curing_defect",
    "other",
)

TARGET_OPS: tuple[str, ...] = (">=", "<=", ">", "<", "==", "range")

_PROJECT_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
_CONSERVATION_TOL = 0.5
_MAX_BLOCK_ID_LEN = 110


def _sha12(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def normalize_project_code(project_code: str) -> str:
    """Normalize and validate a project code matching ``^[a-z0-9][a-z0-9_-]{1,47}$``."""

    normalized = re.sub(r"\s+", "_", project_code.strip().lower())
    if not _PROJECT_CODE_RE.fullmatch(normalized):
        raise ValueError(
            f"invalid project_code {project_code!r}: normalized {normalized!r} "
            "must match ^[a-z0-9][a-z0-9_-]{1,47}$"
        )
    return normalized


def _clean_run_code(run_code: str) -> str:
    cleaned = run_code.strip()
    if not cleaned:
        raise ValueError("run_code must not be blank")
    return cleaned


def project_scope_tag(project_code: str) -> str:
    """Return the isolated ``scope_tag`` for a project (guaranteed <= 56 chars)."""

    return f"project:{normalize_project_code(project_code)}"


def canonical_exp_grade(project_code: str, run_code: str) -> str:
    """Return the synthetic isolated grade code for an experiment run."""

    return f"EXP:{normalize_project_code(project_code)}:{_clean_run_code(run_code)}"


def deterministic_project_id(project_code: str) -> str:
    """Return deterministic ``prj_<12 hex>`` ID for a project code."""

    return f"prj_{_sha12(normalize_project_code(project_code))}"


def deterministic_run_id(project_code: str, run_code: str) -> str:
    """Return deterministic ``run_<12 hex>`` ID for a project run."""

    key = f"{normalize_project_code(project_code)}:{_clean_run_code(run_code)}"
    return f"run_{_sha12(key)}"


def deterministic_exp_grade_id(project_code: str, run_code: str) -> str:
    """Return deterministic ``grd_exp_<12 hex>`` ID for a synthetic run grade."""

    return f"grd_exp_{_sha12(canonical_exp_grade(project_code, run_code))}"


def deterministic_exp_doc_id(project_code: str, run_code: str) -> str:
    """Return deterministic ``doc_exp_<12 hex>`` ID for a synthetic run document."""

    key = f"{normalize_project_code(project_code)}:{_clean_run_code(run_code)}"
    return f"doc_exp_{_sha12(key)}"


def deterministic_exp_block_id(doc_id: str, suffix: str) -> str:
    """Return a clean block ID ``f'{doc_id}_{suffix}'`` guaranteed <= 110 chars."""

    clean_doc = doc_id.strip()
    if not clean_doc:
        raise ValueError("doc_id must not be blank")
    raw_suffix = suffix.strip()
    clean_suffix = re.sub(r"[^A-Za-z0-9_.:-]+", "_", raw_suffix).strip("_") or "blk"
    candidate = f"{clean_doc}_{clean_suffix}"
    if len(candidate) <= _MAX_BLOCK_ID_LEN:
        return candidate
    digest = _sha12(f"{clean_doc}_{raw_suffix}")
    prefix_budget = _MAX_BLOCK_ID_LEN - len(clean_doc) - 1 - 1 - len(digest)
    if prefix_budget >= 1:
        return f"{clean_doc}_{clean_suffix[:prefix_budget]}_{digest}"
    return f"blk_{_sha12(f'{clean_doc}_{raw_suffix}')}"


def deterministic_exp_prop_id(run_id: str, prop_key: str) -> str:
    """Return deterministic ``prp_exp_<12 hex>`` ID for a run property row."""

    clean_run = run_id.strip()
    clean_key = prop_key.strip()
    if not clean_run or not clean_key:
        raise ValueError("run_id and prop_key must not be blank")
    return f"prp_exp_{_sha12(f'{clean_run}:{clean_key}')}"


# ---------------------------------------------------------------------------
# Input / Workbook Pydantic Models
# ---------------------------------------------------------------------------


class TargetSpecItem(BaseModel):
    property_name_std: str
    op: Literal[">=", "<=", ">", "<", "==", "range"]
    target_value: float | None = None
    target_upper: float | None = None
    unit: str | None = None
    enum_value: str | None = None
    condition_state: Literal["dry", "conditioned", "unspecified"] = "unspecified"
    priority: Literal["must", "should", "nice"] = "must"
    notes: str | None = None


class ProjectSpecInput(BaseModel):
    project_code: str
    title: str
    polymer_family: str
    status: Literal["active", "completed", "archived"] = "active"
    target_spec: list[TargetSpecItem] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)
    notes: str | None = None


class FormulationComponentInput(BaseModel):
    component_role: str
    material_name: str
    amount_value: float
    amount_unit: str = "wt%"
    grade_ref: str | None = None
    lot_no: str | None = None
    notes: str | None = None


class ProcessParamInput(BaseModel):
    stage: str
    param_name_std: str
    raw_value_str: str
    param_name_raw: str | None = None
    si_value: float | None = None
    si_unit: str | None = None
    raw_json: dict[str, Any] = Field(default_factory=dict)


class TestResultInput(BaseModel):
    __test__ = False
    property_name_std: str
    raw_value_str: str
    raw_unit: str | None = None
    property_name_raw: str | None = None
    value_role: Literal["typical", "nominal", "min", "max"] = "typical"
    condition_state: Literal["dry", "conditioned", "unspecified"] = "unspecified"
    test_standard_raw: str | None = None
    specimen_code: str | None = None
    condition_temp_c: float | None = None
    condition_humidity_pct: float | None = None
    condition_load_mpa: float | None = None
    condition_thickness_mm: float | None = None
    condition_frequency_hz: float | None = None


class OutcomeNoteInput(BaseModel):
    outcome_type: str = "observation"
    severity: Literal["info", "warning", "blocker"] = "info"
    failure_category: str | None = None
    summary_text: str


class ExperimentRunInput(BaseModel):
    run_code: str
    parent_run_code: str | None = None
    run_date: str | None = None
    operator: str | None = None
    hypothesis_text: str | None = None
    overall_status: str = "completed"
    changed_variables: list[str] = Field(default_factory=list)
    formulation: list[FormulationComponentInput] = Field(default_factory=list)
    process_params: list[ProcessParamInput] = Field(default_factory=list)
    test_results: list[TestResultInput] = Field(default_factory=list)
    outcomes: list[OutcomeNoteInput] = Field(default_factory=list)


class ExperimentWorkbook(BaseModel):
    project: ProjectSpecInput
    runs: list[ExperimentRunInput] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Validation & Normalization Helpers
# ---------------------------------------------------------------------------


class ValidationIssue(BaseModel):
    severity: Literal["error", "warning"]
    run_code: str | None = None
    field: str
    message: str


class ValidationReport(BaseModel):
    valid: bool
    issues: list[ValidationIssue] = Field(default_factory=list)


def _validate_target_spec(target_spec: list[TargetSpecItem], issues: list[ValidationIssue]) -> None:
    for idx, item in enumerate(target_spec):
        prefix = f"project.target_spec[{idx}]"
        if item.property_name_std not in PROPERTY_VOCABULARY:
            issues.append(
                ValidationIssue(
                    severity="error",
                    field=f"{prefix}.property_name_std",
                    message=f"unknown property_name_std: {item.property_name_std!r}",
                )
            )
            continue
        spec = PROPERTY_VOCABULARY[item.property_name_std]
        if spec.is_enum:
            if item.enum_value is None or not item.enum_value.strip():
                issues.append(
                    ValidationIssue(
                        severity="error",
                        field=f"{prefix}.enum_value",
                        message=f"enum property {item.property_name_std} requires enum_value",
                    )
                )
            elif canonicalize_ul94_rating(item.enum_value) is None:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        field=f"{prefix}.enum_value",
                        message=f"unsupported {item.property_name_std} value: {item.enum_value!r}",
                    )
                )
            continue
        if item.op == "range":
            if item.target_value is None or item.target_upper is None:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        field=prefix,
                        message="range target requires both target_value and target_upper",
                    )
                )
            elif item.target_value > item.target_upper:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        field=prefix,
                        message=(
                            f"range target_value ({item.target_value}) exceeds "
                            f"target_upper ({item.target_upper})"
                        ),
                    )
                )
        elif item.target_value is None:
            issues.append(
                ValidationIssue(
                    severity="error",
                    field=f"{prefix}.target_value",
                    message=f"numeric target ({item.op}) requires target_value",
                )
            )
        if item.unit is not None and item.target_value is not None:
            try:
                normalize_property_value(
                    item.property_name_std, str(item.target_value), item.unit
                )
            except (UnknownPropertyError, UnsupportedUnitError, ValueError) as exc:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        field=f"{prefix}.unit",
                        message=str(exc),
                    )
                )


def _detect_parent_cycles(
    parent_map: dict[str, str],
    known_codes: set[str],
    issues: list[ValidationIssue],
) -> None:
    reported_cycles: set[frozenset[str]] = set()
    for start in parent_map:
        if start not in known_codes:
            continue
        visited: dict[str, int] = {}
        path: list[str] = []
        current: str | None = start
        while current is not None and current in parent_map:
            if current in visited:
                cycle_nodes = path[visited[current] :]
                key = frozenset(cycle_nodes)
                if key not in reported_cycles:
                    reported_cycles.add(key)
                    chain = " -> ".join([*cycle_nodes, current])
                    issues.append(
                        ValidationIssue(
                            severity="error",
                            run_code=cycle_nodes[0],
                            field="parent_run_code",
                            message=f"parent run cycle detected: {chain}",
                        )
                    )
                break
            visited[current] = len(path)
            path.append(current)
            nxt = parent_map[current]
            if nxt not in known_codes or nxt == current:
                break
            current = nxt


def _validate_formulation(run: ExperimentRunInput, run_code: str, issues: list[ValidationIssue]) -> None:
    if not run.formulation:
        return
    amounts_ok = True
    for idx, comp in enumerate(run.formulation):
        field = f"formulation[{idx}]"
        if comp.component_role not in COMPONENT_ROLES:
            issues.append(
                ValidationIssue(
                    severity="error",
                    run_code=run_code,
                    field=f"{field}.component_role",
                    message=f"invalid component_role: {comp.component_role!r}",
                )
            )
        if not comp.material_name.strip():
            issues.append(
                ValidationIssue(
                    severity="error",
                    run_code=run_code,
                    field=f"{field}.material_name",
                    message="material_name must not be blank",
                )
            )
        if not math.isfinite(comp.amount_value) or comp.amount_value < 0:
            amounts_ok = False
            issues.append(
                ValidationIssue(
                    severity="error",
                    run_code=run_code,
                    field=f"{field}.amount_value",
                    message=f"amount_value must be finite and >= 0, got {comp.amount_value!r}",
                )
            )
        if comp.amount_unit not in AMOUNT_UNITS:
            amounts_ok = False
            issues.append(
                ValidationIssue(
                    severity="error",
                    run_code=run_code,
                    field=f"{field}.amount_unit",
                    message=f"invalid amount_unit: {comp.amount_unit!r}",
                )
            )

    if not amounts_ok:
        return

    units = {comp.amount_unit for comp in run.formulation}
    if units == {"wt%"}:
        total = sum(comp.amount_value for comp in run.formulation)
        if abs(total - 100.0) > _CONSERVATION_TOL:
            issues.append(
                ValidationIssue(
                    severity="error",
                    run_code=run_code,
                    field="formulation",
                    message=(
                        f"wt% formulation sum must equal 100.0 ± {_CONSERVATION_TOL}, "
                        f"got {total:.4f}"
                    ),
                )
            )
    elif units == {"phr"}:
        matrix_rows = [comp for comp in run.formulation if comp.component_role == "matrix"]
        if not matrix_rows:
            issues.append(
                ValidationIssue(
                    severity="warning",
                    run_code=run_code,
                    field="formulation",
                    message="phr formulation has no component_role='matrix' row to verify 100 phr base",
                )
            )
        else:
            matrix_sum = sum(comp.amount_value for comp in matrix_rows)
            if abs(matrix_sum - 100.0) > _CONSERVATION_TOL:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        run_code=run_code,
                        field="formulation",
                        message=(
                            f"phr matrix component sum must equal 100.0 ± {_CONSERVATION_TOL}, "
                            f"got {matrix_sum:.4f}"
                        ),
                    )
                )
    elif len(units) > 1:
        sorted_units = ", ".join(sorted(units))
        issues.append(
            ValidationIssue(
                severity="error",
                run_code=run_code,
                field="formulation",
                message=(
                    f"mixed formulation units ({sorted_units}) are not allowed in the same run; "
                    "use a single unit system"
                ),
            )
        )


def _validate_test_results(run: ExperimentRunInput, run_code: str, issues: list[ValidationIssue]) -> None:
    for idx, res in enumerate(run.test_results):
        field = f"test_results[{idx}]"
        if res.property_name_std not in PROPERTY_VOCABULARY:
            issues.append(
                ValidationIssue(
                    severity="error",
                    run_code=run_code,
                    field=f"{field}.property_name_std",
                    message=f"unknown property_name_std: {res.property_name_std!r}",
                )
            )
            continue
        spec = PROPERTY_VOCABULARY[res.property_name_std]
        try:
            norm = normalize_property_value(
                res.property_name_std,
                res.raw_value_str,
                res.raw_unit,
            )
        except (UnknownPropertyError, UnsupportedUnitError, ValueError) as exc:
            issues.append(
                ValidationIssue(
                    severity="error",
                    run_code=run_code,
                    field=field,
                    message=str(exc),
                )
            )
            continue
        if spec.is_enum and canonicalize_ul94_rating(res.raw_value_str) is None:
            issues.append(
                ValidationIssue(
                    severity="error",
                    run_code=run_code,
                    field=f"{field}.raw_value_str",
                    message=norm.failure_reason or f"invalid enum value: {res.raw_value_str!r}",
                )
            )
        elif not norm.ok:
            issues.append(
                ValidationIssue(
                    severity="error",
                    run_code=run_code,
                    field=field,
                    message=norm.failure_reason or norm.failure_code or "normalization failed",
                )
            )


def validate_workbook(workbook: ExperimentWorkbook) -> ValidationReport:
    """Validate project metadata, run graph, formulations, parameters, and properties."""

    issues: list[ValidationIssue] = []

    try:
        normalize_project_code(workbook.project.project_code)
    except ValueError as exc:
        issues.append(
            ValidationIssue(
                severity="error",
                field="project.project_code",
                message=str(exc),
            )
        )

    if not workbook.project.title.strip():
        issues.append(
            ValidationIssue(
                severity="error",
                field="project.title",
                message="project title must not be blank",
            )
        )

    if workbook.project.polymer_family not in POLYMER_FAMILIES:
        issues.append(
            ValidationIssue(
                severity="error",
                field="project.polymer_family",
                message=f"unsupported polymer_family: {workbook.project.polymer_family!r}",
            )
        )

    _validate_target_spec(workbook.project.target_spec, issues)

    seen_run_codes: set[str] = set()
    parent_map: dict[str, str] = {}

    for idx, run in enumerate(workbook.runs):
        run_code = run.run_code.strip()
        if not run_code:
            issues.append(
                ValidationIssue(
                    severity="error",
                    field=f"runs[{idx}].run_code",
                    message="run_code must not be blank",
                )
            )
            continue

        if run_code in seen_run_codes:
            issues.append(
                ValidationIssue(
                    severity="error",
                    run_code=run_code,
                    field="run_code",
                    message=f"duplicate run_code: {run_code!r}",
                )
            )
        else:
            seen_run_codes.add(run_code)

        if run.overall_status not in RUN_STATUSES:
            issues.append(
                ValidationIssue(
                    severity="error",
                    run_code=run_code,
                    field="overall_status",
                    message=f"invalid overall_status: {run.overall_status!r}",
                )
            )

        if run.run_date is not None and run.run_date.strip():
            try:
                date.fromisoformat(run.run_date.strip())
            except ValueError:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        run_code=run_code,
                        field="run_date",
                        message=f"invalid ISO date (expected YYYY-MM-DD): {run.run_date!r}",
                    )
                )

        if run.parent_run_code is not None and run.parent_run_code.strip():
            parent_code = run.parent_run_code.strip()
            if parent_code == run_code:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        run_code=run_code,
                        field="parent_run_code",
                        message=f"run {run_code!r} cannot be its own parent",
                    )
                )
            elif run_code not in parent_map:
                parent_map[run_code] = parent_code

        _validate_formulation(run, run_code, issues)

        for p_idx, param in enumerate(run.process_params):
            p_field = f"process_params[{p_idx}]"
            if param.stage not in PROCESS_STAGES:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        run_code=run_code,
                        field=f"{p_field}.stage",
                        message=f"invalid process stage: {param.stage!r}",
                    )
                )
            if not param.param_name_std.strip():
                issues.append(
                    ValidationIssue(
                        severity="error",
                        run_code=run_code,
                        field=f"{p_field}.param_name_std",
                        message="param_name_std must not be blank",
                    )
                )
            if not param.raw_value_str.strip():
                issues.append(
                    ValidationIssue(
                        severity="error",
                        run_code=run_code,
                        field=f"{p_field}.raw_value_str",
                        message="raw_value_str must not be blank",
                    )
                )

        _validate_test_results(run, run_code, issues)

        for o_idx, note in enumerate(run.outcomes):
            o_field = f"outcomes[{o_idx}]"
            if note.outcome_type not in OUTCOME_TYPES:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        run_code=run_code,
                        field=f"{o_field}.outcome_type",
                        message=f"invalid outcome_type: {note.outcome_type!r}",
                    )
                )
            if note.failure_category is not None and note.failure_category not in FAILURE_CATEGORIES:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        run_code=run_code,
                        field=f"{o_field}.failure_category",
                        message=f"invalid failure_category: {note.failure_category!r}",
                    )
                )
            if not note.summary_text.strip():
                issues.append(
                    ValidationIssue(
                        severity="error",
                        run_code=run_code,
                        field=f"{o_field}.summary_text",
                        message="summary_text must not be blank",
                    )
                )

    for child_code, parent_code in parent_map.items():
        if parent_code not in seen_run_codes:
            issues.append(
                ValidationIssue(
                    severity="warning",
                    run_code=child_code,
                    field="parent_run_code",
                    message=(
                        f"parent_run_code {parent_code!r} is not in this workbook "
                        "(must already exist in the project)"
                    ),
                )
            )

    _detect_parent_cycles(parent_map, seen_run_codes, issues)

    return ValidationReport(
        valid=not any(issue.severity == "error" for issue in issues),
        issues=issues,
    )


# ---------------------------------------------------------------------------
# Analytics & Mode D Output Models (shared with Tracks 3 & 4)
# ---------------------------------------------------------------------------


class RunPropertySummary(BaseModel):
    prop_id: str
    property_name_std: str
    value_role: str = "typical"
    raw_value_str: str | None = None
    raw_unit: str | None = None
    si_lower: float | None = None
    si_upper: float | None = None
    si_unit: str | None = None
    enum_value_std: str | None = None
    condition_state: str = "unspecified"
    test_standard_raw: str | None = None
    specimen_code: str | None = None
    condition_temp_c: float | None = None
    condition_humidity_pct: float | None = None
    condition_frequency_hz: float | None = None
    condition_thickness_mm: float | None = None
    condition_load_mpa: float | None = None


class RunSummary(BaseModel):
    run_id: str
    run_code: str
    parent_run_code: str | None = None
    run_date: str | None = None
    operator: str | None = None
    hypothesis_text: str | None = None
    overall_status: str
    changed_variables: list[str] = Field(default_factory=list)
    formulation: list[FormulationComponentInput] = Field(default_factory=list)
    process_params: list[ProcessParamInput] = Field(default_factory=list)
    properties: list[RunPropertySummary] = Field(default_factory=list)
    outcomes: list[OutcomeNoteInput] = Field(default_factory=list)


class TargetGapItem(BaseModel):
    property_name_std: str
    op: str
    target_display: str
    priority: str = "must"
    best_run_code: str | None = None
    best_value_display: str | None = None
    met: bool = False
    condition_mismatch: bool = False
    gap_value: float | None = None
    gap_unit: str | None = None
    status_note: str = ""


class RunDelta(BaseModel):
    parent_run_code: str
    child_run_code: str
    formulation_changes: list[str] = Field(default_factory=list)
    process_changes: list[str] = Field(default_factory=list)
    property_changes: list[str] = Field(default_factory=list)
    child_status: str = "completed"


class RedlineItem(BaseModel):
    run_code: str
    severity: str
    failure_category: str | None = None
    summary_text: str
    formulation_hint: str = ""
    process_hint: str = ""


class ProjectAnalysisSnapshot(BaseModel):
    project_id: str
    project_code: str
    scope_tag: str
    title: str
    polymer_family: str
    status: str
    target_spec: list[TargetSpecItem] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)
    run_count: int = 0
    runs: list[RunSummary] = Field(default_factory=list)
    target_gaps: list[TargetGapItem] = Field(default_factory=list)
    lineage_deltas: list[RunDelta] = Field(default_factory=list)
    redlines: list[RedlineItem] = Field(default_factory=list)
    joint_feasible: bool = False
    joint_best_run_code: str | None = None
    joint_must_met_count: int = 0
    joint_must_total: int = 0
    joint_summary: str = ""


class ProposalGuardrailWarning(BaseModel):
    code: str
    severity: Literal["warning", "blocker"] = "warning"
    message: str


class ExternalLiteratureRef(BaseModel):
    doc_id: str
    block_id: str
    page_no: int
    file_name: str | None = None
    excerpt: str = ""


class DoeFactorSummary(BaseModel):
    factor_key: str
    factor_kind: Literal["formulation", "process"]
    label: str
    unit: str = ""
    observed_min: float
    observed_max: float
    best_run_value: float | None = None
    sensitivity_by_target: dict[str, float] = Field(default_factory=dict)
    effect_direction: str = "neutral"


class DoeCandidateRun(BaseModel):
    candidate_code: str
    strategy: str
    factor_settings: dict[str, float] = Field(default_factory=dict)
    formulation_wt_pct: dict[str, float] = Field(default_factory=dict)
    process_settings: dict[str, float] = Field(default_factory=dict)
    desirability_score: float = 0.0
    rationale: str = ""
    avoids_blockers: bool = True
    wt_sum_ok: bool = True


class DoeRecommendation(BaseModel):
    method: Literal[
        "orthogonal_l4",
        "orthogonal_l8",
        "orthogonal_l9",
        "rsm_ccd",
        "steepest_ascent",
        "insufficient_data",
    ]
    confidence: Literal["low", "medium", "high"]
    n_runs_used: int = 0
    active_factors: list[DoeFactorSummary] = Field(default_factory=list)
    candidates: list[DoeCandidateRun] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    surrogate_model: str = "linear_ridge"
    loocv_r2: float | None = None
    loocv_rmse: float | None = None
    uncertainty_tier: Literal["low", "medium", "high"] | None = None
    ul94_modeling: str | None = None


class ExperimentAdviseResult(BaseModel):
    project_code: str
    query: str
    mode: Literal["D"] = "D"
    abstained: bool = False
    abstention_reason: str | None = None
    proposal_text: str
    snapshot: ProjectAnalysisSnapshot
    literature_refs: list[ExternalLiteratureRef] = Field(default_factory=list)
    guardrail_warnings: list[ProposalGuardrailWarning] = Field(default_factory=list)
    doe_recommendation: DoeRecommendation | None = None
    blocked_by_guardrail: bool = False
    self_repair_attempted: bool = False
    self_repair_succeeded: bool = False


__all__ = [
    "AMOUNT_UNITS",
    "COMPONENT_ROLES",
    "FAILURE_CATEGORIES",
    "OUTCOME_SEVERITIES",
    "OUTCOME_TYPES",
    "PROCESS_STAGES",
    "PROJECT_STATUSES",
    "RUN_STATUSES",
    "TARGET_OPS",
    "DoeCandidateRun",
    "DoeFactorSummary",
    "DoeRecommendation",
    "ExperimentAdviseResult",
    "ExperimentRunInput",
    "ExperimentWorkbook",
    "ExternalLiteratureRef",
    "FormulationComponentInput",
    "OutcomeNoteInput",
    "ProcessParamInput",
    "ProjectAnalysisSnapshot",
    "ProjectSpecInput",
    "ProposalGuardrailWarning",
    "RedlineItem",
    "RunDelta",
    "RunPropertySummary",
    "RunSummary",
    "TargetGapItem",
    "TargetSpecItem",
    "TestResultInput",
    "ValidationIssue",
    "ValidationReport",
    "canonical_exp_grade",
    "deterministic_exp_block_id",
    "deterministic_exp_doc_id",
    "deterministic_exp_grade_id",
    "deterministic_exp_prop_id",
    "deterministic_project_id",
    "deterministic_run_id",
    "normalize_project_code",
    "project_scope_tag",
    "validate_workbook",
]
