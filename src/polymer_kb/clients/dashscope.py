"""Aliyun Bailian DashScope client with a temperature lock and disk cache.

PRD §4.2: structured extraction is cached at temperature 0 under
``sha256([content_hash, model_id, prompt_version, schema_version])``.
PRD §3.4: dense vectors are 1024-dimensional. The client never stores the
API key or an ``Authorization`` header, and ``offline_replay_only`` refuses
a miss instead of opening a socket.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import math
import os
import queue
import random
import re
import socket
import tempfile
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import quote

import httpx

from polymer_kb.contracts.egress import (
    ACTIVE_EGRESS_SCOPE,
    enforce_private_egress_policy,
    parse_allowlist_hosts,
)

DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_RERANK_URL = (
    "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
)
DEFAULT_EMBEDDING_MODEL = "text-embedding-v3"
DEFAULT_EMBEDDING_DIMENSIONS = 1024
DEFAULT_RERANK_MODEL = "gte-rerank-v2"

_EXTRACTION_NS = "extraction"
_EMBEDDING_NS = "embedding"
_RERANK_NS = "rerank"
_RECORD_FIELDS = (
    "cache_key",
    "cached_at",
    "model_id",
    "payload",
    "prompt_version",
    "schema_version",
    "temperature",
    "usage",
)
_RERANK_API_FORMATS = frozenset({"dashscope", "openai_compat"})
_RESERVED_CHAT_KEYS = frozenset({"model", "messages", "response_format", "temperature"})
_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "api-key",
        "apikey",
        "authorization",
        "dashscope_api_key",
        "x-api-key",
    }
)
_BEARER_RE = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
_CACHE_KEY_RE = re.compile(r"^[0-9a-f]{64}$")
_CACHE_FILENAME_RE = re.compile(r"^([0-9a-f]{64})\.json$")
_TENANT_PREFIX_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")
_SCOPE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SCOPE_DIR_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

ACTIVE_LLM_CACHE_SCOPE: ContextVar[str | None] = ContextVar(
    "polymer_kb_llm_cache_scope",
    default=None,
)


def get_active_cache_scope() -> str | None:
    """Return the active per-request LLM cache scope, or ``None`` if unset."""

    return ACTIVE_LLM_CACHE_SCOPE.get()


def scope_to_cache_prefix(scope: str) -> str:
    """Deterministically map a tenant/project scope string to a safe directory name."""

    if not isinstance(scope, str):
        raise TypeError("cache scope must be a string")
    if "\x00" in scope:
        raise ValueError("cache scope must not contain NUL bytes")
    cleaned = scope.strip()
    if not cleaned:
        raise ValueError("cache scope must not be empty")
    if cleaned == "public":
        return "scope_public"
    slug = _SCOPE_SLUG_RE.sub("_", cleaned).strip("._-") or "tenant"
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]
    max_slug_len = 64 - len("scope_") - 1 - len(digest)
    slug = slug[:max_slug_len].rstrip("._-") or "t"
    prefix = f"scope_{slug}_{digest}"
    if not _SCOPE_DIR_RE.fullmatch(prefix):
        raise ValueError("generated cache scope prefix failed validation")
    return prefix


@contextmanager
def scoped_llm_cache(scope: str | None) -> Iterator[None]:
    """Bind ``ACTIVE_LLM_CACHE_SCOPE`` for the duration of a request block."""

    if scope is None:
        yield
        return
    if not isinstance(scope, str):
        raise TypeError("cache scope must be a string or None")
    if "\x00" in scope:
        raise ValueError("cache scope must not contain NUL bytes")
    cleaned = scope.strip()
    if not cleaned:
        raise ValueError("cache scope must not be empty")
    scope_to_cache_prefix(cleaned)
    token = ACTIVE_LLM_CACHE_SCOPE.set(cleaned)
    try:
        yield
    finally:
        ACTIVE_LLM_CACHE_SCOPE.reset(token)
_CACHE_IO_LOCK = threading.RLock()
_CACHE_IO_MAX_ATTEMPTS = 5
_CACHE_IO_BASE_DELAY_S = 0.01
_CACHE_IO_MAX_DELAY_S = 0.16
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_RETRY_AFTER_STATUS = frozenset({429, 503})
_RETRY_AFTER_CAP_S = 10.0
DEFAULT_CONNECT_TIMEOUT_S = 5.0
_CANCEL_READ_TIMEOUT_CAP_S = 60.0
STREAM_CONCURRENCY_LIMIT = 32
UNARY_CONCURRENCY_LIMIT = 64
_STREAM_CONCURRENCY_SEMAPHORE = threading.BoundedSemaphore(STREAM_CONCURRENCY_LIMIT)
_UNARY_CONCURRENCY_SEMAPHORE = threading.BoundedSemaphore(UNARY_CONCURRENCY_LIMIT)
_TRANSIENT_HTTPX = (
    httpx.TimeoutException,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
)


class DashScopeError(RuntimeError):
    """Base failure for the DashScope client."""


class DashScopeConfigError(DashScopeError):
    """Live call is blocked because required client configuration is missing."""


class NonZeroTemperatureError(ValueError):
    """Caller asked for a temperature other than exactly 0."""


class CacheMissInOfflineModeError(DashScopeError):
    """Offline replay has no disk record and must not call the network."""


class EmbeddingDimensionError(DashScopeError):
    """A vector length does not match the requested dimension."""


_NON_RETRYABLE_ACCOUNT_ERROR_CODES: tuple[str, ...] = (
    "Arrearage",
    "InvalidApiKey",
    "AccountSuspended",
    "AccessDenied.Unpurchased",
    "QuotaExhausted",
)
_ACCOUNT_ERROR_CODE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\barrearage\b", re.IGNORECASE), "Arrearage"),
    (re.compile(r"\binvalid[_]?api[_]?key\b", re.IGNORECASE), "InvalidApiKey"),
    (re.compile(r"\baccount[_]?suspended\b", re.IGNORECASE), "AccountSuspended"),
    (
        re.compile(r"\baccess[_]?denied\.unpurchased\b", re.IGNORECASE),
        "AccessDenied.Unpurchased",
    ),
    (re.compile(r"\bquota[_]?exhausted\b", re.IGNORECASE), "QuotaExhausted"),
)


def _match_account_error_code(value: str) -> str | None:
    for pattern, canonical in _ACCOUNT_ERROR_CODE_PATTERNS:
        if pattern.search(value):
            return canonical
    return None


def _parse_account_error_code(message: str) -> str | None:
    if not message:
        return None
    brace_start = message.find("{")
    brace_end = message.rfind("}")
    if 0 <= brace_start < brace_end:
        try:
            parsed = json.loads(message[brace_start : brace_end + 1])
        except (TypeError, ValueError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, Mapping):
            candidates: list[str] = []
            top_code = parsed.get("code")
            if isinstance(top_code, str) and top_code.strip():
                candidates.append(top_code.strip())
            nested_error = parsed.get("error")
            if isinstance(nested_error, Mapping):
                nested_code = nested_error.get("code")
                if isinstance(nested_code, str) and nested_code.strip():
                    candidates.append(nested_code.strip())
            # Authoritative JSON error code present: never fall through to scan message prose.
            if candidates:
                for candidate in candidates:
                    matched = _match_account_error_code(candidate)
                    if matched is not None:
                        return matched
                return None
    return _match_account_error_code(message)


class DashScopeHTTPError(DashScopeError):
    """DashScope returned a non-success status. The message is redacted."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        super().__init__(message)

    @property
    def account_error_code(self) -> str | None:
        """Read-only upstream non-retryable account error code, if detected."""

        return _parse_account_error_code(str(self))

    @property
    def is_non_retryable_account_error(self) -> bool:
        """True when the error indicates a non-retryable account/billing/key failure."""

        return self.account_error_code is not None


class DashScopeCircuitOpenError(DashScopeError):
    """Upstream circuit breaker is open; request failed fast without HTTP."""


class DashScopeCancelledError(DashScopeError):
    """Caller cancelled an in-flight or queued DashScope request."""


class DashScopeOverloadError(DashScopeError):
    """Local non-blocking concurrency lane is full; fail fast without queuing."""


@dataclass(frozen=True, slots=True)
class TokenUsageRecord:
    """Single real upstream token-usage observation."""

    model: str
    operation: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached: bool = False


