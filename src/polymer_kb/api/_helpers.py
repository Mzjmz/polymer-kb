"""Pure shared API helpers for Polymer-KB REST routers.

This module performs no disk, database, or network IO at import time.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from psycopg import Connection as PsycopgConnection
from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from polymer_kb.api.auth import (
    AuthPolicy,
    GatewayAuthError,
    LazyAuthPolicy,
    get_current_principal,
    get_current_request_id,
)
from polymer_kb.api.middleware import error_envelope
from polymer_kb.config import get_settings
from polymer_kb.db.connection import connect
from polymer_kb.runtime import redact_secrets

_WRITER_ROLES: frozenset[str] = frozenset({"reviewer", "admin"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_EMPTY_SETTINGS = object()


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


__all__ = [
    "_check_conn_frozen_v1_write",
    "_contains_nul",
    "_current_conn_db_name",
    "_extract_dbname_from_dsn",
    "_frozen_db_names",
    "_frozen_v1_blocked_response",
    "_is_psycopg_connection",
    "_reject_nul_fields",
    "_require_admin_role",
    "_require_writer_role",
    "_resolve_policy",
    "_resolve_target_db_name",
    "_safe_redact",
    "_safe_source_name",
    "_service_connection",
]
