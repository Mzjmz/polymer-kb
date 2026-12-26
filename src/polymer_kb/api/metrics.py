"""Zero-dependency Prometheus 0.0.4 metrics registry for the polymer-kb gateway.

This module uses only the Python standard library and performs zero disk or
network IO on import or during metric recording.
"""

from __future__ import annotations

import math
import re
import sys
import threading
import time
import weakref
from collections import defaultdict
from collections.abc import Callable
from typing import Any

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

DEFAULT_LATENCY_BUCKETS: tuple[float, ...] = (
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
)

# Standard Qwen-Plus tier indicative RMB pricing per 1k tokens.
DEFAULT_PROMPT_COST_RMB_PER_1K = 0.0008
DEFAULT_COMPLETION_COST_RMB_PER_1K = 0.0020

_ALLOWED_HTTP_METHODS: frozenset[str] = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
)

_EXACT_PATH_GROUPS: frozenset[str] = frozenset(
    {
        "/",
        "/healthz",
        "/readyz",
        "/metrics",
        "/docs",
        "/docs-full",
        "/docs/oauth2-redirect",
        "/redoc",
        "/openapi.json",
        "/openapi-full.json",
        "/api/v1/auth/me",
        "/favicon.ico",
        "/explorer",
        "/catalog",
        "/integrations",
        "/workbench",
        "/v1/models",
        "/v1/chat/completions",
        "/api/v1/entities/resolve",
        "/api/v1/query/properties",
        "/api/v1/query",
        "/api/v1/query/routed",
        "/api/v1/answer",
        "/api/v1/answer/stream",
        "/api/v1/search/literature",
        "/api/v1/feedback",
        "/api/v1/projects",
        "/api/v1/projects/import",
        "/api/v1/projects/template.xlsx",
        "/api/v1/review/queue",
        "/api/v1/review-queue/batch-decide",
        "/api/v1/catalog/overview",
        "/api/v1/catalog/documents",
        "/api/v1/catalog/grades",
        "/api/v1/documents/upload",
        "/api/v1/documents/jobs",
    }
)

_EVIDENCE_PAGE_IMAGE_RE = re.compile(r"^/api/v1/evidence/[^/]+/page-image$")
_PROJECT_SUBPATH_RE = re.compile(r"^/api/v1/projects/[^/]+/(.+)$")
_PROJECT_ITEM_RE = re.compile(r"^/api/v1/projects/[^/]+$")
_PROJECT_CONFIRM_RE = re.compile(r"^report-drafts/[^/]+/confirm$")
_PROJECT_RUN_RE = re.compile(r"^runs/[^/]+$")
_REVIEW_DECISION_RE = re.compile(r"^/api/v1/review/[^/]+/decision$")
_DOCUMENT_REVISIONS_RE = re.compile(r"^/api/v1/documents/[^/]+/revisions$")
_DOCUMENT_ITEM_RE = re.compile(r"^/api/v1/documents/[^/]+$")
_DOCUMENT_JOB_RE = re.compile(r"^/api/v1/documents/jobs/[^/]+$")
_CJK_CHAR_RE = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]")
_SAFE_LABEL_RE = re.compile(r"[^A-Za-z0-9._:/-]+")
_CIRCUIT_BREAKER_STATES: tuple[str, ...] = ("closed", "open", "half_open")
_CIRCUIT_BREAKER_SEVERITY: dict[str, int] = {
    "closed": 0,
    "half_open": 1,
    "open": 2,
}
_MAX_CIRCUIT_BREAKER_ENDPOINTS = 32
_MAX_ROUTE_HISTOGRAMS = 128
_MAX_MILVUS_OPERATIONS = 16
_MAX_LABEL_LEN = 64
_DEFAULT_PROVIDER_TTL_S = 5.0

_SSE_PATH_GROUPS: frozenset[str] = frozenset(
    {
        "/api/v1/answer/stream",
        "/api/v1/projects/{code}/advise/stream",
    }
)


def _sanitize_bounded_label(raw: str, *, fallback: str = "unknown") -> str:
    cleaned = _SAFE_LABEL_RE.sub("_", (raw or "").strip()).strip("_")
    if not cleaned:
        return fallback
    return cleaned[:_MAX_LABEL_LEN]


def _get_pg_pool_stats() -> dict[str, Any] | None:
    conn_mod = sys.modules.get("polymer_kb.db.connection")
    if conn_mod is None:
        return None
    stats_fn = getattr(conn_mod, "pool_stats", None)
    if not callable(stats_fn):
        return None
    try:
        raw = stats_fn()
    except Exception:  # noqa: BLE001 - metrics rendering must never fail
        return None
    if not isinstance(raw, dict):
        return None
    return raw


