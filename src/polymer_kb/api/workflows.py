"""Web workflow routes: template download, experiment import, and review queue.

All routes are registered with ``include_in_schema=False`` so the locked
15-path public OpenAPI contract remains unchanged. Importing this module
performs no disk, database, or network IO.
"""

from __future__ import annotations

import json
import logging
import math
import re
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Form, HTTPException, Query, Response, UploadFile
from fastapi.responses import JSONResponse
from psycopg import Connection as PsycopgConnection
from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from polymer_kb.api.auth import (
    ANONYMOUS_PRINCIPAL,
    AuthPolicy,
    GatewayAuthError,
    LazyAuthPolicy,
    get_current_principal,
    get_current_request_id,
)
from polymer_kb.api.middleware import error_envelope
from polymer_kb.api.schemas import (
    ImportIssuePayload,
    ProjectImportResponse,
    ReviewBatchDecideRequest,
    ReviewBatchDecideResponse,
    ReviewBatchItemFailure,
    ReviewDecisionRequest,
    ReviewDecisionResponse,
    ReviewQueueItemPayload,
    ReviewQueueResponse,
)
from polymer_kb.config import get_settings
from polymer_kb.db.connection import connect
from polymer_kb.experiments.importer import import_experiment_workbook, parse_experiment_workbook
from polymer_kb.experiments.models import (
    deterministic_exp_doc_id,
    normalize_project_code,
    project_scope_tag,
)
from polymer_kb.experiments.spreadsheet import (
    DEFAULT_MAX_ZIP_ENTRIES,
    DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES,
    SHEET_FORMULATION,
    SHEET_OUTCOMES,
    SHEET_PROCESS,
    SHEET_PROJECT,
    SHEET_RESULTS,
    SHEET_RUNS,
    SHEET_TARGETS,
    validate_safe_zip_archive,
    write_experiment_template_xlsx,
)
from polymer_kb.ingestion.conflicts import ExpertConflictBlockedError, _optional_009_columns
from polymer_kb.ingestion.review_cli import (
    approve_property,
    edit_approve_property,
    reject_property,
)
from polymer_kb.runtime import redact_secrets

MAX_IMPORT_BYTES = 10 * 1024 * 1024
MAX_XLSX_UNCOMPRESSED_BYTES = DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES
MAX_XLSX_MEMBERS = DEFAULT_MAX_ZIP_ENTRIES

