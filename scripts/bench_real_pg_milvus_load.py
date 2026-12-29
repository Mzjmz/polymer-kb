"""Dual-track real PostgreSQL + Milvus + multi-worker load benchmark for polymer-kb.

Replaces the historical in-process mock ASGI benchmark
(``git show 9266519:docs/LOAD_BENCHMARK_REPORT.md``, 544.89 ms total) with two
honest, strictly separated measurement tracks:

1. **Track 1 (``local_saturation``)**:
   - Launches a real multi-process Uvicorn gateway (default 2 workers) wired to
     real local PostgreSQL (``polymer_kb_commercial_v2``) and real local Milvus
     (``polymer_knowledge_chunks_commercial_v2``).
   - Enforces PostgreSQL server-side read-only mode via DSN
     ``options=-c default_transaction_read_only=on``.
   - Uses optional Redis only if ``--redis-url`` is provided AND reachable via
     RESP PING (supporting ``rediss://`` TLS and ACL ``AUTH``); otherwise
     explicitly marks ``redis_mode="disabled_local"``.
   - Stubs only the external DashScope HTTP layer using precomputed 2048-dim
     vectors (cached on D: at ``D:\\polymer-kb-backups\\v1c_bench_vectors.json``)
     plus deterministic jitter latency (``--stub-jitter-ms``), so every Mode A/B/C
     query exercises real PostgreSQL ``corpus_generations`` / ``v_searchable_properties``
     and real Milvus HNSW+BM25 hybrid retrieval.
   - Redirects Uvicorn stdout/stderr to a log file under ``D:\\polymer-kb-backups\\``
     (never un-drained ``PIPE``), closes the runtime cleanly on FastAPI lifespan
     shutdown, and probes ``/metrics`` with short ``Connection: close`` requests
     until every observed worker OS PID is verified at ``polymer_kb_llm_active_slots=0``.

2. **Track 2 (``real_api_smoke``)**:
   - Runs low-concurrency (default ``c=1`` and ``c=2``) cold-start E2E queries
     against the **real** DashScope API, real PostgreSQL (server-side read-only),
     and real Milvus, giving **each concurrency tier its own isolated empty LLM
     cache directory** under ``D:\\polymer-kb-backups\\``.
   - Measures real ``live_api_calls``, ``cache_hits`` (via thin observation wrapper
     around ``DashScopeClient`` return values, since disk hits do not emit usage
     observer callbacks), ``cache_hit_rate``, ``abstained_count``, failure rate,
     circuit-breaker snapshots (including non-zero ``consecutive_failures``), and
     P50/P95/Max E2E latency.

Safety guardrails:
- Strictly fail-closed validation rejects any path/query/fragment/encoding/DSN
  tricks targeting frozen database ``polymer_kb`` (re-checked inside child worker).
- All default caches, logs, temp dirs, and outputs reside under
  ``D:\\polymer-kb-backups\\`` (never C: drive).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import signal
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlencode, urlsplit, urlunsplit

import httpx

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from polymer_kb.clients.dashscope import (
    EmbeddingResponse,
    ExtractionResponse,
    RerankItem,
    RerankResponse,
    get_circuit_breaker_snapshots,
    register_usage_observer,
)

DEFAULT_PG_DB = "polymer_kb_commercial_v2"
DEFAULT_COLLECTION = "polymer_knowledge_chunks_commercial_v2"
DEFAULT_BACKUP_ROOT = Path(r"D:\polymer-kb-backups")
DEFAULT_VECTORS_CACHE = DEFAULT_BACKUP_ROOT / "v1c_bench_vectors.json"
DEFAULT_WARMUP_CACHE_DIR = DEFAULT_BACKUP_ROOT / "v1c_embed_warmup_cache"
DEFAULT_OUTPUT_JSON = DEFAULT_BACKUP_ROOT / "v1c_real_load_bench.json"
DEFAULT_EMBEDDING_MODEL = "qwen3.7-text-embedding"
DEFAULT_EMBEDDING_DIM = 2048
DEFAULT_WORKERS = 2
DEFAULT_CONCURRENCIES = "4,8,16,32"
DEFAULT_SMOKE_CONCURRENCIES = "1,2"
DEFAULT_REQUESTS_PER_TIER = 40
DEFAULT_STUB_JITTER_MS = 20.0
DEFAULT_FROZEN_DBS: frozenset[str] = frozenset({"polymer_kb"})

# NOTE: src/polymer_kb/api/app.py exposes GET /readyz (not /api/v1/readiness).
READINESS_ROUTE = "/readyz"
HEALTHZ_ROUTE = "/healthz"
QUERY_ROUTE = "/api/v1/query"
METRICS_ROUTE = "/metrics"

HISTORICAL_MOCK_BENCH_REF = {
    "script": "scripts/bench_gateway_load.py",
    "report": "git show 9266519:docs/LOAD_BENCHMARK_REPORT.md",
    "total_duration_ms": 544.89,
    "run_at_utc": "2026-12-25T04:26:12.452827+00:00",
    "note": (
        "Historical in-process ASGI benchmark using httpx.ASGITransport with mocked "
        "upstream LLM transports and in-memory DB stubs; retained solely for comparison."
    ),
}

_VALID_PG_DB_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_FORBIDDEN_DB_TOKENS = ("/", "\\", "?", "#", "..", "%", "://")
_READONLY_PG_OPTION = "-c default_transaction_read_only=on"

_CORPUS_GEN_EXPLAIN_SQL = """
EXPLAIN (ANALYZE, FORMAT JSON)
SELECT scope_tag, gen_seq
FROM corpus_generations
WHERE scope_tag IN (%(scope)s, '*global*')
ORDER BY scope_tag
"""

_PG_STAT_ACTIVITY_SQL = """
SELECT
    COUNT(*)::int AS total_conns,
    COUNT(*) FILTER (WHERE state = 'active')::int AS active_conns