def _get_circuit_breaker_snapshots() -> list[dict[str, Any]]:
    dashscope_mod = sys.modules.get("polymer_kb.clients.dashscope")
    if dashscope_mod is None:
        return []
    getter = getattr(dashscope_mod, "get_circuit_breaker_snapshots", None)
    if not callable(getter):
        return []
    try:
        raw = getter()
    except Exception:  # noqa: BLE001 - metrics rendering must never fail
        return []
    if not isinstance(raw, (list, tuple)):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _get_redis_fallback_status() -> dict[str, int]:
    mw_mod = sys.modules.get("polymer_kb.api.middleware")
    if mw_mod is None:
        return {}
    getter = getattr(mw_mod, "get_redis_fallback_status", None)
    if not callable(getter):
        return {}
    try:
        raw = getter()
    except Exception:  # noqa: BLE001 - metrics rendering must never fail
        return {}
    if not isinstance(raw, dict):
        return {}
    result: dict[str, int] = {}
    for key, val in raw.items():
        label = _sanitize_bounded_label(str(key), fallback="rate_limiter")
        result[label] = 1 if bool(val) else 0
    return result


def _normalize_path_group(path: str) -> str:
    """Collapse dynamic route parameters to bound Prometheus label cardinality."""

    if not path:
        return "/other"
    cleaned = path.split("?", 1)[0]
    if cleaned in _EXACT_PATH_GROUPS:
        return cleaned
    if cleaned == "/mcp" or cleaned.startswith("/mcp/"):
        return "/mcp"
    if cleaned.startswith("/assets/"):
        return "/assets/{asset}"
    if _EVIDENCE_PAGE_IMAGE_RE.match(cleaned):
        return "/api/v1/evidence/{id}/page-image"
    if cleaned.startswith("/api/v1/evidence/"):
        return "/api/v1/evidence/{id}"
    if _DOCUMENT_REVISIONS_RE.match(cleaned):
        return "/api/v1/documents/{id}/revisions"
    if _DOCUMENT_JOB_RE.match(cleaned):
        return "/api/v1/documents/jobs/{job_id}"
    if _DOCUMENT_ITEM_RE.match(cleaned):
        return "/api/v1/documents/{id}"
    if _REVIEW_DECISION_RE.match(cleaned):
        return "/api/v1/review/{id}/decision"
    if _PROJECT_ITEM_RE.match(cleaned):
        return "/api/v1/projects/{code}"
    project_match = _PROJECT_SUBPATH_RE.match(cleaned)
    if project_match:
        sub = project_match.group(1)
        if sub in {"snapshot", "doe", "advise", "advise/stream", "runs/clone", "report-drafts/extract"}:
            return f"/api/v1/projects/{{code}}/{sub}"
        if _PROJECT_RUN_RE.match(sub):
            return "/api/v1/projects/{project_code}/runs/{run_code}"
        if _PROJECT_CONFIRM_RE.match(sub):
            return "/api/v1/projects/{code}/report-drafts/{id}/confirm"
        return "/api/v1/projects/{code}/other"
    return "/other"


def _status_class(status_code: int) -> str:
    if 100 <= status_code < 600:
        return f"{status_code // 100}xx"
    return "unknown"


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_float(value: float) -> str:
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if math.isnan(value):
        return "NaN"
    return f"{value:.6f}".rstrip("0").rstrip(".") or "0"


def _format_labels(labels: dict[str, str]) -> str:
    if not labels:
        return ""
    parts = [f'{key}="{_escape_label_value(val)}"' for key, val in sorted(labels.items())]
    return "{" + ",".join(parts) + "}"


def estimate_token_count(text: str) -> int:
    """Deterministically estimate LLM tokens for mixed CJK and Latin text."""

    if not text or not text.strip():
        return 0
    cjk_count = len(_CJK_CHAR_RE.findall(text))
    other_count = len(text) - cjk_count
    return max(1, round(cjk_count * 1.15 + other_count * 0.28))


def estimate_cost_rmb(
    prompt_tokens: int,
    completion_tokens: int,
    *,
    prompt_rate_per_1k: float = DEFAULT_PROMPT_COST_RMB_PER_1K,
    completion_rate_per_1k: float = DEFAULT_COMPLETION_COST_RMB_PER_1K,
) -> float:
    """Estimate request cost in RMB from prompt and completion token counts."""

    p_tok = max(0, int(prompt_tokens))
    c_tok = max(0, int(completion_tokens))
    return (p_tok / 1000.0) * prompt_rate_per_1k + (c_tok / 1000.0) * completion_rate_per_1k


class _HistogramState:
    __slots__ = ("buckets", "counts", "sum_value", "total_count")

    def __init__(self, buckets: tuple[float, ...]) -> None:
        self.buckets = buckets
        self.counts = [0 for _ in buckets]
        self.sum_value = 0.0
        self.total_count = 0

    def observe(self, value: float) -> None:
        v = max(0.0, float(value)) if math.isfinite(value) else 0.0
        for idx, bound in enumerate(self.buckets):
            if v <= bound:
                self.counts[idx] += 1
        self.sum_value += v
        self.total_count += 1

    def reset(self) -> None:
        self.counts = [0 for _ in self.buckets]
        self.sum_value = 0.0
        self.total_count = 0


