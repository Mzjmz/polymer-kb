"""Wave 6D Track 2: Historical run clone-and-tweak and report draft staging.

Provides two isolated L5 experiment authoring workflows:
1. Clone-and-tweak: deterministically diff and validate a child run derived
   from an existing project run, optionally committing only that single run.
2. Non-standard report draft extractor: securely extract text from ``.docx``,
   ``.pdf``, ``.txt``, or ``.md`` lab reports (stdlib ZIP + iterative XML
   parsing for ``.docx``, ``pypdf`` for ``.pdf``), draft an
   ``ExperimentRunInput`` via cached LLM or deterministic heuristics, stage it
   strictly into ``review_queue`` (zero direct L5 writes), and commit only
   after explicit human confirmation.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal

from psycopg.rows import dict_row
from pydantic import BaseModel, Field

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.domain.properties import PROPERTY_VOCABULARY, canonicalize_ul94_rating
from polymer_kb.experiments.analytics import load_project_snapshot
from polymer_kb.experiments.importer import _execute_import
from polymer_kb.experiments.models import (
    COMPONENT_ROLES,
    FAILURE_CATEGORIES,
    OUTCOME_SEVERITIES,
    OUTCOME_TYPES,
    PROCESS_STAGES,
    RUN_STATUSES,
    ExperimentRunInput,
    ExperimentWorkbook,
    FormulationComponentInput,
    OutcomeNoteInput,
    ProcessParamInput,
    ProjectAnalysisSnapshot,
    ProjectSpecInput,
    RunSummary,
    TestResultInput,
    ValidationIssue,
    ValidationReport,
    deterministic_exp_block_id,
    deterministic_project_id,
    deterministic_run_id,
    normalize_project_code,
    project_scope_tag,
    validate_workbook,
)

# ---------------------------------------------------------------------------
# Security & Staging Constants
# ---------------------------------------------------------------------------

MAX_REPORT_BYTES = 10 * 1024 * 1024
MAX_DOCX_UNCOMPRESSED_BYTES = 30 * 1024 * 1024
MAX_DOCX_MEMBERS = 200
MAX_REPORT_PAGES = 50
MAX_REPORT_CHARS = 80_000
REPORT_DRAFT_REASON_CODE = "experiment_report_draft"

_REPORT_PARSER_FINGERPRINT = "exp_report_draft_v1"
_REPORT_CHUNK_BYTES = 64 * 1024
_XML_DECL_OVERLAP = 32
_RAW_EXCERPT_CHARS = 1200
_EPS = 1e-6
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_ALLOWED_REPORT_EXTENSIONS: frozenset[str] = frozenset({".docx", ".pdf", ".txt", ".md"})
_FORBIDDEN_XML_DECL_MARKERS: tuple[bytes, ...] = (
    b"<!doctype",
    b"<!entity",
    "<!doctype".encode("utf-16le"),
    "<!entity".encode("utf-16le"),
    "<!doctype".encode("utf-16be"),
    "<!entity".encode("utf-16be"),
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_MARKDOWN_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)

# ---------------------------------------------------------------------------
# Frozen Pydantic Contracts
# ---------------------------------------------------------------------------


class CloneRunRequest(BaseModel):
    parent_run_code: str = Field(..., min_length=1, max_length=64)
    new_run_code: str = Field(..., min_length=1, max_length=64)
    run_date: str | None = None
    operator: str | None = None
    hypothesis_text: str | None = None
    overall_status: Literal[
        "passed", "partial", "failed", "aborted", "pending_test", "completed"
    ] = "pending_test"
    formulation: list[FormulationComponentInput] = Field(default_factory=list)
    process_params: list[ProcessParamInput] = Field(default_factory=list)
    test_results: list[TestResultInput] = Field(default_factory=list)
    outcomes: list[OutcomeNoteInput] = Field(default_factory=list)
    dry_run: bool = True
    enqueue_outbox: bool = True
    sync: bool = False
    allow_v1_write: bool = False
    allow_overwrite: bool = False


class CloneRunResponse(BaseModel):
    project_code: str
    parent_run_code: str | None = None
    new_run_code: str
    scope_tag: str
    dry_run: bool
    valid: bool
    wt_sum: float | None = None
    changed_variables: list[str] = Field(default_factory=list)
    runs_imported: int = 0
    properties_imported: int = 0
    outcomes_imported: int = 0
    outbox_enqueued: int = 0
    issues: list[ValidationIssue] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    sync_summary: dict[str, Any] | None = None


class ReportDraftExtractResponse(BaseModel):
    review_id: int
    doc_id: str
    project_code: str
    scope_tag: str
    source_name: str
    review_status: str = "open"
    reason_code: str = REPORT_DRAFT_REASON_CODE
    extractor_mode: Literal["llm", "heuristic"]
    draft: ExperimentRunInput
    valid: bool
    issues: list[ValidationIssue] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    raw_excerpt: str = ""


class ConfirmDraftRequest(BaseModel):
    draft: ExperimentRunInput | None = None
    reviewer_note: str = Field(default="", max_length=2000)
    enqueue_outbox: bool = True
    sync: bool = False
    allow_v1_write: bool = False
    allow_overwrite: bool = False


# ---------------------------------------------------------------------------
# Small Shared Helpers
# ---------------------------------------------------------------------------


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _fmt_num(value: float) -> str:
    fval = float(value)
    if not math.isfinite(fval):
        return str(fval)
    rounded = round(fval, 4)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:g}"


def _contains_nul(value: Any) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(_contains_nul(k) or _contains_nul(v) for k, v in value.items())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_nul(item) for item in value)
    return False


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant {token!r} is not allowed")


def _safe_source_name(filename: str) -> str:
    base = Path(str(filename or "report.txt").replace("\\", "/")).name
    cleaned = _CONTROL_CHARS_RE.sub("", base).strip()
    if not cleaned:
        return "report.txt"
    return cleaned[:160]


def _compute_wt_sum(formulation: Sequence[FormulationComponentInput]) -> float | None:
    wt_values = [
        comp.amount_value
        for comp in formulation
        if comp.amount_unit.strip() == "wt%" and math.isfinite(comp.amount_value)
    ]
    if not wt_values:
        return None
    return round(sum(wt_values), 4)


def _format_param_value(param: ProcessParamInput) -> str:
    if param.si_value is not None and math.isfinite(param.si_value):
        unit = f" {param.si_unit}" if param.si_unit else ""
        return f"{_fmt_num(param.si_value)}{unit}"
    return param.raw_value_str.strip()


def _fetchone_safe(cursor: Any) -> Any:
    if cursor is None:
        return None
    fetchone = getattr(cursor, "fetchone", None)
    if callable(fetchone):
        return fetchone()
    return None


def _row_value(row: Any, key: str, index: int = 0) -> Any:
    if row is None:
        return None
    if isinstance(row, dict):
        return row.get(key)
    try:
        return row[index]
    except (IndexError, KeyError, TypeError):
        return None


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _snapshot_to_project_spec(
    snapshot: ProjectAnalysisSnapshot,
    *,
    notes: str | None = None,
) -> ProjectSpecInput:
    status_val = snapshot.status if snapshot.status in ("active", "completed", "archived") else "active"
    return ProjectSpecInput(
        project_code=snapshot.project_code,
        title=snapshot.title,
        polymer_family=snapshot.polymer_family,
        status=status_val,  # type: ignore[arg-type]
        target_spec=list(snapshot.target_spec),
        constraints=dict(snapshot.constraints),
        notes=notes,
    )


def _run_summary_to_input(run: RunSummary) -> ExperimentRunInput:
    return ExperimentRunInput(
        run_code=run.run_code,
        parent_run_code=run.parent_run_code,
        run_date=run.run_date,
        operator=run.operator,
        hypothesis_text=run.hypothesis_text,
        overall_status=run.overall_status,
        changed_variables=list(run.changed_variables),
        formulation=list(run.formulation),
        process_params=list(run.process_params),
        test_results=[],
        outcomes=list(run.outcomes),
    )


def _build_validation_workbook(
    snapshot: ProjectAnalysisSnapshot,
    candidate: ExperimentRunInput,
    *,
    allow_overwrite: bool,
) -> ExperimentWorkbook:
    target_code = candidate.run_code.strip()
    runs: list[ExperimentRunInput] = []
    replaced = False
    for existing in snapshot.runs:
        if allow_overwrite and existing.run_code.strip() == target_code:
            runs.append(candidate)
            replaced = True
        else:
            runs.append(_run_summary_to_input(existing))
    if not replaced:
        runs.append(candidate)
    return ExperimentWorkbook(
        project=_snapshot_to_project_spec(snapshot),
        runs=runs,
    )


def _collect_candidate_issues(
    report: ValidationReport,
    candidate_code: str,
) -> list[ValidationIssue]:
    relevant: list[ValidationIssue] = []
    for issue in report.issues:
        if issue.run_code is None:
            if issue.field.startswith("project."):
                relevant.append(issue)
            continue
        if issue.run_code.strip() == candidate_code:
            relevant.append(issue)
            continue
        if issue.field == "parent_run_code" and candidate_code in issue.message:
            relevant.append(issue)
    return relevant


def _persist_single_run(
    conn: Any,
    snapshot: ProjectAnalysisSnapshot,
    candidate: ExperimentRunInput,
    *,
    source_name: str,
    enqueue_outbox: bool,
    validation: ValidationReport,
) -> tuple[int, int, int, int]:
    """Idempotently persist one validated run without disturbing sibling runs."""

    norm_code = normalize_project_code(snapshot.project_code)
    project_id = deterministic_project_id(norm_code)
    scope_tag = project_scope_tag(norm_code)

    # Preserve existing research_projects.notes since ProjectAnalysisSnapshot omits it.
    existing_notes: str | None = None
    notes_cur = conn.execute(
        "SELECT notes FROM research_projects WHERE project_id = %(project_id)s",
        {"project_id": project_id},
    )
    notes_row = _fetchone_safe(notes_cur)
    if notes_row is not None:
        raw_notes = _row_value(notes_row, "notes", 0)
        if isinstance(raw_notes, str):
            existing_notes = raw_notes

    single_wb = ExperimentWorkbook(
        project=_snapshot_to_project_spec(snapshot, notes=existing_notes),
        runs=[candidate],
    )
    imp = _execute_import(
        conn,
        single_wb,
        project_code=norm_code,
        project_id=project_id,
        scope_tag=scope_tag,
        source_name=source_name,
        enqueue_outbox=enqueue_outbox,
        validation=validation,
    )

    # Safety net: if parent_run_code was already verified in snapshot.runs, ensure
    # experiment_runs.parent_run_id points to the existing parent run_id (falling
    # back to deterministic_run_id if unset).
    parent_code = (candidate.parent_run_code or "").strip()
    if parent_code:
        runs_by_code = {r.run_code.strip(): r for r in snapshot.runs}
        parent_summary = runs_by_code.get(parent_code)
        if parent_summary is not None:
            child_id = deterministic_run_id(norm_code, candidate.run_code.strip())
            parent_id = parent_summary.run_id or deterministic_run_id(norm_code, parent_code)
            if child_id != parent_id:
                conn.execute(
                    """
                    UPDATE experiment_runs
                    SET parent_run_id = %(parent_run_id)s,
                        updated_at = NOW()
                    WHERE run_id = %(run_id)s
                      AND project_id = %(project_id)s
                      AND parent_run_id IS DISTINCT FROM %(parent_run_id)s
                    """,
                    {
                        "run_id": child_id,
                        "project_id": project_id,
                        "parent_run_id": parent_id,
                    },
                )

    return (
        imp.runs_imported,
        imp.properties_imported,
        imp.outcomes_imported,
        imp.outbox_enqueued,
    )


# ---------------------------------------------------------------------------
# Engine A: Historical Run Clone-and-Tweak
# ---------------------------------------------------------------------------


def compute_run_changed_variables(
    parent: RunSummary,
    candidate: ExperimentRunInput,
) -> list[str]:
    """Deterministically diff formulation and process params between parent and candidate."""

    changes: list[str] = []

    def _group_formulation(
        items: Sequence[FormulationComponentInput],
    ) -> dict[tuple[str, str, str], tuple[str, str, float, str]]:
        grouped: dict[tuple[str, str, str], tuple[str, str, float, str]] = {}
        for comp in items:
            role = comp.component_role.strip().lower()
            name_disp = comp.material_name.strip()
            unit = comp.amount_unit.strip()
            key = (role, name_disp.lower(), unit)
            if key in grouped:
                old_role, old_name, old_val, old_unit = grouped[key]
                grouped[key] = (old_role, old_name, old_val + comp.amount_value, old_unit)
            else:
                grouped[key] = (role, name_disp, float(comp.amount_value), unit)
        return grouped

    p_form = _group_formulation(parent.formulation)
    c_form = _group_formulation(candidate.formulation)

    for key in sorted(set(p_form) | set(c_form)):
        p_entry = p_form.get(key)
        c_entry = c_form.get(key)
        if p_entry is None and c_entry is not None:
            role, name_disp, c_val, unit = c_entry
            changes.append(f"+{role}: {name_disp} {_fmt_num(c_val)} {unit}".strip())
        elif c_entry is None and p_entry is not None:
            role, name_disp, p_val, unit = p_entry
            changes.append(f"-{role}: {name_disp} {_fmt_num(p_val)} {unit}".strip())
        elif p_entry is not None and c_entry is not None:
            _role, name_disp, p_val, unit = p_entry
            _, _, c_val, _ = c_entry
            if not math.isfinite(p_val) or not math.isfinite(c_val) or abs(c_val - p_val) > _EPS:
                changes.append(f"{name_disp}: {_fmt_num(p_val)} -> {_fmt_num(c_val)} {unit}".strip())

    def _group_process(
        items: Sequence[ProcessParamInput],
    ) -> dict[tuple[str, str], ProcessParamInput]:
        return {(p.stage.strip().lower(), p.param_name_std.strip()): p for p in items}

    p_proc = _group_process(parent.process_params)
    c_proc = _group_process(candidate.process_params)

    for key in sorted(set(p_proc) | set(c_proc)):
        stage, name = key
        label = f"{stage}.{name}"
        p_param = p_proc.get(key)
        c_param = c_proc.get(key)
        if p_param is None and c_param is not None:
            changes.append(f"+{label}: {_format_param_value(c_param)}")
        elif c_param is None and p_param is not None:
            changes.append(f"-{label}: {_format_param_value(p_param)}")
        elif p_param is not None and c_param is not None:
            if p_param.si_value is not None and c_param.si_value is not None:
                if (
                    not math.isfinite(p_param.si_value)
                    or not math.isfinite(c_param.si_value)
                    or abs(c_param.si_value - p_param.si_value) > _EPS
                ):
                    unit = c_param.si_unit or p_param.si_unit or ""
                    unit_suffix = f" {unit}" if unit else ""
                    changes.append(
                        f"{label}: {_fmt_num(p_param.si_value)} -> {_fmt_num(c_param.si_value)}{unit_suffix}"
                    )
            else:
                p_raw = p_param.raw_value_str.strip()
                c_raw = c_param.raw_value_str.strip()
                if p_raw != c_raw:
                    changes.append(f"{label}: {p_raw} -> {c_raw}")

    return changes


def clone_and_commit_run(
    conn: Any,
    project_code: str,
    request: CloneRunRequest,
    *,
    caller_scope_filter: str,
) -> CloneRunResponse | None:
    """Validate and optionally commit a cloned child run derived from a parent run."""

    snapshot = load_project_snapshot(
        conn,
        project_code,
        caller_scope_filter=caller_scope_filter,
    )
    if snapshot is None:
        return None

    norm_code = normalize_project_code(snapshot.project_code)
    scope_tag = project_scope_tag(norm_code)
    parent_code = request.parent_run_code.strip()
    new_code = request.new_run_code.strip()

    if _contains_nul(request.model_dump()):
        return CloneRunResponse(
            project_code=norm_code,
            parent_run_code=parent_code or None,
            new_run_code=new_code,
            scope_tag=scope_tag,
            dry_run=request.dry_run,
            valid=False,
            issues=[
                ValidationIssue(
                    severity="error",
                    run_code=new_code or None,
                    field="request",
                    message="Clone request must not contain NUL bytes.",
                )
            ],
        )

    wt_sum = _compute_wt_sum(request.formulation)
    runs_by_code = {run.run_code.strip(): run for run in snapshot.runs}
    pre_issues: list[ValidationIssue] = []

    if not new_code:
        pre_issues.append(
            ValidationIssue(
                severity="error",
                field="new_run_code",
                message="new_run_code must not be blank",
            )
        )
    if not parent_code or parent_code not in runs_by_code:
        pre_issues.append(
            ValidationIssue(
                severity="error",
                run_code=new_code or None,
                field="parent_run_code",
                message=f"parent_run_code {parent_code!r} does not exist in project {norm_code!r}",
            )
        )
    if new_code and parent_code and new_code == parent_code:
        pre_issues.append(
            ValidationIssue(
                severity="error",
                run_code=new_code,
                field="new_run_code",
                message="new_run_code must differ from parent_run_code",
            )
        )
    if new_code and new_code in runs_by_code and not request.allow_overwrite:
        pre_issues.append(
            ValidationIssue(
                severity="error",
                run_code=new_code,
                field="new_run_code",
                message=f"run_code {new_code!r} already exists in project {norm_code!r} (set allow_overwrite=true to replace)",
            )
        )

    parent_run = runs_by_code.get(parent_code)
    candidate_run = ExperimentRunInput(
        run_code=new_code,
        parent_run_code=parent_code,
        run_date=request.run_date,
        operator=request.operator,
        hypothesis_text=request.hypothesis_text,
        overall_status=request.overall_status,
        changed_variables=[],
        formulation=list(request.formulation),
        process_params=list(request.process_params),
        test_results=list(request.test_results),
        outcomes=list(request.outcomes),
    )

    changed_variables: list[str] = []
    if parent_run is not None:
        changed_variables = compute_run_changed_variables(parent_run, candidate_run)
        candidate_run.changed_variables = list(changed_variables)

    if pre_issues:
        return CloneRunResponse(
            project_code=norm_code,
            parent_run_code=parent_code or None,
            new_run_code=new_code,
            scope_tag=scope_tag,
            dry_run=request.dry_run,
            valid=False,
            wt_sum=wt_sum,
            changed_variables=changed_variables,
            issues=pre_issues,
        )

    full_wb = _build_validation_workbook(
        snapshot,
        candidate_run,
        allow_overwrite=request.allow_overwrite,
    )
    report = validate_workbook(full_wb)
    issues = _collect_candidate_issues(report, new_code)
    is_valid = not any(issue.severity == "error" for issue in issues)

    if request.dry_run or not is_valid:
        return CloneRunResponse(
            project_code=norm_code,
            parent_run_code=parent_code,
            new_run_code=new_code,
            scope_tag=scope_tag,
            dry_run=request.dry_run,
            valid=is_valid,
            wt_sum=wt_sum,
            changed_variables=changed_variables,
            issues=issues,
        )

    candidate_validation = ValidationReport(valid=True, issues=issues)
    runs_imp, props_imp, outcomes_imp, outbox_cnt = _persist_single_run(
        conn,
        snapshot,
        candidate_run,
        source_name=f"clone:{parent_code}->{new_code}",
        enqueue_outbox=request.enqueue_outbox,
        validation=candidate_validation,
    )

    return CloneRunResponse(
        project_code=norm_code,
        parent_run_code=parent_code,
        new_run_code=new_code,
        scope_tag=scope_tag,
        dry_run=False,
        valid=True,
        wt_sum=wt_sum,
        changed_variables=changed_variables,
        runs_imported=runs_imp,
        properties_imported=props_imp,
        outcomes_imported=outcomes_imp,
        outbox_enqueued=outbox_cnt,
        issues=issues,
    )


# ---------------------------------------------------------------------------
# Engine B: Non-Standard Report Extractor & Mandatory Human Review Staging
# ---------------------------------------------------------------------------


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _validate_docx_zip_safety(raw_bytes: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), mode="r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_DOCX_MEMBERS:
                raise ValueError(
                    f"docx archive contains too many members ({len(infos)} > {MAX_DOCX_MEMBERS})"
                )
            declared_total = 0
            for info in infos:
                for name in (info.filename, getattr(info, "orig_filename", info.filename)):
                    if (
                        "\x00" in name
                        or "\\" in name
                        or name.startswith("/")
                        or _DRIVE_PREFIX_RE.match(name)
                        or any(part == ".." for part in name.split("/"))
                    ):
                        raise ValueError(f"unsafe path in docx archive: {name!r}")
                if info.file_size < 0:
                    raise ValueError(f"invalid negative size in docx archive: {info.filename!r}")
                declared_total += info.file_size
                if declared_total > MAX_DOCX_UNCOMPRESSED_BYTES:
                    raise ValueError(
                        "docx archive exceeds maximum uncompressed size "
                        f"({MAX_DOCX_UNCOMPRESSED_BYTES} bytes)"
                    )

            actual_total = 0
            for info in infos:
                if info.is_dir():
                    continue
                check_xml = info.filename.lower().endswith((".xml", ".rels"))
                tail = b""
                with zf.open(info, mode="r") as stream:
                    while True:
                        chunk = stream.read(_REPORT_CHUNK_BYTES)
                        if not chunk:
                            break
                        actual_total += len(chunk)
                        if actual_total > MAX_DOCX_UNCOMPRESSED_BYTES:
                            raise ValueError(
                                "docx archive exceeds maximum uncompressed size "
                                f"({MAX_DOCX_UNCOMPRESSED_BYTES} bytes)"
                            )
                        if check_xml:
                            window = (tail + chunk).lower()
                            if any(marker in window for marker in _FORBIDDEN_XML_DECL_MARKERS):
                                raise ValueError(
                                    "XML DTD/ENTITY declarations are not permitted in uploaded docx."
                                )
                            tail = (tail + chunk)[-_XML_DECL_OVERLAP:]
    except ValueError:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        RuntimeError,
        EOFError,
        OSError,
    ) as exc:
        raise ValueError(f"invalid docx zip archive: {exc}") from exc


def _extract_docx_text(raw_bytes: bytes) -> str:
    _validate_docx_zip_safety(raw_bytes)
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), mode="r") as zf:
            names = {info.filename: info for info in zf.infolist() if not info.is_dir()}
            target_info = names.get("word/document.xml")
            if target_info is None:
                lowered = {k.lower(): v for k, v in names.items()}
                target_info = lowered.get("word/document.xml")
            if target_info is None:
                raise ValueError("docx archive is missing word/document.xml")
            doc_xml = zf.read(target_info)
    except ValueError:
        raise
    except (zipfile.BadZipFile, zlib.error, KeyError, OSError) as exc:
        raise ValueError(f"failed to read word/document.xml: {exc}") from exc

    # Iterative streaming XML parse with explicit stacks (immune to deep-nesting RecursionError).
    lines: list[str] = []
    para_stack: list[list[str]] = []
    tc_stack: list[list[str]] = []
    tr_stack: list[list[str]] = []

    try:
        for event, elem in ET.iterparse(io.BytesIO(doc_xml), events=("start", "end")):
            tag = _local_tag(elem.tag)
            if event == "start":
                if tag == "p":
                    para_stack.append([])
                elif tag == "tr":
                    tr_stack.append([])
                elif tag == "tc":
                    tc_stack.append([])
            else:
                if tag == "t":
                    if para_stack and elem.text:
                        para_stack[-1].append(elem.text)
                elif tag == "tab":
                    if para_stack:
                        para_stack[-1].append("\t")
                elif tag in ("br", "cr"):
                    if para_stack:
                        para_stack[-1].append("\n")
                elif tag == "p":
                    parts = para_stack.pop() if para_stack else []
                    p_text = "".join(parts).strip()
                    if p_text:
                        if tc_stack:
                            tc_stack[-1].append(p_text)
                        else:
                            lines.append(p_text)
                elif tag == "tc":
                    cell_paras = tc_stack.pop() if tc_stack else []
                    cell_text = " ".join(p.replace("\n", " ").strip() for p in cell_paras if p.strip())
                    if tr_stack:
                        tr_stack[-1].append(cell_text)
                elif tag == "tr":
                    cells = tr_stack.pop() if tr_stack else []
                    if any(cell.strip() for cell in cells):
                        row_text = " | ".join(cell.strip() for cell in cells)
                        if tc_stack:
                            tc_stack[-1].append(row_text)
                        else:
                            lines.append(row_text)
                elem.clear()
    except ET.ParseError as exc:
        raise ValueError(f"malformed XML in docx word/document.xml: {exc}") from exc

    return "\n".join(lines)


def _extract_pdf_text(raw_bytes: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - pypdf is installed in project env
        raise ValueError("pypdf is required to parse PDF reports") from exc

    try:
        reader = PdfReader(io.BytesIO(raw_bytes))
        if getattr(reader, "is_encrypted", False):
            decrypted = reader.decrypt("")
            if not decrypted:
                raise ValueError("encrypted PDF reports are not supported")
        num_pages = len(reader.pages)
        if num_pages > MAX_REPORT_PAGES:
            raise ValueError(
                f"PDF report exceeds maximum page count ({num_pages} > {MAX_REPORT_PAGES})"
            )
        page_blocks: list[str] = []
        total_chars = 0
        for idx, page in enumerate(reader.pages, start=1):
            page_text = (page.extract_text() or "").strip()
            if page_text:
                block = f"[Page {idx}]\n{page_text}"
                if page_blocks:
                    total_chars += 2  # "\n\n" separator
                page_blocks.append(block)
                total_chars += len(block)
                if total_chars >= MAX_REPORT_CHARS:
                    break
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"failed to extract text from PDF report: {exc}") from exc

    return "\n\n".join(page_blocks)


def _extract_plain_text(raw_bytes: bytes) -> str:
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_bytes.decode("gb18030", errors="replace")


def extract_report_text(raw_bytes: bytes, *, filename: str) -> str:
    """Securely extract text from ``.docx``, ``.pdf``, ``.txt``, or ``.md`` bytes."""

    if not raw_bytes:
        raise ValueError("report file is empty")
    if len(raw_bytes) > MAX_REPORT_BYTES:
        raise ValueError(
            f"report file exceeds maximum size ({len(raw_bytes)} > {MAX_REPORT_BYTES} bytes)"
        )

    suffix = Path(filename or "").suffix.lower()
    if suffix not in _ALLOWED_REPORT_EXTENSIONS:
        raise ValueError(
            f"unsupported report extension {suffix!r}; allowed: {', '.join(sorted(_ALLOWED_REPORT_EXTENSIONS))}"
        )

    if suffix == ".docx":
        text = _extract_docx_text(raw_bytes)
    elif suffix == ".pdf":
        text = _extract_pdf_text(raw_bytes)
    else:
        text = _extract_plain_text(raw_bytes)

    cleaned = text.replace("\x00", "")[:MAX_REPORT_CHARS].strip()
    if not cleaned:
        raise ValueError("extracted report text is empty")
    return cleaned


_DRAFT_SYSTEM_PROMPT = """\
You are a polymer experiment report extractor.
Extract EXACTLY ONE experiment run draft from the provided lab report text as a single JSON object matching this schema:
{
  "run_code": "Run-04",
  "parent_run_code": "Run-03 or null",
  "run_date": "YYYY-MM-DD or null",
  "operator": "string or null",
  "hypothesis_text": "string or null",
  "overall_status": "passed|partial|failed|aborted|pending_test|completed",
  "changed_variables": ["..."],
  "formulation": [
    {"component_role": "matrix|filler|flame_retardant|toughener|compatibilizer|antioxidant|lubricant|curing_agent|catalyst|nucleating_agent|other", "material_name": "...", "amount_value": 60.0, "amount_unit": "wt%|phr|mol%|vol%|g", "grade_ref": null, "lot_no": null, "notes": null}
  ],
  "process_params": [
    {"stage": "drying|compounding|injection|molding|annealing|curing|post_curing|other", "param_name_std": "melt_temp_c", "raw_value_str": "270 °C", "si_value": 270.0, "si_unit": "°C"}
  ],
  "test_results": [
    {"property_name_std": "tensile_strength|tensile_modulus|flexural_strength|flexural_modulus|elongation_at_break|notched_impact_kj_m2|notched_impact_j_m|hdt|glass_transition_temp|melting_temp|density|water_absorption_24h|mold_shrinkage|ul94_rating", "raw_value_str": "142", "raw_unit": "MPa", "condition_state": "dry|conditioned|unspecified", "test_standard_raw": null}
  ],
  "outcomes": [
    {"outcome_type": "observation|failure_mode|characterization_note|next_step_note", "severity": "info|warning|blocker", "failure_category": "dispersion_poor|thermal_degradation|blooming_migration|process_instability|brittle_fracture|warpage_shrinkage|curing_defect|other|null", "summary_text": "..."}
  ]
}
Return ONLY valid JSON with no markdown prose. Never fabricate numbers not present in the report.
"""


def dashscope_report_draft_extractor(
    client: DashScopeClient,
    *,
    model_id: str = "qwen-plus",
    prompt_version: str = "exp-report-draft-v1",
) -> Callable[[str, str], str]:
    """Build a temperature-0 cached DashScope callable for report draft extraction."""

    def _extract(system_prompt: str, user_prompt: str) -> str:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        canonical = json.dumps(
            [system_prompt, user_prompt],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        content_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        response = client.extract_structured(
            content_hash,
            messages,
            model_id,
            prompt_version,
            prompt_version,
            temperature=0.0,
            max_tokens=2048,
        )
        return response.content

    return _extract


def _suggest_next_run_code(snapshot: ProjectAnalysisSnapshot | None) -> str:
    if snapshot is None or not snapshot.runs:
        return "Run-01"
    max_num = 0
    for run in snapshot.runs:
        match = re.search(r"(\d+)$", run.run_code.strip())
        if match:
            max_num = max(max_num, int(match.group(1)))
    if max_num == 0:
        return f"Run-{len(snapshot.runs) + 1:02d}"
    return f"Run-{max_num + 1:02d}"


def _parse_llm_draft_json(
    raw_output: str,
    *,
    suggested_run_code: str,
) -> ExperimentRunInput:
    if "\x00" in raw_output:
        raise ValueError("LLM JSON contains NUL byte")
    cleaned = raw_output.strip()
    fence_match = _MARKDOWN_FENCE_RE.search(cleaned)
    if fence_match is not None:
        cleaned = fence_match.group(1).strip()
    parsed = json.loads(cleaned, parse_constant=_reject_non_finite)
    if _contains_nul(parsed):
        raise ValueError("LLM JSON contains NUL byte")
    if not isinstance(parsed, dict):
        raise TypeError("LLM draft output must be a JSON object")
    if isinstance(parsed.get("draft"), dict):
        parsed = dict(parsed["draft"])
    else:
        parsed = dict(parsed)

    run_code = str(parsed.get("run_code") or "").strip() or suggested_run_code
    parsed["run_code"] = run_code

    raw_status = str(parsed.get("overall_status") or "pending_test").strip().lower()
    parsed["overall_status"] = raw_status if raw_status in RUN_STATUSES else "pending_test"

    raw_form = parsed.get("formulation")
    if isinstance(raw_form, list):
        norm_form = []
        for item in raw_form:
            if not isinstance(item, dict):
                continue
            entry = dict(item)
            role = str(entry.get("component_role") or "other").strip().lower()
            entry["component_role"] = role if role in COMPONENT_ROLES else "other"
            norm_form.append(entry)
        parsed["formulation"] = norm_form

    raw_proc = parsed.get("process_params")
    if isinstance(raw_proc, list):
        norm_proc = []
        for item in raw_proc:
            if not isinstance(item, dict):
                continue
            entry = dict(item)
            stage = str(entry.get("stage") or "other").strip().lower()
            entry["stage"] = stage if stage in PROCESS_STAGES else "other"
            norm_proc.append(entry)
        parsed["process_params"] = norm_proc

    raw_out = parsed.get("outcomes")
    if isinstance(raw_out, list):
        norm_out = []
        for item in raw_out:
            if not isinstance(item, dict):
                continue
            entry = dict(item)
            otype = str(entry.get("outcome_type") or "observation").strip().lower()
            entry["outcome_type"] = otype if otype in OUTCOME_TYPES else "observation"
            sev = str(entry.get("severity") or "info").strip().lower()
            entry["severity"] = sev if sev in OUTCOME_SEVERITIES else "info"
            fcat = entry.get("failure_category")
            if fcat is not None:
                fcat_clean = str(fcat).strip().lower()
                entry["failure_category"] = fcat_clean if fcat_clean in FAILURE_CATEGORIES else None
            norm_out.append(entry)
        parsed["outcomes"] = norm_out

    return ExperimentRunInput.model_validate(parsed)


# ---------------------------------------------------------------------------
# Heuristic Extractor Patterns
# ---------------------------------------------------------------------------

_RUN_CODE_LABEL_RE = re.compile(
    r"(?:实验编号|配方编号|试验编号|批次号|run[_\s]*code|batch[_\s]*id)\s*[:：|]\s*([A-Za-z0-9][A-Za-z0-9_-]{0,31})",
    re.IGNORECASE,
)
_PARENT_RUN_RE = re.compile(
    r"(?:基于|对照(?:组|样)?|基础配方|父实验|parent(?:[_\s]*run(?:[_\s]*code)?)?|based\s+on)\s*[:：]?\s*([A-Za-z][A-Za-z0-9]*[-_][A-Za-z0-9_-]+|Run\s*\d+)",
    re.IGNORECASE,
)
_STANDALONE_RUN_RE = re.compile(r"\b(Run[-_]\d{1,4})\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b")
_CN_DATE_RE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_OPERATOR_RE = re.compile(
    r"(?:实验员|操作人|操作员|测试人|负责人|operator|author)\s*[:：|]\s*([^\s|,;；\n]+)",
    re.IGNORECASE,
)
_HYPOTHESIS_RE = re.compile(
    r"(?:实验目的|研究目的|试验目的|假设|目标|objective|hypothesis|goal)\s*[:：]\s*(.+)",
    re.IGNORECASE,
)
_FORMULATION_LINE_RE = re.compile(
    r"^\s*(?:[-*+•]\s*)?(?P<left>.+?)\s+(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>wt\.?\s*%|质量%|重量%|phr)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_FORMULATION_TABLE_UNIT_RE = re.compile(
    r"^(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>wt\.?\s*%|质量%|重量%|phr)?$",
    re.IGNORECASE,
)
_SKIP_FORMULATION_RE = re.compile(
    r"(?:合计|总计|总量|total|sum\b|目标|target|建议|范围|增加|减少|提高|降低|调整|->|→)",
    re.IGNORECASE,
)
_STANDARD_RE = re.compile(
    r"\b((?:ISO|ASTM\s+D?|GB/T)\s*[0-9]+(?:-[0-9A-Za-z]+)?|UL\s*94)\b",
    re.IGNORECASE,
)
_ROLE_KEYWORDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "flame_retardant",
        re.compile(r"(?:阻燃|flame[\s_-]*retardant|\bfr\b|op\s*1[23]\d\d|\bmca\b|\bapp\b|红磷|氢氧化)", re.IGNORECASE),
    ),
    (
        "toughener",
        re.compile(r"(?:增韧|toughener|poe(?:-g-mah)?|epdm|sebs|mbs|弹性体|elastomer)", re.IGNORECASE),
    ),
    (
        "compatibilizer",
        re.compile(r"(?:相容|偶联|compatibilizer|mah-g-|graft)", re.IGNORECASE),
    ),
    (
        "antioxidant",
        re.compile(r"(?:抗氧|antioxidant|irganox|irgafos|\b1010\b|\b168\b)", re.IGNORECASE),
    ),
    (
        "lubricant",
        re.compile(r"(?:润滑|lubricant|\bebs\b|硬脂酸|stearate|蜡|wax)", re.IGNORECASE),
    ),
    (
        "curing_agent",
        re.compile(r"(?:固化|curing[\s_-]*agent|hardener|ddm|dds|酸酐)", re.IGNORECASE),
    ),
    (
        "catalyst",
        re.compile(r"(?:催化|catalyst|咪唑|imidazole)", re.IGNORECASE),
    ),
    (
        "nucleating_agent",
        re.compile(r"(?:成核|nucleating)", re.IGNORECASE),
    ),
    (
        "filler",
        re.compile(r"(?:玻纤|玻璃纤维|碳纤|滑石粉|填料|glass\s*fiber|carbon\s*fiber|\bgf\d*\b|\bcf\d*\b|talc|filler|silica|caco3)", re.IGNORECASE),
    ),
    (
        "matrix",
        re.compile(r"(?:基体|基材|树脂|matrix|resin|pa66|pa6|\bpc\b|epoxy|环氧|peek|\bpp\b|\bpe\b|pbt|pet|pla|tpu|psu|pbat|abs|pom|pps)", re.IGNORECASE),
    ),
)

_PROCESS_PATTERNS: tuple[tuple[str, str, str, re.Pattern[str]], ...] = (
    (
        "drying",
        "drying_temp_c",
        "°C",
        re.compile(r"(?:干燥温度|drying\s*temp(?:erature)?)\s*[:：=|]?\s*(\d{2,3}(?:\.\d+)?)\s*(?:°C|℃|C\b)", re.IGNORECASE),
    ),
    (
        "compounding",
        "melt_temp_c",
        "°C",
        re.compile(r"(?:熔体温度|挤出温度|加工温度|料筒温度|共混温度|barrel\s*temp(?:erature)?|melt\s*temp(?:erature)?|extrusion\s*temp(?:erature)?)\s*[:：=|]?\s*(\d{2,3}(?:\.\d+)?)\s*(?:°C|℃|C\b)", re.IGNORECASE),
    ),
    (
        "injection",
        "mold_temp_c",
        "°C",
        re.compile(r"(?:模温|模具温度|mold\s*temp(?:erature)?)\s*[:：=|]?\s*(\d{2,3}(?:\.\d+)?)\s*(?:°C|℃|C\b)", re.IGNORECASE),
    ),
    (
        "compounding",
        "screw_speed_rpm",
        "rpm",
        re.compile(r"(?:螺杆转速|转速|screw\s*speed)\s*[:：=|]?\s*(\d{2,4}(?:\.\d+)?)\s*rpm\b", re.IGNORECASE),
    ),
    (
        "curing",
        "cure_temp_c",
        "°C",
        re.compile(r"(?:固化温度|cure\s*temp(?:erature)?|curing\s*temp(?:erature)?)\s*[:：=|]?\s*(\d{2,3}(?:\.\d+)?)\s*(?:°C|℃|C\b)", re.IGNORECASE),
    ),
    (
        "annealing",
        "annealing_temp_c",
        "°C",
        re.compile(r"(?:退火温度|annealing\s*temp(?:erature)?)\s*[:：=|]?\s*(\d{2,3}(?:\.\d+)?)\s*(?:°C|℃|C\b)", re.IGNORECASE),
    ),
)

_PROPERTY_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "tensile_strength",
        re.compile(r"(?:拉伸强度|tensile\s+strength)\s*(?:\([^)]*\))?\s*[:：=|]?\s*(\d+(?:\.\d+)?)\s*(MPa|GPa|psi)", re.IGNORECASE),
        "numeric",
    ),
    (
        "tensile_modulus",
        re.compile(r"(?:拉伸模量|tensile\s+modulus)\s*(?:\([^)]*\))?\s*[:：=|]?\s*(\d+(?:\.\d+)?)\s*(MPa|GPa|psi)", re.IGNORECASE),
        "numeric",
    ),
    (
        "flexural_strength",
        re.compile(r"(?:弯曲强度|flexural\s+strength)\s*(?:\([^)]*\))?\s*[:：=|]?\s*(\d+(?:\.\d+)?)\s*(MPa|GPa|psi)", re.IGNORECASE),
        "numeric",
    ),
    (
        "flexural_modulus",
        re.compile(r"(?:弯曲模量|flexural\s+modulus)\s*(?:\([^)]*\))?\s*[:：=|]?\s*(\d+(?:\.\d+)?)\s*(MPa|GPa|psi)", re.IGNORECASE),
        "numeric",
    ),
    (
        "elongation_at_break",
        re.compile(r"(?:断裂伸长率|elongation\s+at\s+break)\s*(?:\([^)]*\))?\s*[:：=|]?\s*(\d+(?:\.\d+)?)\s*(%)", re.IGNORECASE),
        "numeric",
    ),
    (
        "notched_impact_kj_m2",
        re.compile(r"(?:缺口冲击强度|简支梁缺口冲击|缺口冲击|charpy\s+notched\s+impact|notched\s+impact(?:\s+strength)?)\s*(?:\([^)]*\))?\s*[:：=|]?\s*(\d+(?:\.\d+)?)\s*(kJ/m[²2]|kJ·m⁻²|J/m[²2])", re.IGNORECASE),
        "numeric",
    ),
    (
        "notched_impact_j_m",
        re.compile(r"(?:悬臂梁缺口冲击|izod\s+notched\s+impact|notched\s+impact(?:\s+strength)?)\s*(?:\([^)]*\))?\s*[:：=|]?\s*(\d+(?:\.\d+)?)\s*(J/m(?!\s*[²2])|ft·lb/in)", re.IGNORECASE),
        "numeric",
    ),
    (
        "hdt",
        re.compile(r"(?:热变形温度|\bHDT\b(?:\s*@?\s*\d+(?:\.\d+)?\s*MPa)?)\s*(?:\([^)]*\))?\s*[:：=|]?\s*(\d+(?:\.\d+)?)\s*(°C|℃|K|°F)", re.IGNORECASE),
        "numeric",
    ),
    (
        "glass_transition_temp",
        re.compile(r"(?:玻璃化转变温度|\bTg\b)\s*(?:\([^)]*\))?\s*[:：=|]?\s*(-?\d+(?:\.\d+)?)\s*(°C|℃|K|°F)", re.IGNORECASE),
        "numeric",
    ),
    (
        "melting_temp",
        re.compile(r"(?:熔点|\bTm\b)\s*(?:\([^)]*\))?\s*[:：=|]?\s*(\d+(?:\.\d+)?)\s*(°C|℃|K|°F)", re.IGNORECASE),
        "numeric",
    ),
    (
        "density",
        re.compile(r"(?:密度|density)\s*(?:\([^)]*\))?\s*[:：=|]?\s*(\d+(?:\.\d+)?)\s*(g/cm[³3]|g/cc|kg/m[³3])", re.IGNORECASE),
        "numeric",
    ),
    (
        "water_absorption_24h",
        re.compile(r"(?:吸水率|water\s+absorption)\s*(?:\([^)]*\))?\s*[:：=|]?\s*(\d+(?:\.\d+)?)\s*(%)", re.IGNORECASE),
        "numeric",
    ),
    (
        "mold_shrinkage",
        re.compile(r"(?:成型收缩率|收缩率|mold\s+shrinkage)\s*(?:\([^)]*\))?\s*[:：=|]?\s*(\d+(?:\.\d+)?)\s*(%)", re.IGNORECASE),
        "numeric",
    ),
    (
        "ul94_rating",
        re.compile(r"(?:UL[\s-]?94(?:\s*阻燃等级)?|阻燃等级)\s*(?:\([^)]*\))?\s*[:：=|]?\s*(5VA|5VB|V-?[012]|HB)\b", re.IGNORECASE),
        "enum",
    ),
)

_BLOCKER_KW_RE = re.compile(
    r"(?:阻燃未达标|未通过|试验失败|实验失败|严重降解|无法挤出|断条|aborted|\bfailed\b|\bblocker\b|fail\s+ul[\s-]?94)",
    re.IGNORECASE,
)
_WARNING_KW_RE = re.compile(
    r"(?:脆性断裂|发黄|降解|析出|起霜|喷霜|分散不良|团聚|翘曲|气泡|缩痕|warning|brittle|yellowing|degrad|blooming|poor\s+dispersion|warpage)",
    re.IGNORECASE,
)
_FAILURE_CAT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("brittle_fracture", re.compile(r"(?:脆性|brittle)", re.IGNORECASE)),
    ("thermal_degradation", re.compile(r"(?:发黄|降解|焦料|yellowing|degrad|thermal)", re.IGNORECASE)),
    ("blooming_migration", re.compile(r"(?:析出|起霜|喷霜|迁移|blooming|migration)", re.IGNORECASE)),
    ("dispersion_poor", re.compile(r"(?:分散不良|团聚|dispersion)", re.IGNORECASE)),
    ("warpage_shrinkage", re.compile(r"(?:翘曲|收缩|warpage|shrinkage)", re.IGNORECASE)),
    ("process_instability", re.compile(r"(?:断条|无法挤出|波动|instability|bridging)", re.IGNORECASE)),
    ("curing_defect", re.compile(r"(?:固化不良|欠固化|curing\s+defect)", re.IGNORECASE)),
)


def _infer_component_role(text: str) -> str:
    for role, pattern in _ROLE_KEYWORDS:
        if pattern.search(text):
            return role
    return "other"


def _normalize_amount_unit(raw_unit: str) -> str:
    low = raw_unit.strip().lower().replace(" ", "")
    if low == "phr":
        return "phr"
    return "wt%"


def _normalize_prop_unit(raw_unit: str | None) -> str | None:
    if raw_unit is None:
        return None
    cleaned = raw_unit.strip()
    if cleaned == "℃":
        return "°C"
    return cleaned.replace("²", "2").replace("³", "3")


def _infer_condition_state(line: str) -> Literal["dry", "conditioned", "unspecified"]:
    if re.search(r"(?:干态|烘干|\bdam\b|\bdry\b)", line, re.IGNORECASE):
        return "dry"
    if re.search(r"(?:湿态|调湿|conditioned|\bwet\b)", line, re.IGNORECASE):
        return "conditioned"
    return "unspecified"


def _infer_failure_category(text: str) -> str:
    for category, pattern in _FAILURE_CAT_PATTERNS:
        if pattern.search(text):
            return category
    return "other"


def _parse_formulation_line(line: str) -> FormulationComponentInput | None:
    if _SKIP_FORMULATION_RE.search(line):
        return None

    # 1. Pipe-delimited Word/Markdown table row
    if "|" in line:
        cells = [cell.strip() for cell in line.strip().strip("|").split("|") if cell.strip()]
        if len(cells) >= 2:
            for idx in range(1, len(cells)):
                m = _FORMULATION_TABLE_UNIT_RE.match(cells[idx])
                if not m:
                    continue
                unit_raw = m.group("unit")
                if not unit_raw and idx + 1 < len(cells):
                    next_low = cells[idx + 1].strip().lower().replace(" ", "")
                    if next_low in ("wt%", "wt.%", "质量%", "重量%", "phr"):
                        unit_raw = cells[idx + 1]
                if not unit_raw:
                    continue
                val = float(m.group("val"))
                if not math.isfinite(val) or val < 0:
                    continue
                label_cells = cells[:idx]
                explicit_role: str | None = None
                if len(label_cells) >= 2 and label_cells[0].strip().lower() in COMPONENT_ROLES:
                    explicit_role = label_cells[0].strip().lower()
                    material_name = label_cells[1].strip()
                else:
                    material_name = label_cells[-1].strip()
                role = explicit_role or _infer_component_role(" ".join(label_cells))
                if material_name:
                    return FormulationComponentInput(
                        component_role=role,
                        material_name=material_name[:120],
                        amount_value=val,
                        amount_unit=_normalize_amount_unit(unit_raw),
                    )
        return None

    # 2. Free-text line containing wt% / phr
    m = _FORMULATION_LINE_RE.match(line)
    if not m:
        return None
    left = m.group("left").strip().rstrip(":：=")
    left = re.sub(r"^(?:组分|原料|配方|component|material)\s*[:：]?\s*", "", left, flags=re.IGNORECASE).strip()
    if not left or len(left) > 80:
        return None
    # Reject lines that look like test result percentages (e.g. elongation_at_break = 4.5%)
    if re.search(r"(?:伸长|吸水|收缩|elongation|absorption|shrinkage)", left, re.IGNORECASE):
        return None
    val = float(m.group("val"))
    if not math.isfinite(val) or val < 0:
        return None
    role = _infer_component_role(left)
    # Clean optional leading role label like "基体 PA66" or "matrix: PA66"
    mat_name = re.sub(
        r"^(?:matrix|filler|flame_retardant|toughener|compatibilizer|antioxidant|lubricant|基体|基材|填料|阻燃剂|增韧剂|相容剂|抗氧剂|润滑剂|固化剂|催化剂)\s*[:：]?\s*",
        "",
        left,
        flags=re.IGNORECASE,
    ).strip() or left
    return FormulationComponentInput(
        component_role=role,
        material_name=mat_name[:120],
        amount_value=val,
        amount_unit=_normalize_amount_unit(m.group("unit")),
    )


def _heuristic_extract_run_draft(
    text: str,
    *,
    suggested_run_code: str,
) -> ExperimentRunInput:
    lines = [line.strip() for line in text.splitlines() if line.strip()]

    parent_run_code: str | None = None
    parent_match = _PARENT_RUN_RE.search(text)
    if parent_match:
        parent_run_code = re.sub(r"\s+", "-", parent_match.group(1).strip())

    run_code: str | None = None
    code_match = _RUN_CODE_LABEL_RE.search(text)
    if code_match:
        run_code = code_match.group(1).strip()
    else:
        for match in _STANDALONE_RUN_RE.finditer(text):
            candidate = match.group(1).strip()
            if parent_run_code and candidate.lower() == parent_run_code.lower():
                continue
            run_code = candidate
            break
    if not run_code:
        run_code = suggested_run_code
    if parent_run_code and parent_run_code.lower() == run_code.lower():
        parent_run_code = None

    run_date: str | None = None
    iso_match = _ISO_DATE_RE.search(text)
    if iso_match:
        y, mo, d = int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            run_date = f"{y:04d}-{mo:02d}-{d:02d}"
    else:
        cn_match = _CN_DATE_RE.search(text)
        if cn_match:
            y, mo, d = int(cn_match.group(1)), int(cn_match.group(2)), int(cn_match.group(3))
            if 1 <= mo <= 12 and 1 <= d <= 31:
                run_date = f"{y:04d}-{mo:02d}-{d:02d}"

    operator_match = _OPERATOR_RE.search(text)
    operator = operator_match.group(1).strip() if operator_match else None

    hypothesis_match = _HYPOTHESIS_RE.search(text)
    hypothesis_text = hypothesis_match.group(1).strip()[:500] if hypothesis_match else None

    formulation: list[FormulationComponentInput] = []
    process_params: list[ProcessParamInput] = []
    test_results: list[TestResultInput] = []
    outcomes: list[OutcomeNoteInput] = []

    seen_proc: set[tuple[str, str]] = set()
    seen_props: set[tuple[str, str, str]] = set()
    seen_outcomes: set[str] = set()

    for line in lines:
        # 1. Formulation line check
        comp = _parse_formulation_line(line)
        if comp is not None:
            formulation.append(comp)

        # 2. Process parameter check
        for stage, param_name, unit, pattern in _PROCESS_PATTERNS:
            if (stage, param_name) in seen_proc:
                continue
            pm = pattern.search(line)
            if pm:
                val = float(pm.group(1))
                seen_proc.add((stage, param_name))
                process_params.append(
                    ProcessParamInput(
                        stage=stage,
                        param_name_std=param_name,
                        raw_value_str=f"{_fmt_num(val)} {unit}",
                        si_value=val,
                        si_unit=unit,
                    )
                )

        # 3. Test results check
        cond_state = _infer_condition_state(line)
        std_match = _STANDARD_RE.search(line)
        test_std = std_match.group(1).strip() if std_match else None

        for prop_name, pattern, kind in _PROPERTY_PATTERNS:
            pm = pattern.search(line)
            if not pm:
                continue
            if kind == "enum":
                canon = canonicalize_ul94_rating(pm.group(1))
                if canon is None:
                    continue
                dedup_key = (prop_name, cond_state, canon)
                if dedup_key in seen_props:
                    continue
                seen_props.add(dedup_key)
                test_results.append(
                    TestResultInput(
                        property_name_std=prop_name,
                        raw_value_str=canon,
                        raw_unit=None,
                        condition_state=cond_state,
                        test_standard_raw=test_std,
                    )
                )
            else:
                raw_val = pm.group(1).strip()
                raw_unit = _normalize_prop_unit(pm.group(2))
                if prop_name not in PROPERTY_VOCABULARY:
                    continue
                dedup_key = (prop_name, cond_state, raw_val)
                if dedup_key in seen_props:
                    continue
                seen_props.add(dedup_key)
                test_results.append(
                    TestResultInput(
                        property_name_std=prop_name,
                        raw_value_str=raw_val,
                        raw_unit=raw_unit,
                        condition_state=cond_state,
                        test_standard_raw=test_std,
                    )
                )

        # 4. Outcomes / failures check
        if _BLOCKER_KW_RE.search(line) or _WARNING_KW_RE.search(line):
            note_text = line[:300]
            if note_text not in seen_outcomes:
                seen_outcomes.add(note_text)
                severity: Literal["warning", "blocker"] = (
                    "blocker" if _BLOCKER_KW_RE.search(line) else "warning"
                )
                outcomes.append(
                    OutcomeNoteInput(
                        outcome_type="failure_mode",
                        severity=severity,
                        failure_category=_infer_failure_category(line),
                        summary_text=note_text,
                    )
                )

    if any(out.severity == "blocker" for out in outcomes):
        overall_status = "failed"
    elif any(out.severity == "warning" for out in outcomes):
        overall_status = "partial"
    else:
        overall_status = "pending_test"

    return ExperimentRunInput(
        run_code=run_code,
        parent_run_code=parent_run_code,
        run_date=run_date,
        operator=operator,
        hypothesis_text=hypothesis_text,
        overall_status=overall_status,
        changed_variables=[],
        formulation=formulation,
        process_params=process_params,
        test_results=test_results,
        outcomes=outcomes,
    )


def extract_run_draft_from_text(
    text: str,
    *,
    project_code: str,
    source_name: str,
    snapshot: ProjectAnalysisSnapshot | None = None,
    llm_extract_fn: Callable[[str, str], str] | None = None,
) -> tuple[ExperimentRunInput, Literal["llm", "heuristic"], list[str]]:
    """Extract a candidate ``ExperimentRunInput`` draft via LLM (with fallback) or heuristics."""

    suggested_run_code = _suggest_next_run_code(snapshot)
    warnings: list[str] = []

    if llm_extract_fn is not None:
        existing_codes = (
            ", ".join(r.run_code for r in snapshot.runs) if snapshot and snapshot.runs else "(none)"
        )
        user_prompt = (
            f"Project: {project_code}\n"
            f"Source: {source_name}\n"
            f"Existing runs: {existing_codes}\n"
            f"Suggested next run_code if missing: {suggested_run_code}\n\n"
            f"Report Text:\n{text[:MAX_REPORT_CHARS]}"
        )
        try:
            raw_output = llm_extract_fn(_DRAFT_SYSTEM_PROMPT, user_prompt)
            draft = _parse_llm_draft_json(raw_output, suggested_run_code=suggested_run_code)
            return draft, "llm", warnings
        except Exception:  # noqa: BLE001 — degrade gracefully on any caller LLM failure
            warnings.append("llm_extraction_fallback_to_heuristic")

    draft = _heuristic_extract_run_draft(text, suggested_run_code=suggested_run_code)
    return draft, "heuristic", warnings


_CONDITION_FLOAT_FIELDS: tuple[str, ...] = (
    "condition_temp_c",
    "condition_humidity_pct",
    "condition_load_mpa",
    "condition_thickness_mm",
    "condition_frequency_hz",
)


def _check_max_len(
    issues: list[ValidationIssue],
    *,
    run_code: str | None,
    field: str,
    value: str | None,
    max_len: int,
) -> None:
    if value is not None and len(value) > max_len:
        issues.append(
            ValidationIssue(
                severity="error",
                run_code=run_code,
                field=field,
                message=f"{field} exceeds maximum length {max_len} (got {len(value)})",
            )
        )


def _validate_draft_bounds_and_finiteness(
    draft: ExperimentRunInput,
    run_code: str,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    rc = run_code or None

    _check_max_len(issues, run_code=rc, field="run_code", value=run_code, max_len=64)
    _check_max_len(issues, run_code=rc, field="operator", value=draft.operator, max_len=100)

    for idx, comp in enumerate(draft.formulation):
        prefix = f"formulation[{idx}]"
        _check_max_len(issues, run_code=rc, field=f"{prefix}.material_name", value=comp.material_name, max_len=160)
        _check_max_len(issues, run_code=rc, field=f"{prefix}.component_role", value=comp.component_role, max_len=32)
        _check_max_len(issues, run_code=rc, field=f"{prefix}.amount_unit", value=comp.amount_unit, max_len=16)
        _check_max_len(issues, run_code=rc, field=f"{prefix}.lot_no", value=comp.lot_no, max_len=64)
        _check_max_len(issues, run_code=rc, field=f"{prefix}.grade_ref", value=comp.grade_ref, max_len=100)

    for idx, param in enumerate(draft.process_params):
        prefix = f"process_params[{idx}]"
        _check_max_len(issues, run_code=rc, field=f"{prefix}.stage", value=param.stage, max_len=32)
        _check_max_len(issues, run_code=rc, field=f"{prefix}.param_name_std", value=param.param_name_std, max_len=64)
        _check_max_len(issues, run_code=rc, field=f"{prefix}.param_name_raw", value=param.param_name_raw, max_len=128)
        _check_max_len(issues, run_code=rc, field=f"{prefix}.raw_value_str", value=param.raw_value_str, max_len=128)
        _check_max_len(issues, run_code=rc, field=f"{prefix}.si_unit", value=param.si_unit, max_len=32)
        if param.si_value is not None and not math.isfinite(param.si_value):
            issues.append(
                ValidationIssue(
                    severity="error",
                    run_code=rc,
                    field=f"{prefix}.si_value",
                    message=f"si_value must be finite, got {param.si_value!r}",
                )
            )

    for idx, res in enumerate(draft.test_results):
        prefix = f"test_results[{idx}]"
        for cond_field in _CONDITION_FLOAT_FIELDS:
            val = getattr(res, cond_field)
            if val is not None and not math.isfinite(val):
                issues.append(
                    ValidationIssue(
                        severity="error",
                        run_code=rc,
                        field=f"{prefix}.{cond_field}",
                        message=f"{cond_field} must be finite, got {val!r}",
                    )
                )

    for idx, out in enumerate(draft.outcomes):
        prefix = f"outcomes[{idx}]"
        _check_max_len(issues, run_code=rc, field=f"{prefix}.outcome_type", value=out.outcome_type, max_len=32)
        _check_max_len(issues, run_code=rc, field=f"{prefix}.failure_category", value=out.failure_category, max_len=32)

    return issues


def _validate_draft_against_snapshot(
    snapshot: ProjectAnalysisSnapshot,
    draft: ExperimentRunInput,
    *,
    allow_overwrite: bool,
) -> tuple[bool, list[ValidationIssue], float | None, list[str]]:
    wt_sum = _compute_wt_sum(draft.formulation)
    runs_by_code = {run.run_code.strip(): run for run in snapshot.runs}
    parent_code = (draft.parent_run_code or "").strip()
    changed_variables: list[str] = []
    extra_issues: list[ValidationIssue] = []

    if _contains_nul(draft.model_dump()):
        extra_issues.append(
            ValidationIssue(
                severity="error",
                run_code=draft.run_code.strip() or None,
                field="draft",
                message="Draft content must not contain NUL bytes.",
            )
        )
        return False, extra_issues, wt_sum, changed_variables

    run_code = draft.run_code.strip()
    extra_issues.extend(_validate_draft_bounds_and_finiteness(draft, run_code))
    if run_code and run_code in runs_by_code and not allow_overwrite:
        extra_issues.append(
            ValidationIssue(
                severity="error",
                run_code=run_code,
                field="run_code",
                message=f"run_code {run_code!r} already exists in project {snapshot.project_code!r}",
            )
        )

    if parent_code:
        parent_run = runs_by_code.get(parent_code)
        if parent_run is None:
            extra_issues.append(
                ValidationIssue(
                    severity="error",
                    run_code=run_code or None,
                    field="parent_run_code",
                    message=f"parent_run_code {parent_code!r} does not exist in project {snapshot.project_code!r}",
                )
            )
        else:
            changed_variables = compute_run_changed_variables(parent_run, draft)
            if not draft.changed_variables:
                draft.changed_variables = list(changed_variables)

    full_wb = _build_validation_workbook(
        snapshot,
        draft,
        allow_overwrite=allow_overwrite,
    )
    report = validate_workbook(full_wb)
    issues = [*extra_issues, *_collect_candidate_issues(report, run_code)]
    # Deduplicate exact duplicate run_code errors if both pre-check and validator reported it.
    deduped: list[ValidationIssue] = []
    seen_msgs: set[tuple[str, str | None, str, str]] = set()
    for issue in issues:
        key = (issue.severity, issue.run_code, issue.field, issue.message)
        if key not in seen_msgs:
            seen_msgs.add(key)
            deduped.append(issue)

    is_valid = not any(issue.severity == "error" for issue in deduped)
    return is_valid, deduped, wt_sum, changed_variables


def stage_report_draft_for_review(
    conn: Any,
    *,
    project_code: str,
    caller_scope_filter: str,
    raw_bytes: bytes,
    filename: str,
    llm_extract_fn: Callable[[str, str], str] | None = None,
) -> ReportDraftExtractResponse | None:
    """Extract a draft run from a report and stage it strictly into ``review_queue``.

    HARD INVARIANT: this function NEVER writes to ``experiment_runs``,
    ``formulation_components``, ``process_parameters``, ``experiment_outcomes``,
    or ``material_properties``.
    """

    snapshot = load_project_snapshot(
        conn,
        project_code,
        caller_scope_filter=caller_scope_filter,
    )
    if snapshot is None:
        return None

    norm_code = normalize_project_code(snapshot.project_code)
    scope_tag = project_scope_tag(norm_code)
    safe_name = _safe_source_name(filename)

    report_text = extract_report_text(raw_bytes, filename=safe_name)
    draft, extractor_mode, warnings = extract_run_draft_from_text(
        report_text,
        project_code=norm_code,
        source_name=safe_name,
        snapshot=snapshot,
        llm_extract_fn=llm_extract_fn,
    )
    is_valid, issues, _wt_sum, _changed_vars = _validate_draft_against_snapshot(
        snapshot,
        draft,
        allow_overwrite=False,
    )

    content_hash = _sha256_hex(report_text)
    doc_id = f"doc_rpt_{_sha256_hex(f'{norm_code}:{content_hash}')[:12]}"
    doc_sha256 = _sha256_hex(f"{doc_id}:{content_hash}")
    block_id = deterministic_exp_block_id(doc_id, "report_text")
    raw_excerpt = report_text[:_RAW_EXCERPT_CHARS]

    # 1. Upsert raw_documents as PROJECT_REPORT (isolated by project scope_tag)
    conn.execute(
        """
        INSERT INTO raw_documents (
            doc_id, sha256, revision_group_key, doc_revision, is_latest_revision,
            doc_type, polymer_family, scope_tag, parser_fingerprint, parse_status,
            file_name
        ) VALUES (
            %(doc_id)s, %(sha256)s, %(revision_group_key)s, 'v1', TRUE,
            'PROJECT_REPORT', %(polymer_family)s, %(scope_tag)s, %(parser_fingerprint)s,
            'parsed', %(file_name)s
        )
        ON CONFLICT (doc_id) DO UPDATE SET
            sha256 = EXCLUDED.sha256,
            revision_group_key = EXCLUDED.revision_group_key,
            is_latest_revision = TRUE,
            doc_type = 'PROJECT_REPORT',
            polymer_family = EXCLUDED.polymer_family,
            scope_tag = EXCLUDED.scope_tag,
            parser_fingerprint = EXCLUDED.parser_fingerprint,
            parse_status = 'parsed',
            file_name = EXCLUDED.file_name,
            updated_at = NOW()
        """,
        {
            "doc_id": doc_id,
            "sha256": doc_sha256,
            "revision_group_key": f"rpt:{norm_code}:{doc_id}"[:128],
            "polymer_family": snapshot.polymer_family,
            "scope_tag": scope_tag,
            "parser_fingerprint": _REPORT_PARSER_FINGERPRINT,
            "file_name": safe_name,
        },
    )

    # 2. Upsert parsed_blocks row (required non-NULL block_id for review_queue chk_rq_has_target)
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
            is_active_parse = TRUE,
            content_text = EXCLUDED.content_text,
            content_hash = EXCLUDED.content_hash,
            section_path = EXCLUDED.section_path
        """,
        {
            "block_id": block_id,
            "doc_id": doc_id,
            "parser_run_id": _REPORT_PARSER_FINGERPRINT,
            "section_path": f"{norm_code}/report_draft/{safe_name}"[:500],
            "content_text": report_text,
            "content_hash": content_hash,
        },
    )

    # 3. Insert pending_review row into review_queue (prop_id = NULL, block_id set)
    clean_source_name = safe_name.replace("\x00", "")
    clean_raw_excerpt = raw_excerpt.replace("\x00", "")
    payload = {
        "project_code": norm_code,
        "source_name": clean_source_name,
        "extractor_mode": extractor_mode,
        "draft": draft.model_dump(mode="json"),
        "valid": is_valid,
        "issues": [issue.model_dump(mode="json") for issue in issues],
        "warnings": warnings,
        "raw_excerpt": clean_raw_excerpt,
    }
    if _contains_nul(payload):
        raise ValueError("staged review payload contains NUL byte")
    payload_json = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    if "\x00" in payload_json:
        raise ValueError("staged review payload_json contains NUL byte")
    cur = conn.execute(
        """
        INSERT INTO review_queue (
            prop_id, block_id, doc_id, reason_code, is_safe_deferral, status, payload_json
        ) VALUES (
            NULL, %(block_id)s, %(doc_id)s, %(reason_code)s, FALSE, 'open',
            %(payload_json)s::jsonb
        )
        RETURNING review_id
        """,
        {
            "block_id": block_id,
            "doc_id": doc_id,
            "reason_code": REPORT_DRAFT_REASON_CODE,
            "payload_json": payload_json,
        },
    )
    row = _fetchone_safe(cur)
    review_id_raw = _row_value(row, "review_id", 0)
    review_id = int(review_id_raw) if review_id_raw is not None else 0

    return ReportDraftExtractResponse(
        review_id=review_id,
        doc_id=doc_id,
        project_code=norm_code,
        scope_tag=scope_tag,
        source_name=safe_name,
        review_status="open",
        reason_code=REPORT_DRAFT_REASON_CODE,
        extractor_mode=extractor_mode,
        draft=draft,
        valid=is_valid,
        issues=issues,
        warnings=warnings,
        raw_excerpt=raw_excerpt,
    )