_ALLOWED_IMPORT_EXTENSIONS: frozenset[str] = frozenset({".xlsx", ".json"})
_IMPORT_CHUNK_BYTES = 64 * 1024
_WRITER_ROLES: frozenset[str] = frozenset({"reviewer", "admin"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_EMPTY_SETTINGS = object()
_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_audit_logger = logging.getLogger("polymer_kb.gateway.audit")
_BATCH_APPROVE_BLOCKED_REASONS: frozenset[str] = frozenset(
    {
        "grade_header_mismatch",
        "grade_header_contradiction",
        "unresolved_grade",
        "unnotched_impact_mismatch",
        "loi_out_of_bounds",
        "processing_temp_as_melting_temp",
        "amorphous_polymer_melting_temp",
        "saturated_water_absorption_as_24h",
        "invalid_interval",
        "out_of_physical_bounds",
        "unsupported_unit",
        "unknown_property",
        "unit_mismatch_with_source",
        "cell_value_mismatch",
        "value_role_header_contradiction",
        "property_value_conflict",
        "condition_state_header_mismatch",
        "condition_direction_mismatch",
        "unrelated_footnote_leak",
        "cte_scale_missing",
        "missing_mandatory_condition",
        "unsupported_enum",
        "invalid_condition_state",
        "plus_minus_unsupported",
        "reverse_notched_impact_mismatch",
        "no_break_qualitative",
        "notched_impact_mismatch",
    }
)
_REASON_CODE_SPLIT_RE = re.compile(r"[,;|\s]+")


def _parse_json_object(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _collect_reason_tokens(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                parsed = None
            if isinstance(parsed, list):
                for item in parsed:
                    _collect_reason_tokens(item, out)
                return
        for part in _REASON_CODE_SPLIT_RE.split(stripped):
            token = part.strip().lower()
            if token:
                out.append(token)
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            _collect_reason_tokens(item, out)


def _extract_all_review_reason_codes(
    reason_code: Any,
    verifier_report_json: Any,
) -> list[str]:
    tokens: list[str] = []
    _collect_reason_tokens(reason_code, tokens)
    report = _parse_json_object(verifier_report_json)
    if report is not None:
        _collect_reason_tokens(report.get("reason_codes"), tokens)
        checks = report.get("checks")
        if isinstance(checks, dict):
            for check_entry in checks.values():
                if isinstance(check_entry, dict):
                    _collect_reason_tokens(check_entry.get("reasons"), tokens)
    return tokens


def _blocked_batch_approve_reason(
    raw_reason_code: Any,
    verifier_report_json: Any = None,
) -> str | None:
    for token in _extract_all_review_reason_codes(raw_reason_code, verifier_report_json):
        if token in _BATCH_APPROVE_BLOCKED_REASONS:
            return token
    return None


def _safe_redact(message: str) -> str:
    try:
        return redact_secrets(message)
    except Exception:  # noqa: BLE001 - error formatting must never crash
        return redact_secrets(message, settings=_EMPTY_SETTINGS)


def _resolve_policy(
    policy_provider: LazyAuthPolicy | AuthPolicy | Callable[[], AuthPolicy],
) -> AuthPolicy:
    if isinstance(policy_provider, AuthPolicy):
        return policy_provider
    get_fn = getattr(policy_provider, "get", None)
    if callable(get_fn):
        return get_fn()
    if callable(policy_provider):
        return policy_provider()
    raise TypeError("policy_provider must be an AuthPolicy, LazyAuthPolicy, or callable")


def _require_writer_role(policy: AuthPolicy) -> None:
    if policy.mode != "api_key":
        return
    principal = get_current_principal()
    if principal is None or not principal.authenticated:
        raise GatewayAuthError(401, "UNAUTHORIZED", "Missing authentication context.")
    if principal.role not in _WRITER_ROLES:
        raise GatewayAuthError(
            403,
            "FORBIDDEN_ROLE",
            "Reviewer or admin role is required for write operations.",
        )


def _require_admin_role(policy: AuthPolicy) -> None:
    if policy.mode != "api_key":
        return
    principal = get_current_principal()
    if principal is None or not principal.authenticated:
        raise GatewayAuthError(401, "UNAUTHORIZED", "Missing authentication context.")
    if principal.role != "admin":
        raise GatewayAuthError(
            403,
            "FORBIDDEN_ROLE",
            "Admin role is required to override frozen v1 write protection.",
        )


def _contains_nul(obj: Any) -> bool:
    stack: list[Any] = [obj]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            if "\x00" in current:
                return True
        elif isinstance(current, dict):
            for key, val in current.items():
                stack.append(key)
                stack.append(val)
        elif isinstance(current, (list, tuple, set)):
            stack.extend(current)
    return False


def _safe_source_name(filename: str | None, fallback_ext: str) -> str:
    raw = Path(filename or "").name
    cleaned = _CONTROL_CHARS_RE.sub("", raw).strip()
    cleaned = cleaned.replace("\\", "_").replace("/", "_")
    if not cleaned or cleaned in {".", ".."}:
        return f"upload{fallback_ext}"
    if len(cleaned) > 128:
        stem = Path(cleaned).stem[: 128 - len(fallback_ext)]
        return f"{stem}{fallback_ext}"
    return cleaned


def _validate_xlsx_zip_safety(raw_bytes: bytes) -> None:
    validate_safe_zip_archive(
        raw_bytes,
        label="xlsx",
        max_members=MAX_XLSX_MEMBERS,
        max_uncompressed_bytes=MAX_XLSX_UNCOMPRESSED_BYTES,
        chunk_bytes=_IMPORT_CHUNK_BYTES,
    )


def _infer_issue_sheet(field: str | None) -> str | None:
    if not field:
        return None
    if field.startswith("project.target_spec"):
        return SHEET_TARGETS
    if field.startswith("project."):
        return SHEET_PROJECT
    if field.startswith("formulation"):
        return SHEET_FORMULATION
    if field.startswith("process_params"):
        return SHEET_PROCESS
    if field.startswith("test_results"):
        return SHEET_RESULTS
    if field.startswith("outcomes"):
        return SHEET_OUTCOMES
    if field.startswith(("runs", "run_code", "parent_run_code", "overall_status", "run_date")):
        return SHEET_RUNS
    return None


def _extract_dbname_from_dsn(dsn: str | None) -> str:
    if not isinstance(dsn, str) or not dsn.strip():
        return ""
    try:
        info = conninfo_to_dict(dsn.strip())
    except ProgrammingError:
        return ""
    raw_name = info.get("dbname")
    if not isinstance(raw_name, str):
        return ""
    return raw_name.strip().rstrip("/")


def _frozen_db_names(settings: Any) -> set[str]:
    """Return explicit frozen v1 baseline database names from settings.

    Always includes ``"polymer_kb"``. Never adds the active
    ``settings.pg_database`` or ``settings.database_url`` so isolated/custom
    production databases remain writable while ``polymer_kb`` stays guarded.
    """

    names: set[str] = {"polymer_kb"}
    raw = getattr(settings, "frozen_v1_db_names", None)
    items: list[Any] = []
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, list):
                items = parsed
            else:
                items = [part for part in stripped.split(",")]
        elif stripped:
            items = [part for part in stripped.split(",")]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = list(raw)
    for item in items:
        cleaned = str(item or "").strip().rstrip("/").lower()
        if cleaned:
            names.add(cleaned)
    return names


def _is_psycopg_connection(conn: Any) -> bool:
    if isinstance(conn, PsycopgConnection):
        return True
    cls = getattr(conn, "__class__", None)
    mod = getattr(cls, "__module__", "")
    return isinstance(mod, str) and (mod == "psycopg" or mod.startswith("psycopg."))


def _current_conn_db_name(conn: Any) -> str:
    cursor_fn = getattr(conn, "cursor", None)
    if not callable(cursor_fn):
        return ""
    info = getattr(conn, "info", None)
    tx_status = getattr(info, "transaction_status", None)
    autocommit = bool(getattr(conn, "autocommit", False))
    was_idle = (not autocommit) and (
        (not isinstance(tx_status, bool) and tx_status == 0)
        or getattr(tx_status, "name", "") == "IDLE"
    )
    is_real_pg = _is_psycopg_connection(conn)
    row: Any = None
    raised = False
    try:
        try:
            cursor_ctx = cursor_fn(row_factory=dict_row)
        except TypeError:
            if is_real_pg:
                raise
            cursor_ctx = cursor_fn()
        with cursor_ctx as cursor:
            cursor.execute("SELECT current_database() AS db_name")
            row = cursor.fetchone()
    except (TypeError, AttributeError, NotImplementedError, ProgrammingError):
        if is_real_pg:
            raised = True
            raise
        return ""
    except BaseException:
        raised = True
        raise
    finally:
        if was_idle:
            rollback_fn = getattr(conn, "rollback", None)
            if callable(rollback_fn):
                if raised:
                    with suppress(Exception):
                        rollback_fn()
                else:
                    rollback_fn()
    if isinstance(row, dict):
        raw = row.get("db_name")
        return str(raw).strip().rstrip("/") if raw is not None else ""
    if isinstance(row, (tuple, list)) and row and row[0] is not None:
        return str(row[0]).strip().rstrip("/")
    return ""


def _frozen_v1_blocked_response() -> JSONResponse:
    return error_envelope(
        status_code=409,
        code="FROZEN_V1_WRITE_BLOCKED",
        message=(
            "Refusing write to frozen v1 database; pass allow_v1_write=true "
            "or target an isolated database."
        ),
        request_id=get_current_request_id(),
    )


def _check_conn_frozen_v1_write(
    conn: Any,
    *,
    allow_v1_write: bool,
    settings: Any | None = None,
) -> JSONResponse | None:
    if allow_v1_write:
        return None
    active_settings = settings if settings is not None else get_settings()
    frozen_dbs = _frozen_db_names(active_settings)
    live_db = _current_conn_db_name(conn)
    if live_db and live_db.lower() in frozen_dbs:
        return _frozen_v1_blocked_response()
    return None


def _resolve_target_db_name(
    service: Any,
    *,
    ui_db_name: str | None = None,
    settings: Any | None = None,
) -> str:
    _ = ui_db_name  # display-only label must never govern frozen-v1 write checks
    active_settings = settings if settings is not None else get_settings()
    fallback_db = (getattr(active_settings, "pg_database", "") or "").strip().rstrip("/")
    effective_dsn = getattr(service, "_database_url", None) or getattr(
        active_settings, "database_url", None
    )
    parsed = _extract_dbname_from_dsn(effective_dsn)
    return parsed or fallback_db


def _escape_like_literal(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_batch_scope_predicate(
    policy: AuthPolicy,
    principal: Any,
) -> tuple[str, dict[str, Any]]:
    if policy.mode != "api_key":
        return "TRUE", {}
    if principal is None or not getattr(principal, "authenticated", False):
        return "FALSE", {}
    allowed = getattr(principal, "allowed_scopes", frozenset())
    if "*" in allowed:
        return "TRUE", {}
    exact_scopes: list[str] = []
    clauses: list[str] = []
    params: dict[str, Any] = {}
    pat_idx = 0
    for scope_pat in sorted(allowed):
        if not isinstance(scope_pat, str) or "\x00" in scope_pat:
            continue
        cleaned = scope_pat.strip()
        if not cleaned:
            continue
        if cleaned.endswith("*") and len(cleaned) > 1:
            prefix = cleaned[:-1]
            p_key = f"scope_pat_{pat_idx}"
            l_key = f"scope_min_len_{pat_idx}"
            clauses.append(
                f"(rd.scope_tag LIKE %({p_key})s ESCAPE '\\' "
                f"AND char_length(rd.scope_tag) > %({l_key})s)"
            )
            params[p_key] = f"{_escape_like_literal(prefix)}%"
            params[l_key] = len(prefix)
            pat_idx += 1
        else:
            exact_scopes.append(cleaned)
    if exact_scopes:
        clauses.append("rd.scope_tag = ANY(%(allowed_exact_scopes)s)")
        params["allowed_exact_scopes"] = exact_scopes
    if not clauses:
        return "FALSE", {}
    return "(" + " OR ".join(clauses) + ")", params


@contextmanager
def _service_connection(service: Any) -> Iterator[Any]:
    conn_ctx = getattr(service, "_connection", None)
    if callable(conn_ctx):
        with conn_ctx() as conn:
            yield conn
        return
    injected = getattr(service, "_conn", None)
    if injected is not None:
        yield injected
        return
    with connect(getattr(service, "_database_url", None)) as conn:
        yield conn


def _reject_nul_fields(fields: dict[str, str | None]) -> None:
    for name, value in fields.items():
        if value is not None and "\x00" in value:
            raise HTTPException(
                status_code=422,
                detail=f"{name} must not contain NUL bytes",
            )


def _text_or_none(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        fval = float(value)
    except (TypeError, ValueError):
        return None
    return fval if math.isfinite(fval) else None


class _WorkflowReviewQueueItemPayload(ReviewQueueItemPayload):
    blocked_high_risk_reason: str | None = None


class _WorkflowReviewQueueResponse(ReviewQueueResponse):
    items: list[_WorkflowReviewQueueItemPayload] = Field(default_factory=list)


def _build_review_item(row: dict[str, Any]) -> _WorkflowReviewQueueItemPayload:
    extra = row.get("condition_extra_json")
    extra_dict = extra if isinstance(extra, dict) else {}
    load_kg = row.get("condition_load_kg")
    if load_kg is None and "load_kg" in extra_dict:
        load_kg = extra_dict.get("load_kg")
    direction = row.get("condition_direction")
    if direction is None and "direction" in extra_dict:
        direction = extra_dict.get("direction")
    blocked_reason = _blocked_batch_approve_reason(
        row.get("reason_code"),
        row.get("verifier_report_json"),
    )
    return _WorkflowReviewQueueItemPayload(
        review_id=int(row["review_id"]),
        prop_id=_text_or_none(row.get("prop_id")),
        block_id=_text_or_none(row.get("block_id")),
        doc_id=str(row["doc_id"]),
        file_name=_text_or_none(row.get("file_name")),
        scope_tag=str(row["scope_tag"]),
        reason_code=str(row["reason_code"]),
        blocked_high_risk_reason=blocked_reason,
        is_safe_deferral=bool(row.get("is_safe_deferral", False)),
        status=str(row["status"]),
        reviewer_note=_text_or_none(row.get("reviewer_note")),
        payload_json=row.get("payload_json"),
        created_at=row.get("created_at"),
        resolved_at=row.get("resolved_at"),
        grade_id=_text_or_none(row.get("grade_id")),
        canonical_grade=_text_or_none(row.get("canonical_grade")),
        property_name_std=_text_or_none(row.get("property_name_std")),
        review_status=_text_or_none(row.get("review_status")),
        trust_level=_text_or_none(row.get("trust_level")),
        raw_value_str=_text_or_none(row.get("raw_value_str")),
        raw_unit=_text_or_none(row.get("raw_unit")),
        value_role=_text_or_none(row.get("value_role")),
        condition_state=_text_or_none(row.get("condition_state")),
        test_standard_raw=_text_or_none(row.get("test_standard_raw")),
        test_standard_family=_text_or_none(row.get("test_standard_family")),
        condition_temp_c=_float_or_none(row.get("condition_temp_c")),
        condition_thickness_mm=_float_or_none(row.get("condition_thickness_mm")),
        condition_frequency_hz=_float_or_none(row.get("condition_frequency_hz")),
        condition_load_mpa=_float_or_none(row.get("condition_load_mpa")),
        condition_load_kg=_float_or_none(load_kg),
        condition_direction=_text_or_none(direction),
        conflict_group_id=_text_or_none(row.get("conflict_group_id")),
        si_lower=_float_or_none(row.get("si_lower")),
        si_upper=_float_or_none(row.get("si_upper")),
    )


def create_workflows_router(
    service: Any,
    *,
    policy_provider: LazyAuthPolicy | Callable[[], AuthPolicy],
    require_authenticated: Callable[[], None],
    enforce_scope: Callable[[str], str],
    ui_db_name: str | None = None,
) -> APIRouter:
    """Build an APIRouter exposing template download, project import, and review APIs."""

    router = APIRouter()

    @router.get("/api/v1/projects/template.xlsx", include_in_schema=False)
    def download_project_template(sample: bool = True) -> Response:
        require_authenticated()
        fname = (
            "experiment_template_sample.xlsx"
            if sample
            else "experiment_template_blank.xlsx"
        )
        with tempfile.TemporaryDirectory(prefix="polymer_kb_tpl_") as tmp_dir:
            tmp_file = Path(tmp_dir) / fname
            write_experiment_template_xlsx(tmp_file, include_sample=sample)
            data = tmp_file.read_bytes()
        return Response(
            content=data,
            media_type=_XLSX_MEDIA_TYPE,
            headers={
                "Content-Disposition": f'attachment; filename="{fname}"',
                "Cache-Control": "no-store",
            },
        )

    def _process_import_sync(
        raw_bytes: bytes,
        raw_filename: str,
        suffix: str,
        *,
        policy: AuthPolicy,
        dry_run: bool,
        enqueue_outbox: bool,
        sync: bool,
        allow_v1_write: bool,
        declared_scope: str | None = None,
        declared_project_code: str | None = None,
    ) -> ProjectImportResponse | JSONResponse:
        if suffix == ".xlsx":
            try:
                _validate_xlsx_zip_safety(raw_bytes)
            except ValueError as exc:
                return error_envelope(
                    status_code=422,
                    code="INVALID_XLSX",
                    message=_safe_redact(str(exc)),
                    request_id=get_current_request_id(),
                )

        safe_source_name = _safe_source_name(raw_filename, suffix)
        with tempfile.TemporaryDirectory(prefix="polymer_kb_imp_") as tmp_dir:
            upload_path = Path(tmp_dir) / f"upload{suffix}"
            upload_path.write_bytes(raw_bytes)
            try:
                workbook = parse_experiment_workbook(upload_path)
            except (
                ValueError,
                json.JSONDecodeError,
                KeyError,
                zipfile.BadZipFile,
                RecursionError,
            ) as exc:
                return error_envelope(
                    status_code=422,
                    code="INVALID_WORKBOOK",
                    message=_safe_redact(str(exc)),
                    request_id=get_current_request_id(),
                )

        if _contains_nul(workbook.model_dump()):
            return error_envelope(
                status_code=422,
                code="INVALID_WORKBOOK",
                message="Workbook content must not contain NUL bytes.",
                request_id=get_current_request_id(),
            )

        try:
            project_code = normalize_project_code(workbook.project.project_code)
        except ValueError as exc:
            if policy.mode == "api_key":
                return error_envelope(
                    status_code=422,
                    code="INVALID_PROJECT_CODE",
                    message=_safe_redact(str(exc)),
                    request_id=get_current_request_id(),
                )
            project_code = None

        if project_code is not None:
            expected_scope = project_scope_tag(project_code)
            if declared_project_code is not None and project_code != declared_project_code:
                return error_envelope(
                    status_code=403,
                    code="FORBIDDEN_SCOPE",
                    message="Workbook project_code does not match declared project_code.",
                    request_id=get_current_request_id(),
                )
            if declared_scope is not None and expected_scope != declared_scope:
                return error_envelope(
                    status_code=403,
                    code="FORBIDDEN_SCOPE",
                    message="Workbook project scope does not match declared caller_scope_filter.",
                    request_id=get_current_request_id(),
                )
            if policy.mode == "api_key":
                enforce_scope(expected_scope)
                if not dry_run:
                    _require_writer_role(policy)

        active_settings = get_settings()
        frozen_dbs = _frozen_db_names(active_settings)
        if not dry_run and not allow_v1_write and getattr(service, "_conn", None) is None:
            target_db = _resolve_target_db_name(service, settings=active_settings)
            if target_db and target_db.lower() in frozen_dbs:
                return _frozen_v1_blocked_response()

        if not dry_run and not allow_v1_write:
            with _service_connection(service) as conn:
                blocked = _check_conn_frozen_v1_write(
                    conn,
                    allow_v1_write=allow_v1_write,
                    settings=active_settings,
                )
                if blocked is not None:
                    return blocked
                use_tx = (
                    getattr(service, "_conn", None) is None
                    and callable(getattr(conn, "transaction", None))
                )
                tx_ctx = conn.transaction() if use_tx else nullcontext()
                with tx_ctx:
                    result = import_experiment_workbook(
                        workbook,
                        conn=conn,
                        database_url=None,
                        source_name=safe_source_name,
                        dry_run=dry_run,
                        enqueue_outbox=enqueue_outbox,
                    )
        else:
            result = import_experiment_workbook(
                workbook,
                conn=getattr(service, "_conn", None),
                database_url=getattr(service, "_database_url", None),
                source_name=safe_source_name,
                dry_run=dry_run,
                enqueue_outbox=enqueue_outbox,
            )

        sync_summary: dict[str, Any] | None = None
        warnings: list[str] = []
        if sync and not dry_run and result.valid and enqueue_outbox and result.outbox_enqueued > 0:
            retriever = getattr(service, "_retriever", None)
            index_store = getattr(retriever, "index_store", None) if retriever is not None else None
            embed_fn = getattr(retriever, "embed_fn", None) if retriever is not None else None
            db_url = getattr(service, "_database_url", None) or getattr(
                retriever, "database_url", None
            )
            if index_store is not None and callable(embed_fn) and isinstance(db_url, str) and db_url:
                imported_doc_ids = (
                    [
                        deterministic_exp_doc_id(project_code, run.run_code)
                        for run in workbook.runs
                        if isinstance(run.run_code, str) and run.run_code.strip()
                    ]
                    if project_code is not None
                    else []
                )
                if imported_doc_ids:
                    try:
                        from polymer_kb.sync.worker import MilvusSyncWorker

                        worker = MilvusSyncWorker(
                            database_url=db_url,
                            index_store=index_store,
                            embed_fn=embed_fn,
                        )
                        raw_summary = worker.drain(doc_ids=imported_doc_ids).as_dict()
                        if isinstance(raw_summary.get("errors"), list):
                            raw_summary = dict(raw_summary)
                            raw_summary["errors"] = [
                                _safe_redact(str(err)) for err in raw_summary["errors"]
                            ]
                        sync_summary = raw_summary
                    except Exception as exc:  # noqa: BLE001 - committed PG import still returns 200
                        warnings.append(f"sync_failed: {_safe_redact(str(exc))}")
            else:
                warnings.append("sync_skipped: retriever not initialized or offline")

        issues = [
            ImportIssuePayload(
                severity=issue.severity,
                sheet=_infer_issue_sheet(issue.field),
                run_code=issue.run_code,
                field=issue.field,
                message=issue.message,
            )
            for issue in result.validation.issues
        ]
        return ProjectImportResponse(
            project_code=result.project_code,
            project_id=result.project_id,
            scope_tag=result.scope_tag,
            dry_run=result.dry_run,
            valid=result.valid,
            runs_imported=result.runs_imported,
            properties_imported=result.properties_imported,
            outcomes_imported=result.outcomes_imported,
            outbox_enqueued=result.outbox_enqueued,
            issues=issues,
            sync_summary=sync_summary,
            warnings=warnings,
        )

    @router.post(
        "/api/v1/projects/import",
        response_model=ProjectImportResponse,
        include_in_schema=False,
    )
    async def import_project(
        file: Annotated[UploadFile, File()],
        dry_run: bool = Form(True),
        enqueue_outbox: bool = Form(True),
        sync: bool = Form(False),
        allow_v1_write: bool = Form(False),
        caller_scope_filter: str | None = Form(None),
        project_code: str | None = Form(None),
    ) -> ProjectImportResponse | JSONResponse:
        try:
            require_authenticated()
            policy = _resolve_policy(policy_provider)
            _reject_nul_fields(
                {
                    "caller_scope_filter": caller_scope_filter,
                    "project_code": project_code,
                }
            )
            if not dry_run:
                _require_writer_role(policy)
                if allow_v1_write and policy.mode == "api_key":
                    _require_admin_role(policy)

            declared_scope: str | None = None
            declared_project_code: str | None = None
            if caller_scope_filter is not None and caller_scope_filter.strip():
                declared_scope = enforce_scope(caller_scope_filter.strip())
            if project_code is not None and project_code.strip():
                try:
                    declared_project_code = normalize_project_code(project_code.strip())
                except ValueError as exc:
                    return error_envelope(
                        status_code=422,
                        code="INVALID_PROJECT_CODE",
                        message=_safe_redact(str(exc)),
                        request_id=get_current_request_id(),
                    )
                expected_declared_scope = project_scope_tag(declared_project_code)
                if declared_scope is not None and declared_scope != expected_declared_scope:
                    return error_envelope(
                        status_code=403,
                        code="FORBIDDEN_SCOPE",
                        message=(
                            "Declared caller_scope_filter does not match declared project_code."
                        ),
                        request_id=get_current_request_id(),
                    )
                declared_scope = enforce_scope(expected_declared_scope)
            if policy.mode == "api_key":
                principal = get_current_principal()
                if principal is None or not principal.authenticated:
                    raise GatewayAuthError(401, "UNAUTHORIZED", "Missing authentication context.")
                if not principal.has_project_scope_access():
                    raise GatewayAuthError(
                        403,
                        "FORBIDDEN_SCOPE",
                        "Caller has no project scope access required for project import.",
                    )

            raw_filename = file.filename or ""
            suffix = Path(raw_filename).suffix.lower()
            if suffix not in _ALLOWED_IMPORT_EXTENSIONS:
                return error_envelope(
                    status_code=422,
                    code="UNSUPPORTED_FILE_TYPE",
                    message=(
                        f"Unsupported file extension {suffix or '(none)'!r}; "
                        "only .xlsx and .json are allowed."
                    ),
                    request_id=get_current_request_id(),
                )

            chunks: list[bytes] = []
            total_bytes = 0
            while True:
                chunk = await file.read(_IMPORT_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_IMPORT_BYTES:
                    return error_envelope(
                        status_code=413,
                        code="PAYLOAD_TOO_LARGE",
                        message=f"Import file exceeds maximum size of {MAX_IMPORT_BYTES} bytes.",
                        request_id=get_current_request_id(),
                    )
                chunks.append(chunk)
            raw_bytes = b"".join(chunks)
            if not raw_bytes:
                return error_envelope(
                    status_code=422,
                    code="EMPTY_FILE",
                    message="Uploaded import file is empty.",
                    request_id=get_current_request_id(),
                )

            return await run_in_threadpool(
                _process_import_sync,
                raw_bytes,
                raw_filename,
                suffix,
                policy=policy,
                dry_run=dry_run,
                enqueue_outbox=enqueue_outbox,
                sync=sync,
                allow_v1_write=allow_v1_write,
                declared_scope=declared_scope,
                declared_project_code=declared_project_code,
            )
        finally:
            await file.close()

    @router.get(
        "/api/v1/review/queue",
        response_model=_WorkflowReviewQueueResponse,
        include_in_schema=False,
    )
    def review_queue(
        status: Literal["open", "resolved", "dismissed"] = "open",
        caller_scope_filter: str = Query(default="public", max_length=100),
        doc_id: str | None = Query(default=None, max_length=128),
        reason_code: str | None = Query(default=None, max_length=128),
        safe_deferral_only: bool = False,
        limit: int = Query(default=20, ge=1, le=200),
        offset: int = Query(default=0, ge=0, le=1_000_000),
    ) -> _WorkflowReviewQueueResponse:
        _reject_nul_fields(
            {
                "caller_scope_filter": caller_scope_filter,
                "doc_id": doc_id,
                "reason_code": reason_code,
            }
        )
        effective_scope = enforce_scope(caller_scope_filter)

        clauses = ["rd.scope_tag = %(scope)s", "q.status = %(status)s"]
        params: dict[str, Any] = {
            "scope": effective_scope,
            "status": status,
            "limit": limit,
            "offset": offset,
        }
        if doc_id is not None and doc_id.strip():
            clauses.append("q.doc_id = %(doc_id)s")
            params["doc_id"] = doc_id.strip()
        if reason_code is not None and reason_code.strip():
            clauses.append("q.reason_code = %(reason_code)s")
            params["reason_code"] = reason_code.strip()
        if safe_deferral_only:
            clauses.append("q.is_safe_deferral = TRUE")
        where_sql = " AND ".join(clauses)

        with _service_connection(service) as conn:
            extra_009_cols = _optional_009_columns(conn)
            extra_select_parts = [
                "p.test_standard_raw",
                "p.test_standard_family",
                "p.condition_temp_c",
                "p.condition_thickness_mm",
                "p.condition_frequency_hz",
                "p.condition_load_mpa",
                "p.condition_extra_json",
            ]
            if "condition_load_kg" in extra_009_cols:
                extra_select_parts.append("p.condition_load_kg")
            if "condition_direction" in extra_009_cols:
                extra_select_parts.append("p.condition_direction")
            extra_select_sql = ", ".join(extra_select_parts)

            with conn.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    f"""
                    SELECT COUNT(*)::int AS total
                    FROM review_queue q
                    JOIN raw_documents rd ON rd.doc_id = q.doc_id
                    WHERE {where_sql}
                    """,
                    params,
                )
                count_row = cursor.fetchone()
                total = int(count_row["total"]) if count_row is not None else 0

                cursor.execute(
                    f"""
                    SELECT
                        q.review_id, q.prop_id, q.block_id, q.doc_id,
                        rd.file_name, rd.scope_tag,
                        q.reason_code, q.is_safe_deferral, q.status,
                        q.reviewer_note, q.payload_json, q.created_at, q.resolved_at,
                        p.grade_id, mg.canonical_grade, p.property_name_std,
                        p.review_status, p.trust_level, p.raw_value_str, p.raw_unit,
                        p.value_role, p.condition_state, p.conflict_group_id,
                        p.si_lower, p.si_upper, p.verifier_report_json,
                        {extra_select_sql}
                    FROM review_queue q
                    JOIN raw_documents rd ON rd.doc_id = q.doc_id
                    LEFT JOIN material_properties p ON p.prop_id = q.prop_id
                    LEFT JOIN material_grades mg ON mg.grade_id = p.grade_id
                    WHERE {where_sql}
                    ORDER BY q.review_id ASC
                    LIMIT %(limit)s OFFSET %(offset)s
                    """,
                    params,
                )
                rows = [dict(row) for row in cursor.fetchall()]

        return _WorkflowReviewQueueResponse(
            scope_tag=effective_scope,
            status=status,
            total=total,
            limit=limit,
            offset=offset,
            items=[_build_review_item(row) for row in rows],
        )

    @router.post(
        "/api/v1/review/{review_id}/decision",
        response_model=ReviewDecisionResponse,
        include_in_schema=False,
    )
    def review_decision(
        review_id: int,
        body: ReviewDecisionRequest,
        allow_v1_write: bool = Query(default=False),
    ) -> ReviewDecisionResponse | JSONResponse:
        if review_id <= 0:
            return error_envelope(
                status_code=422,
                code="INVALID_REVIEW_ID",
                message="review_id must be a positive integer.",
                request_id=get_current_request_id(),
            )
        nul_fields: dict[str, str | None] = {
            "caller_scope_filter": body.caller_scope_filter,
            "raw_value_str": body.raw_value_str,
            "raw_unit": body.raw_unit,
            "test_standard_raw": body.test_standard_raw,
            "condition_direction": body.condition_direction,
            "reviewer_note": body.reviewer_note,
        }
        for idx, item in enumerate(body.supersede_existing):
            nul_fields[f"supersede_existing[{idx}]"] = item
        _reject_nul_fields(nul_fields)

        effective_scope = enforce_scope(body.caller_scope_filter)
        policy = _resolve_policy(policy_provider)
        _require_writer_role(policy)
        if allow_v1_write and policy.mode == "api_key":
            _require_admin_role(policy)

        active_settings = get_settings()
        frozen_dbs = _frozen_db_names(active_settings)
        if not allow_v1_write and getattr(service, "_conn", None) is None:
            target_db = _resolve_target_db_name(service, settings=active_settings)
            if target_db and target_db.lower() in frozen_dbs:
                return _frozen_v1_blocked_response()

        principal = get_current_principal()
        clean_note = (body.reviewer_note or "").strip()
        auth_caller_id = (
            (principal.caller_id or "").strip()
            if (
                principal is not None
                and principal is not ANONYMOUS_PRINCIPAL
                and principal.authenticated
                and principal.auth_method != "none"
                and (principal.caller_id or "").strip()
            )
            else ""
        )
        if auth_caller_id:
            effective_note = (
                f"[{auth_caller_id}] {clean_note}"
                if clean_note
                else f"reviewed_by={auth_caller_id}"
            )
            dismiss_note: str | None = effective_note
            audit_actor = auth_caller_id
        else:
            effective_note = body.reviewer_note or ""
            dismiss_note = body.reviewer_note
            audit_actor = "anonymous"

        response_payload: ReviewDecisionResponse | None = None
        audit_event: dict[str, Any] | None = None

        try:
            with _service_connection(service) as conn:
                blocked = _check_conn_frozen_v1_write(
                    conn,
                    allow_v1_write=allow_v1_write,
                    settings=active_settings,
                )
                if blocked is not None:
                    return blocked
                use_tx = (
                    getattr(service, "_conn", None) is None
                    and callable(getattr(conn, "transaction", None))
                )
                tx_ctx = conn.transaction() if use_tx else nullcontext()
                with tx_ctx:
                    with conn.cursor(row_factory=dict_row) as cursor:
                        cursor.execute(
                            """
                            SELECT
                                q.review_id, q.prop_id, q.status, q.doc_id, q.reason_code,
                                rd.scope_tag,
                                mp.grade_id, mp.property_name_std, mp.verifier_report_json
                            FROM review_queue q
                            JOIN raw_documents rd ON rd.doc_id = q.doc_id
                            LEFT JOIN material_properties mp ON mp.prop_id = q.prop_id
                            WHERE q.review_id = %(review_id)s
                              AND rd.scope_tag = %(scope)s
                            FOR UPDATE OF q
                            """,
                            {"review_id": review_id, "scope": effective_scope},
                        )
                        row_raw = cursor.fetchone()
                    if row_raw is None:
                        return JSONResponse(
                            status_code=404,
                            content={"detail": "not_found_or_out_of_scope"},
                        )
                    row = dict(row_raw)
                    if row["status"] != "open":
                        return error_envelope(
                            status_code=409,
                            code="REVIEW_ALREADY_CLOSED",
                            message=f"Review item {review_id} is already {row['status']}.",
                            request_id=get_current_request_id(),
                        )

                    prop_id = _text_or_none(row.get("prop_id"))
                    row_reason_code = _text_or_none(row.get("reason_code"))
                    if body.action == "dismiss":
                        if prop_id is not None:
                            return error_envelope(
                                status_code=422,
                                code="USE_REJECT_FOR_PROPERTY",
                                message=(
                                    "Review items linked to a property cannot be dismissed; "
                                    "use action='reject', 'approve', or 'edit_approve'."
                                ),
                                request_id=get_current_request_id(),
                            )
                        with conn.cursor() as cursor:
                            cursor.execute(
                                """
                                UPDATE review_queue
                                SET status = 'dismissed',
                                    reviewer_note = %(note)s,
                                    resolved_at = NOW()
                                WHERE review_id = %(review_id)s
                                """,
                                {"review_id": review_id, "note": dismiss_note},
                            )
                        response_payload = ReviewDecisionResponse(
                            review_id=review_id,
                            action="dismiss",
                            prop_id=prop_id,
                            review_status="dismissed",
                        )
                        audit_event = {
                            "event": "review_single_decide",
                            "decision_source": "single_api",
                            "review_id": review_id,
                            "property_id": prop_id,
                            "decision": "dismiss",
                            "actor": _safe_redact(audit_actor),
                            "reason_code": row_reason_code,
                            "request_id": get_current_request_id(),
                        }
                    else:
                        if not prop_id:
                            return error_envelope(
                                status_code=422,
                                code="NO_LINKED_PROPERTY",
                                message=(
                                    "Review item has no linked property; use action='dismiss'."
                                ),
                                request_id=get_current_request_id(),
                            )

                        if body.action == "approve":
                            blocked_reason = _blocked_batch_approve_reason(
                                row.get("reason_code"),
                                row.get("verifier_report_json"),
                            )
                            if blocked_reason is not None:
                                return error_envelope(
                                    status_code=409,
                                    code="HIGH_RISK_REQUIRES_MANUAL_EDIT",
                                    message=(
                                        f"high_risk_requires_manual_edit: reason_code "
                                        f"'{blocked_reason}' cannot be approved directly; "
                                        "use action='edit_approve' or 'reject' after manual "
                                        "verification."
                                    ),
                                    request_id=get_current_request_id(),
                                )

                        validated_supersede: list[str] = []
                        if body.action in {"approve", "edit_approve"} and body.supersede_existing:
                            for item in body.supersede_existing:
                                if not isinstance(item, str) or not item.strip():
                                    return error_envelope(
                                        status_code=422,
                                        code="INVALID_REVIEW_REQUEST",
                                        message="supersede_existing entries must be non-empty strings.",
                                        request_id=get_current_request_id(),
                                    )
                            validated_supersede = list(
                                dict.fromkeys(item.strip() for item in body.supersede_existing)
                            )
                            with conn.cursor(row_factory=dict_row) as cursor:
                                cursor.execute(
                                    """
                                    SELECT mp.prop_id, mp.grade_id, mp.property_name_std, rd.scope_tag
                                    FROM material_properties mp
                                    JOIN raw_documents rd ON rd.doc_id = mp.doc_id
                                    WHERE mp.prop_id = ANY(%(ids)s)
                                      AND rd.scope_tag = %(scope)s
                                    """,
                                    {"ids": validated_supersede, "scope": effective_scope},
                                )
                                sup_rows = {
                                    str(sr["prop_id"]): sr
                                    for sr in cursor.fetchall()
                                    if sr.get("prop_id") is not None
                                }
                            target_grade = _text_or_none(row.get("grade_id"))
                            target_prop_name = _text_or_none(row.get("property_name_std"))
                            if len(sup_rows) != len(validated_supersede):
                                return JSONResponse(
                                    status_code=404,
                                    content={"detail": "not_found_or_out_of_scope"},
                                )
                            for sr in sup_rows.values():
                                sr_scope = _text_or_none(sr.get("scope_tag"))
                                if sr_scope is not None and sr_scope != effective_scope:
                                    return JSONResponse(
                                        status_code=404,
                                        content={"detail": "not_found_or_out_of_scope"},
                                    )
                                if (
                                    target_grade is not None
                                    and _text_or_none(sr.get("grade_id")) != target_grade
                                ):
                                    return JSONResponse(
                                        status_code=404,
                                        content={"detail": "not_found_or_out_of_scope"},
                                    )
                                if (
                                    target_prop_name is not None
                                    and _text_or_none(sr.get("property_name_std")) != target_prop_name
                                ):
                                    return JSONResponse(
                                        status_code=404,
                                        content={"detail": "not_found_or_out_of_scope"},
                                    )

                        if body.action == "approve":
                            result = approve_property(
                                conn,
                                prop_id,
                                reviewer_note=effective_note,
                                supersede_existing=validated_supersede,
                            )
                        elif body.action == "edit_approve":
                            result = edit_approve_property(
                                conn,
                                prop_id,
                                raw_value_str=body.raw_value_str,
                                raw_unit=body.raw_unit,
                                value_role=body.value_role,
                                condition_state=body.condition_state,
                                test_standard_raw=body.test_standard_raw,
                                condition_temp_c=body.condition_temp_c,
                                condition_thickness_mm=body.condition_thickness_mm,
                                condition_frequency_hz=body.condition_frequency_hz,
                                condition_load_mpa=body.condition_load_mpa,
                                condition_load_kg=body.condition_load_kg,
                                condition_direction=body.condition_direction,
                                clear_fields=body.clear_fields,
                                reviewer_note=effective_note,
                                supersede_existing=validated_supersede,
                            )
                        else:
                            result = reject_property(
                                conn,
                                prop_id,
                                reviewer_note=effective_note,
                            )
                        response_payload = ReviewDecisionResponse(
                            review_id=review_id,
                            action=body.action,
                            **result.as_dict(),
                        )
                        audit_event = {
                            "event": "review_single_decide",
                            "decision_source": "single_api",
                            "review_id": review_id,
                            "property_id": prop_id,
                            "decision": str(body.action),
                            "actor": _safe_redact(audit_actor),
                            "reason_code": row_reason_code,
                            "request_id": get_current_request_id(),
                        }
        except ExpertConflictBlockedError as exc:
            raw_ids = [str(pid) for pid in exc.conflicting_prop_ids]
            visible_ids: list[str] = []
            if raw_ids:
                try:
                    with (
                        _service_connection(service) as filter_conn,
                        filter_conn.cursor(row_factory=dict_row) as cursor,
                    ):
                            cursor.execute(
                                """
                                SELECT mp.prop_id
                                FROM material_properties mp
                                JOIN raw_documents rd ON rd.doc_id = mp.doc_id
                                WHERE mp.prop_id = ANY(%(ids)s)
                                  AND rd.scope_tag = %(scope)s
                                """,
                                {"ids": raw_ids, "scope": effective_scope},
                            )
                            in_scope_set = {
                                str(r["prop_id"])
                                for r in cursor.fetchall()
                                if r.get("prop_id") is not None
                            }
                    visible_ids = [pid for pid in raw_ids if pid in in_scope_set]
                except Exception:  # noqa: BLE001 - fail closed: never leak foreign prop IDs
                    visible_ids = []
            if visible_ids and len(visible_ids) == len(raw_ids):
                listed = ", ".join(visible_ids)
                conflict_message = (
                    "EXPERT_CONFLICT_BLOCKED: approval contradicts active "
                    f"expert_verified rows [{listed}]. Pass supersede_existing to "
                    "reject those rows in the same transaction."
                )
            else:
                conflict_message = "Approval blocked by an existing conflicting expert value."
            return JSONResponse(
                status_code=409,
                content={
                    "detail": "expert_conflict_blocked",
                    "code": exc.code,
                    "conflicting_prop_ids": visible_ids,
                    "message": conflict_message,
                },
            )
        except ValueError as exc:
            return error_envelope(
                status_code=422,
                code="INVALID_REVIEW_REQUEST",
                message=_safe_redact(str(exc)),
                request_id=get_current_request_id(),
            )

        assert response_payload is not None
        if audit_event is not None:
            _audit_logger.info(
                "%s",
                json.dumps(audit_event, ensure_ascii=False, sort_keys=True),
            )
        return response_payload

    @router.post(
        "/api/v1/review-queue/batch-decide",
        response_model=ReviewBatchDecideResponse,
        include_in_schema=False,
    )
    def review_batch_decide(
        body: ReviewBatchDecideRequest,
    ) -> ReviewBatchDecideResponse | JSONResponse:
        _reject_nul_fields(
            {
                "note": body.note,
                "reviewer_id": body.reviewer_id,
            }
        )
        require_authenticated()
        policy = _resolve_policy(policy_provider)
        _require_writer_role(policy)
        if body.allow_v1_write and policy.mode == "api_key":
            _require_admin_role(policy)

        active_settings = get_settings()
        frozen_dbs = _frozen_db_names(active_settings)
        if not body.allow_v1_write and getattr(service, "_conn", None) is None:
            target_db = _resolve_target_db_name(service, settings=active_settings)
            if target_db and target_db.lower() in frozen_dbs:
                return _frozen_v1_blocked_response()

        principal = get_current_principal()
        scope_sql, scope_params = _build_batch_scope_predicate(policy, principal)
        clean_note = (body.note or "").strip()
        auth_caller_id = (
            (principal.caller_id or "").strip()
            if (
                principal is not None
                and principal is not ANONYMOUS_PRINCIPAL
                and principal.authenticated
                and principal.auth_method != "none"
                and (principal.caller_id or "").strip()
            )
            else ""
        )
        if auth_caller_id:
            clean_reviewer = auth_caller_id
        elif policy.mode == "none":
            clean_reviewer = (body.reviewer_id or "").strip()
        else:
            clean_reviewer = ""
        if clean_reviewer and clean_note:
            effective_note = f"[{clean_reviewer}] {clean_note}"
        elif clean_reviewer:
            effective_note = f"reviewed_by={clean_reviewer}"
        elif clean_note:
            effective_note = clean_note
        else:
            effective_note = "[batch-decide]"

        succeeded_ids: list[int] = []
        skipped_ids: list[int] = []
        failed: list[ReviewBatchItemFailure] = []
        touched_doc_ids: set[str] = set()
        blocked_high_risk_count = 0

        with _service_connection(service) as conn:
            blocked = _check_conn_frozen_v1_write(
                conn,
                allow_v1_write=body.allow_v1_write,
                settings=active_settings,
            )
            if blocked is not None:
                return blocked

            use_tx = (
                getattr(service, "_conn", None) is None
                and callable(getattr(conn, "transaction", None))
            )
            tx_ctx = conn.transaction() if use_tx else nullcontext()
            with tx_ctx:
                with conn.cursor(row_factory=dict_row) as cursor:
                    query_params: dict[str, Any] = {"review_ids": body.review_ids, **scope_params}
                    cursor.execute(
                        f"""
                        SELECT
                            q.review_id, q.prop_id, q.status, q.doc_id, q.reason_code, rd.scope_tag,
                            mp.grade_id, mp.property_name_std, mp.verifier_report_json
                        FROM review_queue q
                        JOIN raw_documents rd ON rd.doc_id = q.doc_id
                        LEFT JOIN material_properties mp ON mp.prop_id = q.prop_id
                        WHERE q.review_id = ANY(%(review_ids)s)
                          AND {scope_sql}
                        ORDER BY q.review_id ASC
                        FOR UPDATE OF q
                        """,
                        query_params,
                    )
                    rows_by_id = {
                        int(raw["review_id"]): dict(raw)
                        for raw in (cursor.fetchall() or [])
                    }

                for rid in body.review_ids:
                    row = rows_by_id.get(rid)
                    row_scope = str(row.get("scope_tag") or "") if row is not None else ""
                    if row is None or (
                        policy.mode == "api_key"
                        and (
                            principal is None
                            or not principal.authenticated
                            or not principal.allows_scope(row_scope)
                        )
                    ):
                        failed.append(
                            ReviewBatchItemFailure(
                                review_id=rid,
                                code="not_found_or_out_of_scope",
                                detail="review item not found or out of scope",
                            )
                        )
                        continue

                    if str(row.get("status") or "") != "open":
                        skipped_ids.append(rid)
                        continue

                    prop_id = _text_or_none(row.get("prop_id"))
                    doc_id = _text_or_none(row.get("doc_id"))

                    if body.action == "dismiss":
                        if prop_id is not None:
                            failed.append(
                                ReviewBatchItemFailure(
                                    review_id=rid,
                                    code="use_reject_for_property",
                                    detail=(
                                        "review item linked to a property cannot be dismissed"
                                    ),
                                )
                            )
                            continue
                        try:
                            item_ctx = conn.transaction() if use_tx else nullcontext()
                            with item_ctx, conn.cursor() as cursor:
                                cursor.execute(
                                    """
                                    UPDATE review_queue
                                    SET status = 'dismissed',
                                        reviewer_note = %(note)s,
                                        resolved_at = NOW()
                                    WHERE review_id = %(review_id)s
                                      AND status = 'open'
                                    """,
                                    {"review_id": rid, "note": effective_note},
                                )
                                rc = getattr(cursor, "rowcount", None)
                                if isinstance(rc, int) and rc == 0:
                                    skipped_ids.append(rid)
                                    continue
                        except ValueError as exc:
                            failed.append(
                                ReviewBatchItemFailure(
                                    review_id=rid,
                                    code="invalid_review_item",
                                    detail=_safe_redact(str(exc)),
                                )
                            )
                            continue
                        succeeded_ids.append(rid)
                        continue

                    if not prop_id:
                        failed.append(
                            ReviewBatchItemFailure(
                                review_id=rid,
                                code="no_linked_property",
                                detail=(
                                    "review item has no linked property; use action='dismiss'"
                                ),
                            )
                        )
                        continue

                    if body.action == "approve":
                        blocked_reason = _blocked_batch_approve_reason(
                            row.get("reason_code"),
                            row.get("verifier_report_json"),
                        )
                        if blocked_reason is not None:
                            blocked_high_risk_count += 1
                            failed.append(
                                ReviewBatchItemFailure(
                                    review_id=rid,
                                    code="high_risk_requires_manual_edit",
                                    detail=(
                                        f"reason_code '{blocked_reason}' cannot be bulk-approved; "
                                        "use edit_approve after manual verification"
                                    ),
                                )
                            )
                            continue

                    try:
                        item_ctx = conn.transaction() if use_tx else nullcontext()
                        with item_ctx:
                            if body.action == "approve":
                                action_result = approve_property(
                                    conn,
                                    prop_id,
                                    reviewer_note=effective_note,
                                    supersede_existing=[],
                                )
                            else:
                                action_result = reject_property(
                                    conn,
                                    prop_id,
                                    reviewer_note=effective_note,
                                )
                    except ExpertConflictBlockedError:
                        failed.append(
                            ReviewBatchItemFailure(
                                review_id=rid,
                                code="expert_conflict_blocked",
                                detail="approval blocked by existing conflicting expert value",
                            )
                        )
                        continue
                    except ValueError as exc:
                        failed.append(
                            ReviewBatchItemFailure(
                                review_id=rid,
                                code="invalid_review_item",
                                detail=_safe_redact(str(exc)),
                            )
                        )
                        continue

                    succeeded_ids.append(rid)
                    if doc_id and doc_id.strip():
                        touched_doc_ids.add(doc_id.strip())
                    summary_obj = getattr(action_result, "summary", None)
                    touched_cards = getattr(summary_obj, "touched_cards", None) or ()
                    for card_item in touched_cards:
                        if (
                            isinstance(card_item, (tuple, list))
                            and len(card_item) >= 2
                            and isinstance(card_item[1], str)
                            and card_item[1].strip()
                        ):
                            touched_doc_ids.add(card_item[1].strip())

        caller_id = (
            principal.caller_id
            if principal is not None and principal.authenticated
            else (clean_reviewer or "anonymous")
        )
        role = (
            principal.role
            if principal is not None and principal.authenticated
            else "none"
        )
        _audit_logger.info(
            "%s",
            json.dumps(
                {
                    "event": "review_batch_decide",
                    "caller_id": _safe_redact(str(caller_id)),
                    "role": str(role),
                    "action": str(body.action),
                    "requested": len(body.review_ids),
                    "succeeded": len(succeeded_ids),
                    "skipped": len(skipped_ids),
                    "failed": len(failed),
                    "blocked_high_risk_count": blocked_high_risk_count,
                    "decision_source": "batch_api",
                    "request_id": get_current_request_id(),
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
        )

        synced_docs = 0
        warnings: list[str] = []
        if body.sync and touched_doc_ids:
            retriever = getattr(service, "_retriever", None)
            if retriever is None and getattr(service, "_conn", None) is None:
                ensure_fn = (
                    getattr(service, "_ensure_retriever", None)
                    or getattr(service, "_get_retriever", None)
                    or getattr(service, "_require_retriever", None)
                )
                if callable(ensure_fn):
                    try:
                        retriever = ensure_fn()
                    except Exception as exc:  # noqa: BLE001 - PG batch already committed
                        warnings.append(f"sync_failed: {_safe_redact(str(exc))}")
                        retriever = None
            index_store = getattr(retriever, "index_store", None) if retriever is not None else None
            embed_fn = getattr(retriever, "embed_fn", None) if retriever is not None else None
            db_url = getattr(service, "_database_url", None) or getattr(
                retriever, "database_url", None
            )
            if (
                retriever is not None
                and index_store is not None
                and callable(embed_fn)
                and isinstance(db_url, str)
                and db_url
            ):
                from polymer_kb.sync.worker import MilvusSyncWorker

                worker = MilvusSyncWorker(
                    database_url=db_url,
                    index_store=index_store,
                    embed_fn=embed_fn,
                )
                for target_doc_id in sorted(touched_doc_ids):
                    try:
                        summary = worker.drain(doc_ids=[target_doc_id])
                        failed_chunks = int(getattr(summary, "failed_chunks", 0) or 0)
                        worker_errors = getattr(summary, "errors", None) or []
                        if worker_errors:
                            warnings.extend(_safe_redact(str(e)) for e in worker_errors)
                        if failed_chunks == 0 and not worker_errors:
                            synced_docs += 1
                        elif failed_chunks > 0 and not worker_errors:
                            warnings.append(
                                f"sync_failed_chunks:{target_doc_id}:{failed_chunks}"
                            )
                    except Exception as exc:  # noqa: BLE001 - PG batch already committed
                        warnings.append(
                            f"sync_failed:{target_doc_id}: {_safe_redact(str(exc))}"
                        )
            elif not warnings:
                warnings.append("sync_skipped: retriever not initialized or offline")

        return ReviewBatchDecideResponse(
            action=body.action,
            requested_count=len(body.review_ids),
            succeeded_ids=succeeded_ids,
            skipped_ids=skipped_ids,
            failed=failed,
            synced_docs=synced_docs,
            warnings=warnings,
        )

    return router


__all__ = [
    "MAX_IMPORT_BYTES",
    "MAX_XLSX_MEMBERS",
    "MAX_XLSX_UNCOMPRESSED_BYTES",
    "create_workflows_router",
]