class GatewayMetricsRegistry:
    """Thread-safe pure-Python registry exporting Prometheus 0.0.4 text format."""

    def __init__(self, *, buckets: tuple[float, ...] = DEFAULT_LATENCY_BUCKETS) -> None:
        self._lock = threading.Lock()
        self._buckets = tuple(sorted(buckets))
        self._http_requests_total: dict[tuple[str, str, str], int] = defaultdict(int)
        self._http_request_duration_by_route: dict[tuple[str, str], _HistogramState] = {}
        self._sse_stream_duration_by_route: dict[tuple[str, str], _HistogramState] = {}
        self._llm_queue_wait = _HistogramState(self._buckets)
        self._llm_active_slots = 0
        self._llm_queue_rejected_total = 0
        self._rate_limited_total: dict[str, int] = defaultdict(int)
        self._tokens_total: dict[tuple[str, str], int] = defaultdict(int)
        self._estimated_cost_rmb_total: dict[str, float] = defaultdict(float)
        self._errors_total: dict[str, int] = defaultdict(int)
        self._milvus_search_duration: dict[str, _HistogramState] = {}
        self._milvus_errors_total: dict[tuple[str, str], int] = defaultdict(int)
        self._upload_metrics_provider: Callable[[], dict[str, int]] | None = None
        self._upload_metrics_ttl_s: float = _DEFAULT_PROVIDER_TTL_S
        self._upload_metrics_cache: tuple[float, dict[str, int]] | None = None
        self._upload_metrics_refresh_lock = threading.Lock()
        self._outbox_metrics_provider: Callable[[], dict[str, int]] | None = None
        self._outbox_metrics_ttl_s: float = _DEFAULT_PROVIDER_TTL_S
        self._outbox_metrics_cache: tuple[float, dict[str, int]] | None = None
        self._outbox_metrics_refresh_lock = threading.Lock()

    def reset(self) -> None:
        """Clear all accumulated metrics (intended for tests)."""

        with self._lock:
            self._http_requests_total.clear()
            self._http_request_duration_by_route.clear()
            self._sse_stream_duration_by_route.clear()
            self._llm_queue_wait.reset()
            self._llm_active_slots = 0
            self._llm_queue_rejected_total = 0
            self._rate_limited_total.clear()
            self._tokens_total.clear()
            self._estimated_cost_rmb_total.clear()
            self._errors_total.clear()
            self._milvus_search_duration.clear()
            self._milvus_errors_total.clear()
            self._upload_metrics_cache = None
            self._outbox_metrics_cache = None

    def record_http_request(
        self,
        method: str,
        path: str,
        status_code: int,
        duration_s: float,
        *,
        is_sse: bool = False,
    ) -> None:
        """Record one completed HTTP request with per-route latency histograms.

        Long-lived SSE streaming endpoints (either known SSE path groups or
        explicitly flagged via ``is_sse=True``, such as streaming
        ``/v1/chat/completions``) are excluded from
        ``polymer_kb_http_request_duration_seconds`` and recorded in
        ``polymer_kb_sse_stream_duration_seconds`` instead.
        """

        raw_method = (method or "").strip().upper() or "GET"
        norm_method = raw_method if raw_method in _ALLOWED_HTTP_METHODS else "OTHER"
        path_group = _normalize_path_group(path)
        s_class = _status_class(int(status_code))
        effective_is_sse = bool(is_sse) or path_group in _SSE_PATH_GROUPS
        with self._lock:
            self._http_requests_total[(norm_method, path_group, s_class)] += 1
            if effective_is_sse:
                hist_map = self._sse_stream_duration_by_route
            else:
                hist_map = self._http_request_duration_by_route
            key = (norm_method, path_group)
            hist = hist_map.get(key)
            if hist is None:
                if len(hist_map) >= _MAX_ROUTE_HISTOGRAMS:
                    key = (norm_method, "/other")
                    hist = hist_map.get(key)
                if hist is None:
                    hist = _HistogramState(self._buckets)
                    hist_map[key] = hist
            hist.observe(duration_s)

    def observe_milvus_search(
        self,
        operation: str,
        duration_s: float,
        *,
        error_type: str | None = None,
    ) -> None:
        """Record one Milvus search operation latency and optional error type."""

        op_label = _sanitize_bounded_label(operation, fallback="search")
        err_label = (
            _sanitize_bounded_label(error_type, fallback="error")
            if error_type
            else None
        )
        with self._lock:
            hist = self._milvus_search_duration.get(op_label)
            if hist is None:
                if len(self._milvus_search_duration) >= _MAX_MILVUS_OPERATIONS:
                    op_label = "other"
                    hist = self._milvus_search_duration.get(op_label)
                if hist is None:
                    hist = _HistogramState(self._buckets)
                    self._milvus_search_duration[op_label] = hist
            hist.observe(duration_s)
            if err_label is not None:
                self._milvus_errors_total[(op_label, err_label)] += 1

    def register_upload_metrics_provider(
        self,
        provider: Callable[[], dict[str, int]] | None,
        *,
        ttl_s: float = _DEFAULT_PROVIDER_TTL_S,
    ) -> None:
        """Register a TTL-cached provider returning ``active``, ``reserved``, ``stale`` counts."""

        safe_ttl = max(0.0, float(ttl_s)) if math.isfinite(ttl_s) else _DEFAULT_PROVIDER_TTL_S
        with self._lock:
            self._upload_metrics_provider = provider
            self._upload_metrics_ttl_s = safe_ttl
            self._upload_metrics_cache = None

    def register_outbox_metrics_provider(
        self,
        provider: Callable[[], dict[str, int]] | None,
        *,
        ttl_s: float = _DEFAULT_PROVIDER_TTL_S,
    ) -> None:
        """Register a TTL-cached provider returning ``pending`` and ``failed`` outbox counts."""

        safe_ttl = max(0.0, float(ttl_s)) if math.isfinite(ttl_s) else _DEFAULT_PROVIDER_TTL_S
        with self._lock:
            self._outbox_metrics_provider = provider
            self._outbox_metrics_ttl_s = safe_ttl
            self._outbox_metrics_cache = None

    def _poll_cached_provider(self, kind: str) -> dict[str, int]:
        refresh_lock = (
            self._upload_metrics_refresh_lock
            if kind == "upload"
            else self._outbox_metrics_refresh_lock
        )
        now = time.monotonic()
        with self._lock:
            if kind == "upload":
                provider = self._upload_metrics_provider
                ttl_s = self._upload_metrics_ttl_s
                cache = self._upload_metrics_cache
            else:
                provider = self._outbox_metrics_provider
                ttl_s = self._outbox_metrics_ttl_s
                cache = self._outbox_metrics_cache
            if provider is None:
                return {}
            if cache is not None and (now - cache[0]) < ttl_s:
                return dict(cache[1])

        # Single-flight refresh lock prevents thundering-herd DB scrapes on TTL expiry.
        with refresh_lock:
            now = time.monotonic()
            with self._lock:
                if kind == "upload":
                    provider = self._upload_metrics_provider
                    ttl_s = self._upload_metrics_ttl_s
                    cache = self._upload_metrics_cache
                else:
                    provider = self._outbox_metrics_provider
                    ttl_s = self._outbox_metrics_ttl_s
                    cache = self._outbox_metrics_cache
                if provider is None:
                    return {}
                if cache is not None and (now - cache[0]) < ttl_s:
                    return dict(cache[1])
            try:
                raw = provider()
            except Exception:  # noqa: BLE001 - metrics provider must never fail scrape
                return dict(cache[1]) if cache is not None else {}
            if not isinstance(raw, dict):
                return dict(cache[1]) if cache is not None else {}
            cleaned: dict[str, int] = {}
            for key, value in raw.items():
                if isinstance(value, bool):
                    continue
                if isinstance(value, (int, float)) and math.isfinite(value):
                    cleaned[str(key)] = max(0, int(value))
            with self._lock:
                if kind == "upload":
                    if self._upload_metrics_provider is provider:
                        self._upload_metrics_cache = (time.monotonic(), cleaned)
                else:
                    if self._outbox_metrics_provider is provider:
                        self._outbox_metrics_cache = (time.monotonic(), cleaned)
            return dict(cleaned)

    def observe_llm_queue_wait(self, wait_s: float) -> None:
        """Record wait time spent acquiring an LLM concurrency slot."""

        with self._lock:
            self._llm_queue_wait.observe(wait_s)

    def inc_llm_active_slots(self) -> None:
        """Increment the active LLM slot gauge."""

        with self._lock:
            self._llm_active_slots += 1

    def dec_llm_active_slots(self) -> None:
        """Decrement the active LLM slot gauge (clamped at 0)."""

        with self._lock:
            if self._llm_active_slots > 0:
                self._llm_active_slots -= 1

    def inc_llm_queue_rejected(self) -> None:
        """Increment rejected LLM queue acquisitions (overflow or timeout)."""

        with self._lock:
            self._llm_queue_rejected_total += 1

    def inc_rate_limited(self, path: str) -> None:
        """Increment rate-limited request counter for the normalized path group."""

        path_group = _normalize_path_group(path)
        with self._lock:
            self._rate_limited_total[path_group] += 1

    def record_tokens(
        self,
        endpoint: str,
        prompt_tokens: int,
        completion_tokens: int,
        *,
        estimated_cost_rmb: float | None = None,
    ) -> None:
        """Record prompt/completion token counts and estimated RMB cost."""

        p_tok = max(0, int(prompt_tokens))
        c_tok = max(0, int(completion_tokens))
        ep_group = _normalize_path_group(endpoint) if endpoint.startswith("/") else endpoint
        cost = (
            max(0.0, float(estimated_cost_rmb))
            if estimated_cost_rmb is not None
            else estimate_cost_rmb(p_tok, c_tok)
        )
        with self._lock:
            if p_tok:
                self._tokens_total[(ep_group, "prompt")] += p_tok
            if c_tok:
                self._tokens_total[(ep_group, "completion")] += c_tok
            if cost:
                self._estimated_cost_rmb_total[ep_group] += cost

    def inc_error(self, code: str) -> None:
        """Increment gateway error counter for ``code``."""

        cleaned = (code or "UNKNOWN").strip().upper()
        with self._lock:
            self._errors_total[cleaned] += 1

    def render_prometheus(self) -> str:
        """Render all metrics in Prometheus Exposition Format 0.0.4."""

        with self._lock:
            http_reqs = sorted(self._http_requests_total.items())
            http_dur_series = [
                (
                    key,
                    tuple(zip(state.buckets, state.counts, strict=True)),
                    state.sum_value,
                    state.total_count,
                )
                for key, state in sorted(self._http_request_duration_by_route.items())
            ]
            sse_dur_series = [
                (
                    key,
                    tuple(zip(state.buckets, state.counts, strict=True)),
                    state.sum_value,
                    state.total_count,
                )
                for key, state in sorted(self._sse_stream_duration_by_route.items())
            ]
            queue_buckets = tuple(zip(self._llm_queue_wait.buckets, self._llm_queue_wait.counts, strict=True))
            queue_sum = self._llm_queue_wait.sum_value
            queue_count = self._llm_queue_wait.total_count
            active_slots = self._llm_active_slots
            queue_rejected = self._llm_queue_rejected_total
            rate_limited = sorted(self._rate_limited_total.items())
            tokens = sorted(self._tokens_total.items())
            costs = sorted(self._estimated_cost_rmb_total.items())
            errors = sorted(self._errors_total.items())
            milvus_dur_series = [
                (
                    op,
                    tuple(zip(state.buckets, state.counts, strict=True)),
                    state.sum_value,
                    state.total_count,
                )
                for op, state in sorted(self._milvus_search_duration.items())
            ]
            milvus_errors = sorted(self._milvus_errors_total.items())

        lines: list[str] = [
            "# HELP polymer_kb_http_requests_total Total HTTP requests handled by the gateway.",
            "# TYPE polymer_kb_http_requests_total counter",
        ]
        for (method, path_group, status_class), value in http_reqs:
            labels = _format_labels(
                {"method": method, "path_group": path_group, "status_class": status_class}
            )
            lines.append(f"polymer_kb_http_requests_total{labels} {value}")

        lines.extend(
            [
                "# HELP polymer_kb_http_request_duration_seconds HTTP request latency in seconds (excludes SSE streams).",
                "# TYPE polymer_kb_http_request_duration_seconds histogram",
            ]
        )
        for (method, path_group), buckets, total_sum, total_count in http_dur_series:
            for bound, count in buckets:
                labels = _format_labels(
                    {"le": _format_float(bound), "method": method, "path_group": path_group}
                )
                lines.append(f"polymer_kb_http_request_duration_seconds_bucket{labels} {count}")
            inf_labels = _format_labels(
                {"le": "+Inf", "method": method, "path_group": path_group}
            )
            base_labels = _format_labels({"method": method, "path_group": path_group})
            lines.append(
                f"polymer_kb_http_request_duration_seconds_bucket{inf_labels} {total_count}"
            )
            lines.append(
                f"polymer_kb_http_request_duration_seconds_sum{base_labels} {_format_float(total_sum)}"
            )
            lines.append(
                f"polymer_kb_http_request_duration_seconds_count{base_labels} {total_count}"
            )

        lines.extend(
            [
                "# HELP polymer_kb_sse_stream_duration_seconds SSE streaming endpoint lifetime in seconds.",
                "# TYPE polymer_kb_sse_stream_duration_seconds histogram",
            ]
        )
        for (method, path_group), buckets, total_sum, total_count in sse_dur_series:
            for bound, count in buckets:
                labels = _format_labels(
                    {"le": _format_float(bound), "method": method, "path_group": path_group}
                )
                lines.append(f"polymer_kb_sse_stream_duration_seconds_bucket{labels} {count}")
            inf_labels = _format_labels(
                {"le": "+Inf", "method": method, "path_group": path_group}
            )
            base_labels = _format_labels({"method": method, "path_group": path_group})
            lines.append(
                f"polymer_kb_sse_stream_duration_seconds_bucket{inf_labels} {total_count}"
            )
            lines.append(
                f"polymer_kb_sse_stream_duration_seconds_sum{base_labels} {_format_float(total_sum)}"
            )
            lines.append(
                f"polymer_kb_sse_stream_duration_seconds_count{base_labels} {total_count}"
            )

        lines.extend(
            [
                "# HELP polymer_kb_llm_queue_wait_seconds Time spent waiting for an LLM concurrency slot.",
                "# TYPE polymer_kb_llm_queue_wait_seconds histogram",
            ]
        )
        for bound, count in queue_buckets:
            lines.append(
                f'polymer_kb_llm_queue_wait_seconds_bucket{{le="{_format_float(bound)}"}} {count}'
            )
        lines.append(f'polymer_kb_llm_queue_wait_seconds_bucket{{le="+Inf"}} {queue_count}')
        lines.append(f"polymer_kb_llm_queue_wait_seconds_sum {_format_float(queue_sum)}")
        lines.append(f"polymer_kb_llm_queue_wait_seconds_count {queue_count}")

        lines.extend(
            [
                "# HELP polymer_kb_llm_active_slots Currently occupied LLM concurrency slots.",
                "# TYPE polymer_kb_llm_active_slots gauge",
                f"polymer_kb_llm_active_slots {active_slots}",
                "# HELP polymer_kb_llm_queue_rejected_total Requests rejected due to LLM queue overflow or timeout.",
                "# TYPE polymer_kb_llm_queue_rejected_total counter",
                f"polymer_kb_llm_queue_rejected_total {queue_rejected}",
                "# HELP polymer_kb_rate_limited_total Requests rejected by token-bucket rate limiting.",
                "# TYPE polymer_kb_rate_limited_total counter",
            ]
        )
        for path_group, value in rate_limited:
            labels = _format_labels({"path_group": path_group})
            lines.append(f"polymer_kb_rate_limited_total{labels} {value}")

        lines.extend(
            [
                "# HELP polymer_kb_tokens_total Total LLM prompt and completion tokens accounted.",
                "# TYPE polymer_kb_tokens_total counter",
            ]
        )
        for (endpoint, token_type), value in tokens:
            labels = _format_labels({"endpoint": endpoint, "token_type": token_type})
            lines.append(f"polymer_kb_tokens_total{labels} {value}")

        lines.extend(
            [
                "# HELP polymer_kb_estimated_cost_rmb_total Estimated LLM token cost in RMB.",
                "# TYPE polymer_kb_estimated_cost_rmb_total counter",
            ]
        )
        for endpoint, value in costs:
            labels = _format_labels({"endpoint": endpoint})
            lines.append(f"polymer_kb_estimated_cost_rmb_total{labels} {_format_float(value)}")

        lines.extend(
            [
                "# HELP polymer_kb_errors_total Total gateway errors by error code.",
                "# TYPE polymer_kb_errors_total counter",
            ]
        )
        for code, value in errors:
            labels = _format_labels({"code": code})
            lines.append(f"polymer_kb_errors_total{labels} {value}")

        if milvus_dur_series:
            lines.extend(
                [
                    "# HELP polymer_kb_milvus_search_duration_seconds Milvus search operation latency in seconds.",
                    "# TYPE polymer_kb_milvus_search_duration_seconds histogram",
                ]
            )
            for op, buckets, total_sum, total_count in milvus_dur_series:
                for bound, count in buckets:
                    labels = _format_labels({"le": _format_float(bound), "operation": op})
                    lines.append(f"polymer_kb_milvus_search_duration_seconds_bucket{labels} {count}")
                inf_labels = _format_labels({"le": "+Inf", "operation": op})
                base_labels = _format_labels({"operation": op})
                lines.append(f"polymer_kb_milvus_search_duration_seconds_bucket{inf_labels} {total_count}")
                lines.append(
                    f"polymer_kb_milvus_search_duration_seconds_sum{base_labels} {_format_float(total_sum)}"
                )
                lines.append(f"polymer_kb_milvus_search_duration_seconds_count{base_labels} {total_count}")

        if milvus_errors:
            lines.extend(
                [
                    "# HELP polymer_kb_milvus_errors_total Total Milvus search errors by operation and error type.",
                    "# TYPE polymer_kb_milvus_errors_total counter",
                ]
            )
            for (op, err_type), value in milvus_errors:
                labels = _format_labels({"operation": op, "error_type": err_type})
                lines.append(f"polymer_kb_milvus_errors_total{labels} {value}")

        pg_stats = _get_pg_pool_stats()
        if pg_stats is not None and (
            bool(pg_stats.get("pool_enabled"))
            or int(pg_stats.get("active") or 0) > 0
            or int(pg_stats.get("idle") or 0) > 0
            or int(pg_stats.get("created") or 0) > 0
        ):
            lines.extend(
                [
                    "# HELP polymer_kb_pg_pool_connections PostgreSQL connection pool size by state.",
                    "# TYPE polymer_kb_pg_pool_connections gauge",
                ]
            )
            for state_key in ("active", "idle", "max_size"):
                val = max(0, int(pg_stats.get(state_key) or 0))
                labels = _format_labels({"state": state_key})
                lines.append(f"polymer_kb_pg_pool_connections{labels} {val}")
            lines.extend(
                [
                    "# HELP polymer_kb_pg_pool_events_total Cumulative PostgreSQL connection pool lifecycle events.",
                    "# TYPE polymer_kb_pg_pool_events_total counter",
                ]
            )
            for event_key in ("created", "reused", "discarded"):
                val = max(0, int(pg_stats.get(event_key) or 0))
                labels = _format_labels({"event": event_key})
                lines.append(f"polymer_kb_pg_pool_events_total{labels} {val}")

        upload_snap = self._poll_cached_provider("upload")
        if upload_snap:
            lines.extend(
                [
                    "# HELP polymer_kb_upload_queue_jobs Current document upload queue jobs by state.",
                    "# TYPE polymer_kb_upload_queue_jobs gauge",
                ]
            )
            for state_key in ("active", "reserved", "stale"):
                if state_key in upload_snap:
                    labels = _format_labels({"state": state_key})
                    lines.append(f"polymer_kb_upload_queue_jobs{labels} {upload_snap[state_key]}")

        outbox_snap = self._poll_cached_provider("outbox")
        if outbox_snap:
            lines.extend(
                [
                    "# HELP polymer_kb_outbox_events Current Milvus sync outbox rows by status.",
                    "# TYPE polymer_kb_outbox_events gauge",
                ]
            )
            for status_key in ("pending", "failed"):
                if status_key in outbox_snap:
                    labels = _format_labels({"status": status_key})
                    lines.append(f"polymer_kb_outbox_events{labels} {outbox_snap[status_key]}")

        cb_snapshots = _get_circuit_breaker_snapshots()
        if cb_snapshots:
            merged_states: dict[str, str] = {}
            for snap in cb_snapshots:
                state = str(snap.get("state") or "").strip().lower()
                if state not in _CIRCUIT_BREAKER_SEVERITY:
                    continue
                raw_name = str(snap.get("name") or "")
                endpoint = _sanitize_bounded_label(raw_name, fallback="default")
                prev_state = merged_states.get(endpoint)
                if prev_state is None:
                    if len(merged_states) >= _MAX_CIRCUIT_BREAKER_ENDPOINTS:
                        continue
                    merged_states[endpoint] = state
                elif _CIRCUIT_BREAKER_SEVERITY[state] > _CIRCUIT_BREAKER_SEVERITY[prev_state]:
                    merged_states[endpoint] = state
            if merged_states:
                cb_lines: list[str] = []
                for endpoint in sorted(merged_states):
                    active_state = merged_states[endpoint]
                    for candidate in _CIRCUIT_BREAKER_STATES:
                        labels = _format_labels({"endpoint": endpoint, "state": candidate})
                        cb_lines.append(
                            f"polymer_kb_circuit_breaker_state{labels} "
                            f"{1 if candidate == active_state else 0}"
                        )
                lines.extend(
                    [
                        "# HELP polymer_kb_circuit_breaker_state Current circuit breaker state per upstream endpoint.",
                        "# TYPE polymer_kb_circuit_breaker_state gauge",
                        *cb_lines,
                    ]
                )

        redis_fallback = _get_redis_fallback_status()
        if redis_fallback:
            lines.extend(
                [
                    "# HELP polymer_kb_redis_fallback_active Whether a Redis rate limiter is in local fallback mode (1=fallback, 0=redis).",
                    "# TYPE polymer_kb_redis_fallback_active gauge",
                ]
            )
            for limiter_name in sorted(redis_fallback):
                labels = _format_labels({"limiter": limiter_name})
                lines.append(
                    f"polymer_kb_redis_fallback_active{labels} {redis_fallback[limiter_name]}"
                )

        return "\n".join(lines) + "\n"


