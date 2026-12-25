"""Workbook parser and idempotent PostgreSQL importer for L5 project experiments."""

from __future__ import annotations

import hashlib
import heapq
import json
import math
import re
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any

from psycopg import Connection
from pydantic import BaseModel

from polymer_kb.db.connection import connect
from polymer_kb.domain.properties import (
    PROPERTY_VOCABULARY,
    canonicalize_ul94_rating,
    normalize_property_value,
)
from polymer_kb.domain.standards import normalize_test_standard
from polymer_kb.experiments.models import (
    ExperimentRunInput,
    ExperimentWorkbook,
    FormulationComponentInput,
    OutcomeNoteInput,
    ProcessParamInput,
    ProjectSpecInput,
    TargetSpecItem,
    TestResultInput,
    ValidationReport,
    canonical_exp_grade,
    deterministic_exp_block_id,
    deterministic_exp_doc_id,
    deterministic_exp_grade_id,
    deterministic_exp_prop_id,
    deterministic_project_id,
    deterministic_run_id,
    normalize_project_code,
    project_scope_tag,
    validate_workbook,
)
from polymer_kb.experiments.spreadsheet import (
    SHEET_FORMULATION,
    SHEET_OUTCOMES,
    SHEET_PROCESS,
    SHEET_PROJECT,
    SHEET_RESULTS,
    SHEET_RUNS,
    SHEET_TARGETS,
    read_experiment_tables,
)

# ---------------------------------------------------------------------------
# Canonicalization aliases for user-friendly Excel/CSV/JSON lab sheets
# ---------------------------------------------------------------------------

_PROPERTY_ALIASES: dict[str, str] = {
    "charpy_notched_impact": "notched_impact_kj_m2",
    "hdt_1_8mpa": "hdt",
}

_TARGET_OP_ALIASES: dict[str, str] = {
    "eq": "==",
    "=": "==",
    "ge": ">=",
    "le": "<=",
    "gt": ">",
    "lt": "<",
}

_CONDITION_STATE_ALIASES: dict[str, str] = {
    "dam": "dry",
    "dry_as_molded": "dry",
    "dry-as-molded": "dry",
    "dry": "dry",
    "conditioned": "conditioned",
    "cond": "conditioned",
    "wet": "conditioned",
    "as_molded": "unspecified",
    "as-molded": "unspecified",
    "unspecified": "unspecified",
    "": "unspecified",
}

_VALUE_ROLE_ALIASES: dict[str, str] = {
    "typical": "typical",
    "mean": "typical",
    "avg": "typical",
    "average": "typical",
    "nominal": "nominal",
    "nom": "nominal",
    "rating": "nominal",
    "min": "min",
    "minimum": "min",
    "max": "max",
    "maximum": "max",
}

_COMPONENT_ROLE_ALIASES: dict[str, str] = {
    "base_resin": "matrix",
}

_OUTCOME_TYPE_ALIASES: dict[str, str] = {
    "failure": "failure_mode",
}

_SEVERITY_ALIASES: dict[str, str] = {
    "minor": "info",
}

_CHANGED_VARS_SPLIT_RE = re.compile(r"[,;；|]")

_PARSER_FINGERPRINT = "exp_template_v1"
_PARSER_RUN_ID = "exp_import_v1"


# ---------------------------------------------------------------------------
# Public Result Model
# ---------------------------------------------------------------------------


class CrossTenantOverwriteError(ValueError):
    """Raised when an experiment import attempts to overwrite another tenant's row."""


class ImportResult(BaseModel):
    project_code: str
    project_id: str
    scope_tag: str
    dry_run: bool
    valid: bool
    validation: ValidationReport
    runs_imported: int = 0
    properties_imported: int = 0
    outcomes_imported: int = 0
    outbox_enqueued: int = 0


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _get_sheet_rows(
    tables: dict[str, list[dict[str, str]]],
    canonical_name: str,
) -> list[dict[str, str]]:
    if canonical_name in tables:
        return tables[canonical_name]
    lower_target = canonical_name.lower()
    for key, rows in tables.items():
        if key.strip().lower() == lower_target:
            return rows
    return []


def _opt_str(row: dict[str, str], key: str) -> str | None:
    val = str(row.get(key, "")).strip()
    return val if val else None


def _opt_float(row: dict[str, str], key: str, *, sheet: str, row_num: int) -> float | None:
    raw = str(row.get(key, "")).strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(
            f"sheet {sheet!r} row {row_num}: invalid float for {key!r}: {raw!r}"
        ) from exc
    if not math.isfinite(value):
        raise ValueError(
            f"sheet {sheet!r} row {row_num}: non-finite float for {key!r}: {raw!r}"
        )
    return value


def _req_float(row: dict[str, str], key: str, *, sheet: str, row_num: int) -> float:
    value = _opt_float(row, key, sheet=sheet, row_num=row_num)
    if value is None:
        raise ValueError(f"sheet {sheet!r} row {row_num}: missing required float {key!r}")
    return value