FROM pg_stat_activity
WHERE datname = %(db_name)s
"""

_METRIC_LINE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+"
    r"([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)$"
)


def build_benchmark_queries() -> list[dict[str, Any]]:
    """Return the fixed 12-query polymer workload covering Mode A, B, and C."""

    return [
        # Mode A: structured property gate (v_searchable_properties, no literature supplement)
        {
            "id": "A1",
            "mode": "A",
            "query": "PA66 tensile strength >= 150 MPa",
            "payload": {
                "query": "PA66 tensile strength >= 150 MPa",
                "structured_query": {
                    "polymer_family": "PA66",
                    "predicates": [
                        {
                            "property_name_std": "tensile_strength",
                            "comparator": "gte",
                            "value_si": 150.0,
                        }
                    ],
                },
                "enable_mode_a_routing": True,
                "fetch_mode_a_supplementary_context": False,
                "top_k": 5,
            },
        },
        {
            "id": "A2",
            "mode": "A",
            "query": "PA66 UL94 V-0 flame retardant grades",
            "payload": {
                "query": "PA66 UL94 V-0 flame retardant grades",
                "structured_query": {
                    "polymer_family": "PA66",
                    "predicates": [
                        {
                            "property_name_std": "ul94_rating",
                            "enum_value_std": "V-0",
                            "ul94_at_least": True,
                        }
                    ],
                },
                "enable_mode_a_routing": True,
                "fetch_mode_a_supplementary_context": False,
                "top_k": 5,
            },
        },
        {
            "id": "A3",
            "mode": "A",
            "query": "PC HDT >= 120 degC",
            "payload": {
                "query": "PC HDT >= 120 degC",
                "structured_query": {
                    "polymer_family": "PC",
                    "predicates": [
                        {
                            "property_name_std": "hdt",
                            "comparator": "gte",
                            "value_si": 120.0,
                        }
                    ],
                },
                "enable_mode_a_routing": True,
                "fetch_mode_a_supplementary_context": False,
                "top_k": 5,
            },
        },
        {
            "id": "A4",
            "mode": "A",
            "query": "PBT flexural modulus >= 8000 MPa",
            "payload": {
                "query": "PBT flexural modulus >= 8000 MPa",
                "structured_query": {
                    "polymer_family": "PBT",
                    "predicates": [
                        {
                            "property_name_std": "flexural_modulus",
                            "comparator": "gte",
                            "value_si": 8000.0,
                        }
                    ],
                },
                "enable_mode_a_routing": True,
                "fetch_mode_a_supplementary_context": False,
                "top_k": 5,
            },
        },
        # Mode B: literature hybrid retrieval (Milvus HNSW + BM25)
        {
            "id": "B1",
            "mode": "B",
            "query": "玻璃纤维增强PA66的界面结合机理是什么？",
            "payload": {
                "query": "玻璃纤维增强PA66的界面结合机理是什么？",
                "enable_mode_a_routing": False,
                "top_k": 5,
            },
        },
        {
            "id": "B2",
            "mode": "B",
            "query": "How does moisture absorption affect the mechanical properties of polyamide 66?",
            "payload": {
                "query": "How does moisture absorption affect the mechanical properties of polyamide 66?",
                "enable_mode_a_routing": False,
                "top_k": 5,
            },
        },
        {
            "id": "B3",
            "mode": "B",
            "query": "阻燃剂在聚酰胺材料中的协效阻燃机理与成炭作用",
            "payload": {
                "query": "阻燃剂在聚酰胺材料中的协效阻燃机理与成炭作用",
                "enable_mode_a_routing": False,
                "top_k": 5,
            },
        },
        {
            "id": "B4",
            "mode": "B",
            "query": "What causes thermal oxidative degradation and yellowing in polycarbonate?",
            "payload": {
                "query": "What causes thermal oxidative degradation and yellowing in polycarbonate?",
                "enable_mode_a_routing": False,
                "top_k": 5,
            },
        },
        # Mode C: composite structured gate + literature mechanism context
        {
            "id": "C1",
            "mode": "C",
            "query": "PA66 拉伸强度大于150 MPa 的牌号，并解释玻纤增强机理",
            "payload": {
                "query": "PA66 拉伸强度大于150 MPa 的牌号，并解释玻纤增强机理",
                "structured_query": {
                    "polymer_family": "PA66",
                    "predicates": [
                        {
                            "property_name_std": "tensile_strength",
                            "comparator": "gte",
                            "value_si": 150.0,
                        }
                    ],
                },
                "enable_mode_a_routing": True,
                "fetch_mode_a_supplementary_context": True,
                "top_k": 5,
            },
        },
        {
            "id": "C2",
            "mode": "C",
            "query": "PA66 UL94 V-0 阻燃等级牌号及阻燃作用机理",
            "payload": {
                "query": "PA66 UL94 V-0 阻燃等级牌号及阻燃作用机理",
                "structured_query": {
                    "polymer_family": "PA66",
                    "predicates": [
                        {
                            "property_name_std": "ul94_rating",
                            "enum_value_std": "V-0",
                            "ul94_at_least": True,
                        }
                    ],
                },
                "enable_mode_a_routing": True,
                "fetch_mode_a_supplementary_context": True,
                "top_k": 5,
            },
        },
        {
            "id": "C3",
            "mode": "C",
            "query": "PC 热变形温度高于120℃的牌号及耐热改性原理",
            "payload": {
                "query": "PC 热变形温度高于120℃的牌号及耐热改性原理",
                "structured_query": {
                    "polymer_family": "PC",
                    "predicates": [
                        {
                            "property_name_std": "hdt",
                            "comparator": "gte",
                            "value_si": 120.0,
                        }
                    ],
                },
                "enable_mode_a_routing": True,
                "fetch_mode_a_supplementary_context": True,
                "top_k": 5,
            },
        },
        {
            "id": "C4",
            "mode": "C",
            "query": "PBT 弯曲模量大于8000 MPa 的材料及结晶行为对刚性的影响",
            "payload": {
                "query": "PBT 弯曲模量大于8000 MPa 的材料及结晶行为对刚性的影响",
                "structured_query": {
                    "polymer_family": "PBT",
                    "predicates": [
                        {
                            "property_name_std": "flexural_modulus",
                            "comparator": "gte",
                            "value_si": 8000.0,
                        }
                    ],
                },
                "enable_mode_a_routing": True,
                "fetch_mode_a_supplementary_context": True,
                "top_k": 5,
            },
        },
    ]


def validate_target_db(
    pg_db: str,
    *,
    allow_frozen_readonly: bool = False,
    frozen_dbs: Sequence[str] | None = None,
) -> str:
    """Strictly validate target DB identifier and block frozen DBs (fail-closed)."""

    raw = str(pg_db or "")
    if not raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("Target --pg-db must be a non-empty valid identifier.")
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Target --pg-db must not be empty.")

    protected = {
        str(name).strip().rstrip("/").lower()
        for name in (frozen_dbs if frozen_dbs is not None else DEFAULT_FROZEN_DBS)
        if str(name).strip()
    }
    protected.add("polymer_kb")

    # If a full DSN is supplied, reject it unless it cleanly parses and neither
    # its path nor any dbname query parameter references a frozen DB.
    if "://" in cleaned:
        parsed = urlsplit(cleaned)
        if parsed.scheme.lower() not in {"postgresql", "postgres"}:
            raise ValueError(f"Unsupported DSN scheme in --pg-db: {cleaned!r}")
        if parsed.fragment:
            raise ValueError(f"Fragment not allowed in --pg-db DSN: {cleaned!r}")
        raw_path = unquote(parsed.path or "")
        if not raw_path.startswith("/") or raw_path.count("/") != 1:
            raise ValueError(f"Invalid DSN path in --pg-db: {cleaned!r}")
        candidate = raw_path[1:]
        for q_key, q_val in parse_qsl(parsed.query, keep_blank_values=True):
            if q_key.lower() == "dbname":
                q_cand = unquote(q_val).strip()
                if q_cand.lower() in protected and not allow_frozen_readonly:
                    raise ValueError(
                        f"Refusing to connect to frozen database {q_cand!r} via DSN query."
                    )
                if not _VALID_PG_DB_RE.fullmatch(q_cand):
                    raise ValueError(f"Invalid dbname query parameter in DSN: {q_cand!r}")
                candidate = q_cand
        if not _VALID_PG_DB_RE.fullmatch(candidate):
            raise ValueError(
                f"Invalid PostgreSQL database identifier extracted from DSN: {candidate!r}"
            )
    else:
        if any(ch.isspace() for ch in cleaned):
            raise ValueError(f"Whitespace not allowed in --pg-db: {cleaned!r}")
        if any(tok in cleaned for tok in _FORBIDDEN_DB_TOKENS):
            raise ValueError(
                f"Forbidden path/query/encoding character in --pg-db: {cleaned!r}. "
                f"Pass a plain database identifier such as {DEFAULT_PG_DB!r}."
            )
        if not _VALID_PG_DB_RE.fullmatch(cleaned):
            raise ValueError(
                f"Invalid PostgreSQL database identifier: {cleaned!r}. "
                f"Expected pattern {_VALID_PG_DB_RE.pattern!r}."
            )
        candidate = cleaned

    if candidate.lower() in protected and not allow_frozen_readonly:
        raise ValueError(
            f"Refusing to connect to frozen database {candidate!r}. "
            f"Target the commercial DB ({DEFAULT_PG_DB!r}) or pass "
            "--allow-frozen-readonly explicitly for read-only inspection."
        )
    return candidate


def append_readonly_dsn_option(dsn: str) -> str:
    """Ensure PostgreSQL DSN enforces server-side default_transaction_read_only=on."""

    parts = urlsplit(dsn)
    params = parse_qsl(parts.query, keep_blank_values=True)
    updated: list[tuple[str, str]] = []
    saw_options = False
    for key, val in params:
        if key == "options":
            saw_options = True
            if "default_transaction_read_only=on" not in val:
                val = f"{val.strip()} {_READONLY_PG_OPTION}".strip()
        updated.append((key, val))
    if not saw_options:
        updated.append(("options", _READONLY_PG_OPTION))
    new_query = urlencode(updated, quote_via=quote)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def parse_int_list(raw: str, *, flag_name: str) -> list[int]:
    """Parse a comma-separated list of positive integers."""

    items: list[int] = []
    for part in str(raw or "").split(","):
        token = part.strip()
        if not token:
            continue
        try:
            val = int(token)
        except ValueError as exc:
            raise ValueError(f"{flag_name} contains non-integer value {token!r}") from exc
        if val < 1:
            raise ValueError(f"{flag_name} values must be >= 1, got {val}")
        items.append(val)
    if not items:
        raise ValueError(f"{flag_name} must specify at least one positive integer.")
    return items


def percentile(samples: Sequence[float], pct: float) -> float:
    """Compute linear-interpolated percentile (0..100) using stdlib only."""

    if not samples:
        return 0.0
    ordered = sorted(float(v) for v in samples)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    clamped = max(0.0, min(100.0, float(pct)))
    rank = (clamped / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(ordered[lo], 3)
    frac = rank - lo
    return round(ordered[lo] * (1.0 - frac) + ordered[hi] * frac, 3)


def summarize_latencies(
    latencies_ms: Sequence[float],
    *,
    wall_time_ms: float | None = None,
) -> dict[str, Any]:
    """Return count, P50/P95/P99/Max/Mean latency stats and optional throughput RPS."""

    count = len(latencies_ms)
    mean_ms = round(sum(latencies_ms) / count, 3) if count else 0.0
    summary: dict[str, Any] = {
        "count": count,
        "p50_ms": percentile(latencies_ms, 50.0),
        "p95_ms": percentile(latencies_ms, 95.0),
        "p99_ms": percentile(latencies_ms, 99.0),
        "max_ms": round(max(latencies_ms), 3) if count else 0.0,
        "mean_ms": mean_ms,
    }
    if wall_time_ms is not None:
        summary["wall_time_ms"] = round(float(wall_time_ms), 3)
        summary["throughput_rps"] = (
            round(count / (wall_time_ms / 1000.0), 2) if wall_time_ms > 0 else 0.0
        )
    return summary


def summarize_records(
    records: Sequence[Mapping[str, Any]],
    *,
    wall_time_ms: float,
) -> dict[str, Any]:
    """Aggregate request outcome records into overall and per-route summaries."""

    all_latencies = [float(r["latency_ms"]) for r in records]
    status_counts = Counter(str(r["status_code"]) for r in records)
    by_route_raw: dict[str, list[Mapping[str, Any]]] = {}
    for rec in records:
        route_key = str(rec["route_label"])
        by_route_raw.setdefault(route_key, []).append(rec)

    by_route: dict[str, Any] = {}
    for route_key in sorted(by_route_raw):
        bucket = by_route_raw[route_key]
        lats = [float(r["latency_ms"]) for r in bucket]
        statuses = Counter(str(r["status_code"]) for r in bucket)
        stats = summarize_latencies(lats)
        stats["status_counts"] = dict(sorted(statuses.items()))
        by_route[route_key] = stats

    pid_counts = Counter(str(r.get("worker_pid", "unknown")) for r in records)
    error_count = sum(
        1 for r in records if int(r.get("status_code", 0)) >= 400 or r.get("error")
    )
    abstained_count = sum(1 for r in records if bool(r.get("abstained", False)))
    overall = summarize_latencies(all_latencies, wall_time_ms=wall_time_ms)
    overall["status_counts"] = dict(sorted(status_counts.items()))
    overall["error_count"] = error_count
    overall["error_rate"] = round(error_count / len(records), 4) if records else 0.0
    overall["abstained_count"] = abstained_count
    overall["pid_counts"] = dict(sorted(pid_counts.items()))
    overall["by_route"] = by_route
    return overall


def deterministic_unit_vector(text: str, dimensions: int) -> list[float]:
    """Generate a reproducible L2-normalized vector of length ``dimensions``."""

    if dimensions < 1:
        raise ValueError("dimensions must be >= 1")
    seed = hashlib.sha256(f"{text}::{dimensions}".encode()).digest()
    values: list[float] = []
    block_idx = 0
    while len(values) < dimensions:
        block = hashlib.sha256(seed + struct.pack(">I", block_idx)).digest()
        block_idx += 1
        for offset in range(0, len(block), 4):
            if len(values) >= dimensions:
                break
            raw = struct.unpack(">I", block[offset : offset + 4])[0]
            values.append((raw / 2147483647.5) - 1.0)
    norm = math.sqrt(sum(v * v for v in values)) or 1.0
    return [v / norm for v in values]


def load_vectors_cache(
    path: Path,
    *,
    expected_dim: int = DEFAULT_EMBEDDING_DIM,
) -> dict[str, list[float]]:
    """Load precomputed query vectors from JSON, validating dimensionality."""

    if not path.is_file():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    raw_vectors = payload.get("vectors") if isinstance(payload, dict) else None
    if not isinstance(raw_vectors, dict):
        return {}
    loaded: dict[str, list[float]] = {}
    for key, vec in raw_vectors.items():
        if not isinstance(key, str) or not isinstance(vec, list):
            continue
        if len(vec) != expected_dim:
            continue
        loaded[key.strip()] = [float(x) for x in vec]
    return loaded


def save_vectors_cache(
    path: Path,
    vectors: Mapping[str, Sequence[float]],
    *,
    embedding_model: str,
    dimensions: int,
) -> None:
    """Persist precomputed query vectors atomically to ``path``."""

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "embedding_model": embedding_model,
        "dimensions": dimensions,
        "created_at_utc": datetime.now(UTC).isoformat(),
        "vector_count": len(vectors),
        "vectors": {k: [float(x) for x in v] for k, v in sorted(vectors.items())},
    }
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp_path.replace(path)


def ensure_vectors_cache(
    cache_path: Path,
    queries: Sequence[Mapping[str, Any]],
    *,
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
    dimensions: int = DEFAULT_EMBEDDING_DIM,
    warmup_cache_dir: Path = DEFAULT_WARMUP_CACHE_DIR,
) -> dict[str, Any]:
    """Populate missing query vectors once via real DashScope embedding."""

    existing = load_vectors_cache(cache_path, expected_dim=dimensions)
    target_texts = list(
        dict.fromkeys(str(q["query"]).strip() for q in queries if str(q.get("query", "")).strip())
    )
    missing = [t for t in target_texts if t not in existing]
    if not missing:
        return {
            "path": str(cache_path),
            "warmup_cache_dir": str(warmup_cache_dir),
            "cached_count": len(existing),
            "fetched_count": 0,
            "dimensions": dimensions,
            "embedding_model": embedding_model,
        }

    from polymer_kb.clients.dashscope import DashScopeClient
    from polymer_kb.config import get_settings

    settings = get_settings()
    warmup_cache_dir.mkdir(parents=True, exist_ok=True)
    client = DashScopeClient(
        warmup_cache_dir,
        api_key=settings.dashscope_api_key,
        base_url=settings.dashscope_base_url,
        rerank_url=getattr(settings, "dashscope_rerank_url", None),
        rerank_api_format=getattr(settings, "rerank_api_format", "dashscope"),
        trust_env=True,
    )
    try:
        resp = client.embed_texts(missing, model_id=embedding_model, dimensions=dimensions)
        for text, vec in zip(missing, resp.vectors, strict=True):
            existing[text] = [float(x) for x in vec]
    finally:
        client.close()

    save_vectors_cache(
        cache_path,
        existing,
        embedding_model=embedding_model,
        dimensions=dimensions,
    )
    return {
        "path": str(cache_path),
        "warmup_cache_dir": str(warmup_cache_dir),
        "cached_count": len(existing),
        "fetched_count": len(missing),
        "dimensions": dimensions,
        "embedding_model": embedding_model,
    }


class LocalStubDashScopeClient:
    """Deterministic DashScope stub for Track 1 local saturation benchmarks.

    Only external HTTP calls are stubbed; real PostgreSQL and real Milvus
    continue to execute every Mode A/B/C query. Does not short-circuit on disk
    cache so every request experiences the configured deterministic jitter.
    """

    def __init__(
        self,
        cache_dir: Path | str | None = None,
        *,
        vectors: Mapping[str, Sequence[float]] | None = None,
        stub_jitter_ms: float = DEFAULT_STUB_JITTER_MS,
        jitter_spread_ratio: float = 0.2,
        sleep_fn: Callable[[float], None] | None = None,
        **_kwargs: Any,
    ) -> None:
        self._cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._vectors: dict[str, list[float]] = {
            str(k).strip(): [float(x) for x in v] for k, v in (vectors or {}).items()
        }
        self._stub_jitter_ms = max(0.0, float(stub_jitter_ms))
        self._jitter_spread_ratio = max(0.0, min(0.9, float(jitter_spread_ratio)))
        self._sleep_fn = time.sleep if sleep_fn is None else sleep_fn
        self._lock = threading.Lock()
        self._call_counter = 0
        self.embed_calls = 0
        self.rerank_calls = 0
        self.extract_calls = 0
        self.exact_vector_hits = 0
        self.fallback_vector_hits = 0
        self.offline_replay_only = False
        self.base_url = "https://stub-dashscope.local/compatible-mode/v1"
        self.rerank_url = "https://stub-dashscope.local/rerank"
        self.rerank_api_format = "dashscope"

    def _compute_jitter_ms(self, key: str) -> float:
        if self._stub_jitter_ms <= 0.0:
            return 0.0
        with self._lock:
            idx = self._call_counter
            self._call_counter += 1
        if self._jitter_spread_ratio == 0.0:
            return self._stub_jitter_ms
        digest = hashlib.sha256(f"{idx}:{key}".encode()).digest()
        unit = (digest[0] / 255.0) * 2.0 - 1.0
        jitter = self._stub_jitter_ms * (1.0 + unit * self._jitter_spread_ratio)
        return max(0.0, jitter)

    def _sleep_jitter(self, key: str) -> float:
        ms = self._compute_jitter_ms(key)
        if ms > 0.0:
            self._sleep_fn(ms / 1000.0)
        return ms

    def embed_texts(
        self,
        texts: Sequence[str],
        model_id: str = DEFAULT_EMBEDDING_MODEL,
        dimensions: int = DEFAULT_EMBEDDING_DIM,
        **_kwargs: Any,
    ) -> EmbeddingResponse:
        self._sleep_jitter(f"embed:{len(texts)}")
        vectors: list[list[float]] = []
        exact_hits = 0
        fallback_hits = 0
        for raw_text in texts:
            key = str(raw_text).strip()
            cached = self._vectors.get(key)
            if cached is not None and len(cached) == dimensions:
                vectors.append(list(cached))
                exact_hits += 1
            else:
                vectors.append(deterministic_unit_vector(key, dimensions))
                fallback_hits += 1
        with self._lock:
            self.embed_calls += 1
            self.exact_vector_hits += exact_hits
            self.fallback_vector_hits += fallback_hits
        return EmbeddingResponse(
            vectors=vectors,
            model_id=model_id,
            dimensions=dimensions,
            cache_hits=exact_hits,
            cache_misses=fallback_hits,
        )

    def rerank(
        self,
        query: str,
        documents: Sequence[str],
        model_id: str = "qwen3.7-text-rerank",
        top_n: int | None = None,
        instruct: str | None = None,
        **_kwargs: Any,
    ) -> RerankResponse:
        self._sleep_jitter(f"rerank:{len(documents)}")
        with self._lock:
            self.rerank_calls += 1
        q_tokens = {tok for tok in re.findall(r"[a-zA-Z0-9\u4e00-\u9fff]+", query.lower()) if tok}
        scored: list[RerankItem] = []
        for idx, doc in enumerate(documents):
            doc_text = str(doc)
            d_tokens = {
                tok for tok in re.findall(r"[a-zA-Z0-9\u4e00-\u9fff]+", doc_text.lower()) if tok
            }
            overlap = (len(q_tokens & d_tokens) / max(1, len(q_tokens))) if q_tokens else 0.0
            score = round(min(0.99, max(0.05, 0.55 + 0.30 * overlap - 0.02 * idx)), 6)
            scored.append(RerankItem(index=idx, relevance_score=score, document=doc_text))
        scored.sort(key=lambda item: (-item.relevance_score, item.index))
        if top_n is not None and top_n > 0:
            scored = scored[:top_n]
        return RerankResponse(results=scored, model_id=model_id, from_cache=False)

    def extract_structured(
        self,
        content_hash: str,
        messages: Sequence[Mapping[str, Any]],
        model_id: str,
        prompt_version: str,
        schema_version: str,
        **_kwargs: Any,
    ) -> ExtractionResponse:
        self._sleep_jitter(f"extract:{content_hash[:12]}")
        with self._lock:
            self.extract_calls += 1
        payload = {"unparseable": True}
        return ExtractionResponse(
            cache_key=content_hash,
            model_id=model_id,
            prompt_version=prompt_version,
            schema_version=schema_version,
            content=json.dumps(payload),
            parsed_json=payload,
            usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            from_cache=False,
        )

    def close(self) -> None:
        return None


def _build_resp_auth_command(username: str | None, password: str | None) -> bytes | None:
    if not password:
        return None
    pw_bytes = password.encode("utf-8")
    if username:
        user_bytes = username.encode("utf-8")
        return (
            f"*3\r\n$4\r\nAUTH\r\n${len(user_bytes)}\r\n".encode("ascii")
            + user_bytes
            + f"\r\n${len(pw_bytes)}\r\n".encode("ascii")
            + pw_bytes
            + b"\r\n"
        )
    return (
        f"*2\r\n$4\r\nAUTH\r\n${len(pw_bytes)}\r\n".encode("ascii")
        + pw_bytes
        + b"\r\n"
    )


def probe_redis(redis_url: str | None, *, timeout_s: float = 1.5) -> tuple[str, str]:
    """Probe Redis reachability honestly using RESP PING (TLS + ACL aware)."""

    cleaned = str(redis_url or "").strip()
    if not cleaned:
        return "disabled_local", "no --redis-url supplied"
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname:
        return "disabled_local", f"invalid redis URL scheme/host: {cleaned!r}"
    host = parsed.hostname
    port = parsed.port or 6379
    username = unquote(parsed.username) if parsed.username else None
    password = unquote(parsed.password) if parsed.password else None
    try:
        raw_sock = socket.create_connection((host, port), timeout=timeout_s)
        raw_sock.settimeout(timeout_s)
        sock: socket.socket
        if parsed.scheme == "rediss":
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            sock = raw_sock
        with sock:
            auth_cmd = _build_resp_auth_command(username, password)
            if auth_cmd is not None:
                sock.sendall(auth_cmd)
                auth_reply = sock.recv(128)
                if not auth_reply.startswith(b"+OK"):
                    return "disabled_local", "redis AUTH rejected"
            sock.sendall(b"*1\r\n$4\r\nPING\r\n")
            reply = sock.recv(128)
            if b"PONG" in reply:
                mode_note = "TLS" if parsed.scheme == "rediss" else "plain TCP"
                return "enabled_external", f"reachable at {host}:{port} ({mode_note})"
            return "disabled_local", f"unexpected PING reply: {reply!r}"
    except OSError as exc:
        return "disabled_local", f"unreachable ({type(exc).__name__}: {exc})"


def _build_pg_dsn(pg_db: str, *, read_only: bool = True) -> str:
    from polymer_kb.config import get_settings

    settings = get_settings()
    user = quote_plus(settings.pg_user)
    password = quote_plus(settings.pg_password)
    dsn = f"postgresql://{user}:{password}@{settings.pg_host}:{settings.pg_port}/{pg_db}"
    return append_readonly_dsn_option(dsn) if read_only else dsn


def measure_corpus_generations_explain(
    database_url: str,
    *,
    scope: str = "public",
) -> dict[str, Any]:
    """Run read-only EXPLAIN (ANALYZE, FORMAT JSON) on corpus_generations lookup."""

    import psycopg

    with psycopg.connect(database_url, connect_timeout=10) as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SET default_transaction_read_only = on")
            cur.execute(_CORPUS_GEN_EXPLAIN_SQL, {"scope": scope})
            row = cur.fetchone()
    if not row or not row[0]:
        raise RuntimeError("EXPLAIN (ANALYZE, FORMAT JSON) returned no plan payload.")
    raw_plan = row[0]
    plan_list = json.loads(raw_plan) if isinstance(raw_plan, str) else raw_plan
    root = plan_list[0]
    exec_ms = float(root.get("Execution Time", 0.0))
    plan_ms = float(root.get("Planning Time", 0.0))
    node_types: list[str] = []

    def _walk(node: Mapping[str, Any]) -> None:
        nt = node.get("Node Type")
        if isinstance(nt, str):
            node_types.append(nt)
        for child in node.get("Plans") or ():
            if isinstance(child, Mapping):
                _walk(child)

    if isinstance(root.get("Plan"), Mapping):
        _walk(root["Plan"])
    planner_note = (
        "Small-table planner choice (Seq Scan + Sort on tiny corpus_generations table)."
        if "Seq Scan" in node_types
        else "Index-backed lookup."
    )
    return {
        "execution_time_ms": round(exec_ms, 4),
        "planning_time_ms": round(plan_ms, 4),
        "total_time_ms": round(exec_ms + plan_ms, 4),
        "node_types": node_types,
        "under_1ms": exec_ms < 1.0,
        "planner_note": planner_note,
    }


class _PgActivitySampler:
    """Background daemon thread sampling pg_stat_activity connection counts."""

    def __init__(self, database_url: str, pg_db: str, *, interval_s: float = 0.05) -> None:
        self._database_url = database_url
        self._pg_db = pg_db
        self._interval_s = max(0.02, float(interval_s))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.peak_total_conns = 0
        self.peak_active_conns = 0
        self.final_total_conns = 0
        self.final_active_conns = 0
        self.samples_count = 0
        self.error: str | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run,
            name="v1c-pg-stat-sampler",
            daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        import psycopg

        try:
            with psycopg.connect(self._database_url, connect_timeout=10) as conn:
                conn.autocommit = True
                with conn.cursor() as cur:
                    cur.execute("SET default_transaction_read_only = on")
                    while not self._stop.is_set():
                        cur.execute(_PG_STAT_ACTIVITY_SQL, {"db_name": self._pg_db})
                        row = cur.fetchone()
                        if row is not None:
                            total_c = int(row[0] or 0)
                            active_c = int(row[1] or 0)
                            with self._lock:
                                self.samples_count += 1
                                self.peak_total_conns = max(self.peak_total_conns, total_c)
                                self.peak_active_conns = max(self.peak_active_conns, active_c)
                                self.final_total_conns = total_c
                                self.final_active_conns = active_c
                        self._stop.wait(timeout=self._interval_s)
        except Exception as exc:  # noqa: BLE001 - capture sampler error without crashing bench
            with self._lock:
                self.error = f"{type(exc).__name__}: {exc}"

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        with self._lock:
            return {
                "peak_total_conns": self.peak_total_conns,
                "peak_active_conns": self.peak_active_conns,
                "final_total_conns": self.final_total_conns,
                "final_active_conns": self.final_active_conns,
                "samples_count": self.samples_count,
                "error": self.error,
            }


def _parse_prometheus_samples(text: str) -> dict[str, float]:
    parsed: dict[str, float] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _METRIC_LINE_RE.match(line)
        if not match:
            continue
        name, labels, raw_val = match.groups()
        key = f"{name}{labels}" if labels else name
        try:
            parsed[key] = float(raw_val)
        except ValueError:
            continue
    return parsed


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _terminate_process_tree(proc: Any) -> None:
    """Reliably terminate Uvicorn parent and worker child processes."""

    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            proc.terminate()
    except (OSError, ValueError):
        with suppress(OSError):
            proc.terminate()
    try:
        proc.wait(timeout=6.0)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        with suppress(OSError):
            proc.kill()
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5.0)


def _attach_lifespan_closer(app: Any, runtime: Any) -> None:
    """Wrap FastAPI lifespan context so owned ``runtime.close()`` runs on exit."""

    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _wrapped_lifespan(fastapi_app: Any) -> Any:
        async with original_lifespan(fastapi_app):
            try:
                yield
            finally:
                with suppress(Exception):
                    runtime.close()

    app.router.lifespan_context = _wrapped_lifespan


def create_track1_app() -> Any:
    """Factory imported by multi-worker Uvicorn child processes for Track 1."""

    from polymer_kb.api.app import create_app
    from polymer_kb.api.auth import AuthPolicy
    from polymer_kb.runtime import build_runtime, resolve_profile_target

    allow_frozen = os.environ.get("BENCH_V1C_ALLOW_FROZEN_READONLY") == "1"
    pg_db = validate_target_db(
        os.environ["BENCH_V1C_PG_DB"],
        allow_frozen_readonly=allow_frozen,
    )
    collection = os.environ["BENCH_V1C_COLLECTION"]
    vectors_cache_path = Path(os.environ["BENCH_V1C_VECTORS_CACHE"])
    stub_jitter_ms = float(os.environ.get("BENCH_V1C_STUB_JITTER_MS", str(DEFAULT_STUB_JITTER_MS)))
    embedding_model = os.environ.get("BENCH_V1C_EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL)
    embedding_dim = int(os.environ.get("BENCH_V1C_EMBEDDING_DIM", str(DEFAULT_EMBEDDING_DIM)))
    redis_url = os.environ.get("BENCH_V1C_REDIS_URL") or None
    max_concurrent_llm = int(os.environ.get("BENCH_V1C_MAX_CONCURRENT_LLM", "32"))
    max_queue_depth = int(os.environ.get("BENCH_V1C_MAX_QUEUE_DEPTH", "128"))

    preloaded_vectors = load_vectors_cache(vectors_cache_path, expected_dim=embedding_dim)

    def _stub_client_factory(cache_dir: Path | str | None = None, **kwargs: Any) -> Any:
        return LocalStubDashScopeClient(
            cache_dir,
            vectors=preloaded_vectors,
            stub_jitter_ms=stub_jitter_ms,
            **kwargs,
        )

    readonly_dsn = _build_pg_dsn(pg_db, read_only=True)
    target = resolve_profile_target(
        profile="stress100_v2",
        db_name=pg_db,
        collection=collection,
        database_url=readonly_dsn,
    )
    runtime = build_runtime(
        target,
        direct=True,
        enable_verification=False,
        embedding_model=embedding_model,
        dashscope_client_cls=_stub_client_factory,  # type: ignore[arg-type]
    )
    app = create_app(
        runtime.service,
        ui_profile="v1c_bench",
        ui_db_name=pg_db,
        ui_collection_name=collection,
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        enable_openai_compat=False,
        redis_url=redis_url,
        max_concurrent_llm=max_concurrent_llm,
        max_queue_depth=max_queue_depth,
        llm_rate_limit_per_min=0,
        llm_rate_limit_burst=0,
        audit_log_enabled=False,
        upload_reap_interval_s=0.0,
        outbox_bg_sync_enabled=False,
    )
    app.state._bench_runtime = runtime
    _attach_lifespan_closer(app, runtime)

    class _WorkerPidHeaderMiddleware:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
            if scope.get("type") != "http":
                await self.inner(scope, receive, send)
                return

            async def _send(message: dict[str, Any]) -> None:
                if message.get("type") == "http.response.start":
                    headers = list(message.get("headers") or [])
                    headers.append((b"x-bench-worker-pid", str(os.getpid()).encode("ascii")))
                    message = {**message, "headers": headers}
                await send(message)

            await self.inner(scope, receive, _send)

    app.add_middleware(_WorkerPidHeaderMiddleware)
    return app


def _build_mixed_tier_workload(
    queries: Sequence[Mapping[str, Any]],
    total_requests: int,
) -> list[dict[str, Any]]:
    """Build a deterministic mixed request sequence covering T0 and Modes A/B/C."""

    by_mode: dict[str, list[Mapping[str, Any]]] = {"A": [], "B": [], "C": []}
    for q in queries:
        by_mode.setdefault(str(q["mode"]), []).append(q)

    # 10% /healthz, 10% /readyz, 25% Mode A, 30% Mode B, 25% Mode C (20-slot pattern)
    pattern = (
        ["T0_healthz", "T0_readyz"]
        + ["A"] * 5
        + ["B"] * 6
        + ["C"] * 5
        + ["T0_healthz", "T0_readyz"]
    )
    cursors = {"A": 0, "B": 0, "C": 0}
    workload: list[dict[str, Any]] = []
    for idx in range(total_requests):
        kind = pattern[idx % len(pattern)]
        if kind == "T0_healthz":
            workload.append(
                {"route_label": "T0_healthz", "method": "GET", "path": HEALTHZ_ROUTE, "json": None}
            )
        elif kind == "T0_readyz":
            workload.append(
                {"route_label": "T0_readyz", "method": "GET", "path": READINESS_ROUTE, "json": None}
            )
        else:
            pool = by_mode[kind]
            item = pool[cursors[kind] % len(pool)]
            cursors[kind] += 1
            workload.append(
                {
                    "route_label": f"Mode_{kind}",
                    "method": "POST",
                    "path": QUERY_ROUTE,
                    "json": item["payload"],
                }
            )
    return workload


def _read_log_tail(log_path: Path, max_bytes: int = 4096) -> str:
    if not log_path.is_file():
        return ""
    try:
        raw = log_path.read_bytes()
        return raw[-max_bytes:].decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


async def _wait_until_ready(
    base_url: str,
    *,
    timeout_s: float = 45.0,
    log_path: Path | None = None,
) -> None:
    deadline = time.monotonic() + timeout_s
    async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
        while time.monotonic() < deadline:
            try:
                resp = await client.get(HEALTHZ_ROUTE)
                if resp.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.25)
    tail = _read_log_tail(log_path) if log_path is not None else ""
    detail = f" Uvicorn log tail:\n{tail}" if tail else ""
    raise TimeoutError(
        f"Track 1 Uvicorn gateway did not become ready within {timeout_s}s.{detail}"
    )


def evaluate_metrics_post_check(
    observed_slots: Sequence[Mapping[str, Any]],
    expected_worker_pids: Sequence[str],
) -> dict[str, Any]:
    """Verify every observed worker PID was scraped and reported active_slots==0."""

    expected_set = sorted({str(p) for p in expected_worker_pids if str(p) and str(p) != "unknown"})
    covered_set = sorted(
        {
            str(entry.get("worker_pid", ""))
            for entry in observed_slots
            if str(entry.get("worker_pid", "")) and str(entry.get("worker_pid", "")) != "unknown"
        }
    )
    missing_set = [pid for pid in expected_set if pid not in covered_set]
    max_slots_after = max((int(entry.get("active_slots", -1)) for entry in observed_slots), default=-1)
    all_ok_zero = bool(observed_slots) and all(
        int(entry.get("status_code", 0)) == 200 and int(entry.get("active_slots", -1)) == 0
        for entry in observed_slots
    )
    slots_zero_verified = bool(expected_set) and not missing_set and all_ok_zero
    return {
        "samples": list(observed_slots),
        "expected_worker_pids": expected_set,
        "covered_worker_pids": covered_set,
        "missing_worker_pids": missing_set,
        "all_workers_covered": bool(expected_set) and not missing_set,
        "llm_active_slots_after": max_slots_after,
        "slots_zero_verified": slots_zero_verified,
    }


async def _scrape_metrics_all_workers(
    base_url: str,
    expected_pids: Sequence[str],
    *,
    max_rounds: int = 5,
    burst_size: int = 12,
) -> dict[str, Any]:
    """Poll /metrics in concurrent short-connection bursts to hit all Windows workers."""

    expected_set = {str(p) for p in expected_pids if str(p) and str(p) != "unknown"}
    seen_pids: set[str] = set()
    observed_slots: list[dict[str, Any]] = []
    limits = httpx.Limits(max_keepalive_connections=0, max_connections=max(8, burst_size))
    async with httpx.AsyncClient(base_url=base_url, timeout=10.0, limits=limits) as client:
        for _ in range(max_rounds):
            resps = await asyncio.gather(
                *[
                    client.get(METRICS_ROUTE, headers={"Connection": "close"})
                    for _ in range(burst_size)
                ],
                return_exceptions=True,
            )
            for item in resps:
                if isinstance(item, BaseException):
                    observed_slots.append(
                        {"worker_pid": "unknown", "status_code": 0, "active_slots": -1}
                    )
                    continue
                pid = item.headers.get("x-bench-worker-pid", "unknown")
                samples = (
                    _parse_prometheus_samples(item.text) if item.status_code == 200 else {}
                )
                slots = int(samples.get("polymer_kb_llm_active_slots", -1))
                observed_slots.append(
                    {"worker_pid": pid, "status_code": item.status_code, "active_slots": slots}
                )
                if pid != "unknown":
                    seen_pids.add(pid)
            if expected_set and expected_set.issubset(seen_pids):
                break
    return evaluate_metrics_post_check(observed_slots, sorted(expected_set))


async def _execute_track1_tiers(
    *,
    base_url: str,
    concurrencies: Sequence[int],
    requests_per_tier: int,
    queries: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    all_pids: Counter[str] = Counter()
    tiers: list[dict[str, Any]] = []

    async with httpx.AsyncClient(base_url=base_url, timeout=60.0) as client:
        # Concurrent warm-up hits all worker processes so PG pools & Milvus metadata initialize.
        await asyncio.gather(
            *[client.get(READINESS_ROUTE) for _ in range(12)],
            return_exceptions=True,
        )

        for conc in concurrencies:
            workload = _build_mixed_tier_workload(queries, requests_per_tier)
            sem = asyncio.Semaphore(conc)
            records: list[dict[str, Any]] = []

            async def _run_one(
                item: Mapping[str, Any],
                *,
                _sem: asyncio.Semaphore = sem,
                _records: list[dict[str, Any]] = records,
            ) -> None:
                async with _sem:
                    t0 = time.perf_counter()
                    worker_pid = "unknown"
                    err_text: str | None = None
                    status_code = 0
                    try:
                        if item["method"] == "GET":
                            resp = await client.get(item["path"])
                        else:
                            resp = await client.post(item["path"], json=item["json"])
                        status_code = resp.status_code
                        worker_pid = resp.headers.get("x-bench-worker-pid", "unknown")
                    except httpx.HTTPError as exc:
                        err_text = f"{type(exc).__name__}: {exc}"
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    _records.append(
                        {
                            "route_label": item["route_label"],
                            "status_code": status_code,
                            "latency_ms": elapsed_ms,
                            "worker_pid": worker_pid,
                            "error": err_text,
                        }
                    )

            wall_t0 = time.perf_counter()
            await asyncio.gather(*[_run_one(item) for item in workload])
            wall_ms = (time.perf_counter() - wall_t0) * 1000.0

            summary = summarize_records(records, wall_time_ms=wall_ms)
            summary["concurrency"] = conc
            summary["total_requests"] = requests_per_tier
            tiers.append(summary)
            for pid, cnt in summary["pid_counts"].items():
                if pid != "unknown":
                    all_pids[pid] += int(cnt)

    metrics_post_check = await _scrape_metrics_all_workers(
        base_url,
        sorted(all_pids.keys()),
        max_rounds=5,
        burst_size=12,
    )
    return {
        "tiers": tiers,
        "worker_distribution": {
            "distinct_pids": len(all_pids),
            "pid_counts": dict(sorted(all_pids.items())),
        },
        "metrics_post_check": metrics_post_check,
    }


def run_track1_local_saturation(
    *,
    pg_db: str,
    collection: str,
    workers: int,
    concurrencies: Sequence[int],
    requests_per_tier: int,
    vectors_cache: Path,
    stub_jitter_ms: float,
    redis_url: str | None,
    max_concurrent_llm: int,
    max_queue_depth: int,
    embedding_model: str,
    embedding_dim: int,
    queries: Sequence[Mapping[str, Any]],
    allow_frozen_readonly: bool = False,
) -> dict[str, Any]:
    """Execute Track 1: real PG + real Milvus + multi-worker Uvicorn saturation."""

    validated_db = validate_target_db(pg_db, allow_frozen_readonly=allow_frozen_readonly)
    redis_mode, redis_detail = probe_redis(redis_url)
    effective_redis_url = redis_url if redis_mode == "enabled_external" else ""

    vector_info = ensure_vectors_cache(
        vectors_cache,
        queries,
        embedding_model=embedding_model,
        dimensions=embedding_dim,
    )

    dsn = _build_pg_dsn(validated_db, read_only=True)
    explain_result = measure_corpus_generations_explain(dsn, scope="public")

    port = _free_port()
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    DEFAULT_BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
    uvicorn_log_path = DEFAULT_BACKUP_ROOT / f"v1c_uvicorn_{ts}.log"

    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    extra_pp = os.pathsep.join([str(_SRC_DIR), str(Path(__file__).resolve().parent)])
    env["PYTHONPATH"] = f"{extra_pp}{os.pathsep}{existing_pp}" if existing_pp else extra_pp
    env.update(
        {
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "BENCH_V1C_PG_DB": validated_db,
            "BENCH_V1C_ALLOW_FROZEN_READONLY": "1" if allow_frozen_readonly else "0",
            "BENCH_V1C_COLLECTION": collection,
            "BENCH_V1C_VECTORS_CACHE": str(vectors_cache),
            "BENCH_V1C_STUB_JITTER_MS": str(stub_jitter_ms),
            "BENCH_V1C_EMBEDDING_MODEL": embedding_model,
            "BENCH_V1C_EMBEDDING_DIM": str(embedding_dim),
            "BENCH_V1C_REDIS_URL": effective_redis_url,
            "BENCH_V1C_MAX_CONCURRENT_LLM": str(max_concurrent_llm),
            "BENCH_V1C_MAX_QUEUE_DEPTH": str(max_queue_depth),
        }
    )

    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "bench_real_pg_milvus_load:create_track1_app",
        "--factory",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--workers",
        str(workers),
        "--log-level",
        "warning",
    ]
    log_handle = uvicorn_log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        cmd,
        cwd=str(_REPO_ROOT),
        env=env,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        text=True,
        creationflags=creationflags,
    )
    sampler = _PgActivitySampler(dsn, validated_db, interval_s=0.05)
    base_url = f"http://127.0.0.1:{port}"
    try:
        asyncio.run(_wait_until_ready(base_url, timeout_s=45.0, log_path=uvicorn_log_path))
        sampler.start()
        exec_result = asyncio.run(
            _execute_track1_tiers(
                base_url=base_url,
                concurrencies=concurrencies,
                requests_per_tier=requests_per_tier,
                queries=queries,
            )
        )
    finally:
        pg_activity = sampler.stop()
        _terminate_process_tree(proc)
        log_handle.close()

    distinct_pids = exec_result["worker_distribution"]["distinct_pids"]
    return {
        "track": "local_saturation",
        "pg_db": validated_db,
        "collection": collection,
        "pg_readonly_enforced": True,
        "uvicorn_log_path": str(uvicorn_log_path),
        "workers_requested": workers,
        "multiworker_verified": distinct_pids >= min(2, workers),
        "redis_mode": redis_mode,
        "redis_detail": redis_detail,
        "readiness_route": READINESS_ROUTE,
        "stub_jitter_ms": stub_jitter_ms,
        "vectors_cache": vector_info,
        "corpus_generations_explain": explain_result,
        "pg_stat_activity": pg_activity,
        "worker_distribution": exec_result["worker_distribution"],
        "tiers": exec_result["tiers"],
        "metrics_post_check": exec_result["metrics_post_check"],
    }


def _select_smoke_queries(
    queries: Sequence[Mapping[str, Any]],
    *,
    count: int = 6,
) -> list[Mapping[str, Any]]:
    """Select balanced Mode A/B/C queries for Track 2 cold-start smoke test."""

    by_mode: dict[str, list[Mapping[str, Any]]] = {"A": [], "B": [], "C": []}
    for q in queries:
        by_mode.setdefault(str(q["mode"]), []).append(q)
    selected: list[Mapping[str, Any]] = []
    idx = 0
    while len(selected) < count:
        added = False
        for mode in ("A", "B", "C"):
            pool = by_mode[mode]
            if idx < len(pool) and len(selected) < count:
                selected.append(pool[idx])
                added = True
        if not added:
            break
        idx += 1
    return selected


def wrap_client_for_cache_stats(client: Any) -> dict[str, Any]:
    """Wrap DashScopeClient call methods to count real live calls vs disk hits.

    ``DashScopeClient`` only emits usage observer callbacks on HTTP misses, so
    reading ``from_cache`` / ``cache_hits`` / ``cache_misses`` on the returned
    objects is required for honest cache-hit-rate telemetry without editing ``src/``.
    """

    lock = threading.Lock()
    stats = {"live_api_calls": 0, "cache_hits": 0}

    orig_extract = getattr(client, "extract_structured", None)
    if callable(orig_extract):

        def _wrapped_extract(*args: Any, **kwargs: Any) -> Any:
            resp = orig_extract(*args, **kwargs)
            with lock:
                if bool(getattr(resp, "from_cache", False)):
                    stats["cache_hits"] += 1
                else:
                    stats["live_api_calls"] += 1
            return resp

        client.extract_structured = _wrapped_extract

    orig_embed = getattr(client, "embed_texts", None)
    if callable(orig_embed):

        def _wrapped_embed(*args: Any, **kwargs: Any) -> Any:
            resp = orig_embed(*args, **kwargs)
            hits = int(getattr(resp, "cache_hits", 0) or 0)
            misses = int(getattr(resp, "cache_misses", 0) or 0)
            with lock:
                stats["cache_hits"] += hits
                stats["live_api_calls"] += misses
            return resp

        client.embed_texts = _wrapped_embed

    orig_rerank = getattr(client, "rerank", None)
    if callable(orig_rerank):

        def _wrapped_rerank(*args: Any, **kwargs: Any) -> Any:
            resp = orig_rerank(*args, **kwargs)
            with lock:
                if bool(getattr(resp, "from_cache", False)):
                    stats["cache_hits"] += 1
                else:
                    stats["live_api_calls"] += 1
            return resp

        client.rerank = _wrapped_rerank

    def _snapshot() -> dict[str, int]:
        with lock:
            return dict(stats)

    return {"stats": stats, "snapshot": _snapshot}


def _count_cache_json_files(cache_dir: Path) -> int:
    if not cache_dir.is_dir():
        return 0
    return sum(1 for p in cache_dir.rglob("*.json") if p.is_file())


def run_track2_real_api_smoke(
    *,
    pg_db: str,
    collection: str,
    smoke_cache_dir: Path,
    smoke_concurrencies: Sequence[int],
    queries: Sequence[Mapping[str, Any]],
    allow_frozen_readonly: bool = False,
) -> dict[str, Any]:
    """Execute Track 2: real DashScope API cold-start E2E smoke test per tier."""

    from concurrent.futures import ThreadPoolExecutor, as_completed

    from polymer_kb.api.schemas import RoutedQueryRequest
    from polymer_kb.config import get_settings
    from polymer_kb.runtime import build_runtime, resolve_profile_target

    validated_db = validate_target_db(pg_db, allow_frozen_readonly=allow_frozen_readonly)
    readonly_dsn = _build_pg_dsn(validated_db, read_only=True)
    base_settings = get_settings()

    obs_lock = threading.Lock()
    observer_live_calls = 0

    def _observer(record: Any) -> None:
        nonlocal observer_live_calls
        if not bool(getattr(record, "cached", False)):
            with obs_lock:
                observer_live_calls += 1

    unregister = register_usage_observer(_observer)
    tiers: list[dict[str, Any]] = []
    all_records: list[dict[str, Any]] = []
    tier_cache_dirs: list[str] = []
    total_live_calls = 0
    total_cache_hits = 0
    overall_wall_t0 = time.perf_counter()
    cb_snapshots: list[dict[str, Any]] = []

    try:
        for conc in smoke_concurrencies:
            tier_cache_dir = Path(f"{smoke_cache_dir}_c{conc}")
            tier_cache_dir.mkdir(parents=True, exist_ok=True)
            tier_cache_dirs.append(str(tier_cache_dir))

            isolated_settings = base_settings.model_copy(
                update={"llm_cache_dir": tier_cache_dir}
            )
            target = resolve_profile_target(
                profile="stress100_v2",
                db_name=validated_db,
                collection=collection,
                database_url=readonly_dsn,
                settings=isolated_settings,
            )
            runtime = build_runtime(
                target,
                direct=True,
                enable_verification=False,
                settings=isolated_settings,
            )
            tracker = wrap_client_for_cache_stats(runtime.client)
            tier_queries = _select_smoke_queries(queries, count=6)
            tier_records: list[dict[str, Any]] = []
            try:
                def _exec_one(
                    item: Mapping[str, Any],
                    *,
                    _runtime: Any = runtime,
                ) -> dict[str, Any]:
                    t0 = time.perf_counter()
                    err_text: str | None = None
                    status_code = 200
                    abstained = False
                    try:
                        req = RoutedQueryRequest.model_validate(item["payload"])
                        resp = _runtime.service.routed_query(req)
                        abstained = bool(resp.abstained)
                    except Exception as exc:  # noqa: BLE001 - record failure rate honestly
                        status_code = 500
                        err_text = f"{type(exc).__name__}: {exc}"
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    return {
                        "query_id": item["id"],
                        "route_label": f"Mode_{item['mode']}",
                        "status_code": status_code,
                        "latency_ms": elapsed_ms,
                        "worker_pid": str(os.getpid()),
                        "abstained": abstained,
                        "error": err_text,
                    }

                tier_wall_t0 = time.perf_counter()
                with ThreadPoolExecutor(max_workers=conc) as pool:
                    futures = [pool.submit(_exec_one, q) for q in tier_queries]
                    for fut in as_completed(futures):
                        tier_records.append(fut.result())
                tier_wall_ms = (time.perf_counter() - tier_wall_t0) * 1000.0
            finally:
                runtime.close()

            snap = tracker["snapshot"]()
            t_live = snap["live_api_calls"]
            t_hits = snap["cache_hits"]
            t_total = t_live + t_hits
            total_live_calls += t_live
            total_cache_hits += t_hits

            summary = summarize_records(tier_records, wall_time_ms=tier_wall_ms)
            summary["concurrency"] = conc
            summary["total_requests"] = len(tier_records)
            summary["cache_dir"] = str(tier_cache_dir)
            summary["cache_json_files_written"] = _count_cache_json_files(tier_cache_dir)
            summary["live_api_calls"] = t_live
            summary["cache_hits"] = t_hits
            summary["cache_hit_rate"] = round(t_hits / t_total, 4) if t_total > 0 else 0.0
            tiers.append(summary)
            all_records.extend(tier_records)

        cb_snapshots = get_circuit_breaker_snapshots()
    finally:
        unregister()

    overall_wall_ms = (time.perf_counter() - overall_wall_t0) * 1000.0
    overall = summarize_records(all_records, wall_time_ms=overall_wall_ms)
    total_obs = total_live_calls + total_cache_hits
    cache_hit_rate = round(total_cache_hits / total_obs, 4) if total_obs > 0 else 0.0
    degraded_cb = [
        {"name": item.get("name"), "consecutive_failures": int(item.get("consecutive_failures", 0))}
        for item in cb_snapshots
        if int(item.get("consecutive_failures", 0)) > 0
    ]
    return {
        "track": "real_api_smoke",
        "pg_db": validated_db,
        "collection": collection,
        "pg_readonly_enforced": True,
        "cache_dir": str(smoke_cache_dir),
        "tier_cache_dirs": tier_cache_dirs,
        "live_api_calls": total_live_calls,
        "usage_observer_live_calls": observer_live_calls,
        "cache_hits": total_cache_hits,
        "cache_hit_rate": cache_hit_rate,
        "abstained_count": overall["abstained_count"],
        "failed_count": overall["error_count"],
        "failure_rate": overall["error_rate"],
        "overall": overall,
        "tiers": tiers,
        "circuit_breaker_states": cb_snapshots,
        "circuit_breaker_degraded": degraded_cb,
    }


def build_execution_plan(args: argparse.Namespace) -> dict[str, Any]:
    """Build the zero-side-effect execution plan JSON for ``--dry-run``."""

    pg_db = validate_target_db(
        args.pg_db,
        allow_frozen_readonly=bool(args.allow_frozen_readonly),
    )
    concurrencies = parse_int_list(args.concurrencies, flag_name="--concurrencies")
    smoke_concurrencies = parse_int_list(
        args.smoke_concurrencies,
        flag_name="--smoke-concurrencies",
    )
    queries = build_benchmark_queries()
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    smoke_cache_base = (
        Path(args.smoke_cache_dir)
        if args.smoke_cache_dir
        else DEFAULT_BACKUP_ROOT / f"v1c_smoke_cache_{ts}"
    )
    redis_mode = "pending_probe" if args.redis_url else "disabled_local"
    return {
        "dry_run": True,
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "track": args.track,
        "safety_guardrails": {
            "read_only_mode": True,
            "pg_readonly_enforced": True,
            "target_pg_db": pg_db,
            "target_collection": args.collection,
            "frozen_dbs_protected": sorted(DEFAULT_FROZEN_DBS),
            "allow_frozen_readonly": bool(args.allow_frozen_readonly),
            "c_drive_free_defaults": True,
        },
        "query_set": {
            "total_queries": len(queries),
            "mode_counts": dict(sorted(Counter(q["mode"] for q in queries).items())),
            "readiness_route": READINESS_ROUTE,
        },
        "track1_plan": {
            "enabled": args.track in {"local_saturation", "both"},
            "workers": int(args.workers),
            "concurrencies": concurrencies,
            "requests_per_tier": int(args.requests_per_tier),
            "stub_jitter_ms": float(args.stub_jitter_ms),
            "redis_mode": redis_mode,
            "vectors_cache": str(args.vectors_cache),
            "warmup_cache_dir": str(DEFAULT_WARMUP_CACHE_DIR),
            "embedding_model": args.embedding_model,
            "embedding_dim": int(args.embedding_dim),
            "max_concurrent_llm": int(args.max_concurrent_llm),
            "max_queue_depth": int(args.max_queue_depth),
        },
        "track2_plan": {
            "enabled": args.track in {"real_api_smoke", "both"},
            "concurrencies": smoke_concurrencies,
            "queries_per_tier": 6,
            "smoke_cache_dir": str(smoke_cache_base),
            "tier_cache_dirs": [f"{smoke_cache_base}_c{c}" for c in smoke_concurrencies],
        },
        "outputs": {
            "output_json": str(args.output_json) if args.output_json else None,
            "output_md": str(args.output_md) if args.output_md else None,
        },
        "historical_mock_comparison": HISTORICAL_MOCK_BENCH_REF,
    }


def render_markdown_report(result: Mapping[str, Any]) -> str:
    """Render an honest, transparent dual-track Markdown benchmark report."""

    guardrails = result.get("safety_guardrails") or {}
    track1 = result.get("track1_local_saturation")
    track2 = result.get("track2_real_api_smoke")
    hist = result.get("historical_mock_comparison") or HISTORICAL_MOCK_BENCH_REF

    lines: list[str] = [
        "# Dual-Track Real PG + Milvus Load Benchmark Report",
        "",
        (
            f"> **Run At (UTC)**: `{result.get('timestamp_utc', 'N/A')}` | "
            f"**Track**: `{result.get('track', 'N/A')}` | "
            f"**Target DB**: `{guardrails.get('target_pg_db', DEFAULT_PG_DB)}` | "
            f"**Collection**: `{guardrails.get('target_collection', DEFAULT_COLLECTION)}`"
        ),
        "",
        "> **Honesty & Methodology Disclosure**:",
        (
            "> - **Track 1** exercises **real local PostgreSQL + real local Milvus + real multi-process Uvicorn**, "
            "while replacing only the external DashScope HTTP layer with precomputed 2048-dim vectors and deterministic jitter."
        ),
        (
            "> - **Track 2** exercises the **real DashScope API + real PostgreSQL + real Milvus** at low concurrency "
            "with **per-tier isolated empty cache directories** (true cold start per concurrency tier)."
        ),
        (
            f"> - The historical `{hist.get('total_duration_ms', 544.89)} ms` in-process mock ASGI report "
            f"(`{hist.get('report', HISTORICAL_MOCK_BENCH_REF['report'])}`) is **not** comparable to live PG/Milvus/API latency "
            "and is listed solely as historical context."
        ),
        "",
        "## Safety Guardrails & Environment",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Read-Only Mode | `{guardrails.get('read_only_mode', True)}` (PG server-side `default_transaction_read_only=on`: `{guardrails.get('pg_readonly_enforced', True)}`) |",
        f"| Target PostgreSQL DB | `{guardrails.get('target_pg_db', DEFAULT_PG_DB)}` |",
        f"| Target Milvus Collection | `{guardrails.get('target_collection', DEFAULT_COLLECTION)}` |",
        f"| Frozen DBs Protected | `{guardrails.get('frozen_dbs_protected', ['polymer_kb'])}` |",
        f"| `--allow-frozen-readonly` | `{guardrails.get('allow_frozen_readonly', False)}` |",
        "",
    ]

    if isinstance(track1, Mapping):
        explain = track1.get("corpus_generations_explain") or {}
        wd = track1.get("worker_distribution") or {}
        pg_act = track1.get("pg_stat_activity") or {}
        post = track1.get("metrics_post_check") or {}
        vc = track1.get("vectors_cache") or {}
        lines.extend(
            [
                "## Track 1: Local Real PG + Milvus + Multi-Worker Saturation",
                "",
                (
                    f"- **Workers Requested / Distinct OS PIDs Observed**: "
                    f"`{track1.get('workers_requested')}` / `{wd.get('distinct_pids', 0)}` "
                    f"(verified: `{track1.get('multiworker_verified', False)}`, counts: `{wd.get('pid_counts', {})}`)"
                ),
                f"- **Redis Mode**: `{track1.get('redis_mode', 'disabled_local')}` ({track1.get('redis_detail', '')})",
                (
                    f"- **Readiness Probe Route**: `{track1.get('readiness_route', READINESS_ROUTE)}` "
                    "(actual FastAPI route in `src/polymer_kb/api/app.py`)"
                ),
                (
                    f"- **DashScope Stub**: precomputed vectors `{vc.get('path', 'N/A')}` "
                    f"(dim=`{vc.get('dimensions', DEFAULT_EMBEDDING_DIM)}`, fetched=`{vc.get('fetched_count', 0)}`, "
                    f"warmup_cache=`{vc.get('warmup_cache_dir', 'N/A')}`), "
                    f"deterministic jitter=`{track1.get('stub_jitter_ms', 0.0)} ms`"
                ),
                (
                    f"- **`corpus_generations` `EXPLAIN (ANALYZE, FORMAT JSON)`**: "
                    f"execution=`{explain.get('execution_time_ms', 'N/A')} ms`, "
                    f"planning=`{explain.get('planning_time_ms', 'N/A')} ms`, "
                    f"total=`{explain.get('total_time_ms', 'N/A')} ms`, "
                    f"under_1ms=`{explain.get('under_1ms', False)}`, "
                    f"nodes=`{explain.get('node_types', [])}`"
                    + (f" — {explain.get('planner_note')}" if explain.get("planner_note") else "")
                ),
                (
                    f"- **`pg_stat_activity` Peaks (`{track1.get('pg_db', DEFAULT_PG_DB)}`)**: "
                    f"peak_total=`{pg_act.get('peak_total_conns', 0)}`, "
                    f"peak_active=`{pg_act.get('peak_active_conns', 0)}`, "
                    f"samples=`{pg_act.get('samples_count', 0)}`"
                ),
                (
                    f"- **Post-Run `/metrics` Slot Check**: "
                    f"`polymer_kb_llm_active_slots={post.get('llm_active_slots_after', 'N/A')}` "
                    f"(covered PIDs=`{post.get('covered_worker_pids', [])}` / expected=`{post.get('expected_worker_pids', [])}`, "
                    f"missing=`{post.get('missing_worker_pids', [])}`, "
                    f"zero verified: `{post.get('slots_zero_verified', False)}`)"
                ),
                f"- **Uvicorn Log**: `{track1.get('uvicorn_log_path', 'N/A')}`",
                "",
                "### Track 1 Concurrency Tiers",
                "",
                "| Concurrency | Requests | Worker PIDs | Status Counts | P50 / P95 / P99 / Max (ms) | Throughput (req/s) | Error Rate |",
                "| --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for tier in track1.get("tiers") or []:
            lines.append(
                f"| `{tier.get('concurrency')}` | `{tier.get('total_requests')}` | "
                f"`{tier.get('pid_counts', {})}` | "
                f"`{tier.get('status_counts', {})}` | "
                f"`{tier.get('p50_ms')} / {tier.get('p95_ms')} / {tier.get('p99_ms')} / {tier.get('max_ms')}` | "
                f"`{tier.get('throughput_rps')}` | `{tier.get('error_rate')}` |"
            )
        lines.append("")

        for tier in track1.get("tiers") or []:
            by_route = tier.get("by_route") or {}
            if not by_route:
                continue
            lines.extend(
                [
                    f"#### Tier `c={tier.get('concurrency')}` Per-Route Breakdown (PIDs: `{tier.get('pid_counts', {})}`)",
                    "",
                    "| Route | Count | Status Counts | P50 / P95 / P99 / Max (ms) |",
                    "| --- | --- | --- | --- |",
                ]
            )
            for route_label, stats in sorted(by_route.items()):
                lines.append(
                    f"| `{route_label}` | `{stats.get('count')}` | `{stats.get('status_counts', {})}` | "
                    f"`{stats.get('p50_ms')} / {stats.get('p95_ms')} / {stats.get('p99_ms')} / {stats.get('max_ms')}` |"
                )
            lines.append("")

    if isinstance(track2, Mapping):
        overall = track2.get("overall") or {}
        degraded = track2.get("circuit_breaker_degraded") or []
        degraded_note = (
            f" (degraded: `{degraded}`)" if degraded else " (no consecutive failures)"
        )
        lines.extend(
            [
                "## Track 2: Real DashScope API Cold-Start Smoke Test",
                "",
                f"- **Per-Tier Isolated Empty Cache Dirs**: `{track2.get('tier_cache_dirs', [track2.get('cache_dir', 'N/A')])}`",
                (
                    f"- **Live API Calls**: `{track2.get('live_api_calls', 0)}` "
                    f"(usage observer: `{track2.get('usage_observer_live_calls', 'N/A')}`) | "
                    f"**Cache Hits**: `{track2.get('cache_hits', 0)}` | "
                    f"**Cache Hit Rate**: `{track2.get('cache_hit_rate', 0.0)}`"
                ),
                (
                    f"- **Abstained Count**: `{track2.get('abstained_count', 0)}` | "
                    f"**Failure Count / Rate**: `{track2.get('failed_count', 0)}` / `{track2.get('failure_rate', 0.0)}`"
                ),
                (
                    f"- **Overall E2E Latency (ms)**: P50=`{overall.get('p50_ms', 0.0)}`, "
                    f"P95=`{overall.get('p95_ms', 0.0)}`, Max=`{overall.get('max_ms', 0.0)}`"
                ),
                f"- **Circuit Breaker Snapshots**: `{track2.get('circuit_breaker_states', [])}`{degraded_note}",
                "",
                "| Concurrency | Requests | Status Counts | Abstained | Live / Hits (Rate) | Files Written | P50 / P95 / Max (ms) | Error Rate |",
                "| --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for tier in track2.get("tiers") or []:
            lines.append(
                f"| `{tier.get('concurrency')}` | `{tier.get('total_requests')}` | "
                f"`{tier.get('status_counts', {})}` | `{tier.get('abstained_count', 0)}` | "
                f"`{tier.get('live_api_calls', 0)} / {tier.get('cache_hits', 0)} ({tier.get('cache_hit_rate', 0.0)})` | "
                f"`{tier.get('cache_json_files_written', 'N/A')}` | "
                f"`{tier.get('p50_ms')} / {tier.get('p95_ms')} / {tier.get('max_ms')}` | "
                f"`{tier.get('error_rate')}` |"
            )
        lines.append("")

    lines.extend(
        [
            "## Historical Mock Baseline (Comparison Only)",
            "",
            (
                f"- **Source**: `{hist.get('report', HISTORICAL_MOCK_BENCH_REF['report'])}` "
                f"(`{hist.get('script', 'scripts/bench_gateway_load.py')}`, run at `{hist.get('run_at_utc', 'N/A')}`)"
            ),
            f"- **Total Duration**: `{hist.get('total_duration_ms', 544.89)} ms` (in-process mocked ASGI + in-memory DB stub)",
            f"- **Note**: {hist.get('note', '')}",
            "",
        ]
    )
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dual-track real PostgreSQL + Milvus + multi-worker load benchmark."
    )
    parser.add_argument(
        "--track",
        choices=("local_saturation", "real_api_smoke", "both"),
        default="both",
        help="Benchmark track(s) to execute.",
    )
    parser.add_argument("--pg-db", default=DEFAULT_PG_DB)
    parser.add_argument("--collection", default=DEFAULT_COLLECTION)
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--concurrencies", default=DEFAULT_CONCURRENCIES)
    parser.add_argument("--requests-per-tier", type=int, default=DEFAULT_REQUESTS_PER_TIER)
    parser.add_argument("--stub-jitter-ms", type=float, default=DEFAULT_STUB_JITTER_MS)
    parser.add_argument("--redis-url", default=None)
    parser.add_argument("--max-concurrent-llm", type=int, default=32)
    parser.add_argument("--max-queue-depth", type=int, default=128)
    parser.add_argument("--embedding-model", default=DEFAULT_EMBEDDING_MODEL)
    parser.add_argument("--embedding-dim", type=int, default=DEFAULT_EMBEDDING_DIM)
    parser.add_argument("--vectors-cache", default=str(DEFAULT_VECTORS_CACHE))
    parser.add_argument("--smoke-cache-dir", default=None)
    parser.add_argument("--smoke-concurrencies", default=DEFAULT_SMOKE_CONCURRENCIES)
    parser.add_argument("--output-json", default=str(DEFAULT_OUTPUT_JSON))
    parser.add_argument("--output-md", default=None)
    parser.add_argument("--allow-frozen-readonly", action="store_true")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print execution plan JSON with zero external network/DB/Milvus/disk side effects.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        pg_db = validate_target_db(
            args.pg_db,
            allow_frozen_readonly=bool(args.allow_frozen_readonly),
        )
        concurrencies = parse_int_list(args.concurrencies, flag_name="--concurrencies")
        smoke_concurrencies = parse_int_list(
            args.smoke_concurrencies,
            flag_name="--smoke-concurrencies",
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    if args.workers < 1:
        print(json.dumps({"error": "--workers must be >= 1"}, ensure_ascii=False), file=sys.stderr)
        return 2
    if args.requests_per_tier < 1:
        print(
            json.dumps({"error": "--requests-per-tier must be >= 1"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2

    if args.dry_run:
        plan = build_execution_plan(args)
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    queries = build_benchmark_queries()
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    smoke_cache_dir = (
        Path(args.smoke_cache_dir)
        if args.smoke_cache_dir
        else DEFAULT_BACKUP_ROOT / f"v1c_smoke_cache_{ts}"
    )

    result: dict[str, Any] = {
        "dry_run": False,
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "track": args.track,
        "safety_guardrails": {
            "read_only_mode": True,
            "pg_readonly_enforced": True,
            "target_pg_db": pg_db,
            "target_collection": args.collection,
            "frozen_dbs_protected": sorted(DEFAULT_FROZEN_DBS),
            "allow_frozen_readonly": bool(args.allow_frozen_readonly),
        },
        "historical_mock_comparison": HISTORICAL_MOCK_BENCH_REF,
    }

    if args.track in {"local_saturation", "both"}:
        result["track1_local_saturation"] = run_track1_local_saturation(
            pg_db=pg_db,
            collection=args.collection,
            workers=int(args.workers),
            concurrencies=concurrencies,
            requests_per_tier=int(args.requests_per_tier),
            vectors_cache=Path(args.vectors_cache),
            stub_jitter_ms=float(args.stub_jitter_ms),
            redis_url=args.redis_url,
            max_concurrent_llm=int(args.max_concurrent_llm),
            max_queue_depth=int(args.max_queue_depth),
            embedding_model=args.embedding_model,
            embedding_dim=int(args.embedding_dim),
            queries=queries,
            allow_frozen_readonly=bool(args.allow_frozen_readonly),
        )

    if args.track in {"real_api_smoke", "both"}:
        result["track2_real_api_smoke"] = run_track2_real_api_smoke(
            pg_db=pg_db,
            collection=args.collection,
            smoke_cache_dir=smoke_cache_dir,
            smoke_concurrencies=smoke_concurrencies,
            queries=queries,
            allow_frozen_readonly=bool(args.allow_frozen_readonly),
        )

    rendered_json = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output_json:
        out_json = Path(args.output_json)
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(rendered_json + "\n", encoding="utf-8")
    if args.output_md:
        out_md = Path(args.output_md)
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(render_markdown_report(result), encoding="utf-8")

    print(rendered_json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