_OBSERVER_LOCK = threading.Lock()
_OBSERVED_REGISTRIES: weakref.WeakKeyDictionary[
    GatewayMetricsRegistry, weakref.finalize | None
] = weakref.WeakKeyDictionary()


def _safe_invoke_unregister(unregister_fn: Callable[[], None]) -> None:
    try:
        unregister_fn()
    except Exception:  # noqa: BLE001 - finalizer must never raise
        return


def attach_dashscope_usage_observer(registry: GatewayMetricsRegistry) -> bool:
    """Idempotently attach a real DashScope token-usage observer to ``registry``.

    Automatically unregisters the observer callback via ``weakref.finalize``
    when ``registry`` is garbage-collected, preventing closure leaks in the
    global DashScope observer list.
    """

    with _OBSERVER_LOCK:
        if registry in _OBSERVED_REGISTRIES:
            return True

    dashscope_mod = sys.modules.get("polymer_kb.clients.dashscope")
    if dashscope_mod is None:
        try:
            from polymer_kb.clients import dashscope as dashscope_mod
        except Exception:  # noqa: BLE001 - optional defensive wiring
            return False

    register_fn = getattr(dashscope_mod, "register_usage_observer", None)
    if not callable(register_fn):
        return False

    registry_ref = weakref.ref(registry)

    def _on_usage(rec: Any) -> None:
        target = registry_ref()
        if target is None:
            return
        if bool(getattr(rec, "cached", False)):
            return
        raw_p = getattr(rec, "prompt_tokens", 0)
        raw_c = getattr(rec, "completion_tokens", 0)
        p_tok = int(raw_p) if isinstance(raw_p, int) and not isinstance(raw_p, bool) else 0
        c_tok = int(raw_c) if isinstance(raw_c, int) and not isinstance(raw_c, bool) else 0
        if p_tok <= 0 and c_tok <= 0:
            return
        op_label = _sanitize_bounded_label(
            str(getattr(rec, "operation", "") or "unknown"),
            fallback="unknown",
        )
        target.record_tokens(
            endpoint=f"dashscope:{op_label}",
            prompt_tokens=max(0, p_tok),
            completion_tokens=max(0, c_tok),
        )

    with _OBSERVER_LOCK:
        if registry in _OBSERVED_REGISTRIES:
            return True
        try:
            unregister = register_fn(_on_usage)
        except Exception:  # noqa: BLE001 - observer registration must not crash app creation
            return False
        finalizer: weakref.finalize | None = None
        if callable(unregister):
            finalizer = weakref.finalize(registry, _safe_invoke_unregister, unregister)
        _OBSERVED_REGISTRIES[registry] = finalizer
        return True