def confirm_staged_report_draft(
    conn: Any,
    *,
    project_code: str,
    review_id: int,
    caller_scope_filter: str,
    request: ConfirmDraftRequest,
) -> tuple[str, CloneRunResponse | None]:
    """Validate and commit a human-confirmed staged report draft from ``review_queue``."""

    try:
        norm_code = normalize_project_code(project_code)
    except ValueError:
        return ("not_found", None)
    expected_scope = project_scope_tag(norm_code)
    if caller_scope_filter != expected_scope:
        return ("not_found", None)

    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """
            SELECT
                q.review_id,
                q.status,
                q.reason_code,
                q.doc_id,
                q.payload_json,
                rd.scope_tag
            FROM review_queue q
            JOIN raw_documents rd ON rd.doc_id = q.doc_id
            WHERE q.review_id = %(review_id)s
              AND rd.scope_tag = %(scope)s
            FOR UPDATE OF q
            """,
            {"review_id": int(review_id), "scope": expected_scope},
        )
        row = cursor.fetchone()

    if row is None:
        return ("not_found", None)

    status = str(_row_value(row, "status", 1) or "")
    reason_code = str(_row_value(row, "reason_code", 2) or "")
    payload = _parse_json_obj(_row_value(row, "payload_json", 4))

    if status != "open":
        return ("already_closed", None)

    if reason_code != REPORT_DRAFT_REASON_CODE:
        return ("wrong_kind", None)

    payload_project = payload.get("project_code")
    if not isinstance(payload_project, str):
        return ("wrong_kind", None)
    try:
        if normalize_project_code(payload_project) != norm_code:
            return ("wrong_kind", None)
    except ValueError:
        return ("wrong_kind", None)

    human_edited = request.draft is not None
    if request.draft is not None:
        final_draft = request.draft.model_copy(deep=True)
    else:
        raw_draft = payload.get("draft")
        if not isinstance(raw_draft, dict):
            return ("wrong_kind", None)
        try:
            final_draft = ExperimentRunInput.model_validate(raw_draft)
        except Exception:  # noqa: BLE001 — corrupt stored draft JSON
            return ("wrong_kind", None)

    snapshot = load_project_snapshot(
        conn,
        norm_code,
        caller_scope_filter=caller_scope_filter,
    )
    if snapshot is None:
        return ("not_found", None)

    if human_edited:
        parent_code_key = (final_draft.parent_run_code or "").strip()
        if parent_code_key:
            runs_by_code = {run.run_code.strip(): run for run in snapshot.runs}
            parent_run = runs_by_code.get(parent_code_key)
            if parent_run is not None:
                recomputed = compute_run_changed_variables(parent_run, final_draft)
                final_draft = final_draft.model_copy(update={"changed_variables": recomputed})

    is_valid, issues, wt_sum, changed_variables = _validate_draft_against_snapshot(
        snapshot,
        final_draft,
        allow_overwrite=request.allow_overwrite,
    )
    parent_code = (final_draft.parent_run_code or "").strip() or None
    if not is_valid:
        return (
            "invalid",
            CloneRunResponse(
                project_code=norm_code,
                parent_run_code=parent_code,
                new_run_code=final_draft.run_code.strip(),
                scope_tag=expected_scope,
                dry_run=False,
                valid=False,
                wt_sum=wt_sum,
                changed_variables=changed_variables,
                issues=issues,
            ),
        )

    source_name = str(payload.get("source_name") or f"review:{review_id}")
    candidate_validation = ValidationReport(valid=True, issues=issues)
    runs_imp, props_imp, outcomes_imp, outbox_cnt = _persist_single_run(
        conn,
        snapshot,
        final_draft,
        source_name=source_name,
        enqueue_outbox=request.enqueue_outbox,
        validation=candidate_validation,
    )

    conn.execute(
        """
        UPDATE review_queue
        SET status = 'resolved',
            reviewer_note = %(note)s,
            resolved_at = NOW()
        WHERE review_id = %(review_id)s
        """,
        {
            "review_id": int(review_id),
            "note": request.reviewer_note.strip() or None,
        },
    )

    return (
        "ok",
        CloneRunResponse(
            project_code=norm_code,
            parent_run_code=parent_code,
            new_run_code=final_draft.run_code.strip(),
            scope_tag=expected_scope,
            dry_run=False,
            valid=True,
            wt_sum=wt_sum,
            changed_variables=changed_variables,
            runs_imported=runs_imp,
            properties_imported=props_imp,
            outcomes_imported=outcomes_imp,
            outbox_enqueued=outbox_cnt,
            issues=issues,
        ),
    )


__all__ = [
    "MAX_DOCX_MEMBERS",
    "MAX_DOCX_UNCOMPRESSED_BYTES",
    "MAX_REPORT_BYTES",
    "MAX_REPORT_CHARS",
    "MAX_REPORT_PAGES",
    "REPORT_DRAFT_REASON_CODE",
    "CloneRunRequest",
    "CloneRunResponse",
    "ConfirmDraftRequest",
    "ReportDraftExtractResponse",
    "clone_and_commit_run",
    "compute_run_changed_variables",
    "confirm_staged_report_draft",
    "dashscope_report_draft_extractor",
    "extract_report_text",
    "extract_run_draft_from_text",
    "stage_report_draft_for_review",
]