@dataclass
class UsageAccumulator:
    """Per-scope accumulator collecting real upstream token usage."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    calls: int = 0
    by_model: dict[str, dict[str, int]] = field(default_factory=dict)
    records: list[TokenUsageRecord] = field(default_factory=list)

    def add(self, record: TokenUsageRecord) -> None:
        self.prompt_tokens += record.prompt_tokens
        self.completion_tokens += record.completion_tokens
        self.total_tokens += record.total_tokens
        self.calls += 1
        self.records.append(record)
        bucket = self.by_model.setdefault(
            record.model,
            {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "calls": 0,
            },
        )
        bucket["prompt_tokens"] += record.prompt_tokens
        bucket["completion_tokens"] += record.completion_tokens
        bucket["total_tokens"] += record.total_tokens
        bucket["calls"] += 1

    def as_dict(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "calls": self.calls,
        }


_USAGE_OBSERVERS_LOCK = threading.Lock()
_USAGE_OBSERVERS: dict[int, Callable[[TokenUsageRecord], None]] = {}
_USAGE_OBSERVER_SEQ = 0
_ACTIVE_USAGE_STACK: ContextVar[tuple[UsageAccumulator, ...]] = ContextVar(
    "_ACTIVE_USAGE_STACK",
    default=(),
)


def register_usage_observer(callback: Callable[[TokenUsageRecord], None]) -> Callable[[], None]:
    """Register a global thread-safe usage observer and return its unregister handle."""

    global _USAGE_OBSERVER_SEQ
    if not callable(callback):
        raise TypeError("callback must be callable")
    with _USAGE_OBSERVERS_LOCK:
        _USAGE_OBSERVER_SEQ += 1
        token_id = _USAGE_OBSERVER_SEQ
        _USAGE_OBSERVERS[token_id] = callback

    def _unregister() -> None:
        with _USAGE_OBSERVERS_LOCK:
            _USAGE_OBSERVERS.pop(token_id, None)

    return _unregister


@contextmanager
def capture_usage() -> Iterator[UsageAccumulator]:
    """Capture real upstream token usage emitted inside this context (thread/async safe)."""

    acc = UsageAccumulator()
    current = _ACTIVE_USAGE_STACK.get()
    token = _ACTIVE_USAGE_STACK.set((*current, acc))
    try:
        yield acc
    finally:
        _ACTIVE_USAGE_STACK.reset(token)


def _safe_nonneg_int(raw: Any) -> int:
    if isinstance(raw, bool) or raw is None:
        return 0
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, float) and math.isfinite(raw):
        return max(0, int(raw))
    try:
        return max(0, int(str(raw).strip()))
    except (TypeError, ValueError):
        return 0


def _emit_usage_record(
    model: str,
    operation: str,
    usage: Mapping[str, Any] | None,
    *,
    cached: bool = False,
) -> None:
    if not isinstance(usage, Mapping):
        return
    prompt_tokens = _safe_nonneg_int(
        usage.get("prompt_tokens", usage.get("input_tokens", 0))
    )
    completion_tokens = _safe_nonneg_int(
        usage.get("completion_tokens", usage.get("output_tokens", 0))
    )
    raw_total = usage.get("total_tokens")
    total_tokens = (
        _safe_nonneg_int(raw_total)
        if raw_total is not None
        else prompt_tokens + completion_tokens
    )
    if total_tokens == 0 and (prompt_tokens > 0 or completion_tokens > 0):
        total_tokens = prompt_tokens + completion_tokens
    record = TokenUsageRecord(
        model=str(model or ""),
        operation=str(operation or ""),
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cached=bool(cached),
    )
    stack = _ACTIVE_USAGE_STACK.get()
    for acc in stack:
        acc.add(record)
    with _USAGE_OBSERVERS_LOCK:
        observers = list(_USAGE_OBSERVERS.values())
    for observer in observers:
        with suppress(Exception):
            observer(record)


def _is_stream_options_rejected(response: httpx.Response) -> bool:
    if response.status_code != 400:
        return False
    body_text = response.content.decode("utf-8", errors="replace").casefold()
    return "stream_options" in body_text or "include_usage" in body_text


_BREAKERS_LOCK = threading.RLock()
_LIVE_BREAKERS: weakref.WeakSet[UpstreamCircuitBreaker] = weakref.WeakSet()
_SHARED_BREAKERS: dict[str, UpstreamCircuitBreaker] = {}


class UpstreamCircuitBreaker:
    """Thread-safe consecutive-failure circuit breaker for upstream HTTP calls."""

    def __init__(
        self,
        failure_threshold: int = 5,
        reset_timeout_s: float = 30.0,
        *,
        clock: Callable[[], float] | None = None,
        name: str | None = None,
    ) -> None:
        if (
            isinstance(failure_threshold, bool)
            or not isinstance(failure_threshold, int)
            or failure_threshold < 1
        ):
            raise ValueError("failure_threshold must be an integer >= 1")
        if (
            isinstance(reset_timeout_s, bool)
            or not isinstance(reset_timeout_s, (int, float))
            or not math.isfinite(float(reset_timeout_s))
            or float(reset_timeout_s) <= 0
        ):
            raise ValueError("reset_timeout_s must be a positive finite number")
        self._name = name
        self._failure_threshold = failure_threshold
        self._reset_timeout_s = float(reset_timeout_s)
        self._clock = time.monotonic if clock is None else clock
        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._state: Literal["closed", "open", "half_open"] = "closed"
        self._opened_at: float | None = None
        self._half_open_probe_in_flight = False
        self._probe_generation: int = 0
        self._state_epoch: int = 0
        with _BREAKERS_LOCK:
            _LIVE_BREAKERS.add(self)

    @property
    def name(self) -> str | None:
        return self._name

    @property
    def failure_threshold(self) -> int:
        return self._failure_threshold

    @property
    def reset_timeout_s(self) -> float:
        return self._reset_timeout_s

    @property
    def state(self) -> Literal["closed", "open", "half_open"]:
        with self._lock:
            return self._state

    @property
    def consecutive_failures(self) -> int:
        with self._lock:
            return self._consecutive_failures

    @property
    def opened_at(self) -> float | None:
        with self._lock:
            return self._opened_at

    @property
    def probe_generation(self) -> int:
        with self._lock:
            return self._probe_generation

    @property
    def state_epoch(self) -> int:
        with self._lock:
            return self._state_epoch

    def allow_request_with_token(self) -> tuple[bool, int | None]:
        """Authorize a request and return ``(allowed, state_epoch_token)``."""

        with self._lock:
            now = self._clock()
            if self._state == "closed":
                return (True, self._state_epoch)
            if self._state == "open":
                if self._opened_at is not None and (now - self._opened_at) >= self._reset_timeout_s:
                    self._state = "half_open"
                    self._state_epoch += 1
                    self._probe_generation += 1
                    self._half_open_probe_in_flight = True
                    return (True, self._state_epoch)
                return (False, None)
            if not self._half_open_probe_in_flight:
                self._state_epoch += 1
                self._probe_generation += 1
                self._half_open_probe_in_flight = True
                return (True, self._state_epoch)
            return (False, None)

    def allow_request(self) -> bool:
        return self.allow_request_with_token()[0]

    def record_success(self, probe_token: int | None = None) -> None:
        with self._lock:
            if probe_token is not None and probe_token != self._state_epoch:
                return
            prev_state = self._state
            self._consecutive_failures = 0
            self._state = "closed"
            self._opened_at = None
            self._half_open_probe_in_flight = False
            if prev_state != "closed":
                self._state_epoch += 1

    def record_failure(self, probe_token: int | None = None) -> None:
        with self._lock:
            now = self._clock()
            if probe_token is not None and probe_token != self._state_epoch:
                return
            self._consecutive_failures += 1
            if (
                self._state == "half_open"
                or self._consecutive_failures >= self._failure_threshold
            ):
                prev_state = self._state
                self._state = "open"
                self._opened_at = now
                self._half_open_probe_in_flight = False
                if prev_state != "open":
                    self._state_epoch += 1

    def release_probe(self, probe_token: int | None = None) -> None:
        """Release a half-open probe slot when a call did not hit upstream outcome."""
        with self._lock:
            if probe_token is not None and probe_token != self._state_epoch:
                return
            if self._state == "half_open":
                self._half_open_probe_in_flight = False


def get_shared_circuit_breaker(
    key: str,
    *,
    failure_threshold: int = 5,
    reset_timeout_s: float = 30.0,
) -> UpstreamCircuitBreaker:
    """Return a process-wide shared circuit breaker keyed by ``key``."""

    normalized = str(key or "").strip() or "default"
    with _BREAKERS_LOCK:
        existing = _SHARED_BREAKERS.get(normalized)
        if existing is not None:
            return existing
        breaker = UpstreamCircuitBreaker(
            failure_threshold=failure_threshold,
            reset_timeout_s=reset_timeout_s,
            name=normalized,
        )
        _SHARED_BREAKERS[normalized] = breaker
        return breaker


def get_circuit_breaker_snapshots() -> list[dict[str, Any]]:
    """Return point-in-time health snapshots for all live circuit breakers."""

    with _BREAKERS_LOCK:
        breakers = list(_LIVE_BREAKERS)
    snapshots = [
        {
            "name": b.name or "unnamed",
            "state": b.state,
            "consecutive_failures": b.consecutive_failures,
        }
        for b in breakers
    ]
    snapshots.sort(key=lambda item: (item["name"], item["state"]))
    return snapshots


def reset_shared_circuit_breakers() -> None:
    """Reset and clear all registered shared circuit breakers (useful in tests)."""

    with _BREAKERS_LOCK:
        breakers = list(_SHARED_BREAKERS.values())
        _SHARED_BREAKERS.clear()
    for breaker in breakers:
        breaker.record_success()


def _normalize_tenant_prefix(tenant_prefix: str) -> str:
    if not isinstance(tenant_prefix, str):
        raise TypeError("tenant_prefix must be a string")
    raw = tenant_prefix.strip()
    if not raw:
        return ""
    if raw in {".", ".."} or ".." in raw or "/" in raw or "\\" in raw:
        raise ValueError("tenant_prefix must not contain path traversal characters")
    if not _TENANT_PREFIX_RE.fullmatch(raw):
        raise ValueError("tenant_prefix must match ^[A-Za-z0-9._-]{1,48}$")
    return raw


def gc_llm_cache(
    cache_dir: Path | str,
    *,
    max_mb: int = 500,
    ttl_days: int = 30,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Evict expired and oldest LLM cache JSON files safely under ``cache_dir``.

    Strictly skips symlinks and any resolved path escaping ``cache_dir``.
    1. Deletes files older than ``ttl_days`` (by ``mtime``).
    2. If remaining bytes exceed ``max_mb * 1024 * 1024``, deletes oldest
       ``mtime`` files until total size is ``<= max_bytes``.
    3. Removes empty leaf shard directories without deleting ``cache_dir``.
    """

    if isinstance(max_mb, bool) or not isinstance(max_mb, int) or max_mb < 0:
        raise ValueError("max_mb must be an integer >= 0")
    if isinstance(ttl_days, bool) or not isinstance(ttl_days, int) or ttl_days < 0:
        raise ValueError("ttl_days must be an integer >= 0")

    base_path = Path(cache_dir)
    if not base_path.exists():
        return {
            "scanned_files": 0,
            "scanned_bytes": 0,
            "expired_files": 0,
            "evicted_files": 0,
            "deleted_files": 0,
            "freed_bytes": 0,
            "remaining_files": 0,
            "remaining_bytes": 0,
            "dry_run": bool(dry_run),
        }

    root = base_path.resolve()
    entries: list[tuple[Path, int, float]] = []
    scanned_bytes = 0

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current_dir = Path(dirpath)
        safe_dirnames: list[str] = []
        for dname in dirnames:
            child = current_dir / dname
            if child.is_symlink():
                continue
            try:
                resolved_child = child.resolve(strict=True)
            except OSError:
                continue
            if resolved_child.is_relative_to(root):
                safe_dirnames.append(dname)
        dirnames[:] = safe_dirnames

        for fname in filenames:
            if not fname.endswith(".json"):
                continue
            entry_path = current_dir / fname
            if entry_path.is_symlink():
                continue
            try:
                resolved_file = entry_path.resolve(strict=True)
            except OSError:
                continue
            if not resolved_file.is_relative_to(root):
                continue
            try:
                st = entry_path.stat()
            except OSError:
                continue
            entries.append((entry_path, st.st_size, st.st_mtime))
            scanned_bytes += st.st_size

    scanned_files = len(entries)
    ttl_cutoff = time.time() - (ttl_days * 86400.0)
    max_bytes = max_mb * 1024 * 1024

    to_delete: list[tuple[Path, int, float]] = []
    remaining: list[tuple[Path, int, float]] = []
    for item in entries:
        if item[2] < ttl_cutoff:
            to_delete.append(item)
        else:
            remaining.append(item)
    expired_files = len(to_delete)

    remaining_bytes = sum(size for _, size, _ in remaining)
    evicted_files = 0
    if remaining_bytes > max_bytes:
        remaining.sort(key=lambda item: (item[2], str(item[0])))
        kept: list[tuple[Path, int, float]] = []
        for item in remaining:
            if remaining_bytes > max_bytes:
                to_delete.append(item)
                remaining_bytes -= item[1]
                evicted_files += 1
            else:
                kept.append(item)
        remaining = kept

    deleted_files = 0
    freed_bytes = 0
    if dry_run:
        deleted_files = len(to_delete)
        freed_bytes = sum(size for _, size, _ in to_delete)
    else:
        for file_path, file_size, _mtime in to_delete:
            try:
                file_path.unlink()
                deleted_files += 1
                freed_bytes += file_size
            except OSError:
                continue
        for dirpath, _dirnames, _filenames in os.walk(root, topdown=False, followlinks=False):
            current_dir = Path(dirpath)
            if current_dir == root or current_dir.is_symlink():
                continue
            try:
                resolved_dir = current_dir.resolve(strict=True)
            except OSError:
                continue
            if not resolved_dir.is_relative_to(root):
                continue
            with suppress(OSError):
                current_dir.rmdir()

    final_remaining_files = scanned_files - deleted_files
    final_remaining_bytes = max(0, scanned_bytes - freed_bytes)
    return {
        "scanned_files": scanned_files,
        "scanned_bytes": scanned_bytes,
        "expired_files": expired_files,
        "evicted_files": evicted_files,
        "deleted_files": deleted_files,
        "freed_bytes": freed_bytes,
        "remaining_files": final_remaining_files,
        "remaining_bytes": final_remaining_bytes,
        "dry_run": bool(dry_run),
    }


@dataclass(slots=True)
class CacheMigrateReport:
    """Summary of migrating legacy flat ``<ns>/<hash>.json`` files to 2-level shards."""

    scanned_files: int = 0
    migrated_files: int = 0
    deduplicated_files: int = 0
    skipped_files: int = 0
    errors: list[str] = field(default_factory=list)
    dry_run: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "scanned_files": self.scanned_files,
            "migrated_files": self.migrated_files,
            "deduplicated_files": self.deduplicated_files,
            "skipped_files": self.skipped_files,
            "errors": list(self.errors),
            "dry_run": bool(self.dry_run),
        }