def _parse_scalar_constraint(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return ""
    lowered = text.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if text[0] in "{[":
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    try:
        num_int = int(text)
    except ValueError:
        num_int = None
    if num_int is not None and not (len(text) > 1 and text.startswith("0") and text[1].isdigit()):
        return num_int
    try:
        num_float = float(text)
    except ValueError:
        return text
    return num_float if math.isfinite(num_float) else text


def _parse_changed_variables(raw: str) -> list[str]:
    text = raw.strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    return [part.strip() for part in _CHANGED_VARS_SPLIT_RE.split(text) if part.strip()]


def _canon_property(raw: str) -> str:
    cleaned = raw.strip()
    return _PROPERTY_ALIASES.get(cleaned.lower(), cleaned)


def _canon_target_op(raw: str) -> str:
    cleaned = raw.strip()
    return _TARGET_OP_ALIASES.get(cleaned.lower(), cleaned)


def _canon_condition_state(raw: str | None) -> str:
    cleaned = (raw or "").strip()
    return _CONDITION_STATE_ALIASES.get(cleaned.lower(), cleaned)


def _canon_value_role(raw: str | None) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return "typical"
    return _VALUE_ROLE_ALIASES.get(cleaned.lower(), cleaned.lower())


def _canon_component_role(raw: str) -> str:
    cleaned = raw.strip().lower()
    return _COMPONENT_ROLE_ALIASES.get(cleaned, cleaned)


def _canon_outcome_type(raw: str | None) -> str:
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        return "observation"
    return _OUTCOME_TYPE_ALIASES.get(cleaned, cleaned)


def _canon_severity(raw: str | None) -> str:
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        return "info"
    return _SEVERITY_ALIASES.get(cleaned, cleaned)


def _parse_project_info(
    rows: list[dict[str, str]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    standard_keys = {
        "project_code",
        "title",
        "polymer_family",
        "status",
        "constraints_json",
        "notes",
    }
    fields: dict[str, str] = {}
    extra_constraints: dict[str, Any] = {}
    constraints: dict[str, Any] = {}

    for row_num, row in enumerate(rows, start=2):
        key = str(row.get("field", "")).strip()
        if not key:
            continue
        val = str(row.get("value", "")).strip()
        if key == "constraints_json":
            if val:
                try:
                    parsed = json.loads(val)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"sheet {SHEET_PROJECT!r} row {row_num}: invalid constraints_json: {exc}"
                    ) from exc
                if not isinstance(parsed, dict):
                    raise ValueError(
                        f"sheet {SHEET_PROJECT!r} row {row_num}: constraints_json must be a JSON object"
                    )
                constraints.update(parsed)
        elif key in standard_keys:
            fields[key] = val
        elif val:
            extra_constraints[key] = _parse_scalar_constraint(val)

    for key, val in extra_constraints.items():
        constraints.setdefault(key, val)

    missing = [k for k in ("project_code", "title", "polymer_family") if not fields.get(k, "").strip()]
    if missing:
        raise ValueError(
            f"sheet {SHEET_PROJECT!r} is missing required field(s): {', '.join(missing)}"
        )

    return fields, constraints


def _parse_target_spec(rows: list[dict[str, str]]) -> list[TargetSpecItem]:
    items: list[TargetSpecItem] = []
    for row_num, row in enumerate(rows, start=2):
        raw_prop = str(row.get("property_name_std", "")).strip()
        if not raw_prop:
            if any(str(v).strip() for v in row.values()):
                raise ValueError(
                    f"sheet {SHEET_TARGETS!r} row {row_num}: missing property_name_std"
                )
            continue
        op = _canon_target_op(str(row.get("op", "")))
        if not op:
            raise ValueError(f"sheet {SHEET_TARGETS!r} row {row_num}: missing op")
        priority = (str(row.get("priority", "")).strip().lower() or "must")
        items.append(
            TargetSpecItem(
                property_name_std=_canon_property(raw_prop),
                op=op,  # type: ignore[arg-type]
                target_value=_opt_float(row, "target_value", sheet=SHEET_TARGETS, row_num=row_num),
                target_upper=_opt_float(row, "target_upper", sheet=SHEET_TARGETS, row_num=row_num),
                unit=_opt_str(row, "unit"),
                enum_value=_opt_str(row, "enum_value"),
                condition_state=_canon_condition_state(row.get("condition_state")),  # type: ignore[arg-type]
                priority=priority,  # type: ignore[arg-type]
                notes=_opt_str(row, "notes"),
            )
        )
    return items


def parse_experiment_workbook(path: Path) -> ExperimentWorkbook:
    """Read and parse a 7-sheet experiment workbook (`.xlsx`, `.json`, or CSV dir)."""

    tables = read_experiment_tables(Path(path))

    project_fields, constraints = _parse_project_info(_get_sheet_rows(tables, SHEET_PROJECT))
    target_spec = _parse_target_spec(_get_sheet_rows(tables, SHEET_TARGETS))
    project = ProjectSpecInput(
        project_code=project_fields["project_code"],
        title=project_fields["title"],
        polymer_family=project_fields["polymer_family"],
        status=(project_fields.get("status") or "active").strip().lower(),  # type: ignore[arg-type]
        target_spec=target_spec,
        constraints=constraints,
        notes=project_fields.get("notes") or None,
    )

    runs: list[ExperimentRunInput] = []
    runs_by_code: dict[str, ExperimentRunInput] = {}
    for row in _get_sheet_rows(tables, SHEET_RUNS):
        run_code = str(row.get("run_code", "")).strip()
        if not run_code:
            continue
        run_obj = ExperimentRunInput(
            run_code=run_code,
            parent_run_code=_opt_str(row, "parent_run_code"),
            run_date=_opt_str(row, "run_date"),
            operator=_opt_str(row, "operator"),
            hypothesis_text=_opt_str(row, "hypothesis_text"),
            overall_status=(str(row.get("overall_status", "")).strip().lower() or "completed"),
            changed_variables=_parse_changed_variables(str(row.get("changed_variables", ""))),
        )
        runs.append(run_obj)
        # Keep first entry for child attachment while preserving duplicate rows for validation.
        runs_by_code.setdefault(run_code, run_obj)

    def _resolve_run(sheet: str, row_num: int, row: dict[str, str]) -> ExperimentRunInput:
        run_code = str(row.get("run_code", "")).strip()
        if not run_code:
            raise ValueError(f"sheet {sheet!r} row {row_num}: missing run_code")
        target_run = runs_by_code.get(run_code)
        if target_run is None:
            raise ValueError(
                f"sheet {sheet!r} row {row_num}: references unknown run_code {run_code!r}"
            )
        return target_run

    for row_num, row in enumerate(_get_sheet_rows(tables, SHEET_FORMULATION), start=2):
        if not any(str(v).strip() for v in row.values()):
            continue
        target_run = _resolve_run(SHEET_FORMULATION, row_num, row)
        target_run.formulation.append(
            FormulationComponentInput(
                component_role=_canon_component_role(str(row.get("component_role", ""))),
                material_name=str(row.get("material_name", "")).strip(),
                amount_value=_req_float(row, "amount_value", sheet=SHEET_FORMULATION, row_num=row_num),
                amount_unit=str(row.get("amount_unit", "")).strip() or "wt%",
                grade_ref=_opt_str(row, "grade_ref"),
                lot_no=_opt_str(row, "lot_no"),
                notes=_opt_str(row, "notes"),
            )
        )

    for row_num, row in enumerate(_get_sheet_rows(tables, SHEET_PROCESS), start=2):
        if not any(str(v).strip() for v in row.values()):
            continue
        target_run = _resolve_run(SHEET_PROCESS, row_num, row)
        raw_json: dict[str, Any] = {}
        raw_json_str = str(row.get("raw_json", "")).strip()
        if raw_json_str:
            try:
                parsed_json = json.loads(raw_json_str)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"sheet {SHEET_PROCESS!r} row {row_num}: invalid raw_json: {exc}"
                ) from exc
            if not isinstance(parsed_json, dict):
                raise ValueError(
                    f"sheet {SHEET_PROCESS!r} row {row_num}: raw_json must be a JSON object"
                )
            raw_json = parsed_json
        target_run.process_params.append(
            ProcessParamInput(
                stage=str(row.get("stage", "")).strip().lower(),
                param_name_std=str(row.get("param_name_std", "")).strip(),
                raw_value_str=str(row.get("raw_value_str", "")).strip(),
                param_name_raw=_opt_str(row, "param_name_raw"),
                si_value=_opt_float(row, "si_value", sheet=SHEET_PROCESS, row_num=row_num),
                si_unit=_opt_str(row, "si_unit"),
                raw_json=raw_json,
            )
        )

    for row_num, row in enumerate(_get_sheet_rows(tables, SHEET_RESULTS), start=2):
        if not any(str(v).strip() for v in row.values()):
            continue
        target_run = _resolve_run(SHEET_RESULTS, row_num, row)
        raw_prop = str(row.get("property_name_std", "")).strip()
        cond_load = _opt_float(row, "condition_load_mpa", sheet=SHEET_RESULTS, row_num=row_num)
        if raw_prop.lower() == "hdt_1_8mpa" and cond_load is None:
            cond_load = 1.8
        target_run.test_results.append(
            TestResultInput(
                property_name_std=_canon_property(raw_prop),
                raw_value_str=str(row.get("raw_value_str", "")).strip(),
                raw_unit=_opt_str(row, "raw_unit"),
                property_name_raw=_opt_str(row, "property_name_raw")
                or (raw_prop if _canon_property(raw_prop) != raw_prop else None),
                value_role=_canon_value_role(row.get("value_role")),  # type: ignore[arg-type]
                condition_state=_canon_condition_state(row.get("condition_state")),  # type: ignore[arg-type]
                test_standard_raw=_opt_str(row, "test_standard_raw"),
                specimen_code=_opt_str(row, "specimen_code"),
                condition_temp_c=_opt_float(row, "condition_temp_c", sheet=SHEET_RESULTS, row_num=row_num),
                condition_humidity_pct=_opt_float(
                    row, "condition_humidity_pct", sheet=SHEET_RESULTS, row_num=row_num
                ),
                condition_load_mpa=cond_load,
                condition_thickness_mm=_opt_float(
                    row, "condition_thickness_mm", sheet=SHEET_RESULTS, row_num=row_num
                ),
                condition_frequency_hz=_opt_float(
                    row, "condition_frequency_hz", sheet=SHEET_RESULTS, row_num=row_num
                ),
            )
        )

    for row_num, row in enumerate(_get_sheet_rows(tables, SHEET_OUTCOMES), start=2):
        if not any(str(v).strip() for v in row.values()):
            continue
        target_run = _resolve_run(SHEET_OUTCOMES, row_num, row)
        failure_category = _opt_str(row, "failure_category")
        target_run.outcomes.append(
            OutcomeNoteInput(
                outcome_type=_canon_outcome_type(row.get("outcome_type")),
                severity=_canon_severity(row.get("severity")),  # type: ignore[arg-type]
                failure_category=failure_category.lower() if failure_category else None,
                summary_text=str(row.get("summary_text", "")).strip(),
            )
        )

    return ExperimentWorkbook(project=project, runs=runs)


# ---------------------------------------------------------------------------
# Import helpers
# ---------------------------------------------------------------------------


def _toposort_runs(runs: list[ExperimentRunInput]) -> list[ExperimentRunInput]:
    """Order runs so parents precede children while preserving sibling input order."""

    index_by_code = {run.run_code.strip(): idx for idx, run in enumerate(runs)}
    in_degree = [0] * len(runs)
    children: dict[int, list[int]] = {}

    for idx, run in enumerate(runs):
        parent_code = (run.parent_run_code or "").strip()
        if parent_code and parent_code in index_by_code:
            parent_idx = index_by_code[parent_code]
            if parent_idx != idx:
                in_degree[idx] += 1
                children.setdefault(parent_idx, []).append(idx)

    heap = [idx for idx, deg in enumerate(in_degree) if deg == 0]
    heapq.heapify(heap)
    ordered: list[ExperimentRunInput] = []

    while heap:
        curr = heapq.heappop(heap)
        ordered.append(runs[curr])
        for child_idx in children.get(curr, ()):
            in_degree[child_idx] -= 1
            if in_degree[child_idx] == 0:
                heapq.heappush(heap, child_idx)

    if len(ordered) != len(runs):
        raise ValueError("cycle detected in experiment run parent_run_code graph")

    return ordered


def _build_run_summary_text(project_code: str, run: ExperimentRunInput) -> str:
    run_code = run.run_code.strip()
    header_parts = [f"Project {project_code}", run_code, f"status={run.overall_status}"]
    if run.parent_run_code:
        header_parts.append(f"parent={run.parent_run_code.strip()}")
    if run.run_date:
        header_parts.append(f"date={run.run_date.strip()}")
    lines = ["[" + " | ".join(header_parts) + "]"]

    if run.hypothesis_text:
        lines.append(f"Hypothesis: {run.hypothesis_text.strip()}")
    if run.changed_variables:
        lines.append(f"Changed variables: {'; '.join(run.changed_variables)}")
    if run.formulation:
        comp_parts = []
        for comp in run.formulation:
            grade_suffix = f" [{comp.grade_ref}]" if comp.grade_ref else ""
            comp_parts.append(
                f"{comp.material_name} ({comp.component_role}) "
                f"{comp.amount_value:g} {comp.amount_unit}{grade_suffix}"
            )
        lines.append(f"Formulation: {'; '.join(comp_parts)}")
    if run.process_params:
        proc_parts = [
            f"{param.stage}.{param.param_name_std}={param.raw_value_str}"
            for param in run.process_params
        ]
        lines.append(f"Process: {'; '.join(proc_parts)}")
    if run.test_results:
        res_parts = []
        for tr in run.test_results:
            val_part = f"{tr.raw_value_str} {tr.raw_unit}".strip() if tr.raw_unit else tr.raw_value_str
            meta_items = [tr.condition_state]
            if tr.test_standard_raw:
                meta_items.append(tr.test_standard_raw)
            res_parts.append(f"{tr.property_name_std}={val_part} ({', '.join(meta_items)})")
        lines.append(f"Results: {'; '.join(res_parts)}")
    if run.outcomes:
        out_parts = [
            f"[{out.severity}/{out.failure_category or out.outcome_type}] {out.summary_text}"
            for out in run.outcomes
        ]
        lines.append(f"Outcomes: {'; '.join(out_parts)}")

    return "\n".join(lines)


def _fetchone_safe(cursor: Any) -> Any:
    if cursor is None:
        return None
    fetchone = getattr(cursor, "fetchone", None)
    if callable(fetchone):
        return fetchone()
    return None


def _fetchall_safe(cursor: Any) -> list[Any]:
    if cursor is None:
        return []
    fetchall = getattr(cursor, "fetchall", None)
    if callable(fetchall):
        rows = fetchall()
        return list(rows) if rows is not None else []
    return []


def _extract_scope_tag(row: Any, *, scope_index: int = 2) -> str | None:
    if isinstance(row, Mapping):
        val = row.get("scope_tag")
        return str(val) if val is not None else None
    if isinstance(row, (tuple, list)) and len(row) > scope_index:
        val = row[scope_index]
        return str(val) if val is not None else None
    return None


def _acquire_advisory_locks(conn: Any, keys: list[str]) -> None:
    """Acquire sorted transaction-scoped advisory locks on real psycopg connections."""

    if not isinstance(conn, Connection):
        return
    for key in sorted(set(keys)):
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%(k)s, 0))",
            {"k": key},
        )


