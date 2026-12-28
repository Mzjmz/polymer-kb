"""Project and document lifecycle REST API routes (Wave 15-B).

All routes are registered with ``include_in_schema=False`` so the locked
15-path public ``/openapi.json`` contract remains unchanged while
``/openapi-full.json`` exposes the complete commercial API surface.
Importing this module performs no disk, database, or network IO.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse
from psycopg import errors as pg_errors
from psycopg.rows import dict_row
from pydantic import BaseModel, Field, field_validator, model_validator

from polymer_kb.api.auth import (
    AuthPolicy,
    LazyAuthPolicy,
    get_current_principal,
    get_current_request_id,
)
from polymer_kb.api.middleware import error_envelope
from polymer_kb.api.workflows import (
    _check_conn_frozen_v1_write,
    _frozen_db_names,
    _frozen_v1_blocked_response,
    _is_psycopg_connection,
    _reject_nul_fields,
    _require_admin_role,
    _require_writer_role,
    _resolve_policy,
    _resolve_target_db_name,
    _safe_redact,
    _service_connection,
)
from polymer_kb.config import get_settings
from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.experiments.models import (
    TargetSpecItem,
    ValidationIssue,
    _validate_target_spec,
    deterministic_project_id,
    normalize_project_code,
    project_scope_tag,
)
from polymer_kb.sync.worker import ExpertPropertyProtectedError, retire_document_for_deletion

_audit_logger = logging.getLogger("polymer_kb.gateway.audit")

ProjectStatusName = Literal["active", "archived", "completed"]
_UPDATABLE_PROJECT_FIELDS: frozenset[str] = frozenset(
    {"title", "polymer_family", "status", "target_spec", "constraints", "notes"}
)
_NON_NULLABLE_PROJECT_FIELDS: frozenset[str] = frozenset(
    {"title", "polymer_family", "status", "target_spec", "constraints"}
)


def _validate_safe_json_value(value: Any, *, field_name: str) -> None:
    """Recursively reject NUL bytes and non-finite floats (NaN/Infinity)."""

    stack: list[Any] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            if "\x00" in current:
                raise ValueError(f"{field_name} must not contain NUL bytes")
        elif isinstance(current, float):
            if not math.isfinite(current):
                raise ValueError(f"{field_name} must not contain NaN or Infinity")
        elif isinstance(current, dict):
            for key, val in current.items():
                stack.append(key)
                stack.append(val)
        elif isinstance(current, (list, tuple, set)):
            stack.extend(current)


def _validate_title_text(value: str, *, field_name: str = "title") -> str:
    if "\x00" in value:
        raise ValueError(f"{field_name} must not contain NUL bytes")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty")
    if len(cleaned) > 200:
        raise ValueError(f"{field_name} must be at most 200 characters")
    return cleaned


def _validate_polymer_family_value(value: str) -> str:
    if "\x00" in value:
        raise ValueError("polymer_family must not contain NUL bytes")
    cleaned = value.strip()
    if cleaned not in POLYMER_FAMILIES:
        raise ValueError(
            f"unsupported polymer_family {value!r}; must be one of the canonical polymer families"
        )
    return cleaned


def _validate_notes_text(value: str | None) -> str | None:
    if value is None:
        return None
    if "\x00" in value:
        raise ValueError("notes must not contain NUL bytes")
    if not value.strip():
        return None
    return value


def _validate_target_spec_items(items: list[TargetSpecItem]) -> list[TargetSpecItem]:
    raw_items = [item.model_dump(mode="python") for item in items]
    _validate_safe_json_value(raw_items, field_name="target_spec")
    issues: list[ValidationIssue] = []
    _validate_target_spec(items, issues)
    errors = [issue.message for issue in issues if issue.severity == "error"]
    if errors:
        raise ValueError(f"invalid target_spec: {'; '.join(errors)}")
    return items


class ProjectCreateRequest(BaseModel):
    """Payload for ``POST /api/v1/projects``."""

    project_code: str = Field(min_length=2, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    polymer_family: str = Field(min_length=1, max_length=32)
    status: ProjectStatusName = "active"
    target_spec: list[TargetSpecItem] = Field(default_factory=list, max_length=32)
    constraints: dict[str, Any] = Field(default_factory=dict)
    notes: str | None = Field(default=None, max_length=4000)
    allow_v1_write: bool = False

    @field_validator("project_code")
    @classmethod
    def _check_project_code(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("project_code must not contain NUL bytes")
        return normalize_project_code(value)

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str) -> str:
        return _validate_title_text(value)

    @field_validator("polymer_family")
    @classmethod
    def _check_polymer_family(cls, value: str) -> str:
        return _validate_polymer_family_value(value)

    @field_validator("target_spec")
    @classmethod
    def _check_target_spec(cls, value: list[TargetSpecItem]) -> list[TargetSpecItem]:
        return _validate_target_spec_items(value)

    @field_validator("constraints")
    @classmethod
    def _check_constraints(cls, value: dict[str, Any]) -> dict[str, Any]:
        _validate_safe_json_value(value, field_name="constraints")
        return value

    @field_validator("notes")
    @classmethod
    def _check_notes(cls, value: str | None) -> str | None:
        return _validate_notes_text(value)


class ProjectUpdateRequest(BaseModel):
    """Payload for ``PATCH /api/v1/projects/{project_code}``."""

    title: str | None = Field(default=None, min_length=1, max_length=200)
    polymer_family: str | None = Field(default=None, min_length=1, max_length=32)
    status: ProjectStatusName | None = None
    target_spec: list[TargetSpecItem] | None = Field(default=None, max_length=32)
    constraints: dict[str, Any] | None = None
    notes: str | None = Field(default=None, max_length=4000)
    allow_v1_write: bool = False

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_title_text(value)

    @field_validator("polymer_family")
    @classmethod
    def _check_polymer_family(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_polymer_family_value(value)

    @field_validator("target_spec")
    @classmethod
    def _check_target_spec(cls, value: list[TargetSpecItem] | None) -> list[TargetSpecItem] | None:
        if value is None:
            return None
        return _validate_target_spec_items(value)

    @field_validator("constraints")
    @classmethod
    def _check_constraints(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        _validate_safe_json_value(value, field_name="constraints")
        return value

    @field_validator("notes")
    @classmethod
    def _check_notes(cls, value: str | None) -> str | None:
        return _validate_notes_text(value)

    @model_validator(mode="after")
    def _require_updatable_fields(self) -> ProjectUpdateRequest:
        present = self.model_fields_set & _UPDATABLE_PROJECT_FIELDS
        if not present:
            raise ValueError(
                "at least one updatable field (title, polymer_family, status, "
                "target_spec, constraints, notes) must be provided"
            )
        for field_name in present & _NON_NULLABLE_PROJECT_FIELDS:
            if getattr(self, field_name) is None:
                raise ValueError(f"{field_name} must not be null")
        return self


class ProjectLifecycleResponse(BaseModel):
    """Response payload for project creation and updates."""

    project_id: str
    project_code: str
    scope_tag: str
    title: str
    polymer_family: str
    status: ProjectStatusName
    target_spec: list[dict[str, Any]] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)
    notes: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class DocumentRetireResponse(BaseModel):
    """Response payload for ``DELETE /api/v1/documents/{doc_id}``."""

    doc_id: str
    scope_tag: str
    retired: bool = True
    already_retired: bool = False
    blocks_deactivated: int = 0
    properties_superseded: int = 0
    reviews_dismissed: int = 0
    outbox_enqueued: int = 0
    synced_chunks: int = 0
    warnings: list[str] = Field(default_factory=list)


def _decode_json_field(value: Any, *, fallback: Any) -> Any:
    if value is None:
        return fallback
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return fallback
    return value


def _build_project_response(row: dict[str, Any]) -> ProjectLifecycleResponse:
    raw_targets = _decode_json_field(row.get("target_spec_json"), fallback=[])
    raw_constraints = _decode_json_field(row.get("constraints_json"), fallback={})
    return ProjectLifecycleResponse(
        project_id=str(row["project_id"]),
        project_code=str(row["project_code"]),
        scope_tag=str(row["scope_tag"]),
        title=str(row["title"]),
        polymer_family=str(row["polymer_family"]),
        status=str(row["status"]),  # type: ignore[arg-type]
        target_spec=raw_targets if isinstance(raw_targets, list) else [],
        constraints=raw_constraints if isinstance(raw_constraints, dict) else {},
        notes=None if row.get("notes") is None else str(row["notes"]),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )


def _extract_count(row: Any) -> int:
    if row is None:
        return 0
    if isinstance(row, dict):
        raw = row.get("cnt", row.get("count", 0))
    elif isinstance(row, (tuple, list)) and row:
        raw = row[0]
    else:
        return 0
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def _acquire_project_advisory_locks(conn: Any, project_id: str, project_code: str) -> None:
    if not _is_psycopg_connection(conn):
        return
    keys = sorted({f"proj_upsert:id:{project_id}", f"proj_upsert:code:{project_code}"})
    for key in keys:
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%(k)s, 0))",
            {"k": key},
        )


def _check_static_frozen_v1_write(
    service: Any,
    *,
    allow_v1_write: bool,
    settings: Any,
) -> JSONResponse | None:
    if allow_v1_write or getattr(service, "_conn", None) is not None:
        return None
    target_db = _resolve_target_db_name(service, settings=settings)
    if target_db and target_db.lower() in _frozen_db_names(settings):
        return _frozen_v1_blocked_response()
    return None


def _project_already_exists_response() -> JSONResponse:
    return error_envelope(
        status_code=409,
        code="PROJECT_ALREADY_EXISTS",
        message="A project with this project_code already exists.",
        request_id=get_current_request_id(),
    )


def create_lifecycle_router(
    service: Any,
    *,
    policy_provider: LazyAuthPolicy | AuthPolicy | Callable[[], AuthPolicy],
    require_authenticated: Callable[[], None],
    enforce_scope: Callable[[str], str],
    ui_db_name: str | None = None,
) -> APIRouter:
    """Build an APIRouter exposing project and document lifecycle APIs."""

    _ = ui_db_name  # display-only label must never govern frozen-v1 checks
    router = APIRouter()

    @router.post(
        "/api/v1/projects",
        status_code=201,
        response_model=ProjectLifecycleResponse,
        include_in_schema=False,
    )
    def create_project(
        body: ProjectCreateRequest,
    ) -> ProjectLifecycleResponse | JSONResponse:
        require_authenticated()
        policy = _resolve_policy(policy_provider)
        project_code = body.project_code
        expected_scope = project_scope_tag(project_code)
        enforce_scope(expected_scope)
        _require_writer_role(policy)
        if body.allow_v1_write and policy.mode == "api_key":
            _require_admin_role(policy)

        active_settings = get_settings()
        static_block = _check_static_frozen_v1_write(
            service,
            allow_v1_write=body.allow_v1_write,
            settings=active_settings,
        )
        if static_block is not None:
            return static_block

        project_id = deterministic_project_id(project_code)
        target_spec_json = json.dumps(
            [item.model_dump(mode="json") for item in body.target_spec],
            ensure_ascii=False,
        )
        constraints_json = json.dumps(body.constraints, ensure_ascii=False)

        try:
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
                    _acquire_project_advisory_locks(conn, project_id, project_code)
                    with conn.cursor(row_factory=dict_row) as cursor:
                        cursor.execute(
                            """
                            SELECT project_id, project_code, scope_tag
                            FROM research_projects
                            WHERE project_id = %(project_id)s OR project_code = %(project_code)s
                            FOR UPDATE
                            """,
                            {"project_id": project_id, "project_code": project_code},
                        )
                        if cursor.fetchone() is not None:
                            return _project_already_exists_response()

                        cursor.execute(
                            """
                            INSERT INTO research_projects (
                                project_id, project_code, scope_tag, title, polymer_family,
                                status, target_spec_json, constraints_json, notes
                            ) VALUES (
                                %(project_id)s, %(project_code)s, %(scope_tag)s, %(title)s,
                                %(polymer_family)s, %(status)s, %(target_spec_json)s::jsonb,
                                %(constraints_json)s::jsonb, %(notes)s
                            )
                            RETURNING
                                project_id, project_code, scope_tag, title, polymer_family,
                                status, target_spec_json, constraints_json, notes,
                                created_at, updated_at
                            """,
                            {
                                "project_id": project_id,
                                "project_code": project_code,
                                "scope_tag": expected_scope,
                                "title": body.title,
                                "polymer_family": body.polymer_family,
                                "status": body.status,
                                "target_spec_json": target_spec_json,
                                "constraints_json": constraints_json,
                                "notes": body.notes,
                            },
                        )
                        created = cursor.fetchone()
                        if created is None:
                            return _project_already_exists_response()
                        return _build_project_response(dict(created))
        except pg_errors.UniqueViolation:
            return _project_already_exists_response()

    @router.patch(
        "/api/v1/projects/{project_code}",
        status_code=200,
        response_model=ProjectLifecycleResponse,
        include_in_schema=False,
    )
    def update_project(
        project_code: str,
        body: ProjectUpdateRequest,
    ) -> ProjectLifecycleResponse | JSONResponse:
        _reject_nul_fields({"project_code": project_code})
        require_authenticated()
        policy = _resolve_policy(policy_provider)
        try:
            norm_code = normalize_project_code(project_code)
        except ValueError:
            return JSONResponse(status_code=404, content={"detail": "project_not_found"})

        expected_scope = project_scope_tag(norm_code)
        enforce_scope(expected_scope)
        _require_writer_role(policy)
        if body.allow_v1_write and policy.mode == "api_key":
            _require_admin_role(policy)

        active_settings = get_settings()
        static_block = _check_static_frozen_v1_write(
            service,
            allow_v1_write=body.allow_v1_write,
            settings=active_settings,
        )
        if static_block is not None:
            return static_block

        supplied = body.model_fields_set & _UPDATABLE_PROJECT_FIELDS
        set_clauses: list[str] = []
        params: dict[str, Any] = {"code": norm_code, "scope": expected_scope}
        if "title" in supplied:
            set_clauses.append("title = %(title)s")
            params["title"] = body.title
        if "polymer_family" in supplied:
            set_clauses.append("polymer_family = %(polymer_family)s")
            params["polymer_family"] = body.polymer_family
        if "status" in supplied:
            set_clauses.append("status = %(status)s")
            params["status"] = body.status
        if "target_spec" in supplied:
            assert body.target_spec is not None
            set_clauses.append("target_spec_json = %(target_spec_json)s::jsonb")
            params["target_spec_json"] = json.dumps(
                [item.model_dump(mode="json") for item in body.target_spec],
                ensure_ascii=False,
            )
        if "constraints" in supplied:
            set_clauses.append("constraints_json = %(constraints_json)s::jsonb")
            params["constraints_json"] = json.dumps(body.constraints, ensure_ascii=False)
        if "notes" in supplied:
            set_clauses.append("notes = %(notes)s")
            params["notes"] = body.notes
        set_clauses.append("updated_at = NOW()")
        set_sql = ", ".join(set_clauses)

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
            with tx_ctx, conn.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    """
                    SELECT
                        project_id, project_code, scope_tag, title, polymer_family,
                        status, target_spec_json, constraints_json, notes,
                        created_at, updated_at
                    FROM research_projects
                    WHERE project_code = %(code)s AND scope_tag = %(scope)s
                    FOR UPDATE
                    """,
                    {"code": norm_code, "scope": expected_scope},
                )
                existing = cursor.fetchone()
                if existing is None:
                    return JSONResponse(status_code=404, content={"detail": "project_not_found"})

                cursor.execute(
                    f"""
                    UPDATE research_projects
                    SET {set_sql}
                    WHERE project_code = %(code)s AND scope_tag = %(scope)s
                    RETURNING
                        project_id, project_code, scope_tag, title, polymer_family,
                        status, target_spec_json, constraints_json, notes,
                        created_at, updated_at
                    """,
                    params,
                )
                updated = cursor.fetchone()
                if updated is None:
                    return JSONResponse(status_code=404, content={"detail": "project_not_found"})
                return _build_project_response(dict(updated))

    @router.delete(
        "/api/v1/documents/{doc_id}",
        status_code=200,
        response_model=DocumentRetireResponse,
        include_in_schema=False,
    )
    def retire_document(
        doc_id: str,
        caller_scope_filter: str = Query(default="public", max_length=100),
        sync: bool = False,
        allow_v1_write: bool = False,
        force: bool = Query(default=False),
    ) -> DocumentRetireResponse | JSONResponse:
        _reject_nul_fields(
            {
                "doc_id": doc_id,
                "caller_scope_filter": caller_scope_filter,
            }
        )
        require_authenticated()
        policy = _resolve_policy(policy_provider)
        effective_scope = enforce_scope(caller_scope_filter)
        _require_writer_role(policy)
        if (allow_v1_write or force) and policy.mode == "api_key":
            _require_admin_role(policy)

        active_settings = get_settings()
        static_block = _check_static_frozen_v1_write(
            service,
            allow_v1_write=allow_v1_write,
            settings=active_settings,
        )
        if static_block is not None:
            return static_block

        reviews_dismissed = 0
        blocks_deactivated = 0
        properties_superseded = 0
        outbox_enqueued = 0
        peer_doc_ids: set[str] = set()

        retire_protected_error: str | None = None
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
                            SELECT doc_id, scope_tag
                            FROM raw_documents
                            WHERE doc_id = %(doc_id)s AND scope_tag = %(scope)s
                            FOR UPDATE
                            """,
                            {"doc_id": doc_id, "scope": effective_scope},
                        )
                        if cursor.fetchone() is None:
                            return JSONResponse(
                                status_code=404,
                                content={"detail": "document_not_found_or_out_of_scope"},
                            )
                        cursor.execute(
                            """
                            SELECT COUNT(*)::int AS cnt
                            FROM review_queue
                            WHERE doc_id = %(doc_id)s AND status = 'open'
                            """,
                            {"doc_id": doc_id},
                        )
                        reviews_dismissed = _extract_count(cursor.fetchone())

                    try:
                        retire_summary = retire_document_for_deletion(
                            conn,
                            doc_id,
                            force_supersede_expert=bool(force),
                        )
                    except ExpertPropertyProtectedError as exc:
                        retire_protected_error = _safe_redact(str(exc))
                        raise
                    except ValueError as exc:
                        msg = str(exc)
                        lower_msg = msg.lower()
                        if (
                            "expert_verified" in lower_msg
                            or "approved" in lower_msg
                            or "force_supersede_expert" in lower_msg
                        ):
                            retire_protected_error = _safe_redact(msg)
                        raise
                    already_retired = bool(retire_summary.get("already_retired", False))
                    blocks_deactivated = int(retire_summary.get("retired_blocks", 0) or 0)
                    properties_superseded = int(
                        retire_summary.get("superseded_properties", 0) or 0
                    )
                    raw_superseded_ids = retire_summary.get("superseded_property_ids")
                    superseded_property_ids: list[str] | None = None
                    if isinstance(raw_superseded_ids, (list, tuple, set)):
                        superseded_property_ids = [
                            _safe_redact(str(pid)) for pid in list(raw_superseded_ids)[:20]
                        ]
                    peer_cards = retire_summary.get("touched_peer_cards") or ()
                    for peer_item in peer_cards:
                        if (
                            isinstance(peer_item, (tuple, list))
                            and len(peer_item) >= 2
                            and isinstance(peer_item[1], str)
                            and peer_item[1].strip()
                        ):
                            peer_doc_ids.add(peer_item[1].strip())
                    outbox_enqueued = (
                        int(retire_summary.get("deleted_parsed_chunk_events", 0) or 0)
                        + int(retire_summary.get("deleted_property_card_events", 0) or 0)
                        + len(peer_cards)
                    )
        except ValueError:
            if retire_protected_error is not None:
                return error_envelope(
                    status_code=409,
                    code="EXPERT_PROPERTY_PROTECTED",
                    message=retire_protected_error,
                    request_id=get_current_request_id(),
                )
            raise

        if force:
            principal = get_current_principal()
            caller_id = (
                principal.caller_id
                if principal is not None and principal.authenticated
                else "anonymous"
            )
            role = (
                principal.role
                if principal is not None and principal.authenticated
                else "none"
            )
            audit_payload: dict[str, Any] = {
                "event": "document_force_retire",
                "doc_id": _safe_redact(doc_id),
                "scope_tag": _safe_redact(effective_scope),
                "caller_id": _safe_redact(str(caller_id)),
                "role": str(role),
                "allow_v1_write": bool(allow_v1_write),
                "properties_superseded": properties_superseded,
                "already_retired": already_retired,
                "request_id": get_current_request_id(),
            }
            if superseded_property_ids is not None:
                audit_payload["superseded_property_ids"] = superseded_property_ids
            log_fn = (
                _audit_logger.info
                if (already_retired or properties_superseded == 0)
                else _audit_logger.warning
            )
            log_fn(
                "%s",
                json.dumps(
                    audit_payload,
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            )

        synced_chunks = 0
        warnings: list[str] = []
        if sync:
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
                    except Exception as exc:  # noqa: BLE001 - PG retirement already committed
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
                try:
                    from polymer_kb.sync.worker import MilvusSyncWorker

                    worker = MilvusSyncWorker(
                        database_url=db_url,
                        index_store=index_store,
                        embed_fn=embed_fn,
                    )
                    drain_doc_ids = sorted({doc_id, *peer_doc_ids})
                    summary = worker.drain(doc_ids=drain_doc_ids)
                    synced_chunks = (
                        int(getattr(summary, "deleted_parsed_chunks", 0) or 0)
                        + int(getattr(summary, "deleted_property_cards", 0) or 0)
                        + int(getattr(summary, "upserted_property_cards", 0) or 0)
                    )
                    failed_chunks = int(getattr(summary, "failed_chunks", 0) or 0)
                    worker_errors = getattr(summary, "errors", None) or []
                    if worker_errors:
                        warnings.extend(_safe_redact(str(err)) for err in worker_errors)
                    if failed_chunks > 0 and not worker_errors:
                        warnings.append(f"sync_failed_chunks:{doc_id}:{failed_chunks}")
                except Exception as exc:  # noqa: BLE001 - PG retirement already committed
                    warnings.append(f"sync_failed: {_safe_redact(str(exc))}")
            elif not warnings:
                warnings.append("sync_skipped: retriever not initialized or offline")

        return DocumentRetireResponse(
            doc_id=doc_id,
            scope_tag=effective_scope,
            retired=True,
            already_retired=already_retired,
            blocks_deactivated=blocks_deactivated,
            properties_superseded=properties_superseded,
            reviews_dismissed=reviews_dismissed,
            outbox_enqueued=outbox_enqueued,
            synced_chunks=synced_chunks,
            warnings=warnings,
        )

    return router


__all__ = [
    "DocumentRetireResponse",
    "ProjectCreateRequest",
    "ProjectLifecycleResponse",
    "ProjectUpdateRequest",
    "create_lifecycle_router",
]
