"""Pure-ASGI governance middleware for the polymer-kb gateway.

Implements request-ID propagation, CORS handling, security headers, API-key
authentication, scope enforcement, heavy-endpoint concurrency limiting,
redacted error envelopes, and structured JSON audit logging without
``BaseHTTPMiddleware`` so SSE/Streamable HTTP transports remain intact.
"""

from __future__ import annotations

import asyncio
import hmac
import inspect
import ipaddress
import json
import logging
import logging.handlers
import math
import os
import re
import threading
import time
import uuid
import weakref
from collections import OrderedDict
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from polymer_kb.api.auth import (
    CURRENT_PRINCIPAL,
    CURRENT_REQUEST_ID,
    AuthPolicy,
    AuthPrincipal,
    GatewayAuthError,
    LazyAuthPolicy,
    is_auth_exempt_path,
)
from polymer_kb.api.metrics import (
    GatewayMetricsRegistry,
    _normalize_path_group,
    get_metrics_registry,
)
from polymer_kb.config import get_settings
from polymer_kb.runtime import redact_secrets

AUDIT_LOGGER_NAME = "polymer_kb.gateway.audit"
_AUDIT_HANDLER_TAG = "_polymer_kb_audit_handler"
_audit_config_lock = threading.RLock()

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_USER_AGENT_CHARS = 160
_MAX_BODY_INSPECT_BYTES = 2 * 1024 * 1024
_HEAVY_EXACT_POST_PATHS: frozenset[str] = frozenset(
    {
        "/mcp",
        "/mcp/",
        "/api/v1/answer",
        "/api/v1/answer/stream",
        "/api/v1/query",
        "/api/v1/query/routed",
        "/api/v1/query/properties",
        "/api/v1/search/literature",
        "/api/v1/projects/import",
        "/v1/chat/completions",
    }
)
_RATE_LIMITED_EXACT_POST_PATHS: frozenset[str] = frozenset(
    {
        "/api/v1/feedback",
        "/api/v1/documents/upload",
        "/api/v1/review-queue/batch-decide",
    }
)
_HEAVY_PROJECT_SUFFIXES: tuple[str, ...] = (
    "/advise",
    "/advise/stream",
    "/runs/clone",
    "/report-drafts/extract",
)
_HEAVY_REPORT_CONFIRM_RE = re.compile(r"^/api/v1/projects/[^/]+/report-drafts/[^/]+/confirm$")
_HEAVY_REVIEW_DECISION_RE = re.compile(r"^/api/v1/review/[^/]+/decision$")
_PROJECT_CODE_RE = re.compile(r"^/api/v1/projects/([^/]+)(?:/|$)")
_NORMALIZED_PROJECT_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
_PROJECT_ITEM_RE = re.compile(r"^/api/v1/projects/([^/]+)$")
_RESERVED_PROJECT_SEGMENTS: frozenset[str] = frozenset({"import", "template.xlsx"})
_DOCUMENT_ITEM_RE = re.compile(r"^/api/v1/documents/([^/]+)$")
_RESERVED_DOCUMENT_SEGMENTS: frozenset[str] = frozenset({"upload", "jobs"})
_DOCUMENT_REVISIONS_RE = re.compile(r"^/api/v1/documents/[^/]+/revisions$")
_DOCUMENT_JOB_RE = re.compile(r"^/api/v1/documents/jobs/[^/]+$")
_EVIDENCE_PAGE_IMAGE_RE = re.compile(r"^/api/v1/evidence/[^/]+/page-image$")
_PROJECT_SNAPSHOT_RE = re.compile(r"^/api/v1/projects/[^/]+/snapshot$")
_PROJECT_DOE_RE = re.compile(r"^/api/v1/projects/[^/]+/doe$")
_PROJECT_ADVISE_RE = re.compile(r"^/api/v1/projects/[^/]+/advise$")
_PROJECT_ADVISE_STREAM_RE = re.compile(r"^/api/v1/projects/[^/]+/advise/stream$")
_PROJECT_CLONE_RE = re.compile(r"^/api/v1/projects/[^/]+/runs/clone$")
_PROJECT_RUN_RE = re.compile(r"^/api/v1/projects/[^/]+/runs/[^/]+$")
_PROJECT_EXTRACT_RE = re.compile(r"^/api/v1/projects/[^/]+/report-drafts/extract$")

_DOCS_PATHS: frozenset[str] = frozenset({"/docs", "/docs-full", "/docs/oauth2-redirect", "/redoc"})
_DEFAULT_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)
_DOCS_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "img-src 'self' data: blob: https://fastapi.tiangolo.com; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)
_PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=()"
_COOP_HEADER = "same-origin"

_DEFAULT_LLM_QUEUE_TIMEOUT_S = 15.0
_DEFAULT_AUTH_CONCURRENCY_LIMIT = 8
_DEFAULT_AUTH_FAIL_RATE_LIMIT_RPM = 30
_DEFAULT_AUTH_FAIL_MAX_KEYS = 10_000
_DEFAULT_AUTH_ACQUIRE_TIMEOUT_S = 1.0
_DEFAULT_FEEDBACK_RATE_LIMIT_PER_MIN = 30


def _extract_dedicated_token(headers: dict[str, str], header_name: str) -> str | None:
    """Extract a dedicated probe/metrics token from ``header_name`` or Bearer header."""

    direct = headers.get(header_name.lower(), "").strip()
    if direct:
        return direct
    auth_val = headers.get("authorization", "").strip()
    if auth_val:
        parts = auth_val.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return parts[1].strip()
    return None


def _matches_secret_token(candidate: str | None, expected: str) -> bool:
    if not candidate or not expected:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def _validate_auth_acquire_timeout_s(value: float | None) -> float:
    if value is None:
        return _DEFAULT_AUTH_ACQUIRE_TIMEOUT_S
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError("auth_acquire_timeout_s must be a non-negative finite number.")
    return float(value)
_REDIS_TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local capacity = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local ttl_ms = tonumber(ARGV[4])
local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local last_ts = tonumber(data[2])
if tokens == nil or last_ts == nil then
  tokens = capacity
  last_ts = now
else
  local elapsed = math.max(0, now - last_ts)
  tokens = math.min(capacity, tokens + elapsed * rate)
  last_ts = now
end
if tokens >= 1 then
  tokens = tokens - 1
  redis.call('HSET', key, 'tokens', tokens, 'ts', last_ts)
  redis.call('PEXPIRE', key, ttl_ms)
  return {1, 0}
else
  redis.call('HSET', key, 'tokens', tokens, 'ts', last_ts)
  redis.call('PEXPIRE', key, ttl_ms)
  local retry = (1 - tokens) / rate
  return {0, tostring(retry)}
end
"""
_REDIS_TOKEN_BUCKET_REFUND_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local capacity = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local amount = tonumber(ARGV[4])
local ttl_ms = tonumber(ARGV[5])
local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local last_ts = tonumber(data[2])
if tokens == nil or last_ts == nil then
  return 0
end
local elapsed = math.max(0, now - last_ts)
tokens = math.min(capacity, tokens + elapsed * rate + amount)
if tokens >= capacity then
  redis.call('DEL', key)
  return 1
end
redis.call('HSET', key, 'tokens', tokens, 'ts', now)
redis.call('PEXPIRE', key, ttl_ms)
return 1
"""
_REDIS_TOKEN_BUCKET_PEEK_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local capacity = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local last_ts = tonumber(data[2])
if tokens == nil or last_ts == nil then
  return {0, 0}
end
local elapsed = math.max(0, now - last_ts)
tokens = math.min(capacity, tokens + elapsed * rate)
if tokens >= 1 then
  return {0, 0}