def migrate_llm_cache_to_sharded(
    cache_dir: Path | str,
    *,
    dry_run: bool = False,
) -> CacheMigrateReport:
    """Atomically migrate legacy flat ``<ns>/<sha256>.json`` files to ``<ns>/aa/bb/<sha256>.json``.

    Ignores non-hex temp files, symlinks, paths escaping ``cache_dir``, and
    already-sharded ``xx/yy/`` subdirectories. Deduplicates by removing the flat
    copy when the sharded destination already exists.
    """

    report = CacheMigrateReport(dry_run=bool(dry_run))
    base_path = Path(cache_dir)
    if not base_path.exists():
        return report
    root = base_path.resolve()
    namespaces = (_EXTRACTION_NS, _EMBEDDING_NS, _RERANK_NS)
    ns_dirs: list[Path] = []
    for ns in namespaces:
        candidate = root / ns
        if candidate.is_dir() and not candidate.is_symlink():
            try:
                if candidate.resolve(strict=True).is_relative_to(root):
                    ns_dirs.append(candidate)
            except OSError:
                continue
    # Also scan direct tenant subdirectories (<root>/<tenant>/<ns>).
    try:
        top_entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        report.errors.append(f"iterdir {root}: {exc}")
        return report
    for top in top_entries:
        if top.name in namespaces or top.is_symlink() or not top.is_dir():
            continue
        if not _TENANT_PREFIX_RE.fullmatch(top.name):
            continue
        try:
            resolved_top = top.resolve(strict=True)
        except OSError:
            continue
        if not resolved_top.is_relative_to(root):
            continue
        for ns in namespaces:
            candidate = top / ns
            if candidate.is_dir() and not candidate.is_symlink():
                try:
                    if candidate.resolve(strict=True).is_relative_to(root):
                        ns_dirs.append(candidate)
                except OSError:
                    continue

    for ns_dir in ns_dirs:
        try:
            entries = sorted(ns_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            report.errors.append(f"iterdir {ns_dir}: {exc}")
            continue
        for entry in entries:
            if entry.is_dir() or entry.is_symlink():
                continue
            match = _CACHE_FILENAME_RE.fullmatch(entry.name)
            if match is None:
                report.skipped_files += 1
                continue
            try:
                resolved_src = entry.resolve(strict=True)
            except OSError:
                report.skipped_files += 1
                continue
            if not resolved_src.is_relative_to(root):
                report.skipped_files += 1
                continue
            report.scanned_files += 1
            key = match.group(1)
            target = ns_dir / key[:2] / key[2:4] / f"{key}.json"
            try:
                if target.is_symlink():
                    report.skipped_files += 1
                    continue
                resolved_target = target.resolve(strict=False)
                if not resolved_target.is_relative_to(root):
                    report.skipped_files += 1
                    continue
            except OSError as exc:
                report.errors.append(f"{entry}: {exc}")
                continue
            if target.exists():
                report.deduplicated_files += 1
                if not dry_run:
                    try:
                        with _CACHE_IO_LOCK:
                            entry.unlink(missing_ok=True)
                    except OSError as exc:
                        report.errors.append(f"unlink {entry}: {exc}")
                continue
            report.migrated_files += 1
            if not dry_run:
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    for attempt in range(_CACHE_IO_MAX_ATTEMPTS):
                        try:
                            with _CACHE_IO_LOCK:
                                os.replace(entry, target)
                            break
                        except PermissionError:
                            if attempt >= _CACHE_IO_MAX_ATTEMPTS - 1:
                                raise
                            time.sleep(_cache_io_delay(attempt))
                except OSError as exc:
                    report.errors.append(f"move {entry} -> {target}: {exc}")
    return report


@dataclass(frozen=True, slots=True)
class ExtractionResponse:
    """One structured-extraction result, either fresh or read from disk."""

    cache_key: str
    model_id: str
    prompt_version: str
    schema_version: str
    content: str
    parsed_json: Any
    usage: dict[str, Any] | None
    from_cache: bool


@dataclass(frozen=True, slots=True)
class EmbeddingResponse:
    """Vectors aligned to the original ``texts`` order."""

    vectors: list[list[float]]
    model_id: str
    dimensions: int
    cache_hits: int
    cache_misses: int


@dataclass(frozen=True, slots=True)
class RerankItem:
    """One reranked document. ``index`` refers to the request document list."""

    index: int
    relevance_score: float
    document: str | None = None


@dataclass(frozen=True, slots=True)
class RerankResponse:
    """Rerank results sorted by descending ``relevance_score``."""

    results: list[RerankItem]
    model_id: str
    from_cache: bool


def compute_extraction_cache_key(
    content_hash: str,
    model_id: str,
    prompt_version: str,
    schema_version: str,
    *,
    enable_thinking: bool | None = None,
) -> str:
    """Return the PRD §4.2 key for one structured extraction.

    The digest is SHA-256 of a four-element JSON array
    ``[content_hash, model_id, prompt_version, schema_version]``. Message
    text is not part of the key; callers fold that identity into
    ``content_hash``. Any one of the four values changes the digest.
    Explicit ``enable_thinking`` is folded in only when provided (not
    ``None``) so existing PRD §4.2 cache keys (including calls passing
    ``extra_body``) remain 100% unchanged.
    """

    base: list[Any] = [content_hash, model_id, prompt_version, schema_version]
    if enable_thinking is not None:
        return _sha256_json([*base, {"enable_thinking": enable_thinking}], sort_keys=True)
    return _sha256_json(base)


def compute_embedding_cache_key(text: str, model_id: str, dimensions: int) -> str:
    """Return the disk key for one embedding input."""

    return _sha256_json([text, model_id, dimensions])


def compute_rerank_cache_key(
    query: str,
    documents: Sequence[str],
    model_id: str,
    top_n: int | None,
    *,
    instruct: str | None = None,
    rerank_api_format: str = "dashscope",
) -> str:
    """Return the disk key for one rerank request.

    Document order is significant because result indexes point into that
    list. ``top_n`` is part of the key so a shorter cutoff cannot reuse a
    longer response. ``instruct`` is folded in only when not ``None``, and
    ``rerank_api_format`` is folded in only when not ``"dashscope"``.
    """

    base: list[Any] = [query, list(documents), model_id, top_n]
    if instruct is not None:
        base.append(instruct)
    if rerank_api_format != "dashscope":
        base.append({"rerank_api_format": rerank_api_format})
    return _sha256_json(base)


def _sha256_json(value: Any, *, sort_keys: bool = False) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=sort_keys,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _require_zero_temperature(temperature: object) -> None:
    if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
        raise NonZeroTemperatureError("temperature must be exactly 0")
    if temperature != 0:
        raise NonZeroTemperatureError("temperature must be exactly 0")


class CancelableSettlement:
    """Atomic one-shot settlement coordinator between caller timeout and worker."""

    def __init__(
        self,
        cancel_event: threading.Event | None = None,
        *,
        require_bound_token: bool = False,
    ) -> None:
        if cancel_event is not None and not isinstance(cancel_event, threading.Event):
            raise TypeError("cancel_event must be a threading.Event or None")
        self.cancel_event = threading.Event() if cancel_event is None else cancel_event
        self._lock = threading.Lock()
        self._settled = False
        self._probe_token: int | None = None
        self._probe_token_bound = False
        self._require_bound_token = bool(require_bound_token)

    @property
    def settled(self) -> bool:
        with self._lock:
            return self._settled

    @property
    def probe_token_bound(self) -> bool:
        with self._lock:
            return self._probe_token_bound

    def bind_probe_token(self, probe_token: int | None) -> None:
        """Bind the circuit-breaker epoch token owned by this settlement."""

        with self._lock:
            self._probe_token = probe_token
            self._probe_token_bound = True

    def settle_timeout(self, breaker: UpstreamCircuitBreaker) -> bool:
        """Signal cancel and record one failure iff not already settled."""

        with self._lock:
            self.cancel_event.set()
            if self._settled:
                return False
            self._settled = True
            if not self._probe_token_bound:
                if self._require_bound_token:
                    return True
                breaker.record_failure(None)
            else:
                breaker.record_failure(self._probe_token)
            return True

    def settle_success(self, breaker: UpstreamCircuitBreaker) -> bool:
        """Record success iff not settled/cancelled; otherwise release probe."""

        with self._lock:
            if not self._probe_token_bound:
                if self._require_bound_token:
                    if self._settled or self.cancel_event.is_set():
                        return False
                    self._settled = True
                    return True
                tok: int | None = None
            else:
                tok = self._probe_token
            if self._settled or self.cancel_event.is_set():
                if not self._probe_token_bound or tok is not None:
                    breaker.release_probe(tok)
                return False
            self._settled = True
            breaker.record_success(tok)
            return True

    def settle_failure(self, breaker: UpstreamCircuitBreaker) -> bool:
        """Record failure iff not settled/cancelled; otherwise release probe."""

        with self._lock:
            if not self._probe_token_bound:
                if self._require_bound_token:
                    if self._settled or self.cancel_event.is_set():
                        return False
                    self._settled = True
                    return True
                tok: int | None = None
            else:
                tok = self._probe_token
            if self._settled or self.cancel_event.is_set():
                if not self._probe_token_bound or tok is not None:
                    breaker.release_probe(tok)
                return False
            self._settled = True
            breaker.record_failure(tok)
            return True

    def release_probe(self, breaker: UpstreamCircuitBreaker) -> None:
        """Release a half-open probe slot under the settlement lock."""

        with self._lock:
            if self._settled:
                return
            if not self._probe_token_bound and self._require_bound_token:
                return
            if self._probe_token_bound and self._probe_token is None:
                return
            breaker.release_probe(self._probe_token if self._probe_token_bound else None)


def _validate_circuit_breaker(
    circuit_breaker: UpstreamCircuitBreaker | None,
) -> UpstreamCircuitBreaker | None:
    if circuit_breaker is not None and not isinstance(circuit_breaker, UpstreamCircuitBreaker):
        raise TypeError("circuit_breaker must be an UpstreamCircuitBreaker or None")
    return circuit_breaker


def _resolve_settlement_and_cancel(
    cancel_event: threading.Event | None,
    settlement: CancelableSettlement | None,
) -> tuple[threading.Event | None, CancelableSettlement | None]:
    if settlement is None:
        return cancel_event, None
    if not isinstance(settlement, CancelableSettlement):
        raise TypeError("settlement must be a CancelableSettlement or None")
    if cancel_event is not None and cancel_event is not settlement.cancel_event:
        raise ValueError(
            "cancel_event must match settlement.cancel_event when both are provided"
        )
    return settlement.cancel_event, settlement


def _validate_enable_thinking(
    enable_thinking: bool | None,
    extra: Mapping[str, Any],
) -> None:
    if enable_thinking is None:
        return
    if not isinstance(enable_thinking, bool):
        raise TypeError("enable_thinking must be a boolean or None")
    if "enable_thinking" in extra:
        extra_val = extra["enable_thinking"]
        if not isinstance(extra_val, bool) or extra_val != enable_thinking:
            raise ValueError(
                "conflicting enable_thinking values between parameter and extra_body"
            )


def _bounded_cancel_timeout(timeout: Any) -> httpx.Timeout:
    """Keep explicit timeout overrides while tightening default connect timeout."""

    if isinstance(timeout, httpx.Timeout):
        read = timeout.read
        if read is None or read > _CANCEL_READ_TIMEOUT_CAP_S:
            read = _CANCEL_READ_TIMEOUT_CAP_S
        return httpx.Timeout(
            connect=timeout.connect,
            read=read,
            write=timeout.write,
            pool=timeout.pool,
        )
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
        val = float(timeout)
        connect = min(val, DEFAULT_CONNECT_TIMEOUT_S)
        read = min(val, _CANCEL_READ_TIMEOUT_CAP_S)
        return httpx.Timeout(connect=connect, read=read, write=val, pool=val)
    return httpx.Timeout(
        connect=DEFAULT_CONNECT_TIMEOUT_S,
        read=_CANCEL_READ_TIMEOUT_CAP_S,
        write=30.0,
        pool=15.0,
    )


def _shutdown_response_socket(response: Any) -> None:
    """Wake a blocked reader via OS-level ``socket.shutdown(SHUT_RDWR)``.

    Never touches ``httpcore`` pool state or calls ``self._client.close()``;
    the worker thread exits ``with self._client.stream(...)`` itself and
    discards the closed connection cleanly.
    """

    if response is None:
        return
    candidates: list[Any] = []
    extensions = getattr(response, "extensions", None)
    if isinstance(extensions, Mapping):
        net_stream = extensions.get("network_stream")
        if net_stream is not None:
            candidates.append(net_stream)
    stream = getattr(response, "stream", None)
    if stream is not None:
        hc_stream = getattr(stream, "_httpcore_stream", None)
        conn = getattr(hc_stream, "_connection", None)
        net_stream = getattr(conn, "_network_stream", None)
        if net_stream is not None:
            candidates.append(net_stream)
        direct_net = getattr(hc_stream, "_network_stream", None)
        if direct_net is not None:
            candidates.append(direct_net)

    for net in candidates:
        sock: Any = None
        get_extra = getattr(net, "get_extra_info", None)
        if callable(get_extra):
            with suppress(Exception):
                sock = get_extra("socket")
        if sock is None:
            sock = getattr(net, "_sock", None)
        if isinstance(sock, socket.socket):
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            return


def _retry_after_delay(response: httpx.Response) -> float | None:
    """Return a numeric Retry-After delay capped at 10 seconds."""

    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return min(value, _RETRY_AFTER_CAP_S)


def _redact_text(text: str, secret: str) -> str:
    redacted = text
    if secret:
        redacted = redacted.replace(secret, "[REDACTED]")
        encoded = quote(secret, safe="")
        if encoded and encoded != secret:
            redacted = redacted.replace(encoded, "[REDACTED]")
    return _BEARER_RE.sub("Bearer [REDACTED]", redacted)


def _scrub(value: Any, secret: str) -> Any:
    if isinstance(value, str):
        return _redact_text(value, secret)
    if isinstance(value, list):
        return [_scrub(item, secret) for item in value]
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in _SENSITIVE_KEYS:
                continue
            cleaned[str(key)] = _scrub(item, secret)
        return cleaned
    return value


def _cache_io_delay(attempt: int) -> float:
    base = min(_CACHE_IO_MAX_DELAY_S, _CACHE_IO_BASE_DELAY_S * (2**attempt))
    return min(_CACHE_IO_MAX_DELAY_S, base + random.uniform(0.0, base * 0.25))


def _atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` via a same-directory temp file and ``os.replace``.

    The temporary file sits next to the destination so the replace stays on
    one volume and a crash cannot leave a half-written cache record in place.
    Avoids hot-path ``fsync`` so concurrent readers stay fast; guards only
    the ``os.replace`` step with ``_CACHE_IO_LOCK`` and retries transient
    ``PermissionError`` failures (Windows sharing violations) without holding
    the lock during backoff sleeps.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
        for attempt in range(_CACHE_IO_MAX_ATTEMPTS):
            try:
                with _CACHE_IO_LOCK:
                    os.replace(tmp_path, path)
                break
            except PermissionError:
                if attempt >= _CACHE_IO_MAX_ATTEMPTS - 1:
                    raise
                time.sleep(_cache_io_delay(attempt))
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _record(
    *,
    cache_key: str,
    model_id: str,
    prompt_version: str,
    schema_version: str,
    payload: dict[str, Any],
    usage: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "cache_key": cache_key,
        "model_id": model_id,
        "prompt_version": prompt_version,
        "schema_version": schema_version,
        "temperature": 0,
        "payload": payload,
        "usage": usage,
        "cached_at": datetime.now(UTC).isoformat(),
    }


def _parse_json_text(content: str) -> Any | None:
    stripped = content.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


def _usage(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    if "usage" not in payload or payload["usage"] is None:
        return None
    usage = payload["usage"]
    if not isinstance(usage, dict):
        raise DashScopeError("DashScope usage must be an object")
    return dict(usage)


def _chat_message(payload: Mapping[str, Any]) -> tuple[str, Any]:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise DashScopeError("DashScope response missing choices")
    first = choices[0]
    if not isinstance(first, dict):
        raise DashScopeError("DashScope response missing choices")
    message = first.get("message")
    if not isinstance(message, dict):
        raise DashScopeError("DashScope response missing message content")
    raw = message.get("content")
    if raw is None:
        return "", None
    if isinstance(raw, str):
        return raw, _parse_json_text(raw)
    if isinstance(raw, (dict, list)):
        content = json.dumps(
            raw,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        return content, raw
    raise DashScopeError("DashScope message content is not text")


def _chat_body(
    model_id: str,
    messages: Sequence[Mapping[str, Any]],
    response_format: Mapping[str, Any] | None,
    extra: Mapping[str, Any],
    *,
    enable_thinking: bool | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {}
    for key, value in extra.items():
        lowered = str(key).lower()
        if lowered in _SENSITIVE_KEYS or lowered in _RESERVED_CHAT_KEYS:
            continue
        body[str(key)] = value
    if enable_thinking is not None:
        body["enable_thinking"] = enable_thinking
    body["model"] = model_id
    body["messages"] = [dict(message) for message in messages]
    if response_format is not None:
        body["response_format"] = dict(response_format)
    body["temperature"] = 0
    return body


def _as_text_list(values: Sequence[str], name: str) -> list[str]:
    if isinstance(values, str):
        raise TypeError(f"{name} must be a sequence of strings, not a single string")
    return list(values)


def _finite_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DashScopeError(f"DashScope {label} is not a number")
    number = float(value)
    if not math.isfinite(number):
        raise DashScopeError(f"DashScope {label} is not finite")
    return number


def _require_dimensions(vector: Sequence[float], dimensions: int) -> None:
    if len(vector) != dimensions:
        raise EmbeddingDimensionError(
            f"embedding length {len(vector)} does not match dimensions {dimensions}"
        )


def _as_vector(raw: Any) -> list[float]:
    if not isinstance(raw, list):
        raise DashScopeError("DashScope embedding vector is not a list")
    return [_finite_float(item, "embedding value") for item in raw]


def _embedding_rows(payload: Mapping[str, Any]) -> list[tuple[int | None, list[float]]]:
    raw_items: list[Any] | None = None
    index_names: tuple[str, ...] = ("index",)
    data = payload.get("data")
    if isinstance(data, list):
        raw_items = data
    else:
        output = payload.get("output")
        if isinstance(output, dict) and isinstance(output.get("embeddings"), list):
            raw_items = output["embeddings"]
            index_names = ("text_index", "index")
    if raw_items is None:
        raise DashScopeError("DashScope embedding response missing vectors")
    rows: list[tuple[int | None, list[float]]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            raise DashScopeError("DashScope embedding item is not an object")
        index: int | None = None
        for name in index_names:
            candidate = item.get(name)
            if isinstance(candidate, int) and not isinstance(candidate, bool):
                index = candidate
                break
        rows.append((index, _as_vector(item.get("embedding"))))
    return rows


def _align_embeddings(
    rows: Sequence[tuple[int | None, list[float]]],
    expected: int,
) -> list[list[float]]:
    if len(rows) != expected:
        raise DashScopeError(
            "DashScope embedding response count does not match the request"
        )
    if any(index is None for index, _vector in rows):
        if any(index is not None for index, _vector in rows):
            raise DashScopeError("DashScope embedding response has an invalid index")
        return [vector for _index, vector in rows]
    ordered: list[list[float] | None] = [None] * expected
    seen: set[int] = set()
    for index, vector in rows:
        if index is None or index < 0 or index >= expected or index in seen:
            raise DashScopeError("DashScope embedding response has an invalid index")
        seen.add(index)
        ordered[index] = vector
    if any(vector is None for vector in ordered):
        raise DashScopeError("DashScope embedding response did not cover every input")
    return [vector for vector in ordered if vector is not None]


def _rerank_document(raw: Any) -> str | None:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        text = raw.get("text")
        if isinstance(text, str):
            return text
    return None


def _rerank_rows(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    output = payload.get("output")
    raw: Any = None
    if isinstance(output, dict) and isinstance(output.get("results"), list):
        raw = output["results"]
    elif isinstance(payload.get("results"), list):
        raw = payload["results"]
    elif isinstance(payload.get("data"), list):
        raw = payload["data"]
    if not isinstance(raw, list):
        raise DashScopeError("DashScope rerank response missing results")
    rows: list[Mapping[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise DashScopeError("DashScope rerank result is not an object")
        rows.append(item)
    return rows


def _parse_rerank(
    payload: Mapping[str, Any],
    documents: Sequence[str],
) -> list[RerankItem]:
    items: list[RerankItem] = []
    for item in _rerank_rows(payload):
        index_raw = item.get("index")
        if isinstance(index_raw, bool) or not isinstance(index_raw, int):
            raise DashScopeError("DashScope rerank result missing index")
        if index_raw < 0 or index_raw >= len(documents):
            raise DashScopeError(
                f"DashScope rerank result index {index_raw} out of range for "
                f"{len(documents)} documents"
            )
        document = _rerank_document(item.get("document"))
        if document is None:
            document = documents[index_raw]
        score_raw = item.get("relevance_score")
        if score_raw is None:
            score_raw = item.get("score")
        items.append(
            RerankItem(
                index=index_raw,
                relevance_score=_finite_float(
                    score_raw,
                    "relevance_score",
                ),
                document=document,
            )
        )
    items.sort(key=lambda row: (-row.relevance_score, row.index))
    return items


def _item_dict(item: RerankItem) -> dict[str, Any]:
    return {
        "index": item.index,
        "relevance_score": item.relevance_score,
        "document": item.document,
    }


def _require_record(data: Mapping[str, Any], cache_key: str) -> None:
    missing = [field for field in _RECORD_FIELDS if field not in data]
    if missing:
        raise DashScopeError(f"corrupt cache file {cache_key}.json")
    if data.get("cache_key") != cache_key:
        raise DashScopeError(f"corrupt cache file {cache_key}.json")
    temperature = data.get("temperature")
    if isinstance(temperature, bool) or temperature != 0:
        raise DashScopeError(f"corrupt cache file {cache_key}.json")


def _extraction_from_record(
    record: Mapping[str, Any],
    *,
    from_cache: bool,
) -> ExtractionResponse:
    payload = record.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("content"), str):
        raise DashScopeError("corrupt extraction cache payload")
    usage = record.get("usage")
    if usage is not None and not isinstance(usage, dict):
        raise DashScopeError("corrupt extraction cache usage")
    return ExtractionResponse(
        cache_key=str(record["cache_key"]),
        model_id=str(record["model_id"]),
        prompt_version=str(record["prompt_version"]),
        schema_version=str(record["schema_version"]),
        content=payload["content"],
        parsed_json=payload.get("parsed_json"),
        usage=dict(usage) if isinstance(usage, dict) else None,
        from_cache=from_cache,
    )


def _vector_from_payload(payload: Mapping[str, Any], dimensions: int) -> list[float]:
    if payload.get("dimensions") != dimensions:
        raise EmbeddingDimensionError(
            f"cached embedding dimensions do not match {dimensions}"
        )
    vector = _as_vector(payload.get("vector"))
    _require_dimensions(vector, dimensions)
    return vector


def _rerank_from_record(record: Mapping[str, Any], *, from_cache: bool) -> RerankResponse:
    payload = record.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise DashScopeError("corrupt rerank cache payload")
    items: list[RerankItem] = []
    for item in payload["results"]:
        if not isinstance(item, dict):
            raise DashScopeError("corrupt rerank cache payload")
        index = item.get("index")
        if isinstance(index, bool) or not isinstance(index, int):
            raise DashScopeError("corrupt rerank cache payload")
        document = item.get("document")
        if document is not None and not isinstance(document, str):
            raise DashScopeError("corrupt rerank cache payload")
        items.append(
            RerankItem(
                index=index,
                relevance_score=_finite_float(item.get("relevance_score"), "relevance_score"),
                document=document,
            )
        )
    items.sort(key=lambda row: (-row.relevance_score, row.index))
    return RerankResponse(
        results=items,
        model_id=str(record["model_id"]),
        from_cache=from_cache,
    )


class DashScopeClient:
    """Synchronous DashScope client with deterministic disk replay.

    Pass ``transport`` or ``http_client`` for tests. The owned client is
    closed by :meth:`close` and by the context manager. An injected client
    stays open. ``offline_replay_only`` serves warm cache files and raises
    :class:`CacheMissInOfflineModeError` on a miss without calling HTTP.
    """

    def __init__(
        self,
        cache_dir: str | os.PathLike[str],
        *,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        rerank_url: str = DEFAULT_RERANK_URL,
        rerank_api_format: str = "dashscope",
        allow_empty_api_key: bool = False,
        offline_replay_only: bool = False,
        transport: httpx.BaseTransport | None = None,
        http_client: httpx.Client | None = None,
        timeout: float = 180.0,
        max_retries: int = 3,
        retry_backoff_s: float = 0.5,
        sleep_fn: Callable[[float], None] | None = None,
        trust_env: bool = True,
        embed_lru_max_size: int = 2048,
        tenant_prefix: str = "",
        sharded_cache: bool = True,
        circuit_breaker: UpstreamCircuitBreaker | None = None,
        circuit_breaker_threshold: int = 5,
        circuit_breaker_reset_s: float = 30.0,
        share_circuit_breaker: bool = False,
        circuit_breaker_name: str | None = None,
        scope_tag: str | None = None,
        private_egress_policy: str | None = None,
        private_egress_allowlist_hosts: Sequence[str] | str = (),
        deployment_profile: str | None = None,
    ) -> None:
        if scope_tag is not None and not isinstance(scope_tag, str):
            raise TypeError("scope_tag must be a string or None")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
            raise ValueError("max_retries must be an integer >= 0")
        if (
            isinstance(embed_lru_max_size, bool)
            or not isinstance(embed_lru_max_size, int)
            or embed_lru_max_size < 0
        ):
            raise ValueError("embed_lru_max_size must be an integer >= 0")
        if (
            isinstance(retry_backoff_s, bool)
            or not isinstance(retry_backoff_s, (int, float))
            or not math.isfinite(float(retry_backoff_s))
            or retry_backoff_s < 0
        ):
            raise ValueError("retry_backoff_s must be a number >= 0")
        if http_client is not None and transport is not None:
            raise DashScopeConfigError("pass only one of http_client or transport")
        if not str(base_url).strip():
            raise DashScopeConfigError("dashscope base_url is required")
        if not str(rerank_url).strip():
            raise DashScopeConfigError("dashscope rerank_url is required")
        normalized_rerank_format = str(rerank_api_format).strip().lower()
        if normalized_rerank_format not in _RERANK_API_FORMATS:
            raise ValueError(
                f"rerank_api_format must be one of {sorted(_RERANK_API_FORMATS)}, "
                f"got {rerank_api_format!r}"
            )
        self._tenant_prefix = _normalize_tenant_prefix(tenant_prefix)
        self._scope_tag = (
            scope_tag.strip() if isinstance(scope_tag, str) and scope_tag.strip() else None
        )
        self._private_egress_policy = private_egress_policy
        self._private_egress_allowlist_hosts = parse_allowlist_hosts(
            private_egress_allowlist_hosts
        )
        self._deployment_profile = deployment_profile
        self._sharded_cache = bool(sharded_cache)
        self._cache_dir = Path(cache_dir)
        self._api_key = (api_key or "").strip()
        self._base_url = str(base_url).strip()
        self._rerank_url = str(rerank_url).strip()
        self.rerank_url = self._rerank_url
        self._rerank_api_format = normalized_rerank_format
        self.rerank_api_format = self._rerank_api_format
        self._allow_empty_api_key = bool(allow_empty_api_key)
        self._offline_replay_only = offline_replay_only
        self._max_retries = max_retries
        self._retry_backoff_s = float(retry_backoff_s)
        self._sleep_fn = time.sleep if sleep_fn is None else sleep_fn
        self._trust_env = trust_env
        self._default_timeout = timeout
        self._transport = transport
        self._embed_lru_max_size = embed_lru_max_size
        self._embed_lru: OrderedDict[tuple[str, int, str], tuple[float, ...]] = OrderedDict()
        self._embed_lru_lock = threading.Lock()
        breaker_name = circuit_breaker_name or self._base_url
        if circuit_breaker is not None:
            self._circuit_breaker = circuit_breaker
        elif share_circuit_breaker:
            self._circuit_breaker = get_shared_circuit_breaker(
                breaker_name,
                failure_threshold=circuit_breaker_threshold,
                reset_timeout_s=circuit_breaker_reset_s,
            )
        else:
            self._circuit_breaker = UpstreamCircuitBreaker(
                failure_threshold=circuit_breaker_threshold,
                reset_timeout_s=circuit_breaker_reset_s,
                name=breaker_name,
            )
        self._owns_client = http_client is None
        if http_client is None:
            if isinstance(timeout, httpx.Timeout):
                client_timeout: httpx.Timeout | float = timeout
            elif isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
                tval = float(timeout)
                client_timeout = httpx.Timeout(
                    tval,
                    connect=min(tval, DEFAULT_CONNECT_TIMEOUT_S),
                )
            else:
                client_timeout = httpx.Timeout(
                    connect=DEFAULT_CONNECT_TIMEOUT_S,
                    read=_CANCEL_READ_TIMEOUT_CAP_S,
                    write=30.0,
                    pool=15.0,
                )
            self._client = httpx.Client(
                transport=transport,
                timeout=client_timeout,
                trust_env=trust_env,
                limits=httpx.Limits(
                    max_connections=64,
                    max_keepalive_connections=32,
                    keepalive_expiry=60.0,
                ),
            )
        else:
            self._client = http_client
        self._closed = False

    @property
    def scope_tag(self) -> str | None:
        """Read-only optional egress scope tag."""

        return self._scope_tag

    def _resolve_scope_tag(self, scope_tag: str | None) -> str | None:
        if scope_tag is not None and not isinstance(scope_tag, str):
            raise TypeError("scope_tag must be a string or None")
        explicit = scope_tag.strip() if isinstance(scope_tag, str) and scope_tag.strip() else None
        if explicit is not None:
            return explicit
        active_raw = ACTIVE_EGRESS_SCOPE.get()
        active = (
            active_raw.strip()
            if isinstance(active_raw, str) and active_raw.strip()
            else active_raw
        )
        if self._scope_tag is not None:
            # Never allow a static "public" client to downgrade a non-public active context.
            if self._scope_tag == "public" and active is not None and active != "public":
                return active
            return self._scope_tag
        return active

    def _url_for_operation(self, operation: str) -> str:
        if operation == "rerank":
            return self._rerank_url
        if operation == "embed_texts":
            return self._url("embeddings")
        return self._url("chat/completions")

    def _enforce_egress_url(self, url: str, *, scope_tag: str | None) -> None:
        effective_scope = self._resolve_scope_tag(scope_tag)
        policy = self._private_egress_policy
        allowlist = self._private_egress_allowlist_hosts
        profile = self._deployment_profile
        if policy is None or profile is None:
            try:
                from polymer_kb.config import get_settings

                settings = get_settings()
                if profile is None:
                    profile = str(
                        getattr(settings, "gateway_deployment_profile", "local_dev")
                        or "local_dev"
                    )
                if policy is None:
                    policy = getattr(settings, "gateway_private_egress_policy", None)
                    if not allowlist:
                        allowlist = parse_allowlist_hosts(
                            getattr(settings, "private_egress_allowlist_hosts_tuple", ())
                        )
            except Exception:  # noqa: BLE001 - fail closed when settings unavailable
                if policy is None:
                    policy = "block"
                    allowlist = ()
                if profile is None:
                    profile = "production"
        enforce_private_egress_policy(
            url,
            scope_tag=effective_scope,
            policy=policy,
            allowlist_hosts=allowlist,
            provider_name="dashscope",
            deployment_profile=profile or "production",
        )

    def _check_egress_scope(self, scope_tag: str | None, *, operation: str) -> None:
        """Enforce private-scope outbound egress policy for ``operation``."""

        self._enforce_egress_url(
            self._url_for_operation(operation),
            scope_tag=scope_tag,
        )

    @property
    def circuit_breaker(self) -> UpstreamCircuitBreaker:
        return self._circuit_breaker

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the HTTP client when this object created it."""

        if self._owns_client and not self._closed:
            self._closed = True
            self._client.close()

    def __repr__(self) -> str:
        return (
            "DashScopeClient("
            f"base_url={self._base_url!r}, "
            f"cache_dir={self._cache_dir!r}, "
            f"offline_replay_only={self._offline_replay_only!r})"
        )

    def extract_structured(
        self,
        content_hash: str,
        messages: Sequence[Mapping[str, Any]],
        model_id: str,
        prompt_version: str,
        schema_version: str,
        temperature: float = 0.0,
        response_format: Mapping[str, Any] | None = None,
        extra_body: Mapping[str, Any] | None = None,
        max_tokens: int | None = None,
        enable_thinking: bool | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
        cancel_event: threading.Event | None = None,
        circuit_breaker: UpstreamCircuitBreaker | None = None,
        settlement: CancelableSettlement | None = None,
        scope_tag: str | None = None,
    ) -> ExtractionResponse:
        """Extract JSON at temperature 0, replaying ``cache_dir`` on a hit.

        A hit performs no HTTP. A miss in offline mode raises
        :class:`CacheMissInOfflineModeError`. Otherwise the client posts to
        ``{base_url}/chat/completions`` and stores only the response record.
        """

        _require_zero_temperature(temperature)
        _validate_circuit_breaker(circuit_breaker)
        effective_scope = self._resolve_scope_tag(scope_tag)
        effective_cancel, effective_settlement = _resolve_settlement_and_cancel(
            cancel_event,
            settlement,
        )
        extra = dict(extra_body) if extra_body is not None else {}
        if "temperature" in extra:
            _require_zero_temperature(extra["temperature"])
        _validate_enable_thinking(enable_thinking, extra)
        cache_key = compute_extraction_cache_key(
            content_hash,
            model_id,
            prompt_version,
            schema_version,
            enable_thinking=enable_thinking,
        )
        cached = self._load(_EXTRACTION_NS, cache_key)
        if cached is not None:
            self._require_extraction_meta(
                cached,
                model_id=model_id,
                prompt_version=prompt_version,
                schema_version=schema_version,
            )
            return _extraction_from_record(cached, from_cache=True)
        self._ensure_live("extraction")
        self._check_egress_scope(effective_scope, operation="extract_structured")
        body = _chat_body(
            model_id,
            messages,
            response_format,
            extra,
            enable_thinking=enable_thinking,
        )
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        payload = self._post_json(
            self._url("chat/completions"),
            body,
            timeout=timeout,
            max_retries=max_retries,
            cancel_event=effective_cancel,
            circuit_breaker=circuit_breaker,
            settlement=effective_settlement,
            scope_tag=effective_scope,
        )
        usage = _usage(payload)
        _emit_usage_record(model_id, "extract_structured", usage, cached=False)
        content, parsed = _chat_message(payload)
        stored = self._store(
            _EXTRACTION_NS,
            _record(
                cache_key=cache_key,
                model_id=model_id,
                prompt_version=prompt_version,
                schema_version=schema_version,
                payload={"content": content, "parsed_json": parsed},
                usage=usage,
            ),
        )
        return _extraction_from_record(stored, from_cache=False)

    def stream_chat(
        self,
        content_hash: str,
        messages: Sequence[Mapping[str, Any]],
        model_id: str,
        prompt_version: str,
        schema_version: str,
        temperature: float = 0.0,
        extra_body: Mapping[str, Any] | None = None,
        max_tokens: int | None = None,
        enable_thinking: bool | None = None,
        *,
        on_token: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        settlement: CancelableSettlement | None = None,
        scope_tag: str | None = None,
    ) -> ExtractionResponse:
        """Stream chat completion tokens at temperature 0 with extraction-cache parity.

        On a disk-cache hit, replays the cached text to ``on_token`` in ~48-char
        chunks with zero HTTP. On an online miss, streams SSE chunks from
        ``{base_url}/chat/completions`` (falling back cleanly to non-stream JSON
        if the server ignores ``stream=True``). Retries transient failures only
        before the first token has been emitted, and writes to disk cache only
        when the stream completes cleanly without cancellation.
        """

        _require_zero_temperature(temperature)
        effective_scope = self._resolve_scope_tag(scope_tag)
        effective_cancel, effective_settlement = _resolve_settlement_and_cancel(
            cancel_event, settlement
        )
        extra = dict(extra_body) if extra_body is not None else {}
        if "temperature" in extra:
            _require_zero_temperature(extra["temperature"])
        _validate_enable_thinking(enable_thinking, extra)
        cache_key = compute_extraction_cache_key(
            content_hash,
            model_id,
            prompt_version,
            schema_version,
            enable_thinking=enable_thinking,
        )
        cached = self._load(_EXTRACTION_NS, cache_key)
        if cached is not None:
            self._require_extraction_meta(
                cached,
                model_id=model_id,
                prompt_version=prompt_version,
                schema_version=schema_version,
            )
            result = _extraction_from_record(cached, from_cache=True)
            if on_token is not None and result.content:
                for idx in range(0, len(result.content), 48):
                    if effective_cancel is not None and effective_cancel.is_set():
                        break
                    with suppress(Exception):
                        on_token(result.content[idx : idx + 48])
            return result

        self._ensure_live("extraction")
        if effective_cancel is not None and effective_cancel.is_set():
            return ExtractionResponse(
                cache_key=cache_key,
                model_id=model_id,
                prompt_version=prompt_version,
                schema_version=schema_version,
                content="",
                parsed_json=None,
                usage=None,
                from_cache=False,
            )

        body = _chat_body(
            model_id,
            messages,
            None,
            extra,
            enable_thinking=enable_thinking,
        )
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        stream_options_fallback_used = False

        def _encode_body(raw_body: Mapping[str, Any]) -> bytes:
            try:
                encoded_text = json.dumps(dict(raw_body), ensure_ascii=False, allow_nan=False)
            except (TypeError, ValueError):
                raise DashScopeError("DashScope request body is not JSON serializable") from None
            return encoded_text.encode("utf-8")

        payload_bytes = _encode_body(body)
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        url = self._url("chat/completions")
        self._check_egress_scope(effective_scope, operation="stream_chat")

        chunks: list[str] = []
        emitted_any_token = False
        stream_done = False
        cancelled = False
        finish_reason: str | None = None
        usage: dict[str, Any] | None = None

        attempt = 0
        while True:
            if effective_cancel is not None and effective_cancel.is_set():
                cancelled = True
                break
            allowed, probe_token = self._circuit_breaker.allow_request_with_token()
            if not allowed:
                raise DashScopeCircuitOpenError(
                    "DashScope upstream circuit breaker is open"
                )
            if effective_settlement is not None:
                effective_settlement.bind_probe_token(probe_token)
            if effective_cancel is not None and effective_cancel.is_set():
                if effective_settlement is not None:
                    effective_settlement.release_probe(self._circuit_breaker)
                elif probe_token is not None:
                    self._circuit_breaker.release_probe(probe_token)
                cancelled = True
                break
            probe_resolved = False

            def _record_success(_tok: int | None = probe_token) -> bool:
                nonlocal probe_resolved, cancelled
                if effective_settlement is not None:
                    settled = effective_settlement.settle_success(self._circuit_breaker)
                    probe_resolved = True
                    if not settled:
                        cancelled = True
                    return settled
                if effective_cancel is not None and effective_cancel.is_set():
                    if _tok is not None:
                        self._circuit_breaker.release_probe(_tok)
                    probe_resolved = True
                    cancelled = True
                    return False
                self._circuit_breaker.record_success(_tok)
                probe_resolved = True
                return True

            def _record_failure(_tok: int | None = probe_token) -> bool:
                nonlocal probe_resolved
                if effective_settlement is not None:
                    settled = effective_settlement.settle_failure(self._circuit_breaker)
                    probe_resolved = True
                    return settled
                if effective_cancel is not None and effective_cancel.is_set():
                    if _tok is not None:
                        self._circuit_breaker.release_probe(_tok)
                    probe_resolved = True
                    return False
                self._circuit_breaker.record_failure(_tok)
                probe_resolved = True
                return True

            def _release_probe(_tok: int | None = probe_token) -> None:
                nonlocal probe_resolved
                if effective_settlement is not None:
                    effective_settlement.release_probe(self._circuit_breaker)
                elif _tok is not None:
                    self._circuit_breaker.release_probe(_tok)
                probe_resolved = True

            try:
                if effective_cancel is not None:
                    (
                        attempt_retry,
                        retry_resp,
                        stream_done,
                        cancelled,
                        emitted_any_token,
                        finish_reason,
                        usage,
                    ) = self._run_stream_attempt_cancellable(
                        url=url,
                        payload_bytes=payload_bytes,
                        headers=headers,
                        attempt=attempt,
                        chunks=chunks,
                        emitted_any_token=emitted_any_token,
                        finish_reason=finish_reason,
                        usage=usage,
                        on_token=on_token,
                        cancel_event=effective_cancel,
                        on_record_failure=_record_failure,
                        on_release_probe=_release_probe,
                        allow_stream_options_fallback=(
                            not stream_options_fallback_used
                            and "stream_options" in body
                        ),
                    )
                    if cancelled:
                        _release_probe()
                        break
                    if attempt_retry:
                        _release_probe()
                        if (
                            retry_resp is not None
                            and not stream_options_fallback_used
                            and "stream_options" in body
                            and _is_stream_options_rejected(retry_resp)
                        ):
                            stream_options_fallback_used = True
                            body.pop("stream_options", None)
                            payload_bytes = _encode_body(body)
                            continue
                        if self._sleep_before_retry(
                            attempt, retry_resp, cancel_event=effective_cancel
                        ):
                            cancelled = True
                            break
                        attempt += 1
                        continue
                    _record_success()
                    break

                try:
                    with self._client.stream(
                        "POST", url, content=payload_bytes, headers=headers
                    ) as response:
                        if response.status_code >= 400:
                            response.read()
                            if (
                                not stream_options_fallback_used
                                and "stream_options" in body
                                and not emitted_any_token
                                and _is_stream_options_rejected(response)
                            ):
                                _release_probe()
                                stream_options_fallback_used = True
                                body.pop("stream_options", None)
                                payload_bytes = _encode_body(body)
                                continue
                            if (
                                response.status_code in _RETRYABLE_STATUS
                                and attempt < self._max_retries
                                and not emitted_any_token
                            ):
                                _release_probe()
                                self._sleep_before_retry(attempt, response)
                                attempt += 1
                                continue
                            if response.status_code >= 500 or response.status_code == 429:
                                _record_failure()
                            else:
                                _release_probe()
                            self._raise_http(response)

                        content_type = (response.headers.get("content-type") or "").lower()
                        if (
                            "application/json" in content_type
                            and "text/event-stream" not in content_type
                        ):
                            response.read()
                            try:
                                payload = response.json()
                            except (json.JSONDecodeError, UnicodeDecodeError):
                                _record_failure()
                                raise DashScopeError("DashScope response was not JSON") from None
                            if not isinstance(payload, dict):
                                _record_failure()
                                raise DashScopeError("DashScope response was not a JSON object")
                            if payload.get("error"):
                                _release_probe()
                                self._raise_payload_error(payload["error"])
                            choices = payload.get("choices")
                            if (
                                isinstance(choices, list)
                                and choices
                                and isinstance(choices[0], dict)
                            ):
                                raw_finish = choices[0].get("finish_reason")
                                if isinstance(raw_finish, str) and raw_finish:
                                    finish_reason = raw_finish
                            content_text, _ = _chat_message(payload)
                            usage = _usage(payload)
                            if content_text:
                                chunks.append(content_text)
                                emitted_any_token = True
                                if on_token is not None:
                                    with suppress(Exception):
                                        on_token(content_text)
                            stream_done = True
                            _record_success()
                            break

                        for raw_line in response.iter_lines():
                            line = raw_line.rstrip("\r")
                            if not line or line.startswith(":"):
                                continue
                            if not line.startswith("data:"):
                                continue
                            payload_str = line[5:].strip()
                            if not payload_str:
                                continue
                            if payload_str == "[DONE]":
                                stream_done = True
                                break
                            try:
                                chunk_obj = json.loads(payload_str)
                            except json.JSONDecodeError:
                                continue
                            if not isinstance(chunk_obj, dict):
                                continue
                            if chunk_obj.get("error"):
                                _release_probe()
                                self._raise_payload_error(chunk_obj["error"])
                            chunk_usage = chunk_obj.get("usage")
                            if isinstance(chunk_usage, dict):
                                usage = dict(chunk_usage)
                            choices = chunk_obj.get("choices")
                            if (
                                isinstance(choices, list)
                                and choices
                                and isinstance(choices[0], dict)
                            ):
                                choice = choices[0]
                                raw_finish = choice.get("finish_reason")
                                if isinstance(raw_finish, str) and raw_finish:
                                    finish_reason = raw_finish
                                delta = choice.get("delta")
                                piece: Any = None
                                if isinstance(delta, dict):
                                    piece = delta.get("content")
                                elif isinstance(choice.get("message"), dict):
                                    piece = choice["message"].get("content")
                                if isinstance(piece, str) and piece:
                                    chunks.append(piece)
                                    emitted_any_token = True
                                    if on_token is not None:
                                        with suppress(Exception):
                                            on_token(piece)
                        if not stream_done and finish_reason is None:
                            if not emitted_any_token and attempt < self._max_retries:
                                _release_probe()
                                self._sleep_before_retry(attempt, response)
                                attempt += 1
                                continue
                            _record_failure()
                            raise DashScopeError(
                                "DashScope stream ended unexpectedly before completion"
                            )
                        _record_success()
                        break
                except httpx.TransportError as exc:
                    if not emitted_any_token and attempt < self._max_retries:
                        _release_probe()
                        self._sleep_before_retry(attempt, None)
                        attempt += 1
                        continue
                    _record_failure()
                    raise DashScopeError(
                        f"DashScope stream request failed ({type(exc).__name__})"
                    ) from None
                except httpx.HTTPError as exc:
                    _record_failure()
                    raise DashScopeError(
                        f"DashScope stream request failed ({type(exc).__name__})"
                    ) from None
            finally:
                if not probe_resolved:
                    _release_probe()

        content = "".join(chunks)
        parsed = _parse_json_text(content)
        if usage is not None:
            _emit_usage_record(model_id, "stream_chat", usage, cached=False)
        if (
            not cancelled
            and (stream_done or finish_reason is not None)
            and bool(content.strip())
            and finish_reason not in {"length", "content_filter"}
        ):
            stored = self._store(
                _EXTRACTION_NS,
                _record(
                    cache_key=cache_key,
                    model_id=model_id,
                    prompt_version=prompt_version,
                    schema_version=schema_version,
                    payload={"content": content, "parsed_json": parsed},
                    usage=usage,
                ),
            )
            return _extraction_from_record(stored, from_cache=False)
        return ExtractionResponse(
            cache_key=cache_key,
            model_id=model_id,
            prompt_version=prompt_version,
            schema_version=schema_version,
            content=content,
            parsed_json=parsed,
            usage=usage,
            from_cache=False,
        )

    def _run_stream_attempt_cancellable(
        self,
        *,
        url: str,
        payload_bytes: bytes,
        headers: Mapping[str, str],
        attempt: int,
        chunks: list[str],
        emitted_any_token: bool,
        finish_reason: str | None,
        usage: dict[str, Any] | None,
        on_token: Callable[[str], None] | None,
        cancel_event: threading.Event,
        on_record_failure: Callable[[], None] | None = None,
        on_release_probe: Callable[[], None] | None = None,
        allow_stream_options_fallback: bool = False,
    ) -> tuple[bool, httpx.Response | None, bool, bool, bool, str | None, dict[str, Any] | None]:
        """Run one streaming attempt on a daemon thread so ``cancel_event`` aborts promptly."""

        raw_record_failure = (
            on_record_failure
            if on_record_failure is not None
            else self._circuit_breaker.record_failure
        )
        raw_release_probe = (
            on_release_probe
            if on_release_probe is not None
            else self._circuit_breaker.release_probe
        )

        def record_failure() -> None:
            if cancel_event.is_set():
                return
            raw_record_failure()

        def release_probe() -> None:
            if cancel_event.is_set():
                return
            raw_release_probe()

        if cancel_event.is_set():
            return (
                False,
                None,
                False,
                True,
                emitted_any_token,
                finish_reason,
                usage,
            )

        if not _STREAM_CONCURRENCY_SEMAPHORE.acquire(blocking=False):
            raise DashScopeOverloadError(
                "DashScope stream concurrency limit reached"
            )
        release_lock = threading.Lock()
        released = False

        def _release_slot_once() -> None:
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            _STREAM_CONCURRENCY_SEMAPHORE.release()

        events: queue.Queue[tuple[str, Any]] = queue.Queue()
        aborted = threading.Event()
        holder: dict[str, Any] = {"response": None}
        req_timeout = _bounded_cancel_timeout(self._default_timeout)

        def _abort_transport() -> None:
            # Cooperative cancel + OS-level socket shutdown wakes a blocked recv()
            # immediately without closing self._client or touching pool state.
            aborted.set()
            _shutdown_response_socket(holder.get("response"))

        def _worker() -> None:
            try:
                if aborted.is_set():
                    return
                with self._client.stream(
                    "POST",
                    url,
                    content=payload_bytes,
                    headers=dict(headers),
                    timeout=req_timeout,
                ) as response:
                    holder["response"] = response
                    if aborted.is_set():
                        _shutdown_response_socket(response)
                        return
                    if response.status_code >= 400:
                        response.read()
                        events.put(("http_error", response))
                        return
                    content_type = (response.headers.get("content-type") or "").lower()
                    if (
                        "application/json" in content_type
                        and "text/event-stream" not in content_type
                    ):
                        response.read()
                        events.put(("json_body", response))
                        return
                    for raw_line in response.iter_lines():
                        if aborted.is_set():
                            return
                        events.put(("line", raw_line))
                    events.put(("eof", response))
            except BaseException as exc:  # noqa: BLE001 - marshalled back to caller thread
                if not aborted.is_set():
                    events.put(("exc", exc))
            finally:
                holder["response"] = None
                _release_slot_once()
                events.put(("done", None))

        ctx = contextvars.copy_context()

        def _thread_entry() -> None:
            try:
                ctx.run(_worker)
            finally:
                _release_slot_once()

        worker_started = False
        try:
            worker = threading.Thread(target=_thread_entry, daemon=True)
            worker.start()
            worker_started = True
        finally:
            if not worker_started:
                _release_slot_once()

        stream_done = False
        cancelled = False
        try:
            while True:
                if cancel_event.is_set():
                    cancelled = True
                    _abort_transport()
                    return (
                        False,
                        None,
                        stream_done,
                        True,
                        emitted_any_token,
                        finish_reason,
                        usage,
                    )
                try:
                    kind, payload = events.get(timeout=0.02)
                except queue.Empty:
                    continue

                if kind == "http_error":
                    response = payload
                    _abort_transport()
                    if cancel_event.is_set():
                        return (
                            False,
                            None,
                            stream_done,
                            True,
                            emitted_any_token,
                            finish_reason,
                            usage,
                        )
                    if (
                        allow_stream_options_fallback
                        and not emitted_any_token
                        and _is_stream_options_rejected(response)
                    ):
                        return (
                            True,
                            response,
                            stream_done,
                            False,
                            emitted_any_token,
                            finish_reason,
                            usage,
                        )
                    if (
                        response.status_code in _RETRYABLE_STATUS
                        and attempt < self._max_retries
                        and not emitted_any_token
                    ):
                        return (
                            True,
                            response,
                            stream_done,
                            False,
                            emitted_any_token,
                            finish_reason,
                            usage,
                        )
                    if response.status_code >= 500 or response.status_code == 429:
                        record_failure()
                    else:
                        release_probe()
                    self._raise_http(response)

                if kind == "json_body":
                    response = payload
                    if cancel_event.is_set():
                        _abort_transport()
                        return (
                            False,
                            None,
                            stream_done,
                            True,
                            emitted_any_token,
                            finish_reason,
                            usage,
                        )
                    try:
                        data = response.json()
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        record_failure()
                        raise DashScopeError("DashScope response was not JSON") from None
                    if not isinstance(data, dict):
                        record_failure()
                        raise DashScopeError("DashScope response was not a JSON object")
                    if data.get("error"):
                        release_probe()
                        self._raise_payload_error(data["error"])
                    choices = data.get("choices")
                    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                        raw_finish = choices[0].get("finish_reason")
                        if isinstance(raw_finish, str) and raw_finish:
                            finish_reason = raw_finish
                    content_text, _ = _chat_message(data)
                    usage = _usage(data)
                    if content_text:
                        chunks.append(content_text)
                        emitted_any_token = True
                        if on_token is not None:
                            if cancel_event.is_set():
                                cancelled = True
                            else:
                                with suppress(Exception):
                                    on_token(content_text)
                    if cancel_event.is_set():
                        cancelled = True
                    else:
                        stream_done = True
                    _abort_transport()
                    return (
                        False,
                        None,
                        stream_done,
                        cancelled,
                        emitted_any_token,
                        finish_reason,
                        usage,
                    )

                if kind == "line":
                    line = str(payload).rstrip("\r")
                    if not line or line.startswith(":") or not line.startswith("data:"):
                        continue
                    payload_str = line[5:].strip()
                    if not payload_str:
                        continue
                    if payload_str == "[DONE]":
                        stream_done = True
                        _abort_transport()
                        return (
                            False,
                            None,
                            stream_done,
                            cancel_event.is_set(),
                            emitted_any_token,
                            finish_reason,
                            usage,
                        )
                    try:
                        chunk_obj = json.loads(payload_str)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(chunk_obj, dict):
                        continue
                    if chunk_obj.get("error"):
                        _abort_transport()
                        if cancel_event.is_set():
                            return (
                                False,
                                None,
                                stream_done,
                                True,
                                emitted_any_token,
                                finish_reason,
                                usage,
                            )
                        release_probe()
                        self._raise_payload_error(chunk_obj["error"])
                    chunk_usage = chunk_obj.get("usage")
                    if isinstance(chunk_usage, dict):
                        usage = dict(chunk_usage)
                    choices = chunk_obj.get("choices")
                    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                        choice = choices[0]
                        raw_finish = choice.get("finish_reason")
                        if isinstance(raw_finish, str) and raw_finish:
                            finish_reason = raw_finish
                        delta = choice.get("delta")
                        piece: Any = None
                        if isinstance(delta, dict):
                            piece = delta.get("content")
                        elif isinstance(choice.get("message"), dict):
                            piece = choice["message"].get("content")
                        if isinstance(piece, str) and piece:
                            chunks.append(piece)
                            emitted_any_token = True
                            if on_token is not None:
                                with suppress(Exception):
                                    on_token(piece)
                            if cancel_event.is_set():
                                _abort_transport()
                                return (
                                    False,
                                    None,
                                    stream_done,
                                    True,
                                    emitted_any_token,
                                    finish_reason,
                                    usage,
                                )
                    continue

                if kind == "eof":
                    response = payload
                    if cancel_event.is_set():
                        return (
                            False,
                            None,
                            stream_done,
                            True,
                            emitted_any_token,
                            finish_reason,
                            usage,
                        )
                    if not stream_done and finish_reason is None:
                        if not emitted_any_token and attempt < self._max_retries:
                            return (
                                True,
                                response,
                                stream_done,
                                False,
                                emitted_any_token,
                                finish_reason,
                                usage,
                            )
                        record_failure()
                        raise DashScopeError(
                            "DashScope stream ended unexpectedly before completion"
                        )
                    return (
                        False,
                        None,
                        stream_done,
                        False,
                        emitted_any_token,
                        finish_reason,
                        usage,
                    )

                if kind == "exc":
                    exc = payload
                    if cancel_event.is_set():
                        return (
                            False,
                            None,
                            stream_done,
                            True,
                            emitted_any_token,
                            finish_reason,
                            usage,
                        )
                    if isinstance(exc, httpx.TransportError):
                        if not emitted_any_token and attempt < self._max_retries:
                            return (
                                True,
                                None,
                                stream_done,
                                False,
                                emitted_any_token,
                                finish_reason,
                                usage,
                            )
                        record_failure()
                        raise DashScopeError(
                            f"DashScope stream request failed ({type(exc).__name__})"
                        ) from None
                    if isinstance(exc, httpx.HTTPError):
                        record_failure()
                        raise DashScopeError(
                            f"DashScope stream request failed ({type(exc).__name__})"
                        ) from None
                    release_probe()
                    raise exc

                if kind == "done":
                    return (
                        False,
                        None,
                        stream_done,
                        cancel_event.is_set(),
                        emitted_any_token,
                        finish_reason,
                        usage,
                    )
        finally:
            _abort_transport()

    def _raise_payload_error(self, error_obj: Any) -> None:
        if isinstance(error_obj, Mapping):
            raw_detail = error_obj.get("message") or error_obj.get("code") or str(error_obj)
        else:
            raw_detail = str(error_obj)
        detail = _redact_text(str(raw_detail), self._api_key).strip()
        if len(detail) > 500:
            detail = detail[:500]
        message = f"DashScope error: {detail}" if detail else "DashScope error"
        if self._api_key and self._api_key in message:
            message = "DashScope error"
        raise DashScopeError(message)

    def clear_embed_lru(self) -> None:
        """Clear the bounded in-RAM embedding LRU cache."""

        with self._embed_lru_lock:
            self._embed_lru.clear()

    def embed_texts(
        self,
        texts: Sequence[str],
        model_id: str = DEFAULT_EMBEDDING_MODEL,
        dimensions: int = DEFAULT_EMBEDDING_DIMENSIONS,
        *,
        cancel_event: threading.Event | None = None,
        scope_tag: str | None = None,
    ) -> EmbeddingResponse:
        """Embed ``texts``, checking RAM LRU then disk before calling HTTP.

        Every returned vector has length ``dimensions`` (PRD default 1024)
        and occupies the same position as its input text.
        """

        effective_scope = self._resolve_scope_tag(scope_tag)
        if isinstance(dimensions, bool) or not isinstance(dimensions, int) or dimensions < 1:
            raise ValueError("dimensions must be a positive integer")
        text_list = _as_text_list(texts, "texts")
        ordered: list[list[float] | None] = [None] * len(text_list)
        miss_texts: list[str] = []
        miss_slots: list[list[int]] = []
        slot_of: dict[str, int] = {}
        hits = 0
        for position, text in enumerate(text_list):
            cached_vector = self._lru_get_embedding(model_id, dimensions, text)
            if cached_vector is not None:
                ordered[position] = cached_vector
                hits += 1
                continue
            cached_vector = self._read_embedding(text, model_id, dimensions)
            if cached_vector is not None:
                self._lru_put_embedding(model_id, dimensions, text, cached_vector)
                ordered[position] = list(cached_vector)
                hits += 1
                continue
            slot = slot_of.get(text)
            if slot is None:
                slot_of[text] = len(miss_texts)
                miss_texts.append(text)
                miss_slots.append([position])
            else:
                miss_slots[slot].append(position)
        misses = len(text_list) - hits
        if misses == 0:
            return EmbeddingResponse(
                vectors=[vector for vector in ordered if vector is not None],
                model_id=model_id,
                dimensions=dimensions,
                cache_hits=hits,
                cache_misses=0,
            )
        self._ensure_live("embedding")
        self._check_egress_scope(effective_scope, operation="embed_texts")
        fetched, usage = self._fetch_embeddings(
            miss_texts,
            model_id,
            dimensions,
            cancel_event=cancel_event,
            scope_tag=effective_scope,
        )
        _emit_usage_record(model_id, "embed_texts", usage, cached=False)
        for vector in fetched:
            _require_dimensions(vector, dimensions)
        for text, vector in zip(miss_texts, fetched, strict=True):
            stored = self._store(
                _EMBEDDING_NS,
                _record(
                    cache_key=compute_embedding_cache_key(text, model_id, dimensions),
                    model_id=model_id,
                    prompt_version="",
                    schema_version="",
                    payload={"vector": vector, "dimensions": dimensions},
                    usage=usage,
                ),
            )
            cleaned = _vector_from_payload(stored["payload"], dimensions)
            self._lru_put_embedding(model_id, dimensions, text, cleaned)
            for position in miss_slots[slot_of[text]]:
                ordered[position] = list(cleaned)
        vectors = [vector for vector in ordered if vector is not None]
        if len(vectors) != len(text_list):
            raise DashScopeError("embedding result does not cover every input")
        return EmbeddingResponse(
            vectors=vectors,
            model_id=model_id,
            dimensions=dimensions,
            cache_hits=hits,
            cache_misses=misses,
        )

    def rerank(
        self,
        query: str,
        documents: Sequence[str],
        model_id: str = DEFAULT_RERANK_MODEL,
        top_n: int | None = None,
        instruct: str | None = None,
        *,
        cancel_event: threading.Event | None = None,
        scope_tag: str | None = None,
    ) -> RerankResponse:
        """Rerank ``documents`` and sort by descending relevance score.

        The request goes to ``rerank_url``. Both ``output.results``, a
        top-level ``results`` array, and a top-level ``data`` array are
        accepted. A second call with the same query, documents, model,
        ``top_n``, and ``instruct`` is served from disk.
        """

        effective_scope = self._resolve_scope_tag(scope_tag)
        if top_n is not None and (
            isinstance(top_n, bool) or not isinstance(top_n, int) or top_n < 1
        ):
            raise ValueError("top_n must be a positive integer or None")
        docs = _as_text_list(documents, "documents")
        if not docs:
            return RerankResponse(results=[], model_id=model_id, from_cache=False)
        cache_key = compute_rerank_cache_key(
            query,
            docs,
            model_id,
            top_n,
            instruct=instruct,
            rerank_api_format=self._rerank_api_format,
        )
        cached = self._load(_RERANK_NS, cache_key)
        if cached is not None:
            if cached.get("model_id") != model_id:
                raise DashScopeError(f"corrupt cache file {cache_key}.json")
            return _rerank_from_record(cached, from_cache=True)
        self._ensure_live("rerank")
        self._check_egress_scope(effective_scope, operation="rerank")
        if self._rerank_api_format == "openai_compat":
            body: dict[str, Any] = {
                "model": model_id,
                "query": query,
                "documents": docs,
            }
            if top_n is not None:
                body["top_n"] = top_n
            if instruct is not None:
                body["instruct"] = instruct
        else:
            parameters: dict[str, Any] = {"return_documents": True}
            if top_n is not None:
                parameters["top_n"] = top_n
            if instruct is not None:
                parameters["instruct"] = instruct
            body = {
                "model": model_id,
                "input": {"query": query, "documents": docs},
                "parameters": parameters,
            }
        payload = self._post_json(
            self._rerank_url,
            body,
            cancel_event=cancel_event,
            scope_tag=effective_scope,
        )
        usage = _usage(payload)
        _emit_usage_record(model_id, "rerank", usage, cached=False)
        items = _parse_rerank(payload, docs)
        if top_n is not None:
            items = items[:top_n]
        stored = self._store(
            _RERANK_NS,
            _record(
                cache_key=cache_key,
                model_id=model_id,
                prompt_version="",
                schema_version="",
                payload={"results": [_item_dict(item) for item in items]},
                usage=usage,
            ),
        )
        return _rerank_from_record(stored, from_cache=False)

    def _url(self, path: str) -> str:
        return self._base_url.rstrip("/") + "/" + path.lstrip("/")

    def _validate_cache_key(self, namespace: str, cache_key: str) -> None:
        if namespace not in {_EXTRACTION_NS, _EMBEDDING_NS, _RERANK_NS}:
            raise DashScopeError("unknown cache namespace")
        if not _CACHE_KEY_RE.fullmatch(cache_key):
            raise DashScopeError("invalid cache key")

    def _effective_cache_base(self) -> Path:
        base = self._cache_dir / self._tenant_prefix if self._tenant_prefix else self._cache_dir
        active_scope = ACTIVE_LLM_CACHE_SCOPE.get()
        if active_scope is not None:
            return base / scope_to_cache_prefix(active_scope)
        return base

    def _sharded_cache_path(self, namespace: str, cache_key: str) -> Path:
        self._validate_cache_key(namespace, cache_key)
        base = self._effective_cache_base()
        return base / namespace / cache_key[:2] / cache_key[2:4] / f"{cache_key}.json"

    def _legacy_flat_cache_path(self, namespace: str, cache_key: str) -> Path | None:
        self._validate_cache_key(namespace, cache_key)
        if self._tenant_prefix:
            return None
        active_scope = ACTIVE_LLM_CACHE_SCOPE.get()
        if active_scope is not None and active_scope != "public":
            return None
        return self._cache_dir / namespace / f"{cache_key}.json"

    def _cache_path(self, namespace: str, cache_key: str) -> Path:
        if self._sharded_cache:
            return self._sharded_cache_path(namespace, cache_key)
        self._validate_cache_key(namespace, cache_key)
        base = self._effective_cache_base()
        return base / namespace / f"{cache_key}.json"

    def _read_cache_file(self, path: Path, cache_key: str) -> dict[str, Any] | None:
        """Read one cache JSON file without holding ``_CACHE_IO_LOCK``."""

        raw: str | None = None
        for attempt in range(_CACHE_IO_MAX_ATTEMPTS):
            try:
                raw = path.read_text(encoding="utf-8")
                break
            except FileNotFoundError:
                return None
            except PermissionError:
                if attempt >= _CACHE_IO_MAX_ATTEMPTS - 1:
                    raise DashScopeError(f"corrupt cache file {path.name}") from None
                time.sleep(_cache_io_delay(attempt))
            except OSError:
                raise DashScopeError(f"corrupt cache file {path.name}") from None
        if raw is None:
            raise DashScopeError(f"corrupt cache file {path.name}")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise DashScopeError(f"corrupt cache file {path.name}") from None
        if not isinstance(data, dict):
            raise DashScopeError(f"corrupt cache file {path.name}")
        _require_record(data, cache_key)
        return data

    def _load(self, namespace: str, cache_key: str) -> dict[str, Any] | None:
        primary = self._cache_path(namespace, cache_key)
        data = self._read_cache_file(primary, cache_key)
        if data is not None:
            return data
        active_scope = ACTIVE_LLM_CACHE_SCOPE.get()
        if active_scope is not None and active_scope != "public":
            return None
        if self._sharded_cache and not self._tenant_prefix:
            legacy = self._legacy_flat_cache_path(namespace, cache_key)
            if legacy is not None:
                return self._read_cache_file(legacy, cache_key)
        return None

    def _store(self, namespace: str, record: dict[str, Any]) -> dict[str, Any]:
        cleaned = _scrub(record, self._api_key)
        if not isinstance(cleaned, dict):
            raise DashScopeError("cache record must be an object")
        try:
            text = json.dumps(
                cleaned,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError):
            raise DashScopeError("cache record is not JSON serializable") from None
        text += "\n"
        if self._api_key and self._api_key in text:
            raise DashScopeError(
                "refusing to persist a cache record that contains the API key"
            )
        cache_key = str(cleaned["cache_key"])
        _atomic_write_text(self._cache_path(namespace, cache_key), text)
        return cleaned

    def _ensure_live(self, kind: str) -> None:
        if self._offline_replay_only:
            raise CacheMissInOfflineModeError(
                f"offline replay has no cached {kind} response for this request"
            )
        if not self._api_key and not self._allow_empty_api_key:
            raise DashScopeConfigError(
                "dashscope_api_key is required when the response is not already cached"
            )

    def _post_json(
        self,
        url: str,
        body: Mapping[str, Any],
        *,
        timeout: float | None = None,
        max_retries: int | None = None,
        cancel_event: threading.Event | None = None,
        circuit_breaker: UpstreamCircuitBreaker | None = None,
        settlement: CancelableSettlement | None = None,
        scope_tag: str | None = None,
    ) -> dict[str, Any]:
        _validate_circuit_breaker(circuit_breaker)
        effective_scope = self._resolve_scope_tag(scope_tag)
        effective_cancel, effective_settlement = _resolve_settlement_and_cancel(
            cancel_event,
            settlement,
        )
        breaker = self._circuit_breaker if circuit_breaker is None else circuit_breaker
        if self._offline_replay_only:
            raise CacheMissInOfflineModeError(
                "offline replay has no cached response for this request"
            )
        if not self._api_key and not self._allow_empty_api_key:
            raise DashScopeConfigError(
                "dashscope_api_key is required when the response is not already cached"
            )
        if effective_cancel is not None and effective_cancel.is_set():
            raise DashScopeCancelledError("DashScope request cancelled by caller")
        self._enforce_egress_url(url, scope_tag=effective_scope)
        try:
            encoded = json.dumps(dict(body), ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            raise DashScopeError("DashScope request body is not JSON serializable") from None
        payload_bytes = encoded.encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        retry_limit = (
            self._max_retries
            if max_retries is None
            else max(0, int(max_retries))
        )
        post_kwargs: dict[str, Any] = {"content": payload_bytes, "headers": headers}
        if timeout is not None:
            if isinstance(timeout, bool) or not math.isfinite(float(timeout)) or float(timeout) <= 0:
                raise ValueError("timeout must be a positive finite number")
            post_kwargs["timeout"] = httpx.Timeout(float(timeout))
        if effective_cancel is not None and effective_cancel.is_set():
            raise DashScopeCancelledError("DashScope request cancelled by caller")
        allowed, probe_token = breaker.allow_request_with_token()
        if not allowed:
            raise DashScopeCircuitOpenError("DashScope upstream circuit breaker is open")
        if effective_settlement is not None:
            effective_settlement.bind_probe_token(probe_token)
        if effective_cancel is not None and effective_cancel.is_set():
            if effective_settlement is not None:
                effective_settlement.release_probe(breaker)
            elif probe_token is not None:
                breaker.release_probe(probe_token)
            raise DashScopeCancelledError("DashScope request cancelled by caller")

        def _record_success() -> bool:
            if effective_settlement is not None:
                return effective_settlement.settle_success(breaker)
            if effective_cancel is not None and effective_cancel.is_set():
                if probe_token is not None:
                    breaker.release_probe(probe_token)
                return False
            breaker.record_success(probe_token)
            return True

        def _record_failure() -> bool:
            if effective_settlement is not None:
                return effective_settlement.settle_failure(breaker)
            if effective_cancel is not None and effective_cancel.is_set():
                if probe_token is not None:
                    breaker.release_probe(probe_token)
                return False
            breaker.record_failure(probe_token)
            return True

        def _release_probe() -> None:
            if effective_settlement is not None:
                effective_settlement.release_probe(breaker)
            elif probe_token is not None:
                breaker.release_probe(probe_token)

        probe_resolved = False
        attempt = 0
        try:
            while True:
                if effective_cancel is not None and effective_cancel.is_set():
                    _release_probe()
                    probe_resolved = True
                    raise DashScopeCancelledError("DashScope request cancelled by caller")
                try:
                    if effective_cancel is None:
                        response = self._client.post(url, **post_kwargs)
                    else:
                        response = self._post_cancellable(url, post_kwargs, effective_cancel)
                except DashScopeCancelledError:
                    _release_probe()
                    probe_resolved = True
                    raise
                except _TRANSIENT_HTTPX as exc:
                    if effective_cancel is not None and effective_cancel.is_set():
                        _release_probe()
                        probe_resolved = True
                        raise DashScopeCancelledError(
                            "DashScope request cancelled by caller"
                        ) from None
                    if attempt >= retry_limit:
                        settled = _record_failure()
                        probe_resolved = True
                        if not settled:
                            raise DashScopeCancelledError(
                                "DashScope request cancelled by caller"
                            ) from None
                        raise DashScopeError(
                            f"DashScope request failed ({type(exc).__name__})"
                        ) from None
                    if self._sleep_before_retry(attempt, None, cancel_event=effective_cancel):
                        _release_probe()
                        probe_resolved = True
                        raise DashScopeCancelledError(
                            "DashScope request cancelled by caller"
                        ) from None
                    attempt += 1
                    continue
                except httpx.HTTPError as exc:
                    if effective_cancel is not None and effective_cancel.is_set():
                        _release_probe()
                        probe_resolved = True
                        raise DashScopeCancelledError(
                            "DashScope request cancelled by caller"
                        ) from None
                    settled = _record_failure()
                    probe_resolved = True
                    if not settled:
                        raise DashScopeCancelledError(
                            "DashScope request cancelled by caller"
                        ) from None
                    raise DashScopeError(
                        f"DashScope request failed ({type(exc).__name__})"
                    ) from None
                if 200 <= response.status_code < 300:
                    try:
                        payload = response.json()
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        settled = _record_failure()
                        probe_resolved = True
                        if not settled:
                            raise DashScopeCancelledError(
                                "DashScope request cancelled by caller"
                            ) from None
                        raise DashScopeError("DashScope response was not JSON") from None
                    if not isinstance(payload, dict):
                        settled = _record_failure()
                        probe_resolved = True
                        if not settled:
                            raise DashScopeCancelledError(
                                "DashScope request cancelled by caller"
                            ) from None
                        raise DashScopeError("DashScope response was not a JSON object")
                    settled = _record_success()
                    probe_resolved = True
                    if not settled:
                        raise DashScopeCancelledError(
                            "DashScope request cancelled by caller"
                        )
                    return payload
                if response.status_code in _RETRYABLE_STATUS and attempt < retry_limit:
                    if self._sleep_before_retry(
                        attempt,
                        response,
                        cancel_event=effective_cancel,
                    ):
                        _release_probe()
                        probe_resolved = True
                        raise DashScopeCancelledError(
                            "DashScope request cancelled by caller"
                        ) from None
                    attempt += 1
                    continue
                if response.status_code >= 500 or response.status_code == 429:
                    settled = _record_failure()
                    probe_resolved = True
                    if not settled:
                        raise DashScopeCancelledError(
                            "DashScope request cancelled by caller"
                        )
                else:
                    _release_probe()
                    probe_resolved = True
                self._raise_http(response)
        finally:
            if not probe_resolved:
                _release_probe()

    def _post_cancellable(
        self,
        url: str,
        post_kwargs: Mapping[str, Any],
        cancel_event: threading.Event,
    ) -> httpx.Response:
        """Execute one pooled POST with cooperative ``cancel_event`` abort."""

        if cancel_event.is_set():
            raise DashScopeCancelledError("DashScope request cancelled by caller")
        if not _UNARY_CONCURRENCY_SEMAPHORE.acquire(blocking=False):
            raise DashScopeOverloadError(
                "DashScope unary concurrency limit reached"
            )
        release_lock = threading.Lock()
        released = False

        def _release_slot_once() -> None:
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            _UNARY_CONCURRENCY_SEMAPHORE.release()

        done = threading.Event()
        aborted = threading.Event()
        holder: dict[str, Any] = {
            "response": None,
            "result": None,
            "exc": None,
        }
        stream_kwargs = dict(post_kwargs)
        stream_kwargs["timeout"] = _bounded_cancel_timeout(
            stream_kwargs.get("timeout", self._default_timeout)
        )

        def _abort() -> None:
            # Cooperative cancel + OS-level socket shutdown wakes a blocked recv()
            # immediately without closing self._client or touching pool state.
            aborted.set()
            _shutdown_response_socket(holder.get("response"))

        def _worker() -> None:
            try:
                if aborted.is_set():
                    return
                with self._client.stream("POST", url, **stream_kwargs) as resp:
                    holder["response"] = resp
                    if aborted.is_set():
                        _shutdown_response_socket(resp)
                        return
                    buf = bytearray()
                    for chunk in resp.iter_bytes():
                        if aborted.is_set():
                            return
                        buf.extend(chunk)
                    if aborted.is_set():
                        return
                    clean_headers = [
                        (k, v)
                        for k, v in resp.headers.raw
                        if k.lower()
                        not in {b"content-encoding", b"content-length", b"transfer-encoding"}
                    ]
                    buffered = httpx.Response(
                        status_code=resp.status_code,
                        headers=clean_headers,
                        content=bytes(buf),
                        request=resp.request,
                    )
                    holder["result"] = buffered
            except BaseException as exc:  # noqa: BLE001 - marshalled back to caller thread
                if not aborted.is_set():
                    holder["exc"] = exc
            finally:
                holder["response"] = None
                _release_slot_once()
                done.set()

        ctx = contextvars.copy_context()

        def _thread_entry() -> None:
            try:
                ctx.run(_worker)
            finally:
                _release_slot_once()

        worker_started = False
        try:
            worker = threading.Thread(target=_thread_entry, daemon=True)
            worker.start()
            worker_started = True
        finally:
            if not worker_started:
                _release_slot_once()

        while not done.wait(0.02):
            if cancel_event.is_set():
                _abort()
                raise DashScopeCancelledError("DashScope request cancelled by caller")

        if cancel_event.is_set():
            _abort()
            raise DashScopeCancelledError("DashScope request cancelled by caller")
        if holder["exc"] is not None:
            raise holder["exc"]
        return holder["result"]

    def _sleep_cancellable(
        self,
        delay: float,
        cancel_event: threading.Event | None,
    ) -> bool:
        """Sleep ``delay`` seconds in <=0.05s steps; return True if cancelled."""

        if delay <= 0:
            return bool(cancel_event is not None and cancel_event.is_set())
        if cancel_event is None:
            self._sleep_fn(delay)
            return False
        remaining = delay
        while remaining > 0:
            if cancel_event.is_set():
                return True
            step = min(0.05, remaining)
            if self._sleep_fn is time.sleep:
                if cancel_event.wait(step):
                    return True
            else:
                self._sleep_fn(step)
            remaining -= step
        return bool(cancel_event.is_set())

    def _sleep_before_retry(
        self,
        attempt: int,
        response: httpx.Response | None,
        *,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        delay = self._retry_backoff_s * (2 ** attempt)
        if response is not None and response.status_code in _RETRY_AFTER_STATUS:
            retry_after = _retry_after_delay(response)
            if retry_after is not None:
                delay = retry_after
        return self._sleep_cancellable(delay, cancel_event)

    def _raise_http(self, response: httpx.Response) -> None:
        detail = _redact_text(
            response.content.decode("utf-8", errors="replace"),
            self._api_key,
        ).strip()
        if len(detail) > 500:
            detail = detail[:500]
        message = (
            f"DashScope HTTP {response.status_code}: {detail}"
            if detail
            else f"DashScope HTTP {response.status_code}"
        )
        if self._api_key and self._api_key in message:
            message = f"DashScope HTTP {response.status_code}"
        raise DashScopeHTTPError(response.status_code, message)

    def _require_extraction_meta(
        self,
        record: Mapping[str, Any],
        *,
        model_id: str,
        prompt_version: str,
        schema_version: str,
    ) -> None:
        if (
            record.get("model_id") != model_id
            or record.get("prompt_version") != prompt_version
            or record.get("schema_version") != schema_version
        ):
            raise DashScopeError(f"corrupt cache file {record.get('cache_key')}.json")

    def _lru_get_embedding(
        self,
        model_id: str,
        dimensions: int,
        text: str,
    ) -> list[float] | None:
        if self._embed_lru_max_size == 0:
            return None
        key = (model_id, dimensions, text)
        with self._embed_lru_lock:
            vec = self._embed_lru.get(key)
            if vec is None:
                return None
            self._embed_lru.move_to_end(key)
            return list(vec)

    def _lru_put_embedding(
        self,
        model_id: str,
        dimensions: int,
        text: str,
        vector: Sequence[float],
    ) -> None:
        if self._embed_lru_max_size == 0:
            return
        key = (model_id, dimensions, text)
        frozen = tuple(float(x) for x in vector)
        with self._embed_lru_lock:
            if key in self._embed_lru:
                self._embed_lru.move_to_end(key)
                self._embed_lru[key] = frozen
                return
            self._embed_lru[key] = frozen
            while len(self._embed_lru) > self._embed_lru_max_size:
                self._embed_lru.popitem(last=False)

    def _read_embedding(
        self,
        text: str,
        model_id: str,
        dimensions: int,
    ) -> list[float] | None:
        cache_key = compute_embedding_cache_key(text, model_id, dimensions)
        cached = self._load(_EMBEDDING_NS, cache_key)
        if cached is None:
            return None
        if cached.get("model_id") != model_id:
            raise DashScopeError(f"corrupt cache file {cache_key}.json")
        payload = cached.get("payload")
        if not isinstance(payload, dict):
            raise DashScopeError(f"corrupt cache file {cache_key}.json")
        return _vector_from_payload(payload, dimensions)

    def _fetch_embeddings(
        self,
        texts: Sequence[str],
        model_id: str,
        dimensions: int,
        *,
        cancel_event: threading.Event | None = None,
        scope_tag: str | None = None,
    ) -> tuple[list[list[float]], dict[str, Any] | None]:
        payload = self._post_json(
            self._url("embeddings"),
            {"model": model_id, "input": list(texts), "dimensions": dimensions},
            cancel_event=cancel_event,
            scope_tag=scope_tag,
        )
        vectors = _align_embeddings(_embedding_rows(payload), len(texts))
        return vectors, _usage(payload)


__all__ = [
    "ACTIVE_LLM_CACHE_SCOPE",
    "DEFAULT_BASE_URL",
    "DEFAULT_CONNECT_TIMEOUT_S",
    "DEFAULT_EMBEDDING_DIMENSIONS",
    "DEFAULT_EMBEDDING_MODEL",
    "DEFAULT_RERANK_MODEL",
    "DEFAULT_RERANK_URL",
    "STREAM_CONCURRENCY_LIMIT",
    "UNARY_CONCURRENCY_LIMIT",
    "CacheMigrateReport",
    "CacheMissInOfflineModeError",
    "CancelableSettlement",
    "DashScopeCancelledError",
    "DashScopeCircuitOpenError",
    "DashScopeClient",
    "DashScopeConfigError",
    "DashScopeError",
    "DashScopeHTTPError",
    "DashScopeOverloadError",
    "EmbeddingDimensionError",
    "EmbeddingResponse",
    "ExtractionResponse",
    "NonZeroTemperatureError",
    "RerankItem",
    "RerankResponse",
    "TokenUsageRecord",
    "UpstreamCircuitBreaker",
    "UsageAccumulator",
    "capture_usage",
    "compute_embedding_cache_key",
    "compute_extraction_cache_key",
    "compute_rerank_cache_key",
    "gc_llm_cache",
    "get_active_cache_scope",
    "get_circuit_breaker_snapshots",
    "get_shared_circuit_breaker",
    "migrate_llm_cache_to_sharded",
    "register_usage_observer",
    "reset_shared_circuit_breakers",
    "scope_to_cache_prefix",
    "scoped_llm_cache",
]