_MILVUS_OBSERVER_LOCK = threading.Lock()
_MILVUS_OBSERVED_REGISTRIES: weakref.WeakKeyDictionary[
    GatewayMetricsRegistry, weakref.finalize | None
] = weakref.WeakKeyDictionary()


def attach_milvus_metrics_observer(registry: GatewayMetricsRegistry) -> bool:
    """Idempotently attach a Milvus search latency/error observer to ``registry``.

    Uses ``weakref.finalize`` to unregister cleanly when ``registry`` is collected.
    """

    with _MILVUS_OBSERVER_LOCK:
        if registry in _MILVUS_OBSERVED_REGISTRIES:
            return True

    milvus_mod = sys.modules.get("polymer_kb.sync.milvus_store")
    if milvus_mod is None:
        return False

    register_fn = getattr(milvus_mod, "register_milvus_metrics_observer", None)
    if not callable(register_fn):
        return False

    registry_ref = weakref.ref(registry)

    def _on_milvus(operation: str, duration_s: float, error_type: str | None = None) -> None:
        target = registry_ref()
        if target is None:
            return
        target.observe_milvus_search(operation, duration_s, error_type=error_type)

    with _MILVUS_OBSERVER_LOCK:
        if registry in _MILVUS_OBSERVED_REGISTRIES:
            return True
        try:
            unregister = register_fn(_on_milvus)
        except Exception:  # noqa: BLE001 - observer registration must not crash app creation
            return False
        finalizer: weakref.finalize | None = None
        if callable(unregister):
            finalizer = weakref.finalize(registry, _safe_invoke_unregister, unregister)
        _MILVUS_OBSERVED_REGISTRIES[registry] = finalizer
        return True