end
local retry = (1 - tokens) / rate
return {1, tostring(retry)}
"""
_POST_SCOPE_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "/api/v1/query/properties",
        "/api/v1/query",
        "/api/v1/answer",
        "/api/v1/answer/stream",
        "/api/v1/search/literature",
        "/api/v1/feedback",
        "/v1/chat/completions",
    }
)
_TRUTHY_QUERY_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_CORS_ALLOW_METHODS = "GET, POST, PATCH, DELETE, OPTIONS"
_CORS_ALLOW_HEADERS = "Authorization, Content-Type, X-API-Key, X-Request-ID, Mcp-Session-Id"
_CORS_BASE_EXPOSE_HEADERS = "X-Request-ID, Mcp-Session-Id"
_CORS_EXPOSE_HEADERS = (
    "X-Request-ID, Mcp-Session-Id, "
    "X-PDF-Page-No, X-PDF-Page-Count, X-PDF-Page-Width, "
    "X-PDF-Page-Height, X-PDF-BBox-Space"
)
_EMPTY_SETTINGS = object()

_audit_logger = logging.getLogger(AUDIT_LOGGER_NAME)
_ACTIVE_REDIS_LIMITERS_LOCK = threading.Lock()
_ACTIVE_REDIS_LIMITERS: dict[str, weakref.WeakSet[Any]] = {}


def _register_redis_limiter(name: str, limiter: Any) -> None:
    label = (name or "rate_limiter").strip() or "rate_limiter"
    with _ACTIVE_REDIS_LIMITERS_LOCK:
        bucket = _ACTIVE_REDIS_LIMITERS.get(label)
        if bucket is None:
            bucket = weakref.WeakSet()
            _ACTIVE_REDIS_LIMITERS[label] = bucket
        bucket.add(limiter)


def get_redis_fallback_status() -> dict[str, int]:
    """Return ``{limiter_name: 1|0}`` for active Redis rate limiters in fallback mode."""

    snapshot: dict[str, int] = {}
    with _ACTIVE_REDIS_LIMITERS_LOCK:
        empty_keys: list[str] = []
        for label, bucket in _ACTIVE_REDIS_LIMITERS.items():
            members = list(bucket)
            if not members:
                empty_keys.append(label)
                continue
            snapshot[label] = 1 if any(bool(getattr(lim, "using_fallback", False)) for lim in members) else 0
        for key in empty_keys:
            _ACTIVE_REDIS_LIMITERS.pop(key, None)
    return snapshot


def _resolve_audit_log_file(log_file: Path, *, per_worker: bool) -> Path:
    if not per_worker:
        return log_file
    pid_suffix = f".{os.getpid()}{log_file.suffix}"
    if log_file.name.endswith(pid_suffix):
        return log_file
    return log_file.with_name(f"{log_file.stem}{pid_suffix}")


def configure_audit_logger(
    settings: Any | None = None,
    *,
    per_worker: bool | None = None,
) -> logging.Handler | None:
    """Attach an idempotent UTF-8 rotating JSONL file handler for audit logs.

    Preserves ``logger.propagate = True`` so pytest ``caplog`` continues to
    capture audit records alongside disk persistence. When
    ``per_worker=True``, ``gateway_audit_log_per_worker`` is enabled, or
    ``gateway_workers > 1``, automatically derives ``<stem>.<pid><suffix>`` so
    multiple uvicorn workers never race on ``RotatingFileHandler`` rollover.
    """

    active = settings if settings is not None else get_settings()
    if not bool(getattr(active, "gateway_audit_log_enabled", True)):
        return None
    raw_log_file = getattr(active, "gateway_audit_log_file", None)
    base_log_file = Path(raw_log_file) if raw_log_file else Path("data/logs/audit.jsonl")
    if per_worker is not None:
        effective_per_worker = bool(per_worker)
    else:
        has_explicit_scope = settings is not None and (
            hasattr(settings, "gateway_audit_log_per_worker")
            or hasattr(settings, "gateway_workers")
        )
        env_per_worker = (
            False
            if has_explicit_scope
            else os.environ.get("GATEWAY_AUDIT_LOG_PER_WORKER", "").strip().lower()
            in {"1", "true", "yes"}
        )
        raw_workers = getattr(active, "gateway_workers", 1)
        try:
            workers_count = int(raw_workers or 1)
        except (TypeError, ValueError):
            workers_count = 1
        effective_per_worker = (
            bool(getattr(active, "gateway_audit_log_per_worker", False))
            or workers_count > 1
            or env_per_worker
        )
    log_file = _resolve_audit_log_file(base_log_file, per_worker=effective_per_worker)
    max_bytes = int(getattr(active, "gateway_audit_log_max_bytes", 10 * 1024 * 1024))
    backup_count = int(getattr(active, "gateway_audit_log_backup_count", 5))
    resolved_target = str(log_file.resolve())

    with _audit_config_lock:
        logger = logging.getLogger(AUDIT_LOGGER_NAME)
        if logger.level == logging.NOTSET or logger.level > logging.INFO:
            logger.setLevel(logging.INFO)
        logger.propagate = True

        for existing in list(logger.handlers):
            if not getattr(existing, _AUDIT_HANDLER_TAG, False):
                continue
            existing_path = str(Path(getattr(existing, "baseFilename", "")).resolve())
            existing_max = getattr(existing, "maxBytes", None)
            existing_backups = getattr(existing, "backupCount", None)
            existing_stream = getattr(existing, "stream", None)
            is_open = existing_stream is None or not getattr(existing_stream, "closed", False)
            if (
                existing_path == resolved_target
                and existing_max == max_bytes
                and existing_backups == backup_count
                and is_open
            ):
                return existing
            logger.removeHandler(existing)
            with suppress(Exception):
                existing.close()

        log_file.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            log_file,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("%(message)s"))
        setattr(handler, _AUDIT_HANDLER_TAG, True)
        logger.addHandler(handler)
        return handler


def error_envelope(
    *,
    status_code: int,
    code: str,
    message: str,
    detail: str | None = None,
    request_id: str | None = None,
) -> JSONResponse:
    """Build a unified, secret-redacted JSON error response."""

    try:
        safe_message = redact_secrets(message)
    except Exception:  # noqa: BLE001 - error formatting must never crash
        safe_message = redact_secrets(message, settings=_EMPTY_SETTINGS)

    body = {
        "detail": detail if detail is not None else code.lower(),
        "error": {
            "code": code,
            "message": safe_message,
            "request_id": request_id,
        },
    }
    headers = {"X-Request-ID": request_id} if request_id is not None else None
    return JSONResponse(status_code=status_code, content=body, headers=headers)


def is_heavy_llm_path(path: str, method: str) -> bool:
    """Return True for POST endpoints guarded by the LLM concurrency limiter."""

    if method.upper() != "POST":
        return False
    if path in _HEAVY_EXACT_POST_PATHS:
        return True
    if path.startswith("/api/v1/projects/") and path.endswith(_HEAVY_PROJECT_SUFFIXES):
        return True
    if _HEAVY_REPORT_CONFIRM_RE.match(path):
        return True
    return bool(_HEAVY_REVIEW_DECISION_RE.match(path))


def _is_project_item_path(path: str) -> bool:
    match = _PROJECT_ITEM_RE.match(path)
    return bool(match and match.group(1) not in _RESERVED_PROJECT_SEGMENTS)


def _is_document_item_path(path: str) -> bool:
    match = _DOCUMENT_ITEM_RE.match(path)
    return bool(match and match.group(1) not in _RESERVED_DOCUMENT_SEGMENTS)


def _derive_project_scope_from_code(raw_code: Any) -> str | None:
    if not isinstance(raw_code, str) or "\x00" in raw_code:
        return None
    cleaned = re.sub(r"\s+", "_", raw_code.strip().lower())
    if not _NORMALIZED_PROJECT_CODE_RE.fullmatch(cleaned):
        return None
    return f"project:{cleaned}"


def _is_rate_limited_path(path: str, method: str) -> bool:
    """Return True for mutating endpoints guarded by the token-bucket rate limiter."""

    m = method.upper()
    if m == "PATCH" and (_PROJECT_RUN_RE.match(path) or _is_project_item_path(path)):
        return True
    if m == "DELETE" and _is_document_item_path(path):
        return True
    if m != "POST":
        return False
    if path == "/api/v1/projects":
        return True
    return path in _RATE_LIMITED_EXACT_POST_PATHS or is_heavy_llm_path(path, method)


_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def _parse_trusted_proxies(raw: str | Sequence[str] | None) -> tuple[_IPNetwork, ...]:
    """Parse comma-separated IP addresses or CIDRs into immutable network objects."""

    if raw is None:
        return ()
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        items = [str(part).strip() for part in raw if str(part).strip()]
    networks: list[_IPNetwork] = []
    for token in items:
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            _audit_logger.warning("Ignoring invalid trusted proxy entry: %r", token)
    return tuple(networks)


def _is_ip_trusted(ip_str: str, networks: tuple[_IPNetwork, ...]) -> bool:
    if not networks or not ip_str:
        return False
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(addr in net for net in networks)


def _resolve_client_ip(
    scope: Scope,
    headers: dict[str, str],
    trusted_networks: tuple[_IPNetwork, ...],
) -> str:
    """Resolve caller IP, honoring ``X-Forwarded-For`` only from trusted proxies."""

    client = scope.get("client")
    peer_ip = (
        client[0].strip()
        if client and isinstance(client[0], str) and client[0].strip()
        else "unknown"
    )
    if not trusted_networks or peer_ip == "unknown":
        return peer_ip
    if not _is_ip_trusted(peer_ip, trusted_networks):
        return peer_ip

    xff = headers.get("x-forwarded-for", "")
    if not xff:
        return peer_ip
    hops = [part.strip() for part in xff.split(",") if part.strip()]
    valid_hops: list[str] = []
    for hop in hops:
        try:
            ipaddress.ip_address(hop)
            valid_hops.append(hop)
        except ValueError:
            continue
    if not valid_hops:
        return peer_ip
    for hop in reversed(valid_hops):
        if not _is_ip_trusted(hop, trusted_networks):
            return hop
    return valid_hops[0]


def _sanitize_user_agent(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = _CONTROL_CHARS_RE.sub("", raw).strip()
    if not cleaned:
        return None
    return cleaned[:_MAX_USER_AGENT_CHARS]


def _extract_project_code(path: str) -> str | None:
    match = _PROJECT_CODE_RE.match(path)
    if not match:
        return None
    code = match.group(1)
    if code in _RESERVED_PROJECT_SEGMENTS:
        return None
    return code


def _classify_action(method: str, path: str) -> str:
    m = method.upper()
    if path == "/healthz":
        return "healthz"
    if path == "/readyz":
        return "readyz"
    if path == "/metrics":
        return "metrics"
    if path == "/openapi-full.json":
        return "openapi_full"
    if path == "/docs-full":
        return "docs_full"
    if path == "/api/v1/auth/me":
        return "auth_me"
    if path == "/mcp" or path.startswith("/mcp/"):
        return "mcp"
    if path == "/v1/chat/completions":
        return "chat_completions"
    if path == "/v1/models":
        return "list_models"
    if path == "/api/v1/answer":
        return "answer"
    if path == "/api/v1/answer/stream":
        return "answer_stream"
    if path in {"/api/v1/query", "/api/v1/query/routed"}:
        return "query_routed"
    if path == "/api/v1/query/properties":
        return "query_properties"
    if path == "/api/v1/search/literature":
        return "search_literature"
    if path == "/api/v1/entities/resolve":
        return "resolve_entity"
    if path.startswith("/api/v1/evidence/") and path.endswith("/page-image"):
        return "get_evidence_page_image"
    if path.startswith("/api/v1/evidence/"):
        return "get_evidence"
    if path == "/api/v1/feedback":
        return "submit_feedback" if m == "POST" else "list_feedback"
    if path == "/api/v1/documents/upload":
        return "upload_document"
    if path == "/api/v1/documents/jobs":
        return "list_document_jobs"
    if _DOCUMENT_JOB_RE.match(path):
        return "get_document_job"
    if _DOCUMENT_REVISIONS_RE.match(path):
        return "document_revisions"
    if _is_document_item_path(path) and m == "DELETE":
        return "retire_document"
    if path == "/api/v1/projects":
        return "create_project" if m == "POST" else "list_projects"
    if path == "/api/v1/projects/import":
        return "import_project"
    if path == "/api/v1/projects/template.xlsx":
        return "download_template"
    if _is_project_item_path(path) and m == "PATCH":
        return "update_project"
    if _PROJECT_SNAPSHOT_RE.match(path):
        return "project_snapshot"
    if _PROJECT_DOE_RE.match(path):
        return "project_doe"
    if _PROJECT_ADVISE_STREAM_RE.match(path):
        return "advise_stream"
    if _PROJECT_ADVISE_RE.match(path):
        return "advise"
    if _PROJECT_CLONE_RE.match(path):
        return "clone_run"
    if _PROJECT_RUN_RE.match(path):
        return "patch_run" if m == "PATCH" else "get_run"
    if _PROJECT_EXTRACT_RE.match(path):
        return "extract_report_draft"
    if _HEAVY_REPORT_CONFIRM_RE.match(path):
        return "confirm_report_draft"
    if path == "/api/v1/review/queue":
        return "review_queue"
    if path == "/api/v1/review-queue/batch-decide":
        return "review_batch_decide"
    if _HEAVY_REVIEW_DECISION_RE.match(path):
        return "review_decision"
    if path == "/api/v1/catalog/overview":
        return "catalog_overview"
    if path == "/api/v1/catalog/documents":
        return "catalog_documents"
    if path == "/api/v1/catalog/grades":
        return "catalog_grades"
    return f"{m.lower()}_{_normalize_path_group(path)}"


_GET_SCOPE_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "/api/v1/entities/resolve",
        "/api/v1/projects",
        "/api/v1/catalog/overview",
        "/api/v1/catalog/documents",
        "/api/v1/catalog/grades",
        "/api/v1/review/queue",
        "/api/v1/feedback",
        "/api/v1/documents/jobs",
    }
)


def _is_get_scope_bearing_path(path: str) -> bool:
    if path in _GET_SCOPE_EXACT_PATHS:
        return True
    if path.startswith("/api/v1/evidence/"):
        return True
    if path.startswith("/api/v1/documents/") and path.endswith("/revisions"):
        return True
    return path.startswith("/api/v1/projects/") and path.endswith(
        ("/snapshot", "/doe")
    )


def _is_post_scope_bearing_path(path: str) -> bool:
    if path in _POST_SCOPE_EXACT_PATHS:
        return True
    if path.startswith("/api/v1/projects/") and path.endswith("/advise"):
        return True
    return path.startswith("/api/v1/review/") and path.endswith("/decision")


def _classify_protocol(path: str) -> str:
    if path == "/mcp" or path.startswith("/mcp/"):
        return "mcp"
    if path.startswith("/v1/"):
        return "openai"
    if path.startswith("/api/"):
        return "rest"
    if path in {"/healthz", "/readyz"}:
        return "probe"
    return "web"


def _resolve_request_id(headers: dict[str, str]) -> str:
    incoming = headers.get("x-request-id", "").strip()
    if incoming and _SAFE_REQUEST_ID_RE.fullmatch(incoming):
        return incoming
    return f"req_{uuid.uuid4().hex[:16]}"


def _decode_headers(raw_headers: Any) -> dict[str, str]:
    decoded: dict[str, str] = {}
    for name_bytes, value_bytes in raw_headers or ():
        name = name_bytes.decode("latin-1").lower()
        value = value_bytes.decode("latin-1")
        if name == "x-forwarded-for" and name in decoded:
            existing = decoded[name].strip()
            incoming = value.strip()
            if existing and incoming:
                decoded[name] = f"{existing}, {incoming}"
            elif incoming:
                decoded[name] = incoming
        else:
            decoded[name] = value
    return decoded


def _is_json_media_type(media_type: str) -> bool:
    maintype, sep, subtype = media_type.partition("/")
    return sep == "/" and maintype == "application" and (
        subtype == "json" or subtype.endswith("+json")
    )


def _extract_and_validate_content_type(raw_headers: Any) -> str:
    first_media_type: str | None = None
    for name_bytes, value_bytes in raw_headers or ():
        if name_bytes.decode("latin-1").lower() != "content-type":
            continue
        raw_value = value_bytes.decode("latin-1")
        media_type = raw_value.split(";", 1)[0].strip().lower()
        if first_media_type is None:
            first_media_type = media_type
        elif media_type != first_media_type:
            raise GatewayAuthError(400, "BAD_REQUEST", "Conflicting Content-Type headers.")
    return first_media_type or ""


def _normalize_auth_headers(raw_headers: Any) -> dict[str, str]:
    normalized: dict[str, str] = {}
    auth_raw_first_blank: str | None = None
    bearer_token: str | None = None
    raw_non_bearer_auth: str | None = None
    api_key_token: str | None = None

    for name_bytes, value_bytes in raw_headers or ():
        name = name_bytes.decode("latin-1").lower()
        raw_value = value_bytes.decode("latin-1")
        if name == "authorization":
            stripped = raw_value.strip()
            if not stripped:
                if auth_raw_first_blank is None:
                    auth_raw_first_blank = raw_value
                continue
            parts = stripped.split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
                candidate = parts[1].strip()
                if raw_non_bearer_auth is not None or (
                    bearer_token is not None
                    and not hmac.compare_digest(
                        bearer_token.encode("utf-8"), candidate.encode("utf-8")
                    )
                ):
                    raise GatewayAuthError(401, "UNAUTHORIZED", "Conflicting API key headers.")
                bearer_token = candidate
            else:
                if bearer_token is not None or (
                    raw_non_bearer_auth is not None
                    and not hmac.compare_digest(
                        raw_non_bearer_auth.encode("utf-8"), stripped.encode("utf-8")
                    )
                ):
                    raise GatewayAuthError(401, "UNAUTHORIZED", "Conflicting API key headers.")
                raw_non_bearer_auth = stripped
        elif name == "x-api-key":
            candidate = raw_value.strip()
            if not candidate:
                continue
            if api_key_token is not None and not hmac.compare_digest(
                api_key_token.encode("utf-8"), candidate.encode("utf-8")
            ):
                raise GatewayAuthError(401, "UNAUTHORIZED", "Conflicting API key headers.")
            api_key_token = candidate

    if bearer_token is not None:
        normalized["authorization"] = f"Bearer {bearer_token}"
    elif raw_non_bearer_auth is not None:
        normalized["authorization"] = raw_non_bearer_auth
    elif auth_raw_first_blank is not None:
        normalized["authorization"] = auth_raw_first_blank

    if api_key_token is not None:
        normalized["x-api-key"] = api_key_token

    return normalized


def _record_http_request_metric(
    metrics: GatewayMetricsRegistry,
    method: str,
    path: str,
    status_code: int,
    duration_s: float,
    *,
    is_sse: bool,
) -> None:
    """Record HTTP metrics, forwarding ``is_sse`` when supported by the registry."""

    fn = metrics.record_http_request
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        fn(method, path, status_code, duration_s)
        return
    if "is_sse" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        fn(method, path, status_code, duration_s, is_sse=is_sse)  # type: ignore[call-arg]
    else:
        fn(method, path, status_code, duration_s)


def _append_vary_origin(headers: MutableHeaders) -> None:
    existing = headers.get("vary")
    if not existing:
        headers["Vary"] = "Origin"
        return
    parts = [item.strip() for item in existing.split(",") if item.strip()]
    if any(item.lower() == "origin" for item in parts):
        return
    parts.append("Origin")
    headers["Vary"] = ", ".join(parts)


class TokenBucketRateLimiter:
    """Thread-safe, memory-bounded per-key token bucket rate limiter."""

    def __init__(
        self,
        rate_per_min: int,
        burst: int = 0,
        *,
        max_keys: int = 4096,
    ) -> None:
        if rate_per_min <= 0:
            raise ValueError("rate_per_min must be > 0")
        if burst < 0:
            raise ValueError("burst must be >= 0")
        if max_keys <= 0:
            raise ValueError("max_keys must be > 0")
        self._rate_per_min = int(rate_per_min)
        self._rate_per_s = self._rate_per_min / 60.0
        if burst > 0:
            self._capacity = float(burst)
        else:
            self._capacity = float(
                max(1, min(self._rate_per_min, max(2, self._rate_per_min // 6)))
            )
        self._max_keys = int(max_keys)
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()

    @property
    def rate_per_min(self) -> int:
        return self._rate_per_min

    @property
    def capacity(self) -> float:
        return self._capacity

    @property
    def tracked_keys(self) -> int:
        with self._lock:
            return len(self._buckets)

    def _evict_locked(self, now: float) -> None:
        stale_keys = [
            key
            for key, (tokens, last_ts) in self._buckets.items()
            if tokens + max(0.0, now - last_ts) * self._rate_per_s >= self._capacity
        ]
        for key in stale_keys:
            del self._buckets[key]
        while len(self._buckets) >= self._max_keys:
            self._buckets.popitem(last=False)

    def allow(self, key: str, *, now: float | None = None) -> tuple[bool, float]:
        """Consume one token for ``key`` and return ``(allowed, retry_after_s)``."""

        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            entry = self._buckets.get(key)
            if entry is None:
                if len(self._buckets) >= self._max_keys:
                    self._evict_locked(ts)
                tokens = self._capacity
                last_ts = ts
            else:
                tokens, last_ts = entry
                elapsed = ts - last_ts
                if elapsed > 0:
                    tokens = min(self._capacity, tokens + elapsed * self._rate_per_s)
                last_ts = ts

            if tokens >= 1.0:
                self._buckets[key] = (tokens - 1.0, last_ts)
                self._buckets.move_to_end(key)
                return True, 0.0

            self._buckets[key] = (tokens, last_ts)
            self._buckets.move_to_end(key)
            deficit = 1.0 - tokens
            return False, max(0.0, deficit / self._rate_per_s)

    def consume(self, key: str, *, now: float | None = None) -> tuple[bool, float]:
        """Consume one token for ``key`` (alias of :meth:`allow`)."""

        return self.allow(key, now=now)

    def try_reserve(self, key: str, *, now: float | None = None) -> tuple[bool, float]:
        """Atomically reserve one token for ``key`` before async work."""

        return self.allow(key, now=now)

    def refund(
        self,
        key: str,
        amount: float = 1.0,
        *,
        now: float | None = None,
    ) -> None:
        """Refund ``amount`` tokens to ``key``, capped at bucket capacity."""

        if (
            isinstance(amount, bool)
            or not isinstance(amount, (int, float))
            or not math.isfinite(amount)
            or amount <= 0.0
        ):
            return
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            entry = self._buckets.get(key)
            if entry is None:
                return
            tokens, last_ts = entry
            elapsed = ts - last_ts
            if elapsed > 0:
                tokens = min(self._capacity, tokens + elapsed * self._rate_per_s)
                last_ts = ts
            tokens = min(self._capacity, tokens + float(amount))
            if tokens >= self._capacity:
                del self._buckets[key]
                return
            self._buckets[key] = (tokens, last_ts)
            self._buckets.move_to_end(key)

    def peek_blocked(self, key: str, *, now: float | None = None) -> tuple[bool, float]:
        """Return ``(is_blocked, retry_after_s)`` without consuming a token or allocating a bucket."""

        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            entry = self._buckets.get(key)
            if entry is None:
                return False, 0.0
            tokens, last_ts = entry
            elapsed = ts - last_ts
            if elapsed > 0:
                tokens = min(self._capacity, tokens + elapsed * self._rate_per_s)
            if tokens >= 1.0:
                if tokens >= self._capacity:
                    del self._buckets[key]
                return False, 0.0
            deficit = 1.0 - tokens
            return True, max(0.0, deficit / self._rate_per_s)


class RedisTokenBucketRateLimiter:
    """Optional Redis-backed atomic token bucket with graceful in-memory fallback."""

    def __init__(
        self,
        rate_per_min: int,
        burst: int = 0,
        *,
        redis_url: str = "",
        key_prefix: str = "polymer_kb:rl:",
        max_keys: int = 4096,
        connect_timeout_s: float = 1.0,
        reconnect_cooldown_s: float = 30.0,
        clock: Callable[[], float] | None = None,
        limiter_name: str = "rate_limiter",
    ) -> None:
        self._fallback = TokenBucketRateLimiter(
            rate_per_min=rate_per_min,
            burst=burst,
            max_keys=max_keys,
        )
        self._rate_per_min = self._fallback.rate_per_min
        self._rate_per_s = self._rate_per_min / 60.0
        self._capacity = self._fallback.capacity
        self._key_prefix = key_prefix
        self._limiter_name = (limiter_name or "rate_limiter").strip() or "rate_limiter"
        self._redis_url = (redis_url or "").strip()
        self._redis_client: Any = None
        self._fallback_warned = False
        self._lock = threading.Lock()
        self._reconnect_cooldown_s = max(0.0, float(reconnect_cooldown_s))
        self._clock = time.monotonic if clock is None else clock
        self._cooldown_until = 0.0
        self._ttl_ms = max(60_000, int((self._capacity / max(self._rate_per_s, 1e-6)) * 2000))

        if self._redis_url:
            try:
                import redis  # type: ignore[import-not-found]

                self._redis_client = redis.Redis.from_url(
                    self._redis_url,
                    socket_connect_timeout=connect_timeout_s,
                    socket_timeout=connect_timeout_s,
                    decode_responses=True,
                )
            except Exception as exc:  # noqa: BLE001 - graceful fallback required
                self._redis_client = None
                self._enter_cooldown(exc)
        _register_redis_limiter(self._limiter_name, self)

    def _in_cooldown(self) -> bool:
        with self._lock:
            return self._cooldown_until > 0.0 and self._clock() < self._cooldown_until

    def _enter_cooldown(self, exc: Exception) -> None:
        now_mono = self._clock()
        should_warn = False
        with self._lock:
            if self._reconnect_cooldown_s > 0.0:
                self._cooldown_until = now_mono + self._reconnect_cooldown_s
            if not self._fallback_warned:
                self._fallback_warned = True
                should_warn = True
        if should_warn:
            _audit_logger.warning(
                "Redis rate limiter unavailable (%s); falling back to in-memory limiter.",
                type(exc).__name__,
            )

    @property
    def rate_per_min(self) -> int:
        return self._rate_per_min

    @property
    def capacity(self) -> float:
        return self._capacity

    @property
    def in_cooldown(self) -> bool:
        return self._in_cooldown()

    @property
    def using_fallback(self) -> bool:
        return self._redis_client is None or self._in_cooldown()

    @property
    def backend(self) -> str:
        return "memory" if self._redis_client is None else "redis"

    def allow(self, key: str, *, now: float | None = None) -> tuple[bool, float]:
        client = self._redis_client
        if client is None or self._in_cooldown():
            return self._fallback.allow(key, now=now)
        ts = time.time() if now is None else float(now)
        try:
            res = client.eval(
                _REDIS_TOKEN_BUCKET_LUA,
                1,
                f"{self._key_prefix}{key}",
                str(self._rate_per_s),
                str(self._capacity),
                str(ts),
                str(self._ttl_ms),
            )
            with self._lock:
                self._cooldown_until = 0.0
                self._fallback_warned = False
            allowed = int(res[0]) == 1
            retry_after_s = max(0.0, float(res[1]))
            return allowed, retry_after_s
        except Exception as exc:  # noqa: BLE001 - never break requests on Redis failure
            self._enter_cooldown(exc)
            return self._fallback.allow(key, now=now)

    async def allow_async(self, key: str, *, now: float | None = None) -> tuple[bool, float]:
        """Non-blocking async check: offloads Redis network I/O to a worker thread."""

        if self._redis_client is None or self._in_cooldown():
            return self._fallback.allow(key, now=now)
        return await asyncio.to_thread(self.allow, key, now=now)

    def try_reserve(self, key: str, *, now: float | None = None) -> tuple[bool, float]:
        """Atomically reserve one token for ``key`` before async work."""

        return self.allow(key, now=now)

    async def try_reserve_async(self, key: str, *, now: float | None = None) -> tuple[bool, float]:
        """Non-blocking async reserve: offloads Redis network I/O to a worker thread."""

        return await self.allow_async(key, now=now)

    def refund(
        self,
        key: str,
        amount: float = 1.0,
        *,
        now: float | None = None,
    ) -> None:
        """Atomically refund ``amount`` tokens to ``key``, capped at bucket capacity."""

        if (
            isinstance(amount, bool)
            or not isinstance(amount, (int, float))
            or not math.isfinite(amount)
            or amount <= 0.0
        ):
            return
        client = self._redis_client
        if client is None or self._in_cooldown():
            self._fallback.refund(key, amount, now=now)
            return
        ts = time.time() if now is None else float(now)
        try:
            client.eval(
                _REDIS_TOKEN_BUCKET_REFUND_LUA,
                1,
                f"{self._key_prefix}{key}",
                str(self._rate_per_s),
                str(self._capacity),
                str(ts),
                str(float(amount)),
                str(self._ttl_ms),
            )
            with self._lock:
                self._cooldown_until = 0.0
                self._fallback_warned = False
        except Exception as exc:  # noqa: BLE001 - never break requests on Redis failure
            self._enter_cooldown(exc)
            self._fallback.refund(key, amount, now=now)

    async def refund_async(
        self,
        key: str,
        amount: float = 1.0,
        *,
        now: float | None = None,
    ) -> None:
        """Non-blocking async refund: offloads Redis network I/O to a worker thread."""

        if self._redis_client is None or self._in_cooldown():
            self._fallback.refund(key, amount, now=now)
            return
        await asyncio.to_thread(self.refund, key, amount, now=now)

    def peek_blocked(self, key: str, *, now: float | None = None) -> tuple[bool, float]:
        """Read-only check returning ``(is_blocked, retry_after_s)`` without consuming tokens."""

        client = self._redis_client
        if client is None or self._in_cooldown():
            return self._fallback.peek_blocked(key, now=now)
        ts = time.time() if now is None else float(now)
        try:
            res = client.eval(
                _REDIS_TOKEN_BUCKET_PEEK_LUA,
                1,
                f"{self._key_prefix}{key}",
                str(self._rate_per_s),
                str(self._capacity),
                str(ts),
            )
            with self._lock:
                self._cooldown_until = 0.0
                self._fallback_warned = False
            blocked = int(res[0]) == 1
            retry_after_s = max(0.0, float(res[1]))
            return blocked, retry_after_s
        except Exception as exc:  # noqa: BLE001 - never break requests on Redis failure
            self._enter_cooldown(exc)
            return self._fallback.peek_blocked(key, now=now)

    async def peek_blocked_async(
        self,
        key: str,
        *,
        now: float | None = None,
    ) -> tuple[bool, float]:
        """Non-blocking async read-only peek: offloads Redis network I/O to a worker thread."""

        if self._redis_client is None or self._in_cooldown():
            return self._fallback.peek_blocked(key, now=now)
        return await asyncio.to_thread(self.peek_blocked, key, now=now)


async def _cleanup_acquire_task(
    task: asyncio.Task[bool],
    semaphore: asyncio.Semaphore,
) -> None:
    """Cancel an in-flight semaphore acquire task without leaking any acquired slot."""

    if not task.done():
        task.cancel()
        try:
            await asyncio.gather(task, return_exceptions=True)
        except asyncio.CancelledError:
            def _release_if_acquired(done_task: asyncio.Task[bool]) -> None:
                if not done_task.cancelled() and done_task.exception() is None:
                    semaphore.release()

            if task.done():
                _release_if_acquired(task)
            else:
                task.add_done_callback(_release_if_acquired)
            raise
    if not task.cancelled() and task.exception() is None:
        semaphore.release()


@dataclass
class _LoopQueueState:
    semaphore: asyncio.Semaphore
    limit: int
    waiters: int = 0


class GatewayGovernanceMiddleware:
    """Pure-ASGI governance middleware with lazy zero-IO construction."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        auth_policy: AuthPolicy | LazyAuthPolicy | Callable[[], AuthPolicy] | None = None,
        cors_origins: Sequence[str] | None = None,
        max_concurrent_llm: int | None = None,
        llm_queue_timeout_s: float | None = None,
        max_queue_depth: int | None = None,
        llm_rate_limit_per_min: int | None = None,
        llm_rate_limit_burst: int | None = None,
        feedback_rate_limit_per_min: int | None = None,
        auth_fail_rate_limit_rpm: int | None = None,
        auth_concurrency_limit: int | None = None,
        auth_acquire_timeout_s: float | None = None,
        trusted_proxies: str | Sequence[str] | None = None,
        probe_token: str | None = None,
        probe_allow_cidrs: str | Sequence[str] | None = None,
        metrics_token: str | None = None,
        redis_url: str | None = None,
        metrics_registry: GatewayMetricsRegistry | None = None,
        audit_log_enabled: bool | None = None,
        audit_log_per_worker: bool | None = None,
        acquire_timeout_s: float | None = None,
    ) -> None:
        self.app = app
        self._explicit_auth_policy = auth_policy
        self._explicit_cors_origins = tuple(cors_origins) if cors_origins is not None else None
        self._explicit_max_concurrent_llm = max_concurrent_llm
        self._explicit_llm_queue_timeout_s = llm_queue_timeout_s
        self._explicit_max_queue_depth = max_queue_depth
        self._explicit_llm_rate_limit_per_min = llm_rate_limit_per_min
        self._explicit_llm_rate_limit_burst = llm_rate_limit_burst
        self._explicit_feedback_rate_limit_per_min = feedback_rate_limit_per_min
        self._explicit_auth_fail_rate_limit_rpm = auth_fail_rate_limit_rpm
        self._explicit_auth_concurrency_limit = auth_concurrency_limit
        self._explicit_auth_acquire_timeout_s = auth_acquire_timeout_s
        self._explicit_trusted_proxies = trusted_proxies
        self._explicit_probe_token = probe_token
        self._explicit_probe_allow_cidrs = probe_allow_cidrs
        self._explicit_metrics_token = metrics_token
        self._explicit_redis_url = redis_url
        self._explicit_audit_log_enabled = audit_log_enabled
        self._explicit_audit_log_per_worker = audit_log_per_worker
        # Legacy acquire_timeout_s overrides llm_queue_timeout_s when explicitly passed.
        self._explicit_acquire_timeout_s = acquire_timeout_s
        self._metrics_registry: GatewayMetricsRegistry | None = metrics_registry

        self._lock = threading.RLock()
        self._settings_loaded = False
        self._settings_cache: Any = None
        self._auth_policy_cache: AuthPolicy | None = (
            auth_policy if isinstance(auth_policy, AuthPolicy) else None
        )
        self._cors_origins_cache: tuple[str, ...] | None = self._explicit_cors_origins
        self._max_concurrent_llm_cache: int | None = max_concurrent_llm
        self._llm_queue_timeout_cache: float | None = (
            float(acquire_timeout_s)
            if acquire_timeout_s is not None
            else (float(llm_queue_timeout_s) if llm_queue_timeout_s is not None else None)
        )
        self._trusted_proxies_loaded = trusted_proxies is not None
        self._trusted_proxies_cache: tuple[_IPNetwork, ...] = (
            _parse_trusted_proxies(trusted_proxies) if trusted_proxies is not None else ()
        )
        self._probe_token_loaded = probe_token is not None
        self._probe_token_cache: str = probe_token.strip() if probe_token is not None else ""
        self._probe_allow_cidrs_loaded = probe_allow_cidrs is not None
        self._probe_allow_cidrs_cache: tuple[_IPNetwork, ...] = (
            _parse_trusted_proxies(probe_allow_cidrs) if probe_allow_cidrs is not None else ()
        )
        self._metrics_token_loaded = metrics_token is not None
        self._metrics_token_cache: str = metrics_token.strip() if metrics_token is not None else ""
        self._rate_limiter_loaded = False
        self._rate_limiter_cache: TokenBucketRateLimiter | RedisTokenBucketRateLimiter | None = None
        self._feedback_rate_limiter_loaded = False
        self._feedback_rate_limiter_cache: (
            TokenBucketRateLimiter | RedisTokenBucketRateLimiter | None
        ) = None
        self._auth_fail_limiter_loaded = False
        self._auth_fail_limiter_cache: (
            TokenBucketRateLimiter | RedisTokenBucketRateLimiter | None
        ) = None
        self._auth_concurrency_limit_cache: int | None = (
            max(1, int(auth_concurrency_limit)) if auth_concurrency_limit is not None else None
        )
        self._auth_acquire_timeout_cache: float = _validate_auth_acquire_timeout_s(
            auth_acquire_timeout_s
        )
        self._audit_log_enabled_cache: bool | None = audit_log_enabled
        self._audit_handler_configured = False
        self._queue_states: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, _LoopQueueState
        ] = weakref.WeakKeyDictionary()
        self._auth_queue_states: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, _LoopQueueState
        ] = weakref.WeakKeyDictionary()

    def _get_metrics(self) -> GatewayMetricsRegistry:
        if self._metrics_registry is not None:
            return self._metrics_registry
        with self._lock:
            if self._metrics_registry is None:
                self._metrics_registry = get_metrics_registry()
            return self._metrics_registry

    def _get_settings_lazy(self) -> Any:
        with self._lock:
            if not self._settings_loaded:
                self._settings_cache = get_settings()
                self._settings_loaded = True
            return self._settings_cache

    def _get_auth_policy(self) -> AuthPolicy:
        with self._lock:
            if self._auth_policy_cache is not None:
                return self._auth_policy_cache
            if self._explicit_auth_policy is not None and callable(self._explicit_auth_policy):
                return self._explicit_auth_policy()
            self._auth_policy_cache = AuthPolicy.from_settings(self._get_settings_lazy())
            return self._auth_policy_cache

    def _get_cors_origins(self) -> tuple[str, ...]:
        with self._lock:
            if self._cors_origins_cache is None:
                self._cors_origins_cache = tuple(self._get_settings_lazy().cors_origins_list)
            return self._cors_origins_cache

    def _get_max_concurrent_llm(self) -> int:
        with self._lock:
            if self._max_concurrent_llm_cache is None:
                self._max_concurrent_llm_cache = int(
                    getattr(self._get_settings_lazy(), "gateway_max_concurrent_llm", 12)
                )
            return self._max_concurrent_llm_cache

    def _get_llm_queue_timeout_s(self) -> float:
        with self._lock:
            if self._llm_queue_timeout_cache is None:
                self._llm_queue_timeout_cache = float(
                    getattr(
                        self._get_settings_lazy(),
                        "gateway_llm_queue_timeout_s",
                        _DEFAULT_LLM_QUEUE_TIMEOUT_S,
                    )
                )
            return self._llm_queue_timeout_cache

    def _get_max_queue_depth(self, limit: int) -> int:
        if self._explicit_max_queue_depth is not None:
            return max(0, int(self._explicit_max_queue_depth))
        configured = getattr(self._get_settings_lazy(), "gateway_max_queue_depth", None)
        if isinstance(configured, int) and not isinstance(configured, bool) and configured >= 1:
            return configured
        return max(32, max(1, limit) * 4)

    def _get_trusted_proxies(self) -> tuple[_IPNetwork, ...]:
        with self._lock:
            if not self._trusted_proxies_loaded:
                raw = getattr(self._get_settings_lazy(), "gateway_trusted_proxies", "")
                self._trusted_proxies_cache = _parse_trusted_proxies(raw)
                self._trusted_proxies_loaded = True
            return self._trusted_proxies_cache

    def _get_probe_token(self) -> str:
        with self._lock:
            if not self._probe_token_loaded:
                raw = getattr(self._get_settings_lazy(), "gateway_probe_token", "")
                self._probe_token_cache = str(raw or "").strip()
                self._probe_token_loaded = True
            return self._probe_token_cache

    def _get_probe_allow_cidrs(self) -> tuple[_IPNetwork, ...]:
        with self._lock:
            if not self._probe_allow_cidrs_loaded:
                raw = getattr(self._get_settings_lazy(), "gateway_probe_allow_cidrs", "")
                self._probe_allow_cidrs_cache = _parse_trusted_proxies(raw)
                self._probe_allow_cidrs_loaded = True
            return self._probe_allow_cidrs_cache

    def _get_metrics_token(self) -> str:
        with self._lock:
            if not self._metrics_token_loaded:
                raw = getattr(self._get_settings_lazy(), "gateway_metrics_token", "")
                self._metrics_token_cache = str(raw or "").strip()
                self._metrics_token_loaded = True
            return self._metrics_token_cache

    def _get_redis_url(self, settings: Any = None) -> str:
        if self._explicit_redis_url is not None:
            return str(self._explicit_redis_url).strip()
        active = settings if settings is not None else self._get_settings_lazy()
        return str(getattr(active, "gateway_redis_url", "") or "").strip()

    def _get_feedback_rate_limiter(
        self,
    ) -> TokenBucketRateLimiter | RedisTokenBucketRateLimiter | None:
        with self._lock:
            if self._feedback_rate_limiter_loaded:
                return self._feedback_rate_limiter_cache
            settings: Any = None
            if self._explicit_feedback_rate_limit_per_min is not None:
                rpm = int(self._explicit_feedback_rate_limit_per_min)
            else:
                settings = self._get_settings_lazy()
                rpm = int(
                    getattr(
                        settings,
                        "gateway_feedback_rate_limit_per_min",
                        _DEFAULT_FEEDBACK_RATE_LIMIT_PER_MIN,
                    )
                )
            if rpm <= 0:
                self._feedback_rate_limiter_cache = None
            else:
                burst = min(rpm, max(5, rpm // 3))
                redis_url = self._get_redis_url(settings)
                if redis_url:
                    self._feedback_rate_limiter_cache = RedisTokenBucketRateLimiter(
                        rate_per_min=rpm,
                        burst=burst,
                        redis_url=redis_url,
                        key_prefix="polymer_kb:fbrl:",
                        limiter_name="feedback_rate_limiter",
                    )
                else:
                    self._feedback_rate_limiter_cache = TokenBucketRateLimiter(
                        rate_per_min=rpm,
                        burst=burst,
                    )
            self._feedback_rate_limiter_loaded = True
            return self._feedback_rate_limiter_cache

    def _get_rate_limiter(self) -> TokenBucketRateLimiter | RedisTokenBucketRateLimiter | None:
        with self._lock:
            if self._rate_limiter_loaded:
                return self._rate_limiter_cache
            settings: Any = None
            if self._explicit_llm_rate_limit_per_min is not None:
                rate_per_min = int(self._explicit_llm_rate_limit_per_min)
                burst = (
                    int(self._explicit_llm_rate_limit_burst)
                    if self._explicit_llm_rate_limit_burst is not None
                    else 0
                )
            else:
                settings = self._get_settings_lazy()
                rate_per_min = int(getattr(settings, "gateway_llm_rate_limit_per_min", 0))
                burst = (
                    int(self._explicit_llm_rate_limit_burst)
                    if self._explicit_llm_rate_limit_burst is not None
                    else int(getattr(settings, "gateway_llm_rate_limit_burst", 0))
                )
            if rate_per_min <= 0:
                self._rate_limiter_cache = None
            else:
                if self._explicit_redis_url is not None:
                    redis_url = str(self._explicit_redis_url)
                else:
                    if settings is None:
                        settings = self._get_settings_lazy()
                    redis_url = str(getattr(settings, "gateway_redis_url", "") or "")
                if redis_url.strip():
                    self._rate_limiter_cache = RedisTokenBucketRateLimiter(
                        rate_per_min=rate_per_min,
                        burst=burst,
                        redis_url=redis_url.strip(),
                        limiter_name="rate_limiter",
                    )
                else:
                    self._rate_limiter_cache = TokenBucketRateLimiter(
                        rate_per_min=rate_per_min,
                        burst=burst,
                    )
            self._rate_limiter_loaded = True
            return self._rate_limiter_cache

    def _is_audit_log_enabled(self, *, exempt_request: bool) -> bool:
        if exempt_request:
            return False
        with self._lock:
            if self._audit_log_enabled_cache is not None:
                return self._audit_log_enabled_cache
            self._audit_log_enabled_cache = bool(
                getattr(self._get_settings_lazy(), "gateway_audit_log_enabled", True)
            )
            return self._audit_log_enabled_cache

    def _get_auth_fail_limiter(
        self,
    ) -> TokenBucketRateLimiter | RedisTokenBucketRateLimiter | None:
        with self._lock:
            if self._auth_fail_limiter_loaded:
                return self._auth_fail_limiter_cache
            settings: Any = None
            if self._explicit_auth_fail_rate_limit_rpm is not None:
                rpm = int(self._explicit_auth_fail_rate_limit_rpm)
            else:
                settings = self._get_settings_lazy()
                rpm = int(
                    getattr(
                        settings,
                        "gateway_auth_fail_rate_limit_rpm",
                        _DEFAULT_AUTH_FAIL_RATE_LIMIT_RPM,
                    )
                )
            if rpm <= 0:
                self._auth_fail_limiter_cache = None
            else:
                redis_url = self._get_redis_url(settings)
                # Set burst == rpm so exact per-IP per-minute failure budgets match config.
                if redis_url:
                    self._auth_fail_limiter_cache = RedisTokenBucketRateLimiter(
                        rate_per_min=rpm,
                        burst=rpm,
                        redis_url=redis_url,
                        key_prefix="polymer_kb:authfail:",
                        max_keys=_DEFAULT_AUTH_FAIL_MAX_KEYS,
                        limiter_name="auth_fail_limiter",
                    )
                else:
                    self._auth_fail_limiter_cache = TokenBucketRateLimiter(
                        rate_per_min=rpm,
                        burst=rpm,
                        max_keys=_DEFAULT_AUTH_FAIL_MAX_KEYS,
                    )
            self._auth_fail_limiter_loaded = True
            return self._auth_fail_limiter_cache

    def _get_auth_concurrency_limit(self) -> int:
        with self._lock:
            if self._auth_concurrency_limit_cache is None:
                configured = int(
                    getattr(
                        self._get_settings_lazy(),
                        "gateway_auth_concurrency_limit",
                        _DEFAULT_AUTH_CONCURRENCY_LIMIT,
                    )
                )
                self._auth_concurrency_limit_cache = max(1, configured)
            return self._auth_concurrency_limit_cache

    def _get_auth_queue_state(self, limit: int) -> _LoopQueueState:
        loop = asyncio.get_running_loop()
        with self._lock:
            state = self._auth_queue_states.get(loop)
            if state is None or state.limit != limit:
                state = _LoopQueueState(semaphore=asyncio.Semaphore(limit), limit=limit)
                self._auth_queue_states[loop] = state
            return state

    async def _authenticate_with_threadpool(
        self,
        *,
        policy: AuthPolicy,
        auth_headers: dict[str, str],
        path: str,
        request_id: str,
        scope: Scope,
        receive: Receive,
        send_with_headers: Send,
    ) -> AuthPrincipal | None:
        limit = self._get_auth_concurrency_limit()
        auth_queue = self._get_auth_queue_state(limit)
        auth_sem = auth_queue.semaphore
        timeout_s = self._auth_acquire_timeout_cache
        max_waiters = max(32, limit * 4)
        auth_acquired = False
        acquire_task: asyncio.Task[bool] | None = None
        need_wait = auth_sem.locked() or auth_queue.waiters > 0
        if need_wait and auth_queue.waiters >= max_waiters:
            metrics = self._get_metrics()
            metrics.inc_rate_limited(path)
            metrics.inc_error("TOO_MANY_REQUESTS")
            response = error_envelope(
                status_code=429,
                code="TOO_MANY_REQUESTS",
                message="Authentication service is busy. Please retry shortly.",
                request_id=request_id,
            )
            response.headers["Retry-After"] = "1"
            await response(scope, receive, send_with_headers)
            return None

        if need_wait:
            auth_queue.waiters += 1
        try:
            if not need_wait:
                await auth_sem.acquire()
                auth_acquired = True
            else:
                acquire_task = asyncio.create_task(auth_sem.acquire())
                done, _pending = await asyncio.wait(
                    {acquire_task},
                    timeout=timeout_s,
                )
                if acquire_task in done:
                    await acquire_task
                    auth_acquired = True
                else:
                    await _cleanup_acquire_task(acquire_task, auth_sem)
                    metrics = self._get_metrics()
                    metrics.inc_rate_limited(path)
                    metrics.inc_error("TOO_MANY_REQUESTS")
                    response = error_envelope(
                        status_code=429,
                        code="TOO_MANY_REQUESTS",
                        message="Authentication service is busy. Please retry shortly.",
                        request_id=request_id,
                    )
                    response.headers["Retry-After"] = "1"
                    await response(scope, receive, send_with_headers)
                    return None
        except asyncio.CancelledError:
            if acquire_task is not None and not auth_acquired:
                await _cleanup_acquire_task(acquire_task, auth_sem)
            raise
        finally:
            if need_wait:
                auth_queue.waiters -= 1

        try:
            return await run_in_threadpool(policy.authenticate_headers, auth_headers)
        finally:
            if auth_acquired:
                auth_sem.release()

    def _get_queue_state(self, limit: int) -> _LoopQueueState:
        loop = asyncio.get_running_loop()
        with self._lock:
            state = self._queue_states.get(loop)
            if state is None or state.limit != limit:
                state = _LoopQueueState(semaphore=asyncio.Semaphore(limit), limit=limit)
                self._queue_states[loop] = state
            return state

    def _redact_for_log(self, text: str, *, exempt_request: bool = False) -> str:
        with self._lock:
            settings_for_redaction = (
                self._settings_cache
                if self._settings_loaded
                else (_EMPTY_SETTINGS if exempt_request else None)
            )
        return redact_secrets(text, settings=settings_for_redaction)

    def _emit_audit(
        self,
        *,
        exempt_request: bool,
        request_id: str,
        principal: AuthPrincipal | None,
        method: str,
        path: str,
        status_code: int,
        started_at: float,
        client_ip: str | None = None,
        user_agent: str | None = None,
        scope_tag: str | None = None,
    ) -> None:
        if not self._is_audit_log_enabled(exempt_request=exempt_request):
            return
        if not self._audit_handler_configured:
            with self._lock:
                should_configure = not self._audit_handler_configured
            if should_configure:
                active_settings = self._get_settings_lazy()
                configured_ok = True
                if getattr(active_settings, "gateway_audit_log_file", None) is not None:
                    effective_per_worker = self._explicit_audit_log_per_worker
                    if effective_per_worker is None:
                        raw_serve_workers = os.environ.get("POLYMER_KB_SERVE_WORKERS")
                        if raw_serve_workers:
                            try:
                                if int(raw_serve_workers) > 1:
                                    effective_per_worker = True
                            except (TypeError, ValueError):
                                effective_per_worker = None
                    try:
                        configure_audit_logger(
                            active_settings,
                            per_worker=effective_per_worker,
                        )
                    except OSError:
                        configured_ok = False
                if configured_ok:
                    with self._lock:
                        self._audit_handler_configured = True
        record = {
            "timestamp": datetime.now(UTC).isoformat(),
            "request_id": request_id,
            "caller_id": principal.caller_id if principal is not None else None,
            "role": principal.role if principal is not None else None,
            "protocol": _classify_protocol(path),
            "action": _classify_action(method, path),
            "project_code": _extract_project_code(path),
            "scope_tag": scope_tag,
            "client_ip": client_ip,
            "user_agent": user_agent,
            "method": method,
            "path": path,
            "status_code": status_code,
            "latency_ms": round((time.perf_counter() - started_at) * 1000.0, 2),
        }
        payload = self._redact_for_log(
            json.dumps(record, ensure_ascii=False),
            exempt_request=exempt_request,
        )
        _audit_logger.info(payload)

    async def _buffer_and_check_json_scope(
        self,
        *,
        receive: Receive,
        policy: AuthPolicy | None,
        principal: AuthPrincipal | None,
        path: str,
        scope: Scope | None = None,
        enforce_scope: bool = True,
    ) -> tuple[Receive, bool]:
        chunks: list[bytes] = []
        total = 0
        disconnected = False
        received_messages: list[Message] = []

        while True:
            message = await receive()
            received_messages.append(message)
            msg_type = message.get("type")
            if msg_type == "http.disconnect":
                disconnected = True
                break
            if msg_type == "http.request":
                body = message.get("body", b"")
                total += len(body)
                if total > _MAX_BODY_INSPECT_BYTES:
                    raise GatewayAuthError(
                        413,
                        "PAYLOAD_TOO_LARGE",
                        "Request body exceeds maximum inspection size.",
                    )
                chunks.append(body)
                if not message.get("more_body", False):
                    break

        if not disconnected:
            raw_body = b"".join(chunks)
            parsed_body: Any = None
            if raw_body.strip():
                try:
                    parsed_body = json.loads(raw_body)
                except (ValueError, UnicodeDecodeError):
                    parsed_body = None
            if (
                path == "/api/v1/projects"
                and scope is not None
                and isinstance(parsed_body, dict)
            ):
                derived_scope = _derive_project_scope_from_code(parsed_body.get("project_code"))
                if derived_scope is not None:
                    scope.setdefault("_polymer_kb_audit_scope_tag", derived_scope)
            elif path == "/api/v1/review-queue/batch-decide" and scope is not None:
                scope.setdefault("_polymer_kb_audit_scope_tag", "multi_scope")

        if not disconnected and enforce_scope and policy is not None and principal is not None:
            raw_body = b"".join(chunks)
            if raw_body.strip():
                parsed = parsed_body
                if isinstance(parsed, dict):
                    if "caller_scope_filter" in parsed:
                        val = parsed["caller_scope_filter"]
                        resolved_scope = policy.enforce_scope(
                            principal, val if isinstance(val, str) else ""
                        )
                        if scope is not None:
                            scope["_polymer_kb_audit_scope_tag"] = resolved_scope
                    elif _is_post_scope_bearing_path(path):
                        resolved_scope = policy.enforce_scope(principal, "public")
                        if scope is not None:
                            scope["_polymer_kb_audit_scope_tag"] = resolved_scope
                    if "extra_scope_filters" in parsed and parsed["extra_scope_filters"] is not None:
                        extra_scopes = parsed["extra_scope_filters"]
                        if not isinstance(extra_scopes, list):
                            policy.enforce_scope(principal, "")
                        else:
                            for extra_val in extra_scopes:
                                policy.enforce_scope(
                                    principal,
                                    extra_val if isinstance(extra_val, str) else "",
                                )
                    nested = parsed.get("structured_query")
                    if isinstance(nested, dict):
                        if "caller_scope_filter" in nested:
                            nested_val = nested["caller_scope_filter"]
                            policy.enforce_scope(
                                principal, nested_val if isinstance(nested_val, str) else ""
                            )
                        if (
                            "extra_scope_filters" in nested
                            and nested["extra_scope_filters"] is not None
                        ):
                            nested_extras = nested["extra_scope_filters"]
                            if not isinstance(nested_extras, list):
                                policy.enforce_scope(principal, "")
                            else:
                                for extra_val in nested_extras:
                                    policy.enforce_scope(
                                        principal,
                                        extra_val if isinstance(extra_val, str) else "",
                                    )
                elif _is_post_scope_bearing_path(path):
                    policy.enforce_scope(principal, "public")
            elif _is_post_scope_bearing_path(path):
                policy.enforce_scope(principal, "public")

        replay_index = 0

        async def replay_receive() -> Message:
            nonlocal replay_index
            if replay_index < len(received_messages):
                msg = received_messages[replay_index]
                replay_index += 1
                return msg
            return await receive()

        return replay_receive, disconnected

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started_at = time.perf_counter()
        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", "/"))
        raw_headers = scope.get("headers", ())
        headers = _decode_headers(raw_headers)
        request_id = _resolve_request_id(headers)
        exempt_request = is_auth_exempt_path(path, method)
        cors_expose_headers = (
            _CORS_EXPOSE_HEADERS
            if _EVIDENCE_PAGE_IMAGE_RE.match(path)
            else _CORS_BASE_EXPOSE_HEADERS
        )

        origin = headers.get("origin")
        allowed_origins: tuple[str, ...] = ()
        origin_allowed = False
        vary_on_origin = False
        if origin:
            allowed_origins = self._get_cors_origins()
            origin_allowed = "*" in allowed_origins or origin in allowed_origins
            vary_on_origin = bool(allowed_origins) and "*" not in allowed_origins
        else:
            with self._lock:
                cached_origins = self._cors_origins_cache
            if cached_origins and "*" not in cached_origins:
                vary_on_origin = True

        status_code = 500
        response_started = False
        is_sse_response = False
        principal: AuthPrincipal | None = None
        client_ip: str | None = None
        user_agent = _sanitize_user_agent(headers.get("user-agent"))
        audit_scope_tag: str | None = None
        error_code_recorded = False

        request_id_token = CURRENT_REQUEST_ID.set(request_id)
        principal_token = CURRENT_PRINCIPAL.set(None)

        def _apply_common_headers(target_headers: MutableHeaders) -> None:
            target_headers["X-Request-ID"] = request_id
            target_headers.setdefault("X-Content-Type-Options", "nosniff")
            target_headers.setdefault("X-Frame-Options", "DENY")
            target_headers.setdefault("Referrer-Policy", "same-origin")
            target_headers.setdefault(
                "Content-Security-Policy",
                _DOCS_CSP if path in _DOCS_PATHS else _DEFAULT_CSP,
            )
            target_headers.setdefault("Permissions-Policy", _PERMISSIONS_POLICY)
            target_headers.setdefault("Cross-Origin-Opener-Policy", _COOP_HEADER)
            if origin_allowed and origin is not None:
                target_headers["Access-Control-Allow-Origin"] = (
                    "*" if "*" in allowed_origins else origin
                )
                target_headers["Access-Control-Expose-Headers"] = cors_expose_headers
                _append_vary_origin(target_headers)
            elif vary_on_origin:
                _append_vary_origin(target_headers)

        async def send_with_headers(message: Message) -> None:
            nonlocal response_started, status_code, is_sse_response
            if message["type"] == "http.response.start":
                response_started = True
                status_code = int(message["status"])
                mutable = MutableHeaders(scope=message)
                if "text/event-stream" in mutable.get("content-type", "").lower():
                    is_sse_response = True
                _apply_common_headers(mutable)
            await send(message)

        try:
            if method == "OPTIONS" and "access-control-request-method" in headers:
                preflight_headers: dict[str, str] = {}
                if origin_allowed and origin is not None:
                    preflight_headers["Access-Control-Allow-Origin"] = (
                        "*" if "*" in allowed_origins else origin
                    )
                    preflight_headers["Access-Control-Allow-Methods"] = _CORS_ALLOW_METHODS
                    preflight_headers["Access-Control-Allow-Headers"] = _CORS_ALLOW_HEADERS
                    preflight_headers["Access-Control-Expose-Headers"] = cors_expose_headers
                    preflight_headers["Vary"] = "Origin"
                mutable_preflight = MutableHeaders(raw=[])
                for key, value in preflight_headers.items():
                    mutable_preflight[key] = value
                _apply_common_headers(mutable_preflight)
                status_code = 204
                response_started = True
                await send(
                    {
                        "type": "http.response.start",
                        "status": 204,
                        "headers": mutable_preflight.raw,
                    }
                )
                await send({"type": "http.response.body", "body": b""})
                return

            receive_to_use = receive
            if not exempt_request:
                trusted_networks = self._get_trusted_proxies()
                client_ip = _resolve_client_ip(scope, headers, trusted_networks)
                policy = self._get_auth_policy()
                if policy.mode == "api_key":
                    is_probe_request = path == "/readyz" and method in {"GET", "HEAD"}
                    is_metrics_request = path == "/metrics" and method in {"GET", "HEAD"}
                    dedicated_authenticated = False
                    if is_probe_request:
                        probe_tok = self._get_probe_token()
                        probe_cidrs = self._get_probe_allow_cidrs()
                        cand_probe = _extract_dedicated_token(headers, "x-probe-token")
                        if _matches_secret_token(cand_probe, probe_tok) or _is_ip_trusted(
                            client_ip, probe_cidrs
                        ):
                            principal = AuthPrincipal(
                                caller_id="probe",
                                role="reader",
                                allowed_scopes=frozenset(),
                                authenticated=True,
                                auth_method="api_key",
                            )
                            dedicated_authenticated = True
                    elif is_metrics_request:
                        metrics_tok = self._get_metrics_token()
                        cand_metrics = _extract_dedicated_token(headers, "x-metrics-token")
                        if _matches_secret_token(cand_metrics, metrics_tok):
                            principal = AuthPrincipal(
                                caller_id="metrics_scraper",
                                role="admin",
                                allowed_scopes=frozenset(),
                                authenticated=True,
                                auth_method="api_key",
                            )
                            dedicated_authenticated = True

                    if not dedicated_authenticated:
                        auth_fail_limiter = self._get_auth_fail_limiter()
                        auth_fail_key = f"authfail:{client_ip}"
                        auth_fail_reserved = False
                        auth_fail_keep = False
                        if auth_fail_limiter is not None:
                            if isinstance(auth_fail_limiter, RedisTokenBucketRateLimiter):
                                is_blocked, retry_after_s = (
                                    await auth_fail_limiter.peek_blocked_async(auth_fail_key)
                                )
                            else:
                                is_blocked, retry_after_s = auth_fail_limiter.peek_blocked(
                                    auth_fail_key
                                )
                            if is_blocked:
                                metrics = self._get_metrics()
                                metrics.inc_rate_limited(path)
                                metrics.inc_error("TOO_MANY_REQUESTS")
                                error_code_recorded = True
                                retry_after_header = str(max(1, math.ceil(retry_after_s)))
                                response = error_envelope(
                                    status_code=429,
                                    code="TOO_MANY_REQUESTS",
                                    message=(
                                        "Too many failed authentication attempts. "
                                        "Please retry shortly."
                                    ),
                                    request_id=request_id,
                                )
                                response.headers["Retry-After"] = retry_after_header
                                await response(scope, receive, send_with_headers)
                                return

                        auth_headers: dict[str, str] | None = None
                        header_norm_error: GatewayAuthError | None = None
                        try:
                            auth_headers = _normalize_auth_headers(raw_headers)
                        except GatewayAuthError as exc:
                            header_norm_error = exc

                        if header_norm_error is None and auth_headers is not None:
                            fast_principal = policy.try_authenticate_fast_path(auth_headers)
                            if fast_principal is not None:
                                principal = fast_principal

                        if principal is None:
                            if auth_fail_limiter is not None:
                                if isinstance(auth_fail_limiter, RedisTokenBucketRateLimiter):
                                    reserved, retry_after_s = (
                                        await auth_fail_limiter.try_reserve_async(auth_fail_key)
                                    )
                                else:
                                    reserved, retry_after_s = auth_fail_limiter.try_reserve(
                                        auth_fail_key
                                    )
                                if not reserved:
                                    metrics = self._get_metrics()
                                    metrics.inc_rate_limited(path)
                                    metrics.inc_error("TOO_MANY_REQUESTS")
                                    error_code_recorded = True
                                    retry_after_header = str(max(1, math.ceil(retry_after_s)))
                                    response = error_envelope(
                                        status_code=429,
                                        code="TOO_MANY_REQUESTS",
                                        message=(
                                            "Too many failed authentication attempts. "
                                            "Please retry shortly."
                                        ),
                                        request_id=request_id,
                                    )
                                    response.headers["Retry-After"] = retry_after_header
                                    await response(scope, receive, send_with_headers)
                                    return
                                auth_fail_reserved = True
                            try:
                                if header_norm_error is not None:
                                    raise header_norm_error
                                assert auth_headers is not None
                                if policy.requires_async_offload(auth_headers):
                                    principal = await self._authenticate_with_threadpool(
                                        policy=policy,
                                        auth_headers=auth_headers,
                                        path=path,
                                        request_id=request_id,
                                        scope=scope,
                                        receive=receive,
                                        send_with_headers=send_with_headers,
                                    )
                                    if principal is None:
                                        # Server concurrency limit (429), not a client auth failure.
                                        error_code_recorded = True
                                        return
                                else:
                                    principal = policy.authenticate_headers(auth_headers)
                            except GatewayAuthError as exc:
                                if exc.status_code == 401:
                                    auth_fail_keep = True
                                raise
                            finally:
                                if (
                                    auth_fail_reserved
                                    and not auth_fail_keep
                                    and auth_fail_limiter is not None
                                ):
                                    if isinstance(auth_fail_limiter, RedisTokenBucketRateLimiter):
                                        await auth_fail_limiter.refund_async(auth_fail_key)
                                    else:
                                        auth_fail_limiter.refund(auth_fail_key)

                    if is_metrics_request and principal.role != "admin":
                        raise GatewayAuthError(
                            403,
                            "FORBIDDEN_ROLE",
                            "Admin role or dedicated metrics token is required for /metrics.",
                        )
                else:
                    principal = policy.authenticate_headers(headers)
                CURRENT_PRINCIPAL.set(principal)

                raw_query = scope.get("query_string", b"")
                query_str = raw_query.decode("latin-1") if raw_query else ""
                qs_params = parse_qs(query_str, keep_blank_values=True)
                if qs_params.get("caller_scope_filter"):
                    audit_scope_tag = qs_params["caller_scope_filter"][-1].strip() or None
                if method == "PATCH" and _is_project_item_path(path) and not audit_scope_tag:
                    audit_scope_tag = _derive_project_scope_from_code(_extract_project_code(path))

                if policy.mode == "api_key":
                    if "caller_scope_filter" in qs_params:
                        for scope_value in qs_params["caller_scope_filter"]:
                            audit_scope_tag = policy.enforce_scope(principal, scope_value)
                    elif method == "GET" and _is_get_scope_bearing_path(path):
                        discover_vals = qs_params.get("discover")
                        is_project_discover = (
                            path == "/api/v1/projects"
                            and bool(discover_vals)
                            and discover_vals[-1].strip().lower() in _TRUTHY_QUERY_VALUES
                        )
                        if not is_project_discover:
                            audit_scope_tag = policy.enforce_scope(principal, "public")
                    elif method == "DELETE" and _is_document_item_path(path):
                        audit_scope_tag = policy.enforce_scope(principal, "public")

                    is_mcp = path == "/mcp" or path.startswith("/mcp/")
                    if (
                        method == "POST"
                        and not is_mcp
                        and path.startswith(("/api/", "/v1/"))
                    ):
                        media_type = _extract_and_validate_content_type(raw_headers)
                        if _is_json_media_type(media_type):
                            receive_to_use, disconnected = await self._buffer_and_check_json_scope(
                                receive=receive,
                                policy=policy,
                                principal=principal,
                                path=path,
                                scope=scope,
                                enforce_scope=True,
                            )
                            stashed_scope = scope.pop("_polymer_kb_audit_scope_tag", None)
                            if isinstance(stashed_scope, str) and stashed_scope:
                                audit_scope_tag = stashed_scope
                            if disconnected:
                                status_code = 499
                                return
                        elif _is_post_scope_bearing_path(path) and (
                            "caller_scope_filter" not in qs_params
                        ):
                            audit_scope_tag = policy.enforce_scope(principal, "public")
                else:
                    is_mcp = path == "/mcp" or path.startswith("/mcp/")
                    if (
                        method == "POST"
                        and not is_mcp
                        and path.startswith(("/api/", "/v1/"))
                    ):
                        media_type = _extract_and_validate_content_type(raw_headers)
                        if _is_json_media_type(media_type):
                            receive_to_use, disconnected = await self._buffer_and_check_json_scope(
                                receive=receive,
                                policy=None,
                                principal=None,
                                path=path,
                                scope=scope,
                                enforce_scope=False,
                            )
                            stashed_scope = scope.pop("_polymer_kb_audit_scope_tag", None)
                            if (
                                isinstance(stashed_scope, str)
                                and stashed_scope
                                and not audit_scope_tag
                            ):
                                audit_scope_tag = stashed_scope
                            if disconnected:
                                status_code = 499
                                return

            semaphore: asyncio.Semaphore | None = None
            acquired = False
            slot_transferred = False
            slot_released = False
            release_on_loop: Callable[[], None] | None = None
            metrics = self._get_metrics()
            try:
                if _is_rate_limited_path(path, method):
                    limiters_to_check: list[
                        TokenBucketRateLimiter | RedisTokenBucketRateLimiter
                    ] = []
                    if method == "POST" and path == "/api/v1/feedback":
                        fb_limiter = self._get_feedback_rate_limiter()
                        if fb_limiter is not None:
                            limiters_to_check.append(fb_limiter)
                    global_limiter = self._get_rate_limiter()
                    if global_limiter is not None:
                        limiters_to_check.append(global_limiter)
                    if limiters_to_check:
                        if principal is not None and principal.authenticated:
                            rate_key = f"caller:{principal.caller_id}"
                        else:
                            if client_ip is None:
                                client_ip = _resolve_client_ip(
                                    scope, headers, self._get_trusted_proxies()
                                )
                            rate_key = f"ip:{client_ip}"
                        for limiter in limiters_to_check:
                            if isinstance(limiter, RedisTokenBucketRateLimiter):
                                allowed, retry_after_s = await limiter.allow_async(rate_key)
                            else:
                                allowed, retry_after_s = limiter.allow(rate_key)
                            if not allowed:
                                metrics.inc_rate_limited(path)
                                metrics.inc_error("TOO_MANY_REQUESTS")
                                error_code_recorded = True
                                retry_after_header = str(max(1, math.ceil(retry_after_s)))
                                response = error_envelope(
                                    status_code=429,
                                    code="TOO_MANY_REQUESTS",
                                    message="Rate limit exceeded. Please retry shortly.",
                                    request_id=request_id,
                                )
                                response.headers["Retry-After"] = retry_after_header
                                await response(scope, receive_to_use, send_with_headers)
                                return

                if is_heavy_llm_path(path, method):
                    limit = self._get_max_concurrent_llm()
                    if limit > 0:
                        queue_state = self._get_queue_state(limit)
                        semaphore = queue_state.semaphore
                        max_queue_depth = self._get_max_queue_depth(limit)
                        timeout_s = self._get_llm_queue_timeout_s()
                        wait_started = time.perf_counter()
                        need_wait = semaphore.locked() or queue_state.waiters > 0
                        if need_wait and queue_state.waiters >= max_queue_depth:
                            metrics.inc_llm_queue_rejected()
                            metrics.inc_error("RATE_LIMITED")
                            error_code_recorded = True
                            response = error_envelope(
                                status_code=429,
                                code="RATE_LIMITED",
                                message="LLM request queue is full. Please retry shortly.",
                                request_id=request_id,
                            )
                            response.headers["Retry-After"] = "1"
                            await response(scope, receive_to_use, send_with_headers)
                            return

                        if need_wait:
                            queue_state.waiters += 1
                        acquire_task: asyncio.Task[bool] | None = None
                        try:
                            if not need_wait:
                                await semaphore.acquire()
                                acquired = True
                            else:
                                acquire_task = asyncio.create_task(semaphore.acquire())
                                done, _pending = await asyncio.wait(
                                    {acquire_task},
                                    timeout=timeout_s,
                                )
                                if acquire_task in done:
                                    await acquire_task
                                    acquired = True
                                else:
                                    await _cleanup_acquire_task(acquire_task, semaphore)
                                    metrics.inc_llm_queue_rejected()
                                    metrics.inc_error("TOO_MANY_REQUESTS")
                                    error_code_recorded = True
                                    response = error_envelope(
                                        status_code=429,
                                        code="TOO_MANY_REQUESTS",
                                        message="Concurrent request limit reached. Please retry shortly.",
                                        request_id=request_id,
                                    )
                                    response.headers["Retry-After"] = "1"
                                    await response(scope, receive_to_use, send_with_headers)
                                    return
                        except asyncio.CancelledError:
                            if acquire_task is not None and not acquired:
                                await _cleanup_acquire_task(acquire_task, semaphore)
                            raise
                        finally:
                            if need_wait:
                                queue_state.waiters -= 1

                        metrics.observe_llm_queue_wait(time.perf_counter() - wait_started)
                        metrics.inc_llm_active_slots()

                        loop = asyncio.get_running_loop()
                        sem_ref = semaphore
                        release_lock = threading.Lock()

                        def _release_on_loop() -> None:
                            nonlocal slot_released
                            with release_lock:
                                if slot_released:
                                    return
                                slot_released = True
                            metrics.dec_llm_active_slots()
                            sem_ref.release()

                        release_on_loop = _release_on_loop

                        def _claim_llm_slot() -> Callable[[], None]:
                            nonlocal slot_transferred
                            slot_transferred = True

                            def release_from_worker() -> None:
                                try:
                                    loop.call_soon_threadsafe(_release_on_loop)
                                except RuntimeError:
                                    with suppress(RuntimeError):
                                        _release_on_loop()

                            return release_from_worker

                        scope["_polymer_kb_claim_llm_slot"] = _claim_llm_slot

                await self.app(scope, receive_to_use, send_with_headers)
            finally:
                scope.pop("_polymer_kb_claim_llm_slot", None)
                scope.pop("_polymer_kb_audit_scope_tag", None)
                if release_on_loop is not None and acquired and not slot_transferred:
                    release_on_loop()

        except asyncio.CancelledError:
            status_code = 499
            raise
        except GatewayAuthError as exc:
            if response_started:
                raise
            self._get_metrics().inc_error(exc.code)
            error_code_recorded = True
            response = error_envelope(
                status_code=exc.status_code,
                code=exc.code,
                message=exc.message,
                request_id=request_id,
            )
            await response(scope, receive, send_with_headers)
        except Exception as exc:
            _audit_logger.error(
                "Unhandled gateway error request_id=%s method=%s path=%s error=%s",
                request_id,
                method,
                path,
                self._redact_for_log(
                    f"{type(exc).__name__}: {exc}",
                    exempt_request=exempt_request,
                ),
            )
            if response_started:
                raise
            self._get_metrics().inc_error("INTERNAL_ERROR")
            error_code_recorded = True
            response = error_envelope(
                status_code=500,
                code="INTERNAL_ERROR",
                message="Internal server error.",
                request_id=request_id,
            )
            await response(scope, receive, send_with_headers)
        finally:
            duration_s = time.perf_counter() - started_at
            metrics = self._get_metrics()
            _record_http_request_metric(
                metrics,
                method,
                path,
                status_code,
                duration_s,
                is_sse=is_sse_response,
            )
            if status_code >= 400 and not error_code_recorded:
                metrics.inc_error(f"HTTP_{status_code}")
            self._emit_audit(
                exempt_request=exempt_request,
                request_id=request_id,
                principal=principal,
                method=method,
                path=path,
                status_code=status_code,
                started_at=started_at,
                client_ip=client_ip,
                user_agent=user_agent,
                scope_tag=audit_scope_tag,
            )
            CURRENT_PRINCIPAL.reset(principal_token)
            CURRENT_REQUEST_ID.reset(request_id_token)


def install_gateway_middleware(
    app: FastAPI,
    *,
    auth_policy: AuthPolicy | LazyAuthPolicy | Callable[[], AuthPolicy] | None = None,
    cors_origins: Sequence[str] | None = None,
    max_concurrent_llm: int | None = None,
    llm_queue_timeout_s: float | None = None,
    max_queue_depth: int | None = None,
    llm_rate_limit_per_min: int | None = None,
    llm_rate_limit_burst: int | None = None,
    feedback_rate_limit_per_min: int | None = None,
    auth_fail_rate_limit_rpm: int | None = None,
    auth_concurrency_limit: int | None = None,
    auth_acquire_timeout_s: float | None = None,
    trusted_proxies: str | Sequence[str] | None = None,
    probe_token: str | None = None,
    probe_allow_cidrs: str | Sequence[str] | None = None,
    metrics_token: str | None = None,
    redis_url: str | None = None,
    metrics_registry: GatewayMetricsRegistry | None = None,
    audit_log_enabled: bool | None = None,
    audit_log_per_worker: bool | None = None,
    acquire_timeout_s: float | None = None,
) -> None:
    """Attach :class:`GatewayGovernanceMiddleware` to a FastAPI app."""

    validated_auth_timeout = (
        _validate_auth_acquire_timeout_s(auth_acquire_timeout_s)
        if auth_acquire_timeout_s is not None
        else None
    )
    app.add_middleware(
        GatewayGovernanceMiddleware,
        auth_policy=auth_policy,
        cors_origins=cors_origins,
        max_concurrent_llm=max_concurrent_llm,
        llm_queue_timeout_s=llm_queue_timeout_s,
        max_queue_depth=max_queue_depth,
        llm_rate_limit_per_min=llm_rate_limit_per_min,
        llm_rate_limit_burst=llm_rate_limit_burst,
        feedback_rate_limit_per_min=feedback_rate_limit_per_min,
        auth_fail_rate_limit_rpm=auth_fail_rate_limit_rpm,
        auth_concurrency_limit=auth_concurrency_limit,
        auth_acquire_timeout_s=validated_auth_timeout,
        trusted_proxies=trusted_proxies,
        probe_token=probe_token,
        probe_allow_cidrs=probe_allow_cidrs,
        metrics_token=metrics_token,
        redis_url=redis_url,
        metrics_registry=metrics_registry,
        audit_log_enabled=audit_log_enabled,
        audit_log_per_worker=audit_log_per_worker,
        acquire_timeout_s=acquire_timeout_s,
    )


__all__ = [
    "AUDIT_LOGGER_NAME",
    "GatewayGovernanceMiddleware",
    "RedisTokenBucketRateLimiter",
    "TokenBucketRateLimiter",
    "_parse_trusted_proxies",
    "_resolve_client_ip",
    "configure_audit_logger",
    "error_envelope",
    "get_redis_fallback_status",
    "install_gateway_middleware",
    "is_heavy_llm_path",
]
