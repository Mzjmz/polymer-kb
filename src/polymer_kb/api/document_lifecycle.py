"""Document retirement lifecycle REST API route.

Registered with ``include_in_schema=False`` so the public v2.0
``/openapi.json`` contract remains strictly limited to the 12 pure-RAG paths
while ``/openapi-full.json`` exposes the complete API surface.
Importing this module performs no disk, database, or network IO.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from contextlib import nullcontext
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

from polymer_kb.api._helpers import (
    _check_conn_frozen_v1_write,
    _frozen_db_names,
    _frozen_v1_blocked_response,
    _reject_nul_fields,
    _require_admin_role,
    _require_writer_role,
    _resolve_policy,
    _resolve_target_db_name,
    _safe_redact,
    _service_connection,
)
from polymer_kb.api.auth import (
    AuthPolicy,
    LazyAuthPolicy,
    get_current_principal,
    get_current_request_id,
)
from polymer_kb.api.middleware import error_envelope
from polymer_kb.config import get_settings
from polymer_kb.sync.worker import ExpertPropertyProtectedError, retire_document_for_deletion

_audit_logger = logging.getLogger("polymer_kb.gateway.audit")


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


def create_document_lifecycle_router(
    service: Any,
    *,
    policy_provider: LazyAuthPolicy | AuthPolicy | Callable[[], AuthPolicy],
    require_authenticated: Callable[[], None],
    enforce_scope: Callable[[str], str],
    ui_db_name: str | None = None,
) -> APIRouter:
    """Build an APIRouter exposing document retirement lifecycle API."""

    _ = ui_db_name  # display-only label must never govern frozen-v1 checks
    router = APIRouter()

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
    "create_document_lifecycle_router",
]