_DEFAULT_REGISTRY_LOCK = threading.Lock()
_DEFAULT_REGISTRY: GatewayMetricsRegistry | None = None


def get_metrics_registry() -> GatewayMetricsRegistry:
    """Return the process-wide default :class:`GatewayMetricsRegistry`."""

    global _DEFAULT_REGISTRY
    with _DEFAULT_REGISTRY_LOCK:
        if _DEFAULT_REGISTRY is None:
            _DEFAULT_REGISTRY = GatewayMetricsRegistry()
        return _DEFAULT_REGISTRY


def reset_metrics_registry() -> GatewayMetricsRegistry:
    """Reset the process-wide default metrics registry and return it."""

    registry = get_metrics_registry()
    registry.reset()
    return registry


__all__ = [
    "DEFAULT_COMPLETION_COST_RMB_PER_1K",
    "DEFAULT_LATENCY_BUCKETS",
    "DEFAULT_PROMPT_COST_RMB_PER_1K",
    "PROMETHEUS_CONTENT_TYPE",
    "GatewayMetricsRegistry",
    "_normalize_path_group",
    "attach_dashscope_usage_observer",
    "attach_milvus_metrics_observer",
    "estimate_cost_rmb",
    "estimate_token_count",
    "get_metrics_registry",
    "reset_metrics_registry",
]