def _assert_upsert_updated(conn: Any, cursor: Any, *, label: str) -> None:
    if isinstance(conn, Connection):
        if cursor is None or _fetchone_safe(cursor) is None:
            raise CrossTenantOverwriteError(f"refusing cross-tenant overwrite for {label}")
        return
    if cursor is not None:
        rowcount = getattr(cursor, "rowcount", None)
        if type(rowcount) is int and rowcount == 0:
            raise CrossTenantOverwriteError(f"refusing cross-tenant overwrite for {label}")


def _execute_import(
    conn: Any,
    workbook: ExperimentWorkbook,
    *,
    project_code: str,
    project_id: str,
    scope_tag: str,
    source_name: str | None,
    enqueue_outbox: bool,
    validation: ValidationReport,
) -> ImportResult:
    project = workbook.project
    target_spec_json = json.dumps(
        [item.model_dump(mode="json") for item in project.target_spec],
        ensure_ascii=False,
    )
    constraints_json = json.dumps(project.constraints, ensure_ascii=False)

    _acquire_advisory_locks(
        conn,
        [f"proj_upsert:id:{project_id}", f"proj_upsert:code:{project_code}"],
    )
    existing_projects_cur = conn.execute(
        """
        SELECT project_id, project_code, scope_tag
        FROM research_projects
        WHERE project_id = %(project_id)s OR project_code = %(project_code)s
        FOR UPDATE
        """,
        {"project_id": project_id, "project_code": project_code},
    )
    for existing_row in _fetchall_safe(existing_projects_cur):
        existing_scope = _extract_scope_tag(existing_row, scope_index=2)
        if existing_scope is not None and existing_scope != scope_tag:
            raise CrossTenantOverwriteError(
                f"refusing cross-tenant overwrite for project_code={project_code!r}: "
                f"existing scope_tag={existing_scope!r} != requested scope_tag={scope_tag!r}"
            )

    proj_cur = conn.execute(
        """
        INSERT INTO research_projects (
            project_id, project_code, scope_tag, title, polymer_family,
            status, target_spec_json, constraints_json, notes
        ) VALUES (
            %(project_id)s, %(project_code)s, %(scope_tag)s, %(title)s, %(polymer_family)s,
            %(status)s, %(target_spec_json)s::jsonb, %(constraints_json)s::jsonb, %(notes)s
        )
        ON CONFLICT (project_id) DO UPDATE SET
            project_code = EXCLUDED.project_code,
            scope_tag = EXCLUDED.scope_tag,
            title = EXCLUDED.title,
            polymer_family = EXCLUDED.polymer_family,
            status = EXCLUDED.status,
            target_spec_json = CASE
                WHEN jsonb_array_length(EXCLUDED.target_spec_json) > 0
                    THEN EXCLUDED.target_spec_json
                ELSE research_projects.target_spec_json
            END,
            constraints_json = CASE
                WHEN EXCLUDED.constraints_json <> '{}'::jsonb
                    THEN EXCLUDED.constraints_json
                ELSE research_projects.constraints_json
            END,
            notes = EXCLUDED.notes,
            updated_at = NOW()
        WHERE research_projects.scope_tag = EXCLUDED.scope_tag
        RETURNING project_id
        """,
        {
            "project_id": project_id,
            "project_code": project_code,
            "scope_tag": scope_tag,
            "title": project.title.strip(),
            "polymer_family": project.polymer_family,
            "status": project.status,
            "target_spec_json": target_spec_json,
            "constraints_json": constraints_json,
            "notes": project.notes,
        },
    )
    _assert_upsert_updated(
        conn, proj_cur, label=f"project_code={project_code!r} (scope_tag={scope_tag!r})"
    )

    ordered_runs = _toposort_runs(workbook.runs)
    inserted_run_codes: set[str] = set()
    grade_lookup_cache: dict[str, str | None] = {}

    runs_imported = 0
    properties_imported = 0
    outcomes_imported = 0
    outbox_enqueued = 0
    file_name = source_name or f"{project_code}.xlsx"

    for run in ordered_runs:
        run_code = run.run_code.strip()
        run_id = deterministic_run_id(project_code, run_code)
        doc_id = deterministic_exp_doc_id(project_code, run_code)
        grade_id = deterministic_exp_grade_id(project_code, run_code)
        canonical_grade = canonical_exp_grade(project_code, run_code)
        summary_block_id = deterministic_exp_block_id(doc_id, "summary")
        summary_text = _build_run_summary_text(project_code, run)

        # Salt doc SHA-256 with doc_id so identical runs in different projects never collide.
        canonical_doc_payload = json.dumps(
            {
                "doc_id": doc_id,
                "project_code": project_code,
                "run": run.model_dump(mode="json"),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        doc_sha256 = _sha256_hex(canonical_doc_payload)

        _acquire_advisory_locks(
            conn,
            [f"doc_upsert:id:{doc_id}", f"doc_upsert:sha:{doc_sha256}"],
        )
        existing_docs_cur = conn.execute(
            """
            SELECT doc_id, sha256, scope_tag
            FROM raw_documents
            WHERE doc_id = %(doc_id)s OR sha256 = %(sha256)s
            FOR UPDATE
            """,
            {"doc_id": doc_id, "sha256": doc_sha256},
        )
        for existing_doc in _fetchall_safe(existing_docs_cur):
            existing_scope = _extract_scope_tag(existing_doc, scope_index=2)
            if existing_scope is not None and existing_scope != scope_tag:
                raise CrossTenantOverwriteError(
                    f"refusing cross-tenant overwrite for doc_id={doc_id!r} / "
                    f"sha256={doc_sha256[:12]!r}: existing scope_tag={existing_scope!r} "
                    f"!= requested scope_tag={scope_tag!r}"
                )

        # 1. Upsert raw_documents
        doc_cur = conn.execute(
            """
            INSERT INTO raw_documents (
                doc_id, sha256, revision_group_key, doc_revision, is_latest_revision,
                doc_type, polymer_family, scope_tag, parser_fingerprint, parse_status,
                file_name
            ) VALUES (
                %(doc_id)s, %(sha256)s, %(revision_group_key)s, 'v1', TRUE,
                'LAB_EXPERIMENT', %(polymer_family)s, %(scope_tag)s, %(parser_fingerprint)s,
                'ready_for_index', %(file_name)s
            )
            ON CONFLICT (doc_id) DO UPDATE SET
                sha256 = EXCLUDED.sha256,
                revision_group_key = EXCLUDED.revision_group_key,
                doc_revision = EXCLUDED.doc_revision,
                is_latest_revision = EXCLUDED.is_latest_revision,
                doc_type = EXCLUDED.doc_type,
                polymer_family = EXCLUDED.polymer_family,
                scope_tag = EXCLUDED.scope_tag,
                parser_fingerprint = EXCLUDED.parser_fingerprint,
                parse_status = EXCLUDED.parse_status,
                file_name = EXCLUDED.file_name,
                updated_at = NOW()
            WHERE raw_documents.scope_tag = EXCLUDED.scope_tag
            RETURNING doc_id
            """,
            {
                "doc_id": doc_id,
                "sha256": doc_sha256,
                "revision_group_key": f"exp:{project_code}:{run_code}"[:128],
                "polymer_family": project.polymer_family,
                "scope_tag": scope_tag,
                "parser_fingerprint": _PARSER_FINGERPRINT,
                "file_name": file_name,
            },
        )
        _assert_upsert_updated(
            conn, doc_cur, label=f"doc_id={doc_id!r} (scope_tag={scope_tag!r})"
        )

        # 2. Upsert synthetic material_grades row
        conn.execute(
            """
            INSERT INTO material_grades (
                grade_id, canonical_grade, polymer_family, exact_tokens
            ) VALUES (
                %(grade_id)s, %(canonical_grade)s, %(polymer_family)s, %(exact_tokens)s
            )
            ON CONFLICT (grade_id) DO UPDATE SET
                canonical_grade = EXCLUDED.canonical_grade,
                polymer_family = EXCLUDED.polymer_family,
                exact_tokens = EXCLUDED.exact_tokens
            """,
            {
                "grade_id": grade_id,
                "canonical_grade": canonical_grade,
                "polymer_family": project.polymer_family,
                "exact_tokens": f"{project_code} {run_code}",
            },
        )

        # 3. Upsert summary parsed_blocks row
        conn.execute(
            """
            INSERT INTO parsed_blocks (
                block_id, doc_id, parser_run_id, is_active_parse, page_no,
                reading_order_idx, block_type, section_path, content_text, content_hash
            ) VALUES (
                %(block_id)s, %(doc_id)s, %(parser_run_id)s, TRUE, 1,
                0, 'text', %(section_path)s, %(content_text)s, %(content_hash)s
            )
            ON CONFLICT (block_id) DO UPDATE SET
                parser_run_id = EXCLUDED.parser_run_id,
                is_active_parse = EXCLUDED.is_active_parse,
                page_no = EXCLUDED.page_no,
                reading_order_idx = EXCLUDED.reading_order_idx,
                block_type = EXCLUDED.block_type,
                section_path = EXCLUDED.section_path,
                content_text = EXCLUDED.content_text,
                content_hash = EXCLUDED.content_hash
            """,
            {
                "block_id": summary_block_id,
                "doc_id": doc_id,
                "parser_run_id": _PARSER_RUN_ID,
                "section_path": f"{project_code}/{run_code}/summary",
                "content_text": summary_text,
                "content_hash": _sha256_hex(summary_text),
            },
        )

        # 4. Resolve parent_run_id and upsert experiment_runs
        parent_run_id: str | None = None
        if run.parent_run_code and run.parent_run_code.strip():
            parent_code = run.parent_run_code.strip()
            candidate_parent_id = deterministic_run_id(project_code, parent_code)
            if parent_code in inserted_run_codes:
                parent_run_id = candidate_parent_id
            else:
                cur = conn.execute(
                    "SELECT run_id FROM experiment_runs WHERE run_id = %(parent_run_id)s",
                    {"parent_run_id": candidate_parent_id},
                )
                if _fetchone_safe(cur) is not None:
                    parent_run_id = candidate_parent_id

        parsed_date = date.fromisoformat(run.run_date.strip()) if run.run_date and run.run_date.strip() else None
        conn.execute(
            """
            INSERT INTO experiment_runs (
                run_id, project_id, run_code, parent_run_id, doc_id, grade_id,
                run_date, operator, hypothesis_text, overall_status, changed_variables_json
            ) VALUES (
                %(run_id)s, %(project_id)s, %(run_code)s, %(parent_run_id)s, %(doc_id)s, %(grade_id)s,
                %(run_date)s, %(operator)s, %(hypothesis_text)s, %(overall_status)s,
                %(changed_variables_json)s::jsonb
            )
            ON CONFLICT (run_id) DO UPDATE SET
                project_id = EXCLUDED.project_id,
                run_code = EXCLUDED.run_code,
                parent_run_id = EXCLUDED.parent_run_id,
                doc_id = EXCLUDED.doc_id,
                grade_id = EXCLUDED.grade_id,
                run_date = EXCLUDED.run_date,
                operator = EXCLUDED.operator,
                hypothesis_text = EXCLUDED.hypothesis_text,
                overall_status = EXCLUDED.overall_status,
                changed_variables_json = EXCLUDED.changed_variables_json,
                updated_at = NOW()
            """,
            {
                "run_id": run_id,
                "project_id": project_id,
                "run_code": run_code,
                "parent_run_id": parent_run_id,
                "doc_id": doc_id,
                "grade_id": grade_id,
                "run_date": parsed_date,
                "operator": run.operator,
                "hypothesis_text": run.hypothesis_text,
                "overall_status": run.overall_status,
                "changed_variables_json": json.dumps(run.changed_variables, ensure_ascii=False),
            },
        )
        inserted_run_codes.add(run_code)
        runs_imported += 1

        # 5. Replace formulation_components idempotently
        conn.execute(
            "DELETE FROM formulation_components WHERE run_id = %(run_id)s",
            {"run_id": run_id},
        )
        for comp in run.formulation:
            grade_ref_id: str | None = None
            if comp.grade_ref and comp.grade_ref.strip():
                ref = comp.grade_ref.strip()
                if ref not in grade_lookup_cache:
                    cur = conn.execute(
                        "SELECT grade_id FROM material_grades WHERE canonical_grade = %(ref)s",
                        {"ref": ref},
                    )
                    row = _fetchone_safe(cur)
                    grade_lookup_cache[ref] = str(row[0]) if row is not None else None
                grade_ref_id = grade_lookup_cache[ref]

            conn.execute(
                """
                INSERT INTO formulation_components (
                    run_id, component_role, material_name, grade_ref_id,
                    amount_value, amount_unit, lot_no, notes
                ) VALUES (
                    %(run_id)s, %(component_role)s, %(material_name)s, %(grade_ref_id)s,
                    %(amount_value)s, %(amount_unit)s, %(lot_no)s, %(notes)s
                )
                """,
                {
                    "run_id": run_id,
                    "component_role": comp.component_role,
                    "material_name": comp.material_name.strip(),
                    "grade_ref_id": grade_ref_id,
                    "amount_value": comp.amount_value,
                    "amount_unit": comp.amount_unit,
                    "lot_no": comp.lot_no,
                    "notes": comp.notes,
                },
            )

        # 6. Replace process_parameters idempotently
        conn.execute(
            "DELETE FROM process_parameters WHERE run_id = %(run_id)s",
            {"run_id": run_id},
        )
        for param in run.process_params:
            conn.execute(
                """
                INSERT INTO process_parameters (
                    run_id, stage, param_name_std, param_name_raw,
                    raw_value_str, si_value, si_unit, raw_json
                ) VALUES (
                    %(run_id)s, %(stage)s, %(param_name_std)s, %(param_name_raw)s,
                    %(raw_value_str)s, %(si_value)s, %(si_unit)s, %(raw_json)s::jsonb
                )
                """,
                {
                    "run_id": run_id,
                    "stage": param.stage,
                    "param_name_std": param.param_name_std.strip(),
                    "param_name_raw": param.param_name_raw,
                    "raw_value_str": param.raw_value_str.strip(),
                    "si_value": param.si_value,
                    "si_unit": param.si_unit,
                    "raw_json": json.dumps(param.raw_json, ensure_ascii=False),
                },
            )

        # 7. Replace experiment_outcomes and outcome parsed_blocks idempotently
        outcome_pattern = f"{doc_id}_outcome_%"
        existing_outcome_block_ids: list[str] = []
        existing_cur = conn.execute(
            "SELECT block_id FROM parsed_blocks WHERE doc_id = %(doc_id)s AND block_id LIKE %(pattern)s",
            {"doc_id": doc_id, "pattern": outcome_pattern},
        )
        for row in _fetchall_safe(existing_cur):
            if row and row[0]:
                existing_outcome_block_ids.append(str(row[0]))

        conn.execute(
            "DELETE FROM experiment_outcomes WHERE run_id = %(run_id)s",
            {"run_id": run_id},
        )
        conn.execute(
            "DELETE FROM parsed_blocks WHERE doc_id = %(doc_id)s AND block_id LIKE %(pattern)s",
            {"doc_id": doc_id, "pattern": outcome_pattern},
        )
        outbox_block_ids: list[str] = [summary_block_id]
        for idx, outcome in enumerate(run.outcomes, start=1):
            outcome_block_id = deterministic_exp_block_id(doc_id, f"outcome_{idx}")
            label = outcome.failure_category or outcome.outcome_type
            content_text = f"[{project_code}|{run_code}|{outcome.severity}|{label}] {outcome.summary_text}"
            conn.execute(
                """
                INSERT INTO parsed_blocks (
                    block_id, doc_id, parser_run_id, is_active_parse, page_no,
                    reading_order_idx, block_type, section_path, content_text, content_hash
                ) VALUES (
                    %(block_id)s, %(doc_id)s, %(parser_run_id)s, TRUE, 1,
                    %(reading_order_idx)s, 'text', %(section_path)s, %(content_text)s, %(content_hash)s
                )
                ON CONFLICT (block_id) DO UPDATE SET
                    parser_run_id = EXCLUDED.parser_run_id,
                    is_active_parse = EXCLUDED.is_active_parse,
                    page_no = EXCLUDED.page_no,
                    reading_order_idx = EXCLUDED.reading_order_idx,
                    block_type = EXCLUDED.block_type,
                    section_path = EXCLUDED.section_path,
                    content_text = EXCLUDED.content_text,
                    content_hash = EXCLUDED.content_hash
                """,
                {
                    "block_id": outcome_block_id,
                    "doc_id": doc_id,
                    "parser_run_id": _PARSER_RUN_ID,
                    "reading_order_idx": idx,
                    "section_path": f"{project_code}/{run_code}/{outcome.outcome_type}",
                    "content_text": content_text,
                    "content_hash": _sha256_hex(content_text),
                },
            )
            conn.execute(
                """
                INSERT INTO experiment_outcomes (
                    run_id, block_id, outcome_type, severity, failure_category, summary_text
                ) VALUES (
                    %(run_id)s, %(block_id)s, %(outcome_type)s, %(severity)s,
                    %(failure_category)s, %(summary_text)s
                )
                """,
                {
                    "run_id": run_id,
                    "block_id": outcome_block_id,
                    "outcome_type": outcome.outcome_type,
                    "severity": outcome.severity,
                    "failure_category": outcome.failure_category,
                    "summary_text": outcome.summary_text.strip(),
                },
            )
            outbox_block_ids.append(outcome_block_id)
            outcomes_imported += 1

        # 8. Replace material_properties idempotently
        conn.execute(
            "DELETE FROM material_properties WHERE doc_id = %(doc_id)s",
            {"doc_id": doc_id},
        )
        for idx, tr in enumerate(run.test_results, start=1):
            spec = PROPERTY_VOCABULARY[tr.property_name_std]
            if spec.is_enum:
                enum_val = canonicalize_ul94_rating(tr.raw_value_str)
                if enum_val is None:
                    raise ValueError(
                        f"run {run_code!r}: invalid enum value for {tr.property_name_std}: {tr.raw_value_str!r}"
                    )
                value_relation = "enum"
                si_lower: float | None = None
                si_upper: float | None = None
                si_lower_inclusive = False
                si_upper_inclusive = False
                is_approximate = False
                si_unit: str | None = spec.si_unit
                enum_value_std: str | None = enum_val
            else:
                norm = normalize_property_value(
                    tr.property_name_std,
                    tr.raw_value_str,
                    tr.raw_unit,
                )
                norm.raise_for_status()
                value_relation = norm.value_relation
                si_lower = norm.si_lower
                si_upper = norm.si_upper
                si_lower_inclusive = norm.si_lower_inclusive
                si_upper_inclusive = norm.si_upper_inclusive
                is_approximate = norm.is_approximate
                si_unit = norm.si_unit
                enum_value_std = None

            if tr.test_standard_raw and tr.test_standard_raw.strip():
                std = normalize_test_standard(tr.test_standard_raw)
                test_standard_raw = std.raw
                test_standard_family = std.family
                specimen_code = tr.specimen_code or std.specimen_code
            else:
                test_standard_raw = None
                test_standard_family = None
                specimen_code = tr.specimen_code

            prop_id = deterministic_exp_prop_id(
                run_id,
                f"{idx}:{tr.property_name_std}:{tr.condition_state}:{tr.raw_value_str}",
            )
            evidence_quote = (
                f"{run_code}: {tr.property_name_std} = {tr.raw_value_str} {tr.raw_unit or ''}"
            ).strip()
            extraction_meta_json = json.dumps(
                {
                    "source": "experiment_import",
                    "project_code": project_code,
                    "run_code": run_code,
                },
                ensure_ascii=False,
            )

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
                    condition_frequency_hz, condition_thickness_mm, condition_load_mpa,
                    evidence_quote, evidence_page,
                    trust_level, review_status, conflict_group_id, is_latest_revision,
                    extraction_meta_json
                ) VALUES (
                    %(prop_id)s, %(doc_id)s, %(block_id)s, %(grade_id)s,
                    %(property_category)s, %(property_name_std)s, %(property_name_raw)s,
                    %(value_role)s, %(raw_value_str)s, %(raw_unit)s, %(value_relation)s,
                    %(si_lower)s, %(si_lower_inclusive)s, %(si_upper)s, %(si_upper_inclusive)s,
                    %(is_approximate)s, %(si_unit)s, %(enum_value_std)s,
                    %(test_standard_raw)s, %(test_standard_family)s, %(specimen_code)s,
                    %(condition_state)s, %(condition_temp_c)s, %(condition_humidity_pct)s,
                    %(condition_frequency_hz)s, %(condition_thickness_mm)s, %(condition_load_mpa)s,
                    %(evidence_quote)s, 1,
                    'raw_fact', 'auto_approved', NULL, TRUE,
                    %(extraction_meta_json)s::jsonb
                )
                """,
                {
                    "prop_id": prop_id,
                    "doc_id": doc_id,
                    "block_id": summary_block_id,
                    "grade_id": grade_id,
                    "property_category": spec.category,
                    "property_name_std": tr.property_name_std,
                    "property_name_raw": tr.property_name_raw,
                    "value_role": tr.value_role,
                    "raw_value_str": tr.raw_value_str,
                    "raw_unit": tr.raw_unit,
                    "value_relation": value_relation,
                    "si_lower": si_lower,
                    "si_lower_inclusive": si_lower_inclusive,
                    "si_upper": si_upper,
                    "si_upper_inclusive": si_upper_inclusive,
                    "is_approximate": is_approximate,
                    "si_unit": si_unit,
                    "enum_value_std": enum_value_std,
                    "test_standard_raw": test_standard_raw,
                    "test_standard_family": test_standard_family,
                    "specimen_code": specimen_code,
                    "condition_state": tr.condition_state,
                    "condition_temp_c": tr.condition_temp_c,
                    "condition_humidity_pct": tr.condition_humidity_pct,
                    "condition_frequency_hz": tr.condition_frequency_hz,
                    "condition_thickness_mm": tr.condition_thickness_mm,
                    "condition_load_mpa": tr.condition_load_mpa,
                    "evidence_quote": evidence_quote,
                    "extraction_meta_json": extraction_meta_json,
                },
            )
            properties_imported += 1

        # 9. Enqueue Milvus outbox DELETEs for orphan outcome blocks + UPSERT entries
        if enqueue_outbox:
            new_outcome_block_id_set = set(outbox_block_ids[1:])
            orphan_outcome_block_ids = sorted(
                {bid for bid in existing_outcome_block_ids if bid not in new_outcome_block_id_set}
            )
            for chunk_id in orphan_outcome_block_ids:
                conn.execute(
                    """
                    INSERT INTO milvus_sync_outbox (
                        chunk_id, chunk_kind, doc_id, grade_id, op_type, status
                    ) VALUES (
                        %(chunk_id)s, 'parsed_chunk', %(doc_id)s, %(grade_id)s, 'DELETE', 'pending'
                    )
                    """,
                    {
                        "chunk_id": chunk_id,
                        "doc_id": doc_id,
                        "grade_id": grade_id,
                    },
                )
                outbox_enqueued += 1
            for chunk_id in outbox_block_ids:
                conn.execute(
                    """
                    INSERT INTO milvus_sync_outbox (
                        chunk_id, chunk_kind, doc_id, grade_id, op_type, status
                    ) VALUES (
                        %(chunk_id)s, 'parsed_chunk', %(doc_id)s, %(grade_id)s, 'UPSERT', 'pending'
                    )
                    """,
                    {
                        "chunk_id": chunk_id,
                        "doc_id": doc_id,
                        "grade_id": grade_id,
                    },
                )
                outbox_enqueued += 1

    return ImportResult(
        project_code=project_code,
        project_id=project_id,
        scope_tag=scope_tag,
        dry_run=False,
        valid=True,
        validation=validation,
        runs_imported=runs_imported,
        properties_imported=properties_imported,
        outcomes_imported=outcomes_imported,
        outbox_enqueued=outbox_enqueued,
    )


def import_experiment_workbook(
    workbook: ExperimentWorkbook,
    *,
    conn: Any = None,
    database_url: str | None = None,
    source_name: str | None = None,
    dry_run: bool = False,
    enqueue_outbox: bool = True,
) -> ImportResult:
    """Validate and idempotently import an `ExperimentWorkbook` into PostgreSQL."""

    report = validate_workbook(workbook)
    try:
        project_code = normalize_project_code(workbook.project.project_code)
    except ValueError:
        return ImportResult(
            project_code=workbook.project.project_code,
            project_id="",
            scope_tag="",
            dry_run=dry_run,
            valid=False,
            validation=report,
        )

    project_id = deterministic_project_id(project_code)
    scope_tag = project_scope_tag(project_code)

    if not report.valid or dry_run:
        return ImportResult(
            project_code=project_code,
            project_id=project_id,
            scope_tag=scope_tag,
            dry_run=dry_run,
            valid=report.valid,
            validation=report,
        )

    if conn is not None:
        return _execute_import(
            conn,
            workbook,
            project_code=project_code,
            project_id=project_id,
            scope_tag=scope_tag,
            source_name=source_name,
            enqueue_outbox=enqueue_outbox,
            validation=report,
        )

    with connect(database_url) as managed_conn, managed_conn.transaction():
        return _execute_import(
            managed_conn,
            workbook,
            project_code=project_code,
            project_id=project_id,
            scope_tag=scope_tag,
            source_name=source_name,
            enqueue_outbox=enqueue_outbox,
            validation=report,
        )


def import_experiment_file(
    path: Path,
    *,
    conn: Any = None,
    database_url: str | None = None,
    dry_run: bool = False,
    enqueue_outbox: bool = True,
) -> ImportResult:
    """Parse an experiment workbook file (`.xlsx`/`.json`/CSV dir) and import it."""

    target = Path(path)
    workbook = parse_experiment_workbook(target)
    return import_experiment_workbook(
        workbook,
        conn=conn,
        database_url=database_url,
        source_name=target.name,
        dry_run=dry_run,
        enqueue_outbox=enqueue_outbox,
    )


__all__ = [
    "CrossTenantOverwriteError",
    "ImportResult",
    "import_experiment_file",
    "import_experiment_workbook",
    "parse_experiment_workbook",
]
