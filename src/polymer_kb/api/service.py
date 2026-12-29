"""Shared polymer-kb service used by FastAPI and FastMCP.

Both transports call these methods. SQL and retrieval decisions live here,
not in the route or tool wrappers. A default ``HybridRetriever`` is built
on first use so importing the API does not open PostgreSQL or Milvus.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import threading
import time
import unicodedata
import weakref
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qs, urlparse

import psycopg
from psycopg.rows import dict_row

from polymer_kb.api.auth import AuthPrincipal
from polymer_kb.api.schemas import (
    AdjacentBlockContext,
    AnswerCitationPayload,
    AnswerRequest,
    AnswerResponse,
    CatalogCapabilities,
    CatalogCounts,
    CatalogDocTypeSummary,
    CatalogDocumentItem,
    CatalogDocumentsResponse,
    CatalogFamilySummary,
    CatalogGradeItem,
    CatalogGradesResponse,
    CatalogOverviewResponse,
    CatalogPropertyVocabularyItem,
    DocumentRevisionEntry,
    DocumentRevisionsResponse,
    EntityRelationSummary,
    EvidenceItemPayload,
    EvidenceSourceResponse,
    ExperimentAdviseRequest,
    HealthResponse,
    LiteratureSearchRequest,
    LiteratureSearchResponse,
    MaterialEntityMatch,
    ProjectListEntry,
    ProjectListResponse,
    ReadinessResponse,
    ResolveEntityResponse,
    RouteDecisionPayload,
    RoutedQueryRequest,
    RoutedQueryResponse,
)
from polymer_kb.clients.dashscope import (
    DEFAULT_RERANK_URL,
    DashScopeClient,
    scoped_llm_cache,
)
from polymer_kb.config import get_settings
from polymer_kb.contracts.egress import ACTIVE_EGRESS_SCOPE, egress_scope_context
from polymer_kb.contracts.taxonomy import resolve_taxonomy_analogies
from polymer_kb.db.connection import connect
from polymer_kb.domain.bilingual import (
    dashscope_bilingual_query_rewriter,
    dashscope_query_planner,
)
from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.domain.identity import extract_exact_tokens
from polymer_kb.domain.properties import PROPERTY_VOCABULARY
from polymer_kb.domain.text_clean import clean_mineru_text
from polymer_kb.experiments.models import (
    ExperimentAdviseResult,
    ExternalLiteratureRef,
    ProjectAnalysisSnapshot,
    project_scope_tag,
)
from polymer_kb.ingestion.grade_resolver import alias_key
from polymer_kb.query.answerer import (
    GroundedAnswer,
    SynthesizeFn,
    VerifyAnswerFn,
    _is_highlight_metadata_sentence,
    _split_highlight_sentences,
    dashscope_answer_stream_synthesizer,
    dashscope_answer_synthesizer,
    dashscope_answer_verifier,
    extract_evidence_highlights,
    synthesize_grounded_answer,
)
from polymer_kb.query.grade_resolver import (
    safe_trgm_fallback as _safe_trgm_fallback_shared,
)
from polymer_kb.query.grade_resolver import (
    trgm_candidate_is_safe as _trgm_candidate_is_safe_shared,
)
from polymer_kb.query.models import (
    CellCitation,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
    MultiPropertyFilterQuery,
)
from polymer_kb.query.multiturn import resolve_followup_query
from polymer_kb.query.pg_gate import execute_pg_gate
from polymer_kb.query.reranker import (
    dashscope_reranker,
    recommended_rerank_thresholds,
)
from polymer_kb.query.retriever import (
    EvidenceItem,
    HybridRetriever,
    QueryResponse,
    RetrievalConfig,
    StageCallback,
    extract_mechanism_subquery,
)
from polymer_kb.query.router import RouteDecision, dashscope_structured_query_parser
from polymer_kb.runtime import redact_secrets
from polymer_kb.sync import MilvusIndexStore, create_index_store
from polymer_kb.sync.worker import dashscope_embedder

_KIND_RANK = {"exact_canonical": 0, "approved_alias": 1, "exact_token": 2}
_NOT_FOUND = "not_found_or_out_of_scope"
_ANSWER_CACHE_PROMPT_VERSIONS = "answer-v7|answer-verify-v7|bilingual-v2"
_ANSWER_CACHE_RETRIEVAL_VERSION = "retrieval-v17a"
_ANSWER_CACHE_ROUTER_VERSION = "router-v16a"


def _compute_ontology_version() -> str:
    payload = {
        "families": sorted(POLYMER_FAMILIES),
        "properties": {
            name: {
                "si_unit": spec.si_unit,
                "physical_min": spec.physical_min,
                "physical_max": spec.physical_max,
                "extended_min": spec.extended_min,
                "extended_max": spec.extended_max,
                "enum_values": (
                    sorted(spec.enum_values) if spec.enum_values is not None else None
                ),
            }
            for name, spec in sorted(PROPERTY_VOCABULARY.items())
        },
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


_ANSWER_CACHE_ONTOLOGY_VERSION = _compute_ontology_version()
_PHYSICAL_COLLECTION_CACHE_TTL_S = 30.0
_ANSWER_CACHE_SKIP_WARNINGS = frozenset(
    {
        "answer_verification_fallback",
        "answer_verification_citation_guard_fallback",
    }
)
_CORPUS_GEN_SQL = """
SELECT
    (SELECT COUNT(*)::int FROM raw_documents WHERE scope_tag = %(scope)s) AS rd_cnt,
    (SELECT COALESCE(EXTRACT(EPOCH FROM MAX(updated_at))::text, '0')
     FROM raw_documents WHERE scope_tag = %(scope)s) AS rd_ts,
    (SELECT COUNT(*)::int FROM material_properties mp
     JOIN raw_documents rd ON rd.doc_id = mp.doc_id
     WHERE rd.scope_tag = %(scope)s) AS mp_cnt,
    (SELECT COALESCE(EXTRACT(EPOCH FROM MAX(mp.updated_at))::text, '0')
     FROM material_properties mp
     JOIN raw_documents rd ON rd.doc_id = mp.doc_id
     WHERE rd.scope_tag = %(scope)s) AS mp_ts,
    (SELECT COUNT(*)::int FROM parsed_blocks pb
     JOIN raw_documents rd ON rd.doc_id = pb.doc_id
     WHERE rd.scope_tag = %(scope)s AND pb.is_active_parse) AS pb_cnt,
    (SELECT COALESCE(EXTRACT(EPOCH FROM MAX(pb.created_at))::text, '0')
     FROM parsed_blocks pb
     JOIN raw_documents rd ON rd.doc_id = pb.doc_id
     WHERE rd.scope_tag = %(scope)s AND pb.is_active_parse) AS pb_ts,
    (SELECT COALESCE(BIT_XOR(HASHTEXT(pb.block_id || ':' || pb.content_hash))::text, '0')
     FROM parsed_blocks pb
     JOIN raw_documents rd ON rd.doc_id = pb.doc_id
     WHERE rd.scope_tag = %(scope)s AND pb.is_active_parse) AS pb_fp,
    (SELECT COUNT(*)::int FROM entity_relations) AS er_cnt,
    (SELECT COUNT(*)::int FROM entity_aliases WHERE approved IS TRUE) AS ea_cnt,
    (SELECT COUNT(*)::int FROM material_grades) AS mg_cnt
"""
_CORPUS_GEN_PROBE_SQL = "SELECT to_regclass('corpus_generations') AS reg"
_CORPUS_GEN_FAST_SQL = """
SELECT scope_tag, gen_seq
FROM corpus_generations
WHERE scope_tag IN (%(scope)s, '*global*')
ORDER BY scope_tag
"""
_CORPUS_GEN_PROBE_SP = "_polymer_kb_cg_probe_sp"
_CORPUS_GEN_FAST_SP = "_polymer_kb_cg_fast_sp"
_CORPUS_GEN_CAP_LOCK = threading.Lock()
_CORPUS_GEN_CAP_CACHE: dict[tuple[str, str], bool] = {}
_CORPUS_GEN_ANON_CONN_CACHE: weakref.WeakKeyDictionary[Any, dict[str, bool]] = (
    weakref.WeakKeyDictionary()
)


def reset_corpus_generation_cache() -> None:
    """Clear cached ``corpus_generations`` table capability entries (for tests)."""

    with _CORPUS_GEN_CAP_LOCK:
        _CORPUS_GEN_CAP_CACHE.clear()
        _CORPUS_GEN_ANON_CONN_CACHE.clear()


def _extract_search_path_from_options(raw_options: str | None) -> str | None:
    if not raw_options or not isinstance(raw_options, str):
        return None
    normalized = raw_options.replace("=", " ")
    tokens = normalized.split()
    for idx, tok in enumerate(tokens):
        if tok == "search_path" and idx + 1 < len(tokens):
            val = tokens[idx + 1].strip()
            if val:
                return val
    return None


@contextmanager
def _monotonic_egress_scope(scope_tag: str | None) -> Iterator[str | None]:
    """Bind ``scope_tag`` without downgrading an active non-public egress scope."""

    current = ACTIVE_EGRESS_SCOPE.get()
    if current is not None and current != "public" and scope_tag == "public":
        yield current
        return
    with egress_scope_context(scope_tag) as active:
        yield active


def _corpus_gen_cache_key_and_schema(
    conn: Any,
    db_url: str | None,
) -> tuple[tuple[str, str] | None, str]:
    """Build a secret-free ``(dsn_key, schema)`` capability cache key and schema."""

    schema = "public"
    dsn_key: str | None = None

    info = getattr(conn, "info", None)
    if info is not None:
        host = getattr(info, "host", None)
        port = getattr(info, "port", None)
        dbname = getattr(info, "dbname", None)
        if (
            isinstance(dbname, str)
            and dbname.strip()
            and isinstance(host, str)
            and (isinstance(port, int) and not isinstance(port, bool) or port is None)
        ):
            dsn_key = f"pg:{host}:{port or 5432}:{dbname.strip()}"
        get_params = getattr(info, "get_parameters", None)
        if callable(get_params):
            with suppress(Exception):
                params = get_params()
                if isinstance(params, Mapping):
                    opt_schema = _extract_search_path_from_options(params.get("options"))
                    if opt_schema:
                        schema = opt_schema

    if isinstance(db_url, str) and db_url.strip():
        parsed = urlparse(db_url.strip())
        qs = parse_qs(parsed.query)
        opt_list = qs.get("options")
        if opt_list:
            opt_schema = _extract_search_path_from_options(opt_list[0])
            if opt_schema:
                schema = opt_schema
        if dsn_key is None:
            dbname = parsed.path.lstrip("/")
            if parsed.hostname or dbname:
                dsn_key = (
                    f"url:{parsed.hostname or ''}:{parsed.port or 5432}:{dbname}"
                )
            else:
                dsn_key = f"url:{hashlib.sha256(db_url.strip().encode('utf-8')).hexdigest()[:16]}"

    if dsn_key is None:
        return None, schema
    return (dsn_key, schema), schema


def _corpus_gen_cache_key(
    conn: Any,
    db_url: str | None,
) -> tuple[str, str] | None:
    cache_key, _schema = _corpus_gen_cache_key_and_schema(conn, db_url)
    return cache_key


def _conn_tx_flags(conn: Any) -> tuple[bool, bool, bool, bool]:
    """Return ``(was_idle, use_sp, in_error, autocommit)`` matching ``pg_gate.py``."""

    info = getattr(conn, "info", None)
    tx_status = getattr(info, "transaction_status", None)
    autocommit = bool(getattr(conn, "autocommit", False))
    if isinstance(tx_status, int) and not isinstance(tx_status, bool):
        return (tx_status == 0, tx_status == 2, tx_status == 3, autocommit)
    status_name = (
        str(getattr(tx_status, "name", tx_status)).upper()
        if tx_status is not None
        else ""
    )
    return (
        status_name == "IDLE",
        status_name == "INTRANS",
        status_name == "INERROR",
        autocommit,
    )


def _probe_corpus_generations_table(conn: Any) -> bool | None:
    """Probe ``corpus_generations`` on ``search_path`` via ``SAVEPOINT`` + ``to_regclass``.

    Returns ``True``/``False`` when definitively determined, or ``None`` when the
    probe fails transiently or the cursor does not expose the ``reg`` column.
    """

    was_idle, use_sp, in_error, autocommit = _conn_tx_flags(conn)
    if in_error:
        return None
    try:
        with conn.cursor(row_factory=dict_row) as cursor:
            if use_sp:
                cursor.execute(f"SAVEPOINT {_CORPUS_GEN_PROBE_SP}")
            cursor.execute(_CORPUS_GEN_PROBE_SQL)
            row = cursor.fetchone()
            if use_sp:
                with suppress(Exception):
                    cursor.execute(f"RELEASE SAVEPOINT {_CORPUS_GEN_PROBE_SP}")
            elif was_idle and not autocommit:
                with suppress(Exception):
                    conn.rollback()
    except Exception:  # noqa: BLE001 - safe fallback to legacy _CORPUS_GEN_SQL
        if use_sp:
            with suppress(Exception), conn.cursor(row_factory=dict_row) as rb_cur:
                rb_cur.execute(f"ROLLBACK TO SAVEPOINT {_CORPUS_GEN_PROBE_SP}")
                rb_cur.execute(f"RELEASE SAVEPOINT {_CORPUS_GEN_PROBE_SP}")
        elif was_idle and not autocommit:
            with suppress(Exception):
                conn.rollback()
        return None

    if isinstance(row, Mapping):
        if "reg" not in row:
            return None
        val = row["reg"]
        return val is not None and bool(str(val).strip())
    if isinstance(row, (tuple, list)) and len(row) == 1:
        val = row[0]
        if val is None:
            return False
        if isinstance(val, str):
            return bool(val.strip())
    return None


def _has_corpus_generations_table(conn: Any, db_url: str | None) -> bool:
    cache_key, schema = _corpus_gen_cache_key_and_schema(conn, db_url)
    with _CORPUS_GEN_CAP_LOCK:
        if cache_key is not None:
            cached = _CORPUS_GEN_CAP_CACHE.get(cache_key)
            if cached is not None:
                return cached
        else:
            with suppress(TypeError):
                anon_entry = _CORPUS_GEN_ANON_CONN_CACHE.get(conn)
                if anon_entry is not None and schema in anon_entry:
                    return anon_entry[schema]

    probed = _probe_corpus_generations_table(conn)
    if probed is None:
        return False

    with _CORPUS_GEN_CAP_LOCK:
        if cache_key is not None:
            _CORPUS_GEN_CAP_CACHE[cache_key] = probed
        else:
            with suppress(TypeError):
                entry = _CORPUS_GEN_ANON_CONN_CACHE.setdefault(conn, {})
                entry[schema] = probed
    return probed


def _invalidate_corpus_generations_cache(conn: Any, db_url: str | None) -> None:
    cache_key, schema = _corpus_gen_cache_key_and_schema(conn, db_url)
    with _CORPUS_GEN_CAP_LOCK:
        if cache_key is not None:
            _CORPUS_GEN_CAP_CACHE.pop(cache_key, None)
        else:
            with suppress(TypeError):
                anon_entry = _CORPUS_GEN_ANON_CONN_CACHE.get(conn)
                if anon_entry is not None:
                    anon_entry.pop(schema, None)


def _is_missing_relation_error(exc: Exception) -> bool:
    if isinstance(exc, psycopg.errors.UndefinedTable):
        return True
    sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    return sqlstate == "42P01"


def _fetch_corpus_generation_fast_token(
    conn: Any,
    scope_tag: str,
    *,
    use_sp: bool = False,
) -> str | None:
    if use_sp:
        with conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(f"SAVEPOINT {_CORPUS_GEN_FAST_SP}")
            try:
                cursor.execute(_CORPUS_GEN_FAST_SQL, {"scope": scope_tag})
                rows = list(cursor.fetchall())
            except Exception:
                with suppress(Exception):
                    cursor.execute(f"ROLLBACK TO SAVEPOINT {_CORPUS_GEN_FAST_SP}")
                    cursor.execute(f"RELEASE SAVEPOINT {_CORPUS_GEN_FAST_SP}")
                raise
            with suppress(Exception):
                cursor.execute(f"RELEASE SAVEPOINT {_CORPUS_GEN_FAST_SP}")
    else:
        rows = _fetchall(conn, _CORPUS_GEN_FAST_SQL, {"scope": scope_tag})
    scope_seq = 0
    global_seq = 0
    for row in rows:
        if isinstance(row, Mapping):
            row_scope = row.get("scope_tag")
            row_seq = row.get("gen_seq")
        elif isinstance(row, (tuple, list)) and len(row) >= 2:
            row_scope, row_seq = row[0], row[1]
        else:
            return None
        if row_seq is None:
            continue
        seq_int = int(row_seq)
        if row_scope == scope_tag:
            scope_seq = seq_int
        if row_scope == "*global*":
            global_seq = seq_int
    return f"cg:v1:{scope_seq}:{global_seq}"


def _format_legacy_corpus_gen_token(row: Any) -> str | None:
    if not isinstance(row, Mapping):
        return None
    required = ("rd_cnt", "rd_ts", "mp_cnt", "mp_ts", "ea_cnt", "mg_cnt")
    if not all(key in row and row[key] is not None for key in required):
        return None
    token = (
        f"{int(row['rd_cnt'])}:{row['rd_ts']}:"
        f"{int(row['mp_cnt'])}:{row['mp_ts']}:"
        f"{int(row['ea_cnt'])}:{int(row['mg_cnt'])}"
    )
    if (
        "pb_cnt" in row
        and row["pb_cnt"] is not None
        and "pb_ts" in row
        and row["pb_ts"] is not None
    ):
        token = f"{token}:{int(row['pb_cnt'])}:{row['pb_ts']}"
    if "pb_fp" in row and row["pb_fp"] is not None:
        token = f"{token}:{row['pb_fp']}"
    if "er_cnt" in row and row["er_cnt"] is not None:
        token = f"{token}:{int(row['er_cnt'])}"
    return token


logger = logging.getLogger(__name__)

_READINESS_SQL = """
SELECT
    (SELECT COUNT(*)::int FROM raw_documents
      WHERE parse_status = 'ready_for_index') AS documents_ready,
    (SELECT COUNT(*)::int FROM parsed_blocks
      WHERE is_active_parse) AS active_blocks,
    (SELECT COUNT(*)::int FROM v_searchable_properties) AS searchable_properties,
    (SELECT COUNT(*)::int FROM milvus_sync_outbox
      WHERE status = 'pending') AS outbox_pending
"""


def _resolve_default_models_for_collection(
    settings: Any,
    collection_name: str,
) -> tuple[str, str, str]:
    """Align default embedding/rerank/rewrite models with ``runtime.py`` V2 logic.

    Explicitly configured env vars or ``settings.model_fields_set`` entries are
    always honored (even if set to legacy model names like ``text-embedding-v3``).
    """

    is_v2_collection = (
        collection_name == "polymer_stress100_active"
        or collection_name.endswith("_v2")
    )
    fields_set = getattr(settings, "model_fields_set", frozenset()) or frozenset()
    raw_env_emb = (
        os.environ.get("EMBEDDING_MODEL")
        or os.environ.get("DASHSCOPE_EMBEDDING_MODEL")
        or ""
    ).strip() or None
    raw_settings_emb = (getattr(settings, "embedding_model", None) or "").strip() or None
    emb_explicit = raw_env_emb is not None or "embedding_model" in fields_set
    if raw_env_emb is not None:
        embedding_model = raw_env_emb
    elif not emb_explicit and is_v2_collection and (
        raw_settings_emb is None or raw_settings_emb == "text-embedding-v3"
    ):
        embedding_model = "qwen3.7-text-embedding"
    else:
        embedding_model = raw_settings_emb or "text-embedding-v3"

    raw_env_rerank = (
        os.environ.get("RERANK_MODEL")
        or os.environ.get("DASHSCOPE_RERANK_MODEL")
        or ""
    ).strip() or None
    raw_settings_rerank = (getattr(settings, "rerank_model", None) or "").strip() or None
    rerank_explicit = raw_env_rerank is not None or "rerank_model" in fields_set
    if raw_env_rerank is not None:
        rerank_model = raw_env_rerank
    elif not rerank_explicit and is_v2_collection and (
        raw_settings_rerank is None or raw_settings_rerank == "gte-rerank-v2"
    ):
        rerank_model = "qwen3.7-text-rerank"
    else:
        rerank_model = raw_settings_rerank or "qwen3.7-text-rerank"

    rewrite_model = (
        getattr(settings, "rewrite_model", None) or "deepseek-v4.1-flash"
    ).strip() or "deepseek-v4.1-flash"
    return embedding_model, rerank_model, rewrite_model


def build_default_retriever(database_url: str | None = None) -> HybridRetriever:
    """Build the production retriever from process settings.

    ``settings.retrieval_backend`` selects Milvus or the PostgreSQL fallback.
    Called only when a service method needs retrieval and no retriever was
    injected.
    """

    settings = get_settings()
    url = database_url or settings.database_url
    collection_name = str(getattr(settings, "milvus_collection_name", "") or "")
    embedding_model, rerank_model, rewrite_model = (
        _resolve_default_models_for_collection(settings, collection_name)
    )
    store = (
        create_index_store(
            settings,
            database_url=url,
            expected_embedding_model=embedding_model,
        )
        if _accepts_kwarg(create_index_store, "expected_embedding_model")
        else create_index_store(settings, database_url=url)
    )
    client_kwargs: dict[str, Any] = {
        "api_key": settings.dashscope_api_key,
        "base_url": settings.dashscope_base_url,
    }
    optional_client_kwargs: dict[str, Any] = {
        "rerank_url": getattr(settings, "dashscope_rerank_url", None) or DEFAULT_RERANK_URL,
        "rerank_api_format": getattr(settings, "rerank_api_format", "dashscope"),
        "allow_empty_api_key": bool(getattr(settings, "allow_local_no_api_key", False)),
        "tenant_prefix": getattr(settings, "llm_cache_tenant_prefix", ""),
        "circuit_breaker_threshold": getattr(
            settings, "gateway_circuit_breaker_threshold", 5
        ),
        "circuit_breaker_reset_s": getattr(
            settings, "gateway_circuit_breaker_reset_s", 30.0
        ),
        "share_circuit_breaker": True,
        "private_egress_policy": getattr(settings, "gateway_private_egress_policy", None),
        "private_egress_allowlist_hosts": getattr(
            settings, "private_egress_allowlist_hosts_tuple", ()
        ),
        "deployment_profile": getattr(settings, "gateway_deployment_profile", "local_dev"),
    }
    for key, value in optional_client_kwargs.items():
        if _accepts_kwarg(DashScopeClient, key):
            client_kwargs[key] = value
    client = DashScopeClient(
        settings.llm_cache_dir,
        **client_kwargs,
    )
    tau_low, tau_high, tau_floor = recommended_rerank_thresholds(rerank_model)
    default_cfg = RetrievalConfig(
        min_relevance_score=tau_low,
        crag_high_threshold=tau_high,
        per_item_min_score_floor=tau_floor,
        enforce_per_item_floor=True,
        enable_crag_retry=True,
        enable_adjacent_context=True,
        mode_c_preserve_literature_on_empty_gate=True,
    )
    embed_fn = (
        dashscope_embedder(client, model_id=embedding_model)
        if _accepts_kwarg(dashscope_embedder, "model_id")
        else dashscope_embedder(client)
    )
    rerank_fn = (
        dashscope_reranker(client, model_id=rerank_model)
        if _accepts_kwarg(dashscope_reranker, "model_id")
        else dashscope_reranker(client)
    )
    bilingual_rewriter = (
        dashscope_bilingual_query_rewriter(client, model_id=rewrite_model)
        if _accepts_kwarg(dashscope_bilingual_query_rewriter, "model_id")
        else dashscope_bilingual_query_rewriter(client)
    )
    query_planner = None
    if callable(getattr(client, "extract_structured", None)):
        query_planner = (
            dashscope_query_planner(client, model_id=rewrite_model)
            if _accepts_kwarg(dashscope_query_planner, "model_id")
            else dashscope_query_planner(client)
        )
    retriever_kwargs: dict[str, Any] = {
        "index_store": store,
        "embed_fn": embed_fn,
        "rerank_fn": rerank_fn,
        "database_url": url,
        "conn": None,
        "llm_parser": dashscope_structured_query_parser(client),
        "bilingual_rewriter": bilingual_rewriter,
    }
    if _accepts_kwarg(HybridRetriever, "config"):
        retriever_kwargs["config"] = default_cfg
    if query_planner is not None and _accepts_kwarg(HybridRetriever, "query_planner"):
        retriever_kwargs["query_planner"] = query_planner
    retriever = HybridRetriever(**retriever_kwargs)
    retriever._owned_dashscope_client = client
    retriever._runtime_embedding_model = embedding_model
    retriever._runtime_rerank_model = rerank_model
    retriever._runtime_rewrite_model = rewrite_model
    return retriever


class PolymerKBService:
    """Application service over L1–L4 tables and ``HybridRetriever``."""

    def __init__(
        self,
        *,
        database_url: str | None = None,
        conn: Any = None,
        retriever: HybridRetriever | None = None,
        retriever_factory: Callable[[], HybridRetriever] | None = None,
        synthesize_fn: SynthesizeFn | None = None,
        answer_verifier: VerifyAnswerFn | None = None,
        enable_answer_verification: bool = True,
        experiment_advisor_fn: Callable[[str, str], str] | None = None,
        enable_answer_cache: bool | None = None,
        answer_cache_max_size: int = 512,
    ) -> None:
        if (
            isinstance(answer_cache_max_size, bool)
            or not isinstance(answer_cache_max_size, int)
            or answer_cache_max_size < 0
        ):
            raise ValueError("answer_cache_max_size must be an integer >= 0")
        self._database_url = database_url
        self._conn = conn
        self._retriever = retriever
        self._retriever_factory = retriever_factory
        self._synthesize_fn = synthesize_fn
        self._answer_verifier = answer_verifier
        self._enable_answer_verification = enable_answer_verification
        self._experiment_advisor_fn = experiment_advisor_fn
        self._enable_answer_cache = enable_answer_cache
        self._answer_cache_max_size = answer_cache_max_size
        self._answer_cache: OrderedDict[str, AnswerResponse] = OrderedDict()
        self._answer_cache_lock = threading.Lock()
        self._physical_col_cache: dict[str, tuple[float, str]] = {}
        self._physical_col_cache_lock = threading.Lock()
        self._built_synthesize_fn: SynthesizeFn | None = None
        self._built_stream_synthesize_fn: Callable[..., str] | None = None
        self._built_answer_verifier: VerifyAnswerFn | None = None
        self._built_experiment_advisor_fn: Callable[[str, str], str] | None = None
        self._answer_client: DashScopeClient | None = None
        self._verifier_client: DashScopeClient | None = None
        self._runtime_answer_model: str | None = None
        self._runtime_verifier_model: str | None = None
        self._owned_clients: list[DashScopeClient] = []
        self._owned_retriever: HybridRetriever | None = None
        self._init_lock = threading.RLock()
        self._closed = False

    @property
    def default_verify_answer(self) -> bool:
        """Default Stage-2 answer verification flag for callers omitting an override."""

        return bool(self._enable_answer_verification)

    def health(self) -> HealthResponse:
        """Return liveness without touching PostgreSQL or Milvus."""

        return HealthResponse()

    def readiness(self) -> ReadinessResponse:
        """Check PostgreSQL counts and vector-store readiness. Secrets stay redacted."""

        try:
            return self._readiness_checked()
        except Exception as exc:  # noqa: BLE001 - readiness must degrade, never raise
            return ReadinessResponse(
                status="degraded",
                postgres_ok=False,
                index_ok=False,
                retrieval_backend="unknown",
                detail=_redact_detail(str(exc) or exc.__class__.__name__),
            )

    def close(self) -> None:
        """Close resources this service created. Caller-injected objects stay open."""

        with self._init_lock:
            if self._closed:
                return
            self._closed = True
            self._built_synthesize_fn = None
            self._built_stream_synthesize_fn = None
            self._built_answer_verifier = None
            self._built_experiment_advisor_fn = None
            self._answer_client = None
            self._verifier_client = None
            retriever = self._owned_retriever
            self._owned_retriever = None
            if retriever is not None and self._retriever is retriever:
                self._retriever = None
            clients = list(self._owned_clients)
            self._owned_clients = []
        try:
            if retriever is not None:
                store = getattr(retriever, "index_store", None)
                closer = getattr(store, "close", None)
                if callable(closer):
                    closer()
        finally:
            for client in clients:
                client.close()

    def resolve_material_entity(
        self,
        query: str,
        *,
        polymer_family: str | None = None,
        manufacturer: str | None = None,
        limit: int = 10,
        caller_scope_filter: str | None = None,
    ) -> ResolveEntityResponse:
        """Match a grade by canonical name, approved alias, or exact tokens.

        Token equality uses ``extract_exact_tokens`` on the whole surface.
        ``70G33`` does not match ``70G33L``. An unapproved color suffix such
        as ``NC010`` stays a different grade unless an approved alias says so.
        When ``caller_scope_filter`` is provided, grades, aliases, and
        relations are restricted to that scope (public allows orphan grades
        that have zero links to non-public documents).
        """

        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        family = _blank_to_none(polymer_family)
        maker = _blank_to_none(manufacturer)
        scope = caller_scope_filter.strip() if caller_scope_filter is not None else None
        text = query if isinstance(query, str) else str(query)
        response = ResolveEntityResponse(
            query=text,
            polymer_family=family,
            manufacturer=maker,
        )
        if not text.strip():
            return response
        with self._connection() as conn:
            has_exp_runs = False
            params: dict[str, Any] = {"polymer_family": family, "manufacturer": maker}
            grade_scope_sql = ""
            alias_scope_sql = ""
            if scope is not None:
                has_exp_runs = _has_experiment_runs_table(conn)
                has_alias_scope = _has_entity_alias_scope_column(conn)
                params["scope"] = scope
                grade_scope_sql = " AND " + _grade_scope_clause(
                    "mg",
                    scope=scope,
                    include_experiment_runs=has_exp_runs,
                )
                if has_alias_scope:
                    alias_scope_sql = " AND ea.scope_tag = %(scope)s"
            grades = _fetchall(
                conn,
                f"""
                SELECT mg.grade_id, mg.canonical_grade, mg.polymer_family, mg.manufacturer,
                       mg.base_grade_code, mg.color_variant_code
                FROM material_grades mg
                WHERE (%(polymer_family)s::text IS NULL
                       OR UPPER(mg.polymer_family) = UPPER(%(polymer_family)s))
                  AND (%(manufacturer)s::text IS NULL
                       OR LOWER(BTRIM(mg.manufacturer)) = LOWER(BTRIM(%(manufacturer)s)))
                {grade_scope_sql}
                ORDER BY mg.canonical_grade, mg.grade_id
                """,
                params,
            )
            aliases = _fetchall(
                conn,
                f"""
                SELECT ea.grade_id, ea.alias_text, ea.alias_normalized, ea.approved
                FROM entity_aliases ea
                JOIN material_grades mg ON mg.grade_id = ea.grade_id
                WHERE ea.approved IS TRUE
                {alias_scope_sql}
                  AND (%(polymer_family)s::text IS NULL
                       OR UPPER(mg.polymer_family) = UPPER(%(polymer_family)s))
                  AND (%(manufacturer)s::text IS NULL
                       OR LOWER(BTRIM(mg.manufacturer)) = LOWER(BTRIM(%(manufacturer)s)))
                {grade_scope_sql}
                """,
                params,
            )
            by_grade: dict[str, list[dict[str, Any]]] = {}
            for alias in aliases:
                if not alias.get("approved"):
                    continue
                by_grade.setdefault(str(alias["grade_id"]), []).append(alias)
            found: list[MaterialEntityMatch] = []
            for grade in grades:
                kind = _match_grade(text, grade, by_grade.get(str(grade["grade_id"]), []))
                if kind is None:
                    continue
                match_kind, matched_text = kind
                found.append(
                    MaterialEntityMatch(
                        grade_id=str(grade["grade_id"]),
                        canonical_grade=str(grade["canonical_grade"]),
                        polymer_family=str(grade["polymer_family"]),
                        manufacturer=_text_or_none(grade.get("manufacturer")),
                        base_grade_code=_text_or_none(grade.get("base_grade_code")),
                        color_variant_code=_text_or_none(grade.get("color_variant_code")),
                        match_kind=match_kind,
                        matched_text=matched_text,
                    )
                )
            found.sort(
                key=lambda item: (
                    _KIND_RANK[item.match_kind],
                    item.canonical_grade,
                    item.grade_id,
                )
            )
            chosen = found[:limit]
            if not chosen and callable(getattr(conn, "execute", None)):
                trgm_rows = _safe_trgm_fallback(
                    conn,
                    text,
                    scope_tag=scope if scope is not None else "public",
                    polymer_family=family,
                    manufacturer=maker,
                    limit=limit,
                )
                grade_by_id = {str(row["grade_id"]): row for row in grades}
                seen_ids = {item.grade_id for item in chosen}
                for row in trgm_rows:
                    gid = str(row.get("grade_id") or "")
                    if not gid or gid in seen_ids:
                        continue
                    canonical = str(row.get("canonical_grade") or "")
                    matched_text = str(row.get("matched_text") or canonical)
                    if not _trgm_candidate_is_safe(text, canonical, matched_text):
                        continue
                    meta = grade_by_id.get(gid, {})
                    chosen.append(
                        MaterialEntityMatch(
                            grade_id=gid,
                            canonical_grade=canonical,
                            polymer_family=str(row.get("polymer_family") or ""),
                            manufacturer=_text_or_none(row.get("manufacturer")),
                            base_grade_code=_text_or_none(meta.get("base_grade_code")),
                            color_variant_code=_text_or_none(meta.get("color_variant_code")),
                            match_kind="exact_token",
                            matched_text=matched_text,
                        )
                    )
                    seen_ids.add(gid)
                    if len(chosen) >= limit:
                        break
            if not chosen:
                return response
            relations = _relations_for(
                conn,
                [item.grade_id for item in chosen],
                caller_scope_filter=scope,
                include_experiment_runs=has_exp_runs,
            )
        for item in chosen:
            item.relations = [
                relation
                for relation in relations
                if item.grade_id in {relation.source_grade_id, relation.target_grade_id}
            ]
        response.matches = chosen
        return response

    def query_structured_properties(
        self,
        query: MultiPropertyFilterQuery,
    ) -> GatedQueryResult:
        """Run the PostgreSQL hard gate for one structured query."""

        return execute_pg_gate(
            query,
            conn=self._conn,
            database_url=self._database_url,
        )

    def routed_query(self, request: RoutedQueryRequest) -> RoutedQueryResponse:
        """Route one question and map the retriever response."""

        retriever = self._require_retriever()
        config = _retrieval_config(
            experiment_id=request.experiment_id,
            top_k=request.top_k,
            include_property_cards=request.include_property_cards,
            enable_mode_a_routing=request.enable_mode_a_routing,
            fetch_mode_a_supplementary_context=request.fetch_mode_a_supplementary_context,
            base_config=getattr(retriever, "config", None),
        )
        effective_structured = request.structured_query
        if request.include_conflicts and effective_structured is not None:
            effective_structured = effective_structured.model_copy(
                update={"include_conflicts": True}
            )
        query_kwargs: dict[str, Any] = {
            "structured_query": effective_structured,
            "caller_scope_filter": request.caller_scope_filter,
            "allow_cross_doc_join": request.allow_cross_doc_join,
            "min_trust_level": request.min_trust_level,
            "config": config,
        }
        if request.include_conflicts and _accepts_kwarg(retriever.query, "include_conflicts"):
            query_kwargs["include_conflicts"] = True
        if request.allow_taxonomy_analogy and _accepts_kwarg(
            retriever.query, "allow_taxonomy_analogy"
        ):
            query_kwargs["allow_taxonomy_analogy"] = True
        with (
            scoped_llm_cache(request.caller_scope_filter),
            egress_scope_context(request.caller_scope_filter),
        ):
            response = retriever.query(request.query, **query_kwargs)
        return _routed_response(response, fallback_query=request.query)

    def clear_answer_cache(self) -> None:
        """Clear the bounded in-RAM exact-normalized answer cache."""

        with self._answer_cache_lock:
            self._answer_cache.clear()

    def answer_query(
        self,
        request: AnswerRequest,
        *,
        on_stage: StageCallback | None = None,
        on_structured: Any = None,
        on_evidence: Callable[[list[dict[str, Any]]], None] | None = None,
        on_token: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> AnswerResponse:
        """Route one question and synthesize a grounded answer."""

        effective_query = request.query
        resolved_query: str | None = None
        if request.conversation_history:
            history_turns = [turn.model_dump() for turn in request.conversation_history]
            rewrite = resolve_followup_query(request.query, history_turns)
            if rewrite.rewritten and rewrite.resolved_query.strip():
                effective_query = rewrite.resolved_query
                resolved_query = rewrite.resolved_query

        effective_verify = self._effective_verify_answer(request.verify_answer)
        cache_key: str | None = None
        if self._should_use_answer_cache():
            scope_list = [request.caller_scope_filter]
            if request.structured_query is not None:
                if request.structured_query.caller_scope_filter not in scope_list:
                    scope_list.append(request.structured_query.caller_scope_filter)
                for extra_s in request.structured_query.extra_scope_filters or ():
                    if extra_s not in scope_list:
                        scope_list.append(extra_s)
            gen_parts: list[str] = []
            for sc in scope_list:
                tok = self._corpus_generation_token(sc)
                if tok is None:
                    gen_parts = []
                    break
                gen_parts.append(f"{sc}={tok}")
            corpus_gen_id = "|".join(gen_parts) if gen_parts else None
            if corpus_gen_id is not None:
                cache_init_ok = True
                if self._retriever is None and not self._closed:
                    try:
                        self._require_retriever()
                    except Exception as exc:  # noqa: BLE001 - skip cache on failed lazy init
                        cache_init_ok = False
                        logger.warning(
                            "Skipping answer cache due to lazy retriever init failure: %s",
                            _redact_detail(str(exc) or exc.__class__.__name__),
                        )
                active_retriever = self._retriever
                if active_retriever is None:
                    cache_init_ok = False
                active_store = getattr(active_retriever, "index_store", None)
                if (
                    cache_init_ok
                    and active_store is not None
                    and getattr(active_store, "collection_embedding_model", None) is None
                    and callable(getattr(active_store, "ensure_ready", None))
                    and not getattr(active_store, "_ready", True)
                ):
                    try:
                        active_store.ensure_ready()
                    except Exception as exc:  # noqa: BLE001 - skip cache if store metadata unavailable
                        if not getattr(active_store, "_ready", True):
                            cache_init_ok = False
                        logger.warning(
                            "Skipping answer cache due to lazy store ensure_ready failure "
                            "(collection=%s): %s",
                            getattr(active_store, "collection_name", None),
                            _redact_detail(str(exc) or exc.__class__.__name__),
                        )
                if cache_init_ok:
                    active_settings = None
                    with suppress(Exception):
                        active_settings = get_settings()
                    active_cfg = getattr(active_retriever, "config", None)
                    active_collection = self._resolve_physical_collection_name(
                        active_store,
                        getattr(active_settings, "milvus_collection_name", None),
                    )

                    def _non_empty_str(val: Any) -> str | None:
                        return val.strip() if isinstance(val, str) and val.strip() else None

                    runtime_emb = (
                        _non_empty_str(getattr(active_store, "collection_embedding_model", None))
                        or _non_empty_str(getattr(active_store, "embedding_model", None))
                        or _non_empty_str(getattr(active_retriever, "_runtime_embedding_model", None))
                        or _non_empty_str(getattr(active_settings, "embedding_model", None))
                    )
                    runtime_rerank = (
                        _non_empty_str(getattr(active_retriever, "_runtime_rerank_model", None))
                        or _non_empty_str(getattr(active_settings, "rerank_model", None))
                    )
                    runtime_rewrite = (
                        _non_empty_str(getattr(active_retriever, "_runtime_rewrite_model", None))
                        or _non_empty_str(getattr(active_settings, "rewrite_model", None))
                    )
                    runtime_answer = (
                        _non_empty_str(self._runtime_answer_model)
                        or _non_empty_str(getattr(active_settings, "answer_model", None))
                    )
                    runtime_verifier = (
                        _non_empty_str(self._runtime_verifier_model)
                        or _non_empty_str(getattr(active_settings, "verifier_model", None))
                    )
                    cache_key = _answer_cache_key(
                        request,
                        effective_query=effective_query,
                        corpus_gen_id=corpus_gen_id,
                        effective_verify=effective_verify,
                        retrieval_config=(
                            active_cfg if isinstance(active_cfg, RetrievalConfig) else None
                        ),
                        rerank_model=runtime_rerank,
                        rewrite_model=runtime_rewrite,
                        answer_model=runtime_answer,
                        verifier_model=runtime_verifier,
                        embedding_model=runtime_emb,
                        collection_name=active_collection,
                    )
                    cached = self._get_cached_answer(
                        cache_key,
                        display_query=request.query,
                        resolved_query=resolved_query,
                    )
                    if cached is not None:
                        if (
                            on_structured is not None
                            and cached.query_response.gated_structured_facts is not None
                            and not cached.abstained
                            and cached.route.mode in ("A", "C")
                        ):
                            route_obj = RouteDecision(
                                mode=cached.route.mode,
                                triggered_mode_a=cached.route.triggered_mode_a,
                                trigger_reasons=tuple(cached.route.trigger_reasons),
                                has_mechanism_intent=cached.route.has_mechanism_intent,
                                routing_enabled=cached.route.routing_enabled,
                            )
                            gated_copy = cached.query_response.gated_structured_facts.model_copy(
                                deep=True
                            )
                            with suppress(Exception):
                                on_structured(route_obj, gated_copy)
                        if (
                            on_evidence is not None
                            and cached.query_response.mechanism_context
                            and cached.mechanism_answer_text
                            and not cached.abstained
                        ):
                            cached_names = {
                                c.doc_id: c.file_name
                                for c in cached.citations
                                if c.doc_id and c.file_name
                            }
                            cached_highlight_query = (
                                extract_mechanism_subquery(effective_query)
                                if cached.route.mode == "C"
                                else effective_query
                            )
                            highlights = extract_evidence_highlights(
                                cached.query_response.mechanism_context,  # type: ignore[arg-type]
                                cached_highlight_query,
                                en_query=None,
                                doc_file_names=cached_names,
                            )
                            if highlights:
                                with suppress(Exception):
                                    on_evidence(highlights)
                        if (
                            on_token is not None
                            and cached.mechanism_answer_text
                            and not cached.abstained
                        ):
                            text = cached.mechanism_answer_text
                            for start in range(0, len(text), 48):
                                if cancel_event is not None and cancel_event.is_set():
                                    break
                                with suppress(Exception):
                                    on_token(text[start : start + 48])
                        return cached

        retriever = self._require_retriever()
        config = _retrieval_config(
            experiment_id=request.experiment_id,
            top_k=request.top_k,
            include_property_cards=request.include_property_cards,
            enable_mode_a_routing=request.enable_mode_a_routing,
            fetch_mode_a_supplementary_context=request.fetch_mode_a_supplementary_context,
            base_config=getattr(retriever, "config", None),
        )
        effective_structured = request.structured_query
        if request.include_conflicts and effective_structured is not None:
            effective_structured = effective_structured.model_copy(
                update={"include_conflicts": True}
            )
        query_kwargs: dict[str, Any] = {
            "structured_query": effective_structured,
            "caller_scope_filter": request.caller_scope_filter,
            "allow_cross_doc_join": request.allow_cross_doc_join,
            "min_trust_level": request.min_trust_level,
            "config": config,
        }
        if request.include_conflicts and _accepts_kwarg(retriever.query, "include_conflicts"):
            query_kwargs["include_conflicts"] = True
        if request.allow_taxonomy_analogy and _accepts_kwarg(
            retriever.query, "allow_taxonomy_analogy"
        ):
            query_kwargs["allow_taxonomy_analogy"] = True
        if on_stage is not None and _accepts_kwarg(retriever.query, "on_stage"):
            query_kwargs["on_stage"] = on_stage
        if on_structured is not None and _accepts_kwarg(retriever.query, "on_structured"):
            query_kwargs["on_structured"] = on_structured
        with (
            scoped_llm_cache(request.caller_scope_filter),
            egress_scope_context(request.caller_scope_filter),
        ):
            response = retriever.query(effective_query, **query_kwargs)

            mech_doc_names: dict[str, str] = {}
            if (
                on_evidence is not None
                and not response.abstained
                and response.mechanism_context
                and (cancel_event is None or not cancel_event.is_set())
            ):
                mech_doc_ids = [item.doc_id for item in response.mechanism_context if item.doc_id]
                mech_doc_names = self._lookup_doc_file_names(
                    mech_doc_ids,
                    caller_scope_filter=request.caller_scope_filter,
                )
                mech_query = getattr(response, "mechanism_query", None)
                highlight_query = (
                    mech_query.strip()
                    if response.route.mode == "C"
                    and isinstance(mech_query, str)
                    and mech_query.strip()
                    else effective_query
                )
                highlights = extract_evidence_highlights(
                    response.mechanism_context,
                    highlight_query,
                    en_query=getattr(response, "bilingual_en_query", None),
                    doc_file_names=mech_doc_names,
                )
                if highlights:
                    with suppress(Exception):
                        on_evidence(highlights)

            synth_fn = (
                self._answer_stream_synthesize_fn()
                if on_token is not None
                else self._answer_synthesize_fn()
            )
            grounded = synthesize_grounded_answer(
                response,
                synthesize_fn=synth_fn,
                verify_fn=self._resolve_answer_verifier(verify_override=request.verify_answer),
                on_stage=on_stage,
                on_token=on_token,
                cancel_event=cancel_event,
            )
        doc_ids = [item.doc_id for item in grounded.citations if item.doc_id]
        missing_doc_ids = [doc_id for doc_id in doc_ids if doc_id not in mech_doc_names]
        doc_file_names = dict(mech_doc_names)
        if missing_doc_ids:
            doc_file_names.update(
                self._lookup_doc_file_names(
                    missing_doc_ids,
                    caller_scope_filter=request.caller_scope_filter,
                )
            )
        response_obj = _answer_response(
            grounded,
            doc_file_names=doc_file_names,
            display_query=request.query,
            resolved_query=resolved_query,
        )
        cancelled = cancel_event is not None and cancel_event.is_set()
        if (
            cache_key is not None
            and not cancelled
            and not response_obj.abstained
            and not _ANSWER_CACHE_SKIP_WARNINGS.intersection(response_obj.warnings)
        ):
            self._put_cached_answer(cache_key, response_obj)
        return response_obj

    def search_literature_evidence(
        self,
        request: LiteratureSearchRequest,
    ) -> LiteratureSearchResponse:
        """Run Mode B retrieval. ``grade`` filters ``canonical_grade``."""

        retriever = self._require_retriever()
        config = _retrieval_config(
            experiment_id=request.experiment_id,
            top_k=request.top_k,
            include_property_cards=request.include_property_cards,
            enable_mode_a_routing=False,
            fetch_mode_a_supplementary_context=None,
            base_config=getattr(retriever, "config", None),
        )
        search_kwargs: dict[str, Any] = {
            "caller_scope_filter": request.caller_scope_filter,
            "config": config,
            "polymer_family": _blank_to_none(request.polymer_family),
            "doc_type": request.doc_type,
            "canonical_grade": _blank_to_none(request.grade),
        }
        if request.allow_taxonomy_analogy and _accepts_kwarg(
            retriever.search_literature, "allow_taxonomy_analogy"
        ):
            search_kwargs["allow_taxonomy_analogy"] = True
        with (
            scoped_llm_cache(request.caller_scope_filter),
            _monotonic_egress_scope(request.caller_scope_filter),
        ):
            result = retriever.search_literature(request.query, **search_kwargs)
        return LiteratureSearchResponse(
            query=request.query,
            abstained=result.abstained,
            abstention_reason=result.abstention_reason,
            experiment_id=config.experiment_id,
            results=[_evidence_payload(item) for item in result.items],
            fallback_mode=getattr(result, "fallback_mode", None),
            analogy_suggestions=list(getattr(result, "analogy_suggestions", None) or []),
        )

    def get_evidence_source(
        self,
        block_id: str,
        *,
        prop_id: str | None = None,
        caller_scope_filter: str = "public",
    ) -> EvidenceSourceResponse:
        """Return one in-scope block. A missing or foreign scope is not found.

        A searchable ``prop_id`` becomes a ``GatedPropertyFact``. A row that
        exists on the block but is outside ``v_searchable_properties`` is
        returned only as ``property_audit``.
        """

        missing = EvidenceSourceResponse(
            found=False,
            reason=_NOT_FOUND,
            block_id=block_id,
        )
        with self._connection() as conn:
            effective_block_id = block_id
            card_audit: dict[str, Any] | None = None
            row = _fetchone(
                conn,
                """
                SELECT pb.block_id, pb.doc_id, pb.is_active_parse, pb.page_no,
                       pb.reading_order_idx,
                       pb.page_span, pb.block_type, pb.section_path, pb.bbox,
                       pb.content_text, pb.content_html, pb.content_latex,
                       pb.table_grid_json, pb.linked_footnote_ids,
                       pb.linked_footnote_text, pb.is_cross_page_merged,
                       pb.merge_audit_json,
                       rd.doc_revision, rd.is_latest_revision, rd.doc_type,
                       rd.polymer_family, rd.manufacturer, rd.scope_tag,
                       rd.file_name, rd.source_url, rd.parser_fingerprint,
                       rd.parse_status
                FROM parsed_blocks pb
                JOIN raw_documents rd ON pb.doc_id = rd.doc_id
                WHERE pb.block_id = %(block_id)s
                  AND rd.scope_tag = %(scope)s
                """,
                {"block_id": effective_block_id, "scope": caller_scope_filter},
            )
            if row is None and block_id.startswith("card_"):
                backing_sql = """
                    SELECT pb.block_id
                    FROM material_properties mp
                    JOIN raw_documents rd ON mp.doc_id = rd.doc_id
                    JOIN parsed_blocks pb ON mp.block_id = pb.block_id
                    WHERE rd.scope_tag = %(scope)s
                      AND mp.review_status IN ('auto_approved', 'approved')
                      AND mp.is_latest_revision = TRUE
                      AND mp.conflict_group_id IS NULL
                      AND mp.value_role IN ('typical', 'nominal')
                      AND pb.is_active_parse = TRUE
                      AND (
                        ('card_' || mp.grade_id || '_' || mp.doc_id) = %(card_id)s
                        OR (
                          LENGTH('card_' || mp.grade_id || '_' || mp.doc_id) > 110
                          AND ('card_' || encode(sha256(('card_' || mp.grade_id || '_' || mp.doc_id)::bytea), 'hex')) = %(card_id)s
                        )
                      )
                """
                backing_params: dict[str, Any] = {
                    "card_id": block_id,
                    "scope": caller_scope_filter,
                }
                if prop_id:
                    backing_sql += " AND mp.prop_id = %(prop_id)s"
                    backing_params["prop_id"] = prop_id
                backing_sql += " ORDER BY mp.prop_id ASC LIMIT 1"
                backing = _fetchone(conn, backing_sql, backing_params)
                if backing is not None and backing.get("block_id"):
                    effective_block_id = str(backing["block_id"])
                    card_audit = {
                        "card_chunk_id": block_id,
                        "backing_block_id": effective_block_id,
                    }
                    row = _fetchone(
                        conn,
                        """
                        SELECT pb.block_id, pb.doc_id, pb.is_active_parse, pb.page_no,
                               pb.reading_order_idx,
                               pb.page_span, pb.block_type, pb.section_path, pb.bbox,
                               pb.content_text, pb.content_html, pb.content_latex,
                               pb.table_grid_json, pb.linked_footnote_ids,
                               pb.linked_footnote_text, pb.is_cross_page_merged,
                               pb.merge_audit_json,
                               rd.doc_revision, rd.is_latest_revision, rd.doc_type,
                               rd.polymer_family, rd.manufacturer, rd.scope_tag,
                               rd.file_name, rd.source_url, rd.parser_fingerprint,
                               rd.parse_status
                        FROM parsed_blocks pb
                        JOIN raw_documents rd ON pb.doc_id = rd.doc_id
                        WHERE pb.block_id = %(block_id)s
                          AND rd.scope_tag = %(scope)s
                        """,
                        {"block_id": effective_block_id, "scope": caller_scope_filter},
                    )
            if row is None:
                return missing
            fact: GatedPropertyFact | None = None
            audit: dict[str, Any] | None = card_audit
            if prop_id:
                searchable = _fetchone(
                    conn,
                    """
                    SELECT *
                    FROM v_searchable_properties
                    WHERE prop_id = %(prop_id)s
                      AND block_id = %(block_id)s
                      AND scope_tag = %(scope)s
                    """,
                    {
                        "prop_id": prop_id,
                        "block_id": effective_block_id,
                        "scope": caller_scope_filter,
                    },
                )
                if searchable is not None:
                    fact = _fact_from_searchable_row(searchable)
                else:
                    hidden = _fetchone(
                        conn,
                        """
                        SELECT mp.prop_id, mp.review_status, mp.trust_level,
                               mp.conflict_group_id, mp.is_latest_revision,
                               mp.value_role, rd.doc_revision
                        FROM material_properties mp
                        JOIN raw_documents rd ON mp.doc_id = rd.doc_id
                        WHERE mp.prop_id = %(prop_id)s
                          AND mp.block_id = %(block_id)s
                          AND rd.scope_tag = %(scope)s
                        """,
                        {
                            "prop_id": prop_id,
                            "block_id": effective_block_id,
                            "scope": caller_scope_filter,
                        },
                    )
                    if hidden is not None:
                        hidden_audit = {
                            "prop_id": str(hidden["prop_id"]),
                            "review_status": str(hidden["review_status"]),
                            "trust_level": str(hidden["trust_level"]),
                            "conflict_group_id": _text_or_none(hidden.get("conflict_group_id")),
                            "is_latest_revision": bool(hidden["is_latest_revision"]),
                            "doc_revision": str(hidden["doc_revision"]),
                            "value_role": str(hidden["value_role"]),
                        }
                        if audit is not None:
                            audit = {**audit, **hidden_audit}
                        else:
                            audit = hidden_audit
            adjacent_blocks: list[AdjacentBlockContext] = []
            if (
                row.get("reading_order_idx") is not None
                and bool(row.get("is_active_parse"))
                and str(row.get("block_type") or "") != "table"
            ):
                cur_idx = int(row["reading_order_idx"])
                cur_page = int(row["page_no"])
                neighbor_rows = _fetchall(
                    conn,
                    """
                    SELECT pb.block_id, pb.block_type, pb.page_no, pb.reading_order_idx,
                           pb.content_text, pb.content_latex
                    FROM parsed_blocks pb
                    JOIN raw_documents rd ON pb.doc_id = rd.doc_id
                    WHERE pb.doc_id = %(doc_id)s
                      AND rd.scope_tag = %(scope)s
                      AND pb.is_active_parse = TRUE
                      AND pb.block_id <> %(block_id)s
                      AND pb.reading_order_idx BETWEEN %(lo)s AND %(hi)s
                    ORDER BY pb.reading_order_idx ASC
                    """,
                    {
                        "doc_id": str(row["doc_id"]),
                        "scope": caller_scope_filter,
                        "block_id": effective_block_id,
                        "lo": cur_idx - 1,
                        "hi": cur_idx + 2,
                    },
                )
                allowed_adjacent_types = {"text", "formula", "heading", "footnote"}
                by_idx = {int(nb["reading_order_idx"]): nb for nb in neighbor_rows}

                prev_nb = by_idx.get(cur_idx - 1)
                if prev_nb is not None:
                    prev_type = str(prev_nb["block_type"])
                    prev_page = int(prev_nb["page_no"])
                    if prev_type in allowed_adjacent_types and prev_page == cur_page:
                        adjacent_blocks.append(
                            AdjacentBlockContext(
                                relation="prev",
                                block_id=str(prev_nb["block_id"]),
                                block_type=prev_type,
                                page_no=prev_page,
                                reading_order_idx=cur_idx - 1,
                                content_text=_text_or_none(prev_nb.get("content_text")),
                                content_latex=_text_or_none(prev_nb.get("content_latex")),
                            )
                        )

                for expected_idx in (cur_idx + 1, cur_idx + 2):
                    nb = by_idx.get(expected_idx)
                    if nb is None:
                        break
                    nb_type = str(nb["block_type"])
                    nb_page = int(nb["page_no"])
                    if nb_type not in allowed_adjacent_types:
                        break
                    if nb_page != cur_page and not (
                        nb_type == "formula" and nb_page == cur_page + 1
                    ):
                        break
                    adjacent_blocks.append(
                        AdjacentBlockContext(
                            relation="next",
                            block_id=str(nb["block_id"]),
                            block_type=nb_type,
                            page_no=nb_page,
                            reading_order_idx=expected_idx,
                            content_text=_text_or_none(nb.get("content_text")),
                            content_latex=_text_or_none(nb.get("content_latex")),
                        )
                    )
        return EvidenceSourceResponse(
            found=True,
            reason=None,
            block_id=block_id if card_audit is not None else str(row["block_id"]),
            doc_id=str(row["doc_id"]),
            doc_revision=str(row["doc_revision"]),
            is_latest_revision=bool(row["is_latest_revision"]),
            doc_type=str(row["doc_type"]),
            polymer_family=str(row["polymer_family"]),
            manufacturer=_text_or_none(row.get("manufacturer")),
            scope_tag=str(row["scope_tag"]),
            file_name=_text_or_none(row.get("file_name")),
            source_url=_text_or_none(row.get("source_url")),
            parser_fingerprint=_text_or_none(row.get("parser_fingerprint")),
            parse_status=str(row["parse_status"]),
            is_active_parse=bool(row["is_active_parse"]),
            page_no=int(row["page_no"]),
            reading_order_idx=(
                int(row["reading_order_idx"]) if row.get("reading_order_idx") is not None else None
            ),
            page_span=_as_list(row.get("page_span")),
            block_type=str(row["block_type"]),
            section_path=_text_or_none(row.get("section_path")),
            bbox=_parse_json(row.get("bbox")),
            content_text=_text_or_none(row.get("content_text")),
            content_html=_text_or_none(row.get("content_html")),
            content_latex=_text_or_none(row.get("content_latex")),
            table_grid_json=_parse_json(row.get("table_grid_json")),
            linked_footnote_ids=_as_list(row.get("linked_footnote_ids")),
            linked_footnote_text=_text_or_none(row.get("linked_footnote_text")),
            is_cross_page_merged=bool(row["is_cross_page_merged"]),
            merge_audit_json=_parse_json(row.get("merge_audit_json")),
            property_fact=fact,
            property_audit=audit,
            adjacent_blocks=adjacent_blocks,
        )

    def get_document_revisions(
        self,
        doc_id: str,
        *,
        caller_scope_filter: str = "public",
    ) -> DocumentRevisionsResponse | None:
        """List in-scope revisions that share ``revision_group_key``.

        A document outside ``caller_scope_filter`` returns ``None``. Other
        scopes in the same group are omitted.
        """

        with self._connection() as conn:
            requested = _fetchone(
                conn,
                """
                SELECT doc_id, revision_group_key
                FROM raw_documents
                WHERE doc_id = %(doc_id)s
                  AND scope_tag = %(scope)s
                """,
                {"doc_id": doc_id, "scope": caller_scope_filter},
            )
            if requested is None:
                return None
            group_key = str(requested["revision_group_key"])
            rows = _fetchall(
                conn,
                """
                SELECT rd.doc_id, rd.doc_revision, rd.is_latest_revision,
                       rd.revision_group_key, rd.sha256, rd.doc_type,
                       rd.polymer_family, rd.manufacturer, rd.scope_tag,
                       rd.file_name, rd.source_url, rd.parser_fingerprint,
                       rd.parse_status, rd.created_at,
                       (
                           SELECT COUNT(*)
                           FROM parsed_blocks pb
                           WHERE pb.doc_id = rd.doc_id
                       ) AS total_block_count,
                       (
                           SELECT COUNT(*)
                           FROM parsed_blocks pb
                           WHERE pb.doc_id = rd.doc_id
                             AND pb.is_active_parse
                       ) AS active_block_count
                FROM raw_documents rd
                WHERE rd.revision_group_key = %(group_key)s
                  AND rd.scope_tag = %(scope)s
                ORDER BY rd.created_at ASC, rd.doc_id ASC
                """,
                {"group_key": group_key, "scope": caller_scope_filter},
            )
            doc_ids = [str(row["doc_id"]) for row in rows]
            counts: dict[str, dict[str, int]] = {item: {} for item in doc_ids}
            if doc_ids:
                grouped = _fetchall(
                    conn,
                    """
                    SELECT doc_id, review_status, COUNT(*)::int AS n
                    FROM material_properties
                    WHERE doc_id = ANY(%(doc_ids)s)
                    GROUP BY doc_id, review_status
                    ORDER BY doc_id, review_status
                    """,
                    {"doc_ids": doc_ids},
                )
                for item in grouped:
                    counts[str(item["doc_id"])][str(item["review_status"])] = int(item["n"])
        revisions = [
            DocumentRevisionEntry(
                doc_id=str(row["doc_id"]),
                doc_revision=str(row["doc_revision"]),
                is_latest_revision=bool(row["is_latest_revision"]),
                revision_group_key=str(row["revision_group_key"]),
                sha256=str(row["sha256"]),
                doc_type=str(row["doc_type"]),
                polymer_family=str(row["polymer_family"]),
                manufacturer=_text_or_none(row.get("manufacturer")),
                scope_tag=str(row["scope_tag"]),
                file_name=_text_or_none(row.get("file_name")),
                source_url=_text_or_none(row.get("source_url")),
                parser_fingerprint=_text_or_none(row.get("parser_fingerprint")),
                parse_status=str(row["parse_status"]),
                created_at=row["created_at"],
                active_block_count=int(row["active_block_count"]),
                total_block_count=int(row["total_block_count"]),
                property_status_counts=counts.get(str(row["doc_id"]), {}),
            )
            for row in rows
        ]
        latest = [item.doc_id for item in revisions if item.is_latest_revision]
        return DocumentRevisionsResponse(
            requested_doc_id=doc_id,
            revision_group_key=group_key,
            latest_doc_id=latest[-1] if latest else None,
            total_revisions=len(revisions),
            revisions=revisions,
        )

    def get_catalog_overview(
        self,
        *,
        caller_scope_filter: str = "public",
        profile: str = "v1",
        db_name: str | None = None,
        collection_name: str = "polymer_knowledge_chunks",
        capabilities: CatalogCapabilities | None = None,
    ) -> CatalogOverviewResponse:
        """Return strictly scope-isolated counts, distributions, and vocabulary."""

        scope = (
            _sanitize_catalog_text(
                caller_scope_filter,
                field_name="caller_scope_filter",
                max_length=100,
            )
            or "public"
        )
        scope_params = {"scope": scope}
        with self._connection() as conn:
            counts_row = _fetchone(
                conn,
                """
                SELECT
                    (SELECT COUNT(*)::int FROM raw_documents
                      WHERE scope_tag = %(scope)s
                        AND parse_status = 'ready_for_index') AS documents_ready,
                    (SELECT COUNT(*)::int FROM raw_documents
                      WHERE scope_tag = %(scope)s) AS documents_total,
                    (SELECT COUNT(DISTINCT mp.grade_id)::int
                       FROM material_properties mp
                       JOIN raw_documents rd ON mp.doc_id = rd.doc_id
                      WHERE rd.scope_tag = %(scope)s) AS grades_total,
                    (SELECT COUNT(*)::int
                       FROM parsed_blocks pb
                       JOIN raw_documents rd ON pb.doc_id = rd.doc_id
                      WHERE rd.scope_tag = %(scope)s
                        AND pb.is_active_parse) AS active_blocks,
                    (SELECT COUNT(*)::int
                       FROM v_searchable_properties
                      WHERE scope_tag = %(scope)s) AS searchable_properties,
                    (SELECT COUNT(*)::int
                       FROM review_queue rq
                       JOIN raw_documents rd ON rq.doc_id = rd.doc_id
                      WHERE rd.scope_tag = %(scope)s
                        AND rq.status = 'open') AS open_reviews,
                    (SELECT COUNT(*)::int
                       FROM milvus_sync_outbox o
                       JOIN raw_documents rd ON o.doc_id = rd.doc_id
                      WHERE rd.scope_tag = %(scope)s
                        AND o.status = 'pending') AS outbox_pending
                """,
                scope_params,
            )
            doc_family_rows = _fetchall(
                conn,
                """
                SELECT polymer_family, COUNT(*)::int AS document_count
                FROM raw_documents
                WHERE scope_tag = %(scope)s
                  AND is_latest_revision = TRUE
                GROUP BY polymer_family
                """,
                scope_params,
            )
            grade_family_rows = _fetchall(
                conn,
                """
                SELECT mg.polymer_family, COUNT(DISTINCT mp.grade_id)::int AS grade_count
                FROM material_properties mp
                JOIN raw_documents rd ON mp.doc_id = rd.doc_id
                JOIN material_grades mg ON mg.grade_id = mp.grade_id
                WHERE rd.scope_tag = %(scope)s
                GROUP BY mg.polymer_family
                """,
                scope_params,
            )
            prop_family_rows = _fetchall(
                conn,
                """
                SELECT polymer_family, COUNT(*)::int AS searchable_property_count
                FROM v_searchable_properties
                WHERE scope_tag = %(scope)s
                GROUP BY polymer_family
                """,
                scope_params,
            )
            doc_type_rows = _fetchall(
                conn,
                """
                SELECT doc_type, COUNT(*)::int AS document_count
                FROM raw_documents
                WHERE scope_tag = %(scope)s
                  AND is_latest_revision = TRUE
                GROUP BY doc_type
                ORDER BY document_count DESC, doc_type ASC
                """,
                scope_params,
            )

        counts = (
            CatalogCounts(
                documents_ready=int(counts_row.get("documents_ready", 0) or 0),
                documents_total=int(counts_row.get("documents_total", 0) or 0),
                grades_total=int(counts_row.get("grades_total", 0) or 0),
                active_blocks=int(counts_row.get("active_blocks", 0) or 0),
                searchable_properties=int(counts_row.get("searchable_properties", 0) or 0),
                open_reviews=int(counts_row.get("open_reviews", 0) or 0),
                outbox_pending=int(counts_row.get("outbox_pending", 0) or 0),
            )
            if counts_row is not None
            else CatalogCounts()
        )
        doc_counts: dict[str, int] = {
            str(row["polymer_family"]): int(row.get("document_count", 0) or 0)
            for row in doc_family_rows
            if row.get("polymer_family") is not None
        }
        grade_counts: dict[str, int] = {
            str(row["polymer_family"]): int(row.get("grade_count", 0) or 0)
            for row in grade_family_rows
            if row.get("polymer_family") is not None
        }
        prop_counts: dict[str, int] = {
            str(row["polymer_family"]): int(row.get("searchable_property_count", 0) or 0)
            for row in prop_family_rows
            if row.get("polymer_family") is not None
        }
        all_families = set(POLYMER_FAMILIES) | set(doc_counts) | set(grade_counts) | set(prop_counts)
        family_distribution = sorted(
            (
                CatalogFamilySummary(
                    polymer_family=family,
                    document_count=doc_counts.get(family, 0),
                    grade_count=grade_counts.get(family, 0),
                    searchable_property_count=prop_counts.get(family, 0),
                )
                for family in all_families
            ),
            key=lambda item: (-item.document_count, -item.searchable_property_count, item.polymer_family),
        )
        doc_type_distribution = [
            CatalogDocTypeSummary(
                doc_type=str(row["doc_type"]),
                document_count=int(row.get("document_count", 0) or 0),
            )
            for row in doc_type_rows
            if row.get("doc_type") is not None
        ]
        property_vocabulary = [
            CatalogPropertyVocabularyItem(
                property_name_std=spec.property_name_std,
                category=spec.category,
                si_unit=spec.si_unit,
                is_enum=spec.is_enum,
                enum_values=sorted(spec.enum_values) if spec.enum_values else [],
            )
            for spec in sorted(
                PROPERTY_VOCABULARY.values(),
                key=lambda spec: (spec.category, spec.property_name_std),
            )
        ]
        return CatalogOverviewResponse(
            scope_tag=scope,
            profile=profile,
            db_name=db_name,
            collection_name=collection_name,
            capabilities=capabilities if capabilities is not None else CatalogCapabilities(),
            counts=counts,
            family_distribution=family_distribution,
            doc_type_distribution=doc_type_distribution,
            polymer_families=sorted(POLYMER_FAMILIES),
            property_vocabulary=property_vocabulary,
        )

    def list_catalog_documents(
        self,
        *,
        caller_scope_filter: str = "public",
        polymer_family: str | None = None,
        doc_type: str | None = None,
        q: str | None = None,
        latest_only: bool = True,
        limit: int = 20,
        offset: int = 0,
    ) -> CatalogDocumentsResponse:
        """List paginated, strictly scope-isolated documents matching optional filters."""

        _validate_pagination(limit, offset)
        scope = _sanitize_catalog_text(caller_scope_filter, field_name="caller_scope_filter", max_length=100) or "public"
        family = _sanitize_catalog_text(polymer_family, field_name="polymer_family", max_length=100)
        dtype = _sanitize_catalog_text(doc_type, field_name="doc_type", max_length=100)
        search = _sanitize_catalog_text(q, field_name="q", max_length=256)

        clauses = ["rd.scope_tag = %(scope)s"]
        filter_params: dict[str, Any] = {"scope": scope}
        if family is not None:
            clauses.append("UPPER(rd.polymer_family) = UPPER(%(polymer_family)s)")
            filter_params["polymer_family"] = family
        if dtype is not None:
            clauses.append("UPPER(rd.doc_type) = UPPER(%(doc_type)s)")
            filter_params["doc_type"] = dtype
        if latest_only:
            clauses.append("rd.is_latest_revision = TRUE")
        if search is not None:
            filter_params["q_pattern"] = f"%{_escape_like_pattern(search)}%"
            clauses.append(
                r"(rd.file_name ILIKE %(q_pattern)s ESCAPE '\'"
                r" OR rd.doc_id ILIKE %(q_pattern)s ESCAPE '\'"
                r" OR rd.manufacturer ILIKE %(q_pattern)s ESCAPE '\')"
            )
        where_sql = " AND ".join(clauses)
        page_params = {**filter_params, "limit": limit, "offset": offset}

        with self._connection() as conn:
            total_row = _fetchone(
                conn,
                f"SELECT COUNT(*)::int AS total FROM raw_documents rd WHERE {where_sql}",
                filter_params,
            )
            rows = _fetchall(
                conn,
                f"""
                SELECT rd.doc_id, rd.file_name, rd.doc_type, rd.polymer_family,
                       rd.manufacturer, rd.doc_revision, rd.is_latest_revision,
                       rd.parse_status, rd.scope_tag, rd.created_at,
                       (
                           SELECT COUNT(*)::int
                           FROM parsed_blocks pb
                           WHERE pb.doc_id = rd.doc_id
                             AND pb.is_active_parse
                       ) AS active_block_count,
                       (
                           SELECT COUNT(*)::int
                           FROM v_searchable_properties vsp
                           WHERE vsp.doc_id = rd.doc_id
                             AND vsp.scope_tag = %(scope)s
                       ) AS searchable_property_count
                FROM raw_documents rd
                WHERE {where_sql}
                ORDER BY rd.created_at DESC NULLS LAST, rd.doc_id ASC
                LIMIT %(limit)s OFFSET %(offset)s
                """,
                page_params,
            )

        total = int(total_row.get("total", 0) or 0) if total_row is not None else 0
        items = [
            CatalogDocumentItem(
                doc_id=str(row["doc_id"]),
                file_name=_text_or_none(row.get("file_name")),
                doc_type=str(row["doc_type"]),
                polymer_family=str(row["polymer_family"]),
                manufacturer=_text_or_none(row.get("manufacturer")),
                doc_revision=str(row["doc_revision"]),
                is_latest_revision=bool(row["is_latest_revision"]),
                parse_status=str(row["parse_status"]),
                scope_tag=str(row["scope_tag"]),
                active_block_count=int(row.get("active_block_count", 0) or 0),
                searchable_property_count=int(row.get("searchable_property_count", 0) or 0),
                created_at=row.get("created_at"),
            )
            for row in rows
        ]
        return CatalogDocumentsResponse(
            scope_tag=scope,
            total=total,
            limit=limit,
            offset=offset,
            items=items,
        )

    def list_catalog_grades(
        self,
        *,
        caller_scope_filter: str = "public",
        polymer_family: str | None = None,
        manufacturer: str | None = None,
        has_manufacturer: bool | None = None,
        q: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> CatalogGradesResponse:
        """List paginated grades visible through at least one in-scope document property."""

        _validate_pagination(limit, offset)
        scope = _sanitize_catalog_text(caller_scope_filter, field_name="caller_scope_filter", max_length=100) or "public"
        family = _sanitize_catalog_text(polymer_family, field_name="polymer_family", max_length=100)
        maker = _sanitize_catalog_text(manufacturer, field_name="manufacturer", max_length=100)
        search = _sanitize_catalog_text(q, field_name="q", max_length=256)

        clauses: list[str] = []
        filter_params: dict[str, Any] = {"scope": scope}
        if family is not None:
            clauses.append("UPPER(mg.polymer_family) = UPPER(%(polymer_family)s)")
            filter_params["polymer_family"] = family
        if maker is not None:
            filter_params["manufacturer_pattern"] = f"%{_escape_like_pattern(maker)}%"
            clauses.append(r"mg.manufacturer ILIKE %(manufacturer_pattern)s ESCAPE '\'")
        if has_manufacturer is True:
            clauses.append("mg.manufacturer IS NOT NULL AND BTRIM(mg.manufacturer) <> ''")
        elif has_manufacturer is False:
            clauses.append("(mg.manufacturer IS NULL OR BTRIM(mg.manufacturer) = '')")
        if search is not None:
            filter_params["q_pattern"] = f"%{_escape_like_pattern(search)}%"
            clauses.append(
                r"(mg.canonical_grade ILIKE %(q_pattern)s ESCAPE '\'"
                r" OR mg.grade_id ILIKE %(q_pattern)s ESCAPE '\'"
                r" OR mg.manufacturer ILIKE %(q_pattern)s ESCAPE '\'"
                r" OR mg.base_grade_code ILIKE %(q_pattern)s ESCAPE '\')"
            )
        where_clause = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        page_params = {**filter_params, "limit": limit, "offset": offset}

        with self._connection() as conn:
            total_row = _fetchone(
                conn,
                f"""
                WITH scoped_grades AS (
                    SELECT mp.grade_id,
                           COUNT(DISTINCT mp.doc_id)::int AS document_count
                    FROM material_properties mp
                    JOIN raw_documents rd ON mp.doc_id = rd.doc_id
                    WHERE rd.scope_tag = %(scope)s
                    GROUP BY mp.grade_id
                )
                SELECT COUNT(*)::int AS total
                FROM material_grades mg
                JOIN scoped_grades sg ON sg.grade_id = mg.grade_id
                {where_clause}
                """,
                filter_params,
            )
            rows = _fetchall(
                conn,
                f"""
                WITH scoped_grades AS (
                    SELECT mp.grade_id,
                           COUNT(DISTINCT mp.doc_id)::int AS document_count
                    FROM material_properties mp
                    JOIN raw_documents rd ON mp.doc_id = rd.doc_id
                    WHERE rd.scope_tag = %(scope)s
                    GROUP BY mp.grade_id
                ),
                scoped_props AS (
                    SELECT grade_id,
                           COUNT(*)::int AS searchable_property_count
                    FROM v_searchable_properties
                    WHERE scope_tag = %(scope)s
                    GROUP BY grade_id
                )
                SELECT mg.grade_id, mg.canonical_grade, mg.polymer_family,
                       mg.manufacturer, mg.base_grade_code, mg.color_variant_code,
                       sg.document_count,
                       COALESCE(sp.searchable_property_count, 0)::int AS searchable_property_count
                FROM material_grades mg
                JOIN scoped_grades sg ON sg.grade_id = mg.grade_id
                LEFT JOIN scoped_props sp ON sp.grade_id = mg.grade_id
                {where_clause}
                ORDER BY searchable_property_count DESC, mg.canonical_grade ASC, mg.grade_id ASC
                LIMIT %(limit)s OFFSET %(offset)s
                """,
                page_params,
            )

        total = int(total_row.get("total", 0) or 0) if total_row is not None else 0
        items = [
            CatalogGradeItem(
                grade_id=str(row["grade_id"]),
                canonical_grade=str(row["canonical_grade"]),
                polymer_family=str(row["polymer_family"]),
                manufacturer=_text_or_none(row.get("manufacturer")),
                base_grade_code=_text_or_none(row.get("base_grade_code")),
                color_variant_code=_text_or_none(row.get("color_variant_code")),
                document_count=int(row.get("document_count", 0) or 0),
                searchable_property_count=int(row.get("searchable_property_count", 0) or 0),
            )
            for row in rows
        ]
        return CatalogGradesResponse(
            scope_tag=scope,
            total=total,
            limit=limit,
            offset=offset,
            items=items,
        )

    @staticmethod
    def _load_project_notes(
        conn: Any,
        rows: Sequence[dict[str, Any]],
    ) -> dict[str, str | None]:
        """Fetch ``notes`` for projects whose summary rows omit the column."""

        notes_by_id: dict[str, str | None] = {}
        missing_scopes: dict[str, str] = {}
        for row in rows:
            pid = str(row["project_id"])
            if "notes" in row:
                raw_note = row.get("notes")
                notes_by_id[pid] = None if raw_note is None else str(raw_note)
            else:
                missing_scopes[pid] = str(row["scope_tag"])
        if not missing_scopes or not isinstance(conn, psycopg.Connection):
            return notes_by_id
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT project_id, scope_tag, notes
                FROM research_projects
                WHERE project_id = ANY(%(project_ids)s)
                  AND scope_tag = ANY(%(scope_tags)s)
                """,
                {
                    "project_ids": sorted(missing_scopes),
                    "scope_tags": sorted(set(missing_scopes.values())),
                },
            )
            for fetched in cur.fetchall() or ():
                if not isinstance(fetched, dict):
                    continue
                pid = str(fetched.get("project_id") or "")
                scope = str(fetched.get("scope_tag") or "")
                if missing_scopes.get(pid) != scope:
                    continue
                raw_note = fetched.get("notes")
                notes_by_id[pid] = None if raw_note is None else str(raw_note)
        return notes_by_id

    def list_projects(self, *, caller_scope_filter: str = "public") -> ProjectListResponse:
        """List experiment projects visible under ``caller_scope_filter``.

        Non-project scopes short-circuit to an empty list without opening DB.
        """

        if not caller_scope_filter.startswith("project:"):
            return ProjectListResponse(caller_scope_filter=caller_scope_filter, projects=[])
        from polymer_kb.experiments.analytics import list_projects_in_scope

        with self._connection() as conn:
            rows = list_projects_in_scope(conn, caller_scope_filter=caller_scope_filter)
            notes_by_id = self._load_project_notes(conn, rows)
        entries = [
            ProjectListEntry(
                project_id=str(row["project_id"]),
                project_code=str(row["project_code"]),
                scope_tag=str(row["scope_tag"]),
                title=str(row["title"]),
                polymer_family=str(row["polymer_family"]),
                status=str(row["status"]),
                run_count=int(row.get("run_count", 0)),
                notes=notes_by_id.get(str(row["project_id"])),
            )
            for row in rows
        ]
        return ProjectListResponse(caller_scope_filter=caller_scope_filter, projects=entries)

    def list_authorized_projects(
        self,
        principal: AuthPrincipal,
        *,
        requested_scope: str | None = None,
    ) -> ProjectListResponse:
        """List projects visible to ``principal`` across its authorized scopes.

        When ``requested_scope`` is explicitly provided, strict single-scope
        filtering is applied. Otherwise, principals without any ``project:*``
        or ``*`` scope short-circuit to an empty list with zero DB queries.
        """

        if requested_scope is not None:
            return self.list_projects(caller_scope_filter=requested_scope)
        if not principal.has_project_scope_access():
            return ProjectListResponse(caller_scope_filter="authorized", projects=[])
        from polymer_kb.experiments.analytics import list_projects_for_scopes

        with self._connection() as conn:
            rows = list_projects_for_scopes(conn, allows_scope=principal.allows_scope)
            notes_by_id = self._load_project_notes(conn, rows)
        entries = [
            ProjectListEntry(
                project_id=str(row["project_id"]),
                project_code=str(row["project_code"]),
                scope_tag=str(row["scope_tag"]),
                title=str(row["title"]),
                polymer_family=str(row["polymer_family"]),
                status=str(row["status"]),
                run_count=int(row.get("run_count", 0)),
                notes=notes_by_id.get(str(row["project_id"])),
            )
            for row in rows
        ]
        return ProjectListResponse(caller_scope_filter="authorized", projects=entries)

    def get_project_snapshot(
        self,
        project_code: str,
        *,
        caller_scope_filter: str = "public",
    ) -> ProjectAnalysisSnapshot | None:
        """Return project analytics snapshot if ``caller_scope_filter`` matches scope."""

        try:
            expected_scope = project_scope_tag(project_code)
        except ValueError:
            return None
        if caller_scope_filter != expected_scope:
            return None
        from polymer_kb.experiments.analytics import load_project_snapshot

        with self._connection() as conn:
            return load_project_snapshot(
                conn,
                project_code,
                caller_scope_filter=caller_scope_filter,
            )

    def advise_next_experiment(
        self,
        project_code: str,
        request: ExperimentAdviseRequest,
    ) -> ExperimentAdviseResult | None:
        """Run Mode D experiment analysis and next-run proposal generation."""

        snapshot = self.get_project_snapshot(
            project_code,
            caller_scope_filter=request.caller_scope_filter,
        )
        if snapshot is None:
            return None

        literature_search_fn: Callable[[str], list[ExternalLiteratureRef]] | None = None
        if request.include_literature:

            def _search_public_literature(lit_q: str) -> list[ExternalLiteratureRef]:
                items: Sequence[Any]
                # Keep data-access/cache scope 'public', but NEVER downgrade an
                # active private egress scope (lit_q may contain project:* text).
                with (
                    scoped_llm_cache("public"),
                    _monotonic_egress_scope(request.caller_scope_filter),
                ):
                    if type(self).search_literature_evidence is PolymerKBService.search_literature_evidence:
                        retriever = self._require_retriever()
                        base_cfg = getattr(retriever, "config", None)
                        config = build_mode_d_literature_retrieval_config(
                            base_cfg if isinstance(base_cfg, RetrievalConfig) else None,
                            top_k=request.top_k,
                        )
                        lit_result = retriever.search_literature(
                            lit_q,
                            caller_scope_filter="public",
                            config=config,
                        )
                        items = lit_result.items
                    else:
                        lit_resp = self.search_literature_evidence(
                            LiteratureSearchRequest(
                                query=lit_q,
                                caller_scope_filter="public",
                                top_k=request.top_k,
                                experiment_id="E4b",
                            )
                        )
                        items = lit_resp.results
                doc_ids = [item.doc_id for item in items if item.doc_id]
                file_names = self._lookup_doc_file_names(doc_ids, caller_scope_filter="public")
                refs: list[ExternalLiteratureRef] = []
                for item in items:
                    excerpt = _build_mode_d_literature_excerpt(item, lit_q)
                    refs.append(
                        ExternalLiteratureRef(
                            doc_id=item.doc_id,
                            block_id=item.block_id or item.chunk_id,
                            page_no=item.page_no,
                            file_name=file_names.get(item.doc_id),
                            excerpt=excerpt,
                        )
                    )
                return refs

            literature_search_fn = _search_public_literature

        synthesize_fn: Callable[[str, str], str] | None
        if self._experiment_advisor_fn is not None:
            synthesize_fn = self._experiment_advisor_fn
        elif self._synthesize_fn is not None:
            # Pure-offline stub safety: never open live DashScope when only synthesize_fn is set.
            synthesize_fn = None
        else:

            def _lazy_advisor(system_prompt: str, user_prompt: str) -> str:
                if self._closed:
                    raise RuntimeError("PolymerKBService is closed")
                built = self._built_experiment_advisor_fn
                if built is None:
                    with self._init_lock:
                        if self._closed:
                            raise RuntimeError("PolymerKBService is closed")
                        built = self._built_experiment_advisor_fn
                        if built is None:
                            from polymer_kb.experiments.advisor import (
                                dashscope_experiment_advisor,
                            )

                            built = dashscope_experiment_advisor(self._get_answer_client())
                            self._built_experiment_advisor_fn = built
                return built(system_prompt, user_prompt)

            synthesize_fn = _lazy_advisor

        from polymer_kb.experiments.advisor import advise_next_experiment as run_advisor

        with (
            scoped_llm_cache(request.caller_scope_filter),
            egress_scope_context(request.caller_scope_filter),
        ):
            return run_advisor(
                snapshot,
                request.query,
                literature_search_fn=literature_search_fn,
                synthesize_fn=synthesize_fn,
            )

    def _require_retriever(self) -> HybridRetriever:
        if self._closed:
            raise RuntimeError("PolymerKBService is closed")
        retriever = self._retriever
        if retriever is not None:
            return retriever
        with self._init_lock:
            if self._closed:
                raise RuntimeError("PolymerKBService is closed")
            retriever = self._retriever
            if retriever is not None:
                return retriever
            if self._retriever_factory is not None:
                return self._remember_owned_retriever(self._retriever_factory())
            return self._remember_owned_retriever(build_default_retriever(self._database_url))

    def _remember_owned_retriever(self, retriever: HybridRetriever) -> HybridRetriever:
        with self._init_lock:
            self._retriever = retriever
            self._owned_retriever = retriever
            client = getattr(retriever, "_owned_dashscope_client", None)
            if isinstance(client, DashScopeClient) and client not in self._owned_clients:
                self._owned_clients.append(client)
            return retriever

    def _answer_synthesize_fn(self) -> SynthesizeFn:
        if self._synthesize_fn is not None:
            return self._synthesize_fn

        def lazy(
            query: str,
            passages: Sequence[Mapping[str, Any]],
            *,
            gated_bridge: str = "",
        ) -> str:
            if self._closed:
                raise RuntimeError("PolymerKBService is closed")
            built = self._built_synthesize_fn
            if built is None:
                with self._init_lock:
                    if self._closed:
                        raise RuntimeError("PolymerKBService is closed")
                    built = self._built_synthesize_fn
                    if built is None:
                        built = self._build_answer_synthesizer()
                        self._built_synthesize_fn = built
            if gated_bridge and _accepts_kwarg(built, "gated_bridge"):
                return built(query, passages, gated_bridge=gated_bridge)  # type: ignore[call-arg]
            return built(query, passages)

        return lazy

    def _build_answer_synthesizer(self) -> SynthesizeFn:
        answer_model = (self._runtime_answer_model or "").strip()
        if not answer_model:
            settings = get_settings()
            answer_model = (getattr(settings, "answer_model", "qwen-plus") or "qwen-plus").strip()
            self._runtime_answer_model = answer_model
        client = self._get_answer_client()
        if _accepts_kwarg(dashscope_answer_synthesizer, "model_id"):
            return dashscope_answer_synthesizer(client, model_id=answer_model)
        return dashscope_answer_synthesizer(client)

    def _answer_stream_synthesize_fn(self) -> Callable[..., str]:
        if self._synthesize_fn is not None:
            return self._synthesize_fn

        def lazy(
            query: str,
            passages: Sequence[Mapping[str, Any]],
            *,
            on_token: Callable[[str], None] | None = None,
            cancel_event: threading.Event | None = None,
            gated_bridge: str = "",
        ) -> str:
            if self._closed:
                raise RuntimeError("PolymerKBService is closed")
            built = self._built_stream_synthesize_fn
            if built is None:
                with self._init_lock:
                    if self._closed:
                        raise RuntimeError("PolymerKBService is closed")
                    built = self._built_stream_synthesize_fn
                    if built is None:
                        answer_model = (self._runtime_answer_model or "").strip()
                        if not answer_model:
                            settings = get_settings()
                            answer_model = (
                                getattr(settings, "answer_model", "qwen-plus") or "qwen-plus"
                            ).strip()
                            self._runtime_answer_model = answer_model
                        client = self._get_answer_client()
                        if _accepts_kwarg(dashscope_answer_stream_synthesizer, "model_id"):
                            built = dashscope_answer_stream_synthesizer(
                                client,
                                model_id=answer_model,
                            )
                        else:
                            built = dashscope_answer_stream_synthesizer(client)
                        self._built_stream_synthesize_fn = built
            call_kwargs: dict[str, Any] = {
                "on_token": on_token,
                "cancel_event": cancel_event,
            }
            if gated_bridge and _accepts_kwarg(built, "gated_bridge"):
                call_kwargs["gated_bridge"] = gated_bridge
            return built(query, passages, **call_kwargs)

        return lazy

    def _resolve_answer_verifier(
        self,
        *,
        verify_override: bool | None = None,
    ) -> VerifyAnswerFn | None:
        """Pick the claim verifier without surprising offline synthesizer stubs.

        ``verify_override=False`` always skips Stage-2 verification (fast mode),
        even when an explicit ``answer_verifier`` or default flag is enabled.
        An injected ``answer_verifier`` wins otherwise. When a test injected
        ``synthesize_fn`` without a verifier, verification stays off so that
        stub never opens a live DashScope client. The default service path
        builds ``dashscope_answer_verifier`` on first use.
        """

        if verify_override is False:
            return None
        if self._answer_verifier is not None:
            return self._answer_verifier
        enabled = (
            self._enable_answer_verification
            if verify_override is None
            else bool(verify_override)
        )
        if not enabled:
            return None
        if self._synthesize_fn is not None:
            return None

        def lazy(
            query: str,
            passages: Sequence[Mapping[str, Any]],
            draft: str,
            *,
            gated_bridge: str = "",
        ) -> str:
            if self._closed:
                raise RuntimeError("PolymerKBService is closed")
            built = self._built_answer_verifier
            if built is None:
                with self._init_lock:
                    if self._closed:
                        raise RuntimeError("PolymerKBService is closed")
                    built = self._built_answer_verifier
                    if built is None:
                        verifier_model = (self._runtime_verifier_model or "").strip()
                        if not verifier_model:
                            settings = get_settings()
                            verifier_model = (getattr(settings, "verifier_model", "") or "").strip()
                            if verifier_model:
                                self._runtime_verifier_model = verifier_model
                        verifier_client = self._get_verifier_client()
                        if verifier_model and _accepts_kwarg(dashscope_answer_verifier, "model_id"):
                            built = dashscope_answer_verifier(
                                verifier_client,
                                model_id=verifier_model,
                            )
                        else:
                            built = dashscope_answer_verifier(verifier_client)
                        self._built_answer_verifier = built
            if gated_bridge and _accepts_kwarg(built, "gated_bridge"):
                return built(query, passages, draft, gated_bridge=gated_bridge)  # type: ignore[call-arg]
            return built(query, passages, draft)

        return lazy

    def _should_use_answer_cache(self) -> bool:
        if self._answer_cache_max_size == 0:
            return False
        if self._enable_answer_cache is not None:
            return bool(self._enable_answer_cache)
        return (
            self._conn is None
            and bool(self._database_url)
            and self._synthesize_fn is None
        )

    def _effective_verify_answer(self, verify_override: bool | None) -> bool:
        if verify_override is False:
            return False
        if self._answer_verifier is not None:
            return True
        if self._synthesize_fn is not None:
            return False
        return bool(
            self._enable_answer_verification
            if verify_override is None
            else verify_override
        )

    def _resolve_physical_collection_name(
        self,
        store: Any,
        fallback: str | None = None,
    ) -> str | None:
        """Resolve a Milvus alias to its physical collection name with short TTL cache."""

        raw_name = getattr(store, "collection_name", None) if store is not None else None
        alias_name = (
            raw_name.strip()
            if isinstance(raw_name, str) and raw_name.strip()
            else (fallback.strip() if isinstance(fallback, str) and fallback.strip() else None)
        )
        if alias_name is None or store is None:
            return alias_name
        now = time.monotonic()
        with self._physical_col_cache_lock:
            cached = self._physical_col_cache.get(alias_name)
            if cached is not None and now < cached[0]:
                return cached[1]
        resolved = alias_name
        describe_alias = getattr(store, "describe_alias", None)
        alias_probe_failed = False
        if callable(describe_alias):
            try:
                meta = describe_alias(alias_name)
            except Exception:  # noqa: BLE001 - alias probe must never break answering
                alias_probe_failed = True
                meta = None
            if isinstance(meta, Mapping):
                target = meta.get("collection_name")
                if isinstance(target, str) and target.strip():
                    resolved = target.strip()
        if resolved == alias_name:
            for attr in ("physical_collection_name", "resolved_collection_name"):
                val = getattr(store, attr, None)
                if isinstance(val, str) and val.strip():
                    resolved = val.strip()
                    break
        if not alias_probe_failed:
            with self._physical_col_cache_lock:
                self._physical_col_cache[alias_name] = (
                    now + _PHYSICAL_COLLECTION_CACHE_TTL_S,
                    resolved,
                )
        return resolved

    def _corpus_generation_token(self, scope_tag: str) -> str | None:
        """Fetch a corpus generation token for ``scope_tag``.

        Combines document/property/alias/grade counts & timestamps with a
        XOR hash fingerprint over active ``parsed_blocks`` (``pb_fp`` scans
        active blocks in ``scope_tag``; ``parsed_blocks`` has no ``updated_at``)
        and the ``entity_relations`` count.
        """

        db_url = self._database_url or getattr(self._retriever, "database_url", None)
        if self._conn is None and not db_url:
            return None
        try:
            with self._connection(db_url) as conn:
                if _has_corpus_generations_table(conn, db_url):
                    was_idle, use_sp, in_error, autocommit = _conn_tx_flags(conn)
                    if in_error:
                        return None
                    try:
                        return _fetch_corpus_generation_fast_token(
                            conn,
                            scope_tag,
                            use_sp=use_sp,
                        )
                    except Exception as exc:
                        if _is_missing_relation_error(exc):
                            _invalidate_corpus_generations_cache(conn, db_url)
                            if was_idle and not autocommit:
                                with suppress(Exception):
                                    conn.rollback()
                            # When use_sp is True, the SAVEPOINT rollback already
                            # restored the caller's outer transaction.
                            row = _fetchone(conn, _CORPUS_GEN_SQL, {"scope": scope_tag})
                            return _format_legacy_corpus_gen_token(row)
                        raise
                row = _fetchone(conn, _CORPUS_GEN_SQL, {"scope": scope_tag})
            return _format_legacy_corpus_gen_token(row)
        except Exception:  # noqa: BLE001 - cache token lookup must never break answering
            return None

    def _get_cached_answer(
        self,
        key: str,
        *,
        display_query: str,
        resolved_query: str | None,
    ) -> AnswerResponse | None:
        with self._answer_cache_lock:
            cached = self._answer_cache.get(key)
            if cached is None:
                return None
            self._answer_cache.move_to_end(key)
        return cached.model_copy(
            deep=True,
            update={"query": display_query, "resolved_query": resolved_query},
        )

    def _put_cached_answer(self, key: str, value: AnswerResponse) -> None:
        if self._answer_cache_max_size == 0:
            return
        stored = value.model_copy(deep=True)
        with self._answer_cache_lock:
            if key in self._answer_cache:
                self._answer_cache.move_to_end(key)
                self._answer_cache[key] = stored
                return
            self._answer_cache[key] = stored
            while len(self._answer_cache) > self._answer_cache_max_size:
                self._answer_cache.popitem(last=False)

    def _lookup_doc_file_names(
        self,
        doc_ids: Sequence[str],
        *,
        caller_scope_filter: str = "public",
    ) -> dict[str, str]:
        """Batch-resolve ``raw_documents.file_name`` for citations without N+1 queries."""

        unique_ids = list(dict.fromkeys(doc_id for doc_id in doc_ids if doc_id))
        if not unique_ids:
            return {}
        db_url = self._database_url or getattr(self._retriever, "database_url", None)
        if self._conn is None and not db_url:
            return {}
        try:
            with self._connection(db_url) as conn:
                rows = _fetchall(
                    conn,
                    """
                    SELECT doc_id, file_name
                    FROM raw_documents
                    WHERE doc_id = ANY(%(doc_ids)s)
                      AND scope_tag = %(scope)s
                    """,
                    {"doc_ids": unique_ids, "scope": caller_scope_filter},
                )
        except Exception:  # noqa: BLE001 - filename enrichment is optional metadata
            return {}
        return {
            str(row["doc_id"]): str(row["file_name"])
            for row in rows
            if row.get("doc_id") and row.get("file_name")
        }

    def _get_answer_client(self) -> DashScopeClient:
        if self._closed:
            raise RuntimeError("PolymerKBService is closed")
        cached = self._answer_client
        if cached is not None:
            return cached
        with self._init_lock:
            if self._closed:
                raise RuntimeError("PolymerKBService is closed")
            cached = self._answer_client
            if cached is not None:
                return cached
            if self._retriever is not None:
                found = getattr(self._retriever, "_owned_dashscope_client", None)
                if isinstance(found, DashScopeClient):
                    self._answer_client = found
                    return found
            settings = get_settings()
            client_kwargs: dict[str, Any] = {
                "api_key": settings.dashscope_api_key,
                "base_url": settings.dashscope_base_url,
                "rerank_url": getattr(
                    settings,
                    "dashscope_rerank_url",
                    DEFAULT_RERANK_URL,
                ),
                "rerank_api_format": getattr(settings, "rerank_api_format", "dashscope"),
                "allow_empty_api_key": bool(
                    getattr(settings, "allow_local_no_api_key", False)
                ),
            }
            for key, value in (
                ("tenant_prefix", getattr(settings, "llm_cache_tenant_prefix", "")),
                (
                    "circuit_breaker_threshold",
                    getattr(settings, "gateway_circuit_breaker_threshold", 5),
                ),
                (
                    "circuit_breaker_reset_s",
                    getattr(settings, "gateway_circuit_breaker_reset_s", 30.0),
                ),
                ("share_circuit_breaker", True),
                (
                    "private_egress_policy",
                    getattr(settings, "gateway_private_egress_policy", None),
                ),
                (
                    "private_egress_allowlist_hosts",
                    getattr(settings, "private_egress_allowlist_hosts_tuple", ()),
                ),
                (
                    "deployment_profile",
                    getattr(settings, "gateway_deployment_profile", "local_dev"),
                ),
            ):
                if _accepts_kwarg(DashScopeClient, key):
                    client_kwargs[key] = value
            client = DashScopeClient(
                settings.llm_cache_dir,
                **client_kwargs,
            )
            self._owned_clients.append(client)
            self._answer_client = client
            return client

    def _get_verifier_client(self) -> DashScopeClient:
        if self._closed:
            raise RuntimeError("PolymerKBService is closed")
        cached = self._verifier_client
        if cached is not None:
            return cached
        settings = get_settings()
        verifier_base_url = (getattr(settings, "verifier_base_url", "") or "").strip()
        verifier_api_key = (getattr(settings, "verifier_api_key", "") or "").strip()
        if not verifier_base_url and not verifier_api_key:
            return self._get_answer_client()
        dashscope_base_url = (getattr(settings, "dashscope_base_url", "") or "").strip()
        same_origin = (not verifier_base_url) or _same_endpoint_origin(
            verifier_base_url,
            dashscope_base_url,
        )
        effective_key = verifier_api_key or (
            settings.dashscope_api_key if same_origin else ""
        )
        with self._init_lock:
            if self._closed:
                raise RuntimeError("PolymerKBService is closed")
            cached = self._verifier_client
            if cached is not None:
                return cached
            client_kwargs: dict[str, Any] = {
                "api_key": effective_key,
                "base_url": verifier_base_url or settings.dashscope_base_url,
                "rerank_url": getattr(
                    settings,
                    "dashscope_rerank_url",
                    DEFAULT_RERANK_URL,
                ),
                "rerank_api_format": getattr(settings, "rerank_api_format", "dashscope"),
                "allow_empty_api_key": bool(
                    getattr(settings, "allow_local_no_api_key", False)
                ),
            }
            for key, value in (
                ("tenant_prefix", getattr(settings, "llm_cache_tenant_prefix", "")),
                (
                    "circuit_breaker_threshold",
                    getattr(settings, "gateway_circuit_breaker_threshold", 5),
                ),
                (
                    "circuit_breaker_reset_s",
                    getattr(settings, "gateway_circuit_breaker_reset_s", 30.0),
                ),
                ("share_circuit_breaker", True),
                (
                    "private_egress_policy",
                    getattr(settings, "gateway_private_egress_policy", None),
                ),
                (
                    "private_egress_allowlist_hosts",
                    getattr(settings, "private_egress_allowlist_hosts_tuple", ()),
                ),
                (
                    "deployment_profile",
                    getattr(settings, "gateway_deployment_profile", "local_dev"),
                ),
            ):
                if _accepts_kwarg(DashScopeClient, key):
                    client_kwargs[key] = value
            client = DashScopeClient(
                settings.llm_cache_dir,
                **client_kwargs,
            )
            self._owned_clients.append(client)
            self._verifier_client = client
            return client

    def _readiness_checked(self) -> ReadinessResponse:
        backend = _retrieval_backend()
        postgres_ok = False
        documents_ready = 0
        active_blocks = 0
        searchable_properties = 0
        outbox_pending = 0
        details: list[str] = []
        try:
            with self._connection() as conn:
                row = _fetchone(conn, _READINESS_SQL, {})
            if row is None:
                raise RuntimeError("postgres readiness returned no row")
            documents_ready = int(row["documents_ready"])
            active_blocks = int(row["active_blocks"])
            searchable_properties = int(row["searchable_properties"])
            outbox_pending = int(row["outbox_pending"])
            postgres_ok = True
        except Exception as exc:  # noqa: BLE001 - a database error degrades readiness
            details.append(_redact_detail(str(exc) or exc.__class__.__name__))
        index_ok, index_detail = self._check_index(backend)
        if index_detail:
            details.append(index_detail)
        ready = postgres_ok and index_ok
        return ReadinessResponse(
            status="ready" if ready else "degraded",
            postgres_ok=postgres_ok,
            index_ok=index_ok,
            retrieval_backend=backend,
            documents_ready=documents_ready,
            active_blocks=active_blocks,
            searchable_properties=searchable_properties,
            outbox_pending=outbox_pending,
            detail="; ".join(details) or None,
        )

    def _check_index(self, backend: str) -> tuple[bool, str | None]:
        retriever = self._retriever
        if retriever is not None:
            try:
                retriever.index_store.ensure_ready()
            except Exception as exc:  # noqa: BLE001 - index errors degrade readiness
                return False, _redact_detail(str(exc) or exc.__class__.__name__)
            return True, None
        if backend == "pg_local_fallback":
            return True, None
        if backend != "milvus":
            return False, "unsupported retrieval backend"
        return _probe_milvus()

    @contextmanager
    def _connection(self, database_url: str | None = None) -> Iterator[Any]:
        if self._conn is not None:
            yield self._conn
            return
        with connect(database_url or self._database_url) as conn:
            yield conn


def build_mode_d_literature_retrieval_config(
    base_cfg: RetrievalConfig | None,
    *,
    top_k: int,
) -> RetrievalConfig:
    """Build an E4b Mode D literature config preserving all W9-06/W10 tuning knobs."""

    if isinstance(base_cfg, RetrievalConfig):
        return replace(
            base_cfg,
            use_dense=True,
            use_bm25=True,
            use_exact=True,
            use_rerank=True,
            include_property_cards=True,
            enable_mode_a_routing=False,
            top_k=top_k,
            experiment_id="E4b",
            filter_literature_noise=True,
            mode_c_preserve_literature_on_empty_gate=False,
        )
    return replace(
        RetrievalConfig.for_experiment("E4b"),
        enable_mode_a_routing=False,
        top_k=top_k,
    )


def _retrieval_config(
    *,
    experiment_id: str | None,
    top_k: int | None,
    include_property_cards: bool | None,
    enable_mode_a_routing: bool | None,
    fetch_mode_a_supplementary_context: bool | None,
    base_config: RetrievalConfig | None = None,
) -> RetrievalConfig:
    if experiment_id is None:
        config = base_config if isinstance(base_config, RetrievalConfig) else RetrievalConfig()
    else:
        config = RetrievalConfig.for_experiment(experiment_id)  # type: ignore[arg-type]
    changes: dict[str, Any] = {}
    if top_k is not None:
        changes["top_k"] = top_k
    if include_property_cards is not None:
        changes["include_property_cards"] = include_property_cards
    if enable_mode_a_routing is not None:
        changes["enable_mode_a_routing"] = enable_mode_a_routing
    if fetch_mode_a_supplementary_context is not None:
        changes["fetch_mode_a_supplementary_context"] = fetch_mode_a_supplementary_context
    if not changes:
        return config
    return replace(config, **changes)


def _answer_cache_key(
    request: AnswerRequest,
    *,
    effective_query: str,
    corpus_gen_id: str,
    effective_verify: bool,
    retrieval_config: RetrievalConfig | None = None,
    rerank_model: str | None = None,
    rewrite_model: str | None = None,
    answer_model: str | None = None,
    verifier_model: str | None = None,
    embedding_model: str | None = None,
    collection_name: str | None = None,
) -> str:
    norm_query = " ".join(unicodedata.normalize("NFKC", effective_query).split())
    cfg = retrieval_config
    payload = {
        "scope_tag": request.caller_scope_filter,
        "corpus_gen_id": corpus_gen_id,
        "norm_query": norm_query,
        "structured_query": (
            request.structured_query.model_dump(mode="json")
            if request.structured_query is not None
            else None
        ),
        "allow_cross_doc_join": bool(request.allow_cross_doc_join),
        "include_conflicts": bool(request.include_conflicts),
        "allow_taxonomy_analogy": bool(request.allow_taxonomy_analogy),
        "min_trust_level": request.min_trust_level,
        "experiment_id": request.experiment_id,
        "top_k": request.top_k,
        "include_property_cards": request.include_property_cards,
        "enable_mode_a_routing": request.enable_mode_a_routing,
        "fetch_mode_a_supplementary_context": request.fetch_mode_a_supplementary_context,
        "verify_answer": bool(effective_verify),
        "prompt_versions": _ANSWER_CACHE_PROMPT_VERSIONS,
        "retrieval_version": _ANSWER_CACHE_RETRIEVAL_VERSION,
        "router_version": _ANSWER_CACHE_ROUTER_VERSION,
        "ontology_version": _ANSWER_CACHE_ONTOLOGY_VERSION,
        "rerank_model": rerank_model,
        "rewrite_model": rewrite_model,
        "answer_model": answer_model,
        "verifier_model": verifier_model,
        "embedding_model": embedding_model,
        "collection_name": collection_name,
        "retrieval_cfg": (
            {
                "use_dense": bool(cfg.use_dense),
                "use_bm25": bool(cfg.use_bm25),
                "use_exact": bool(cfg.use_exact),
                "use_rerank": bool(cfg.use_rerank),
                "recall_k": cfg.recall_k,
                "rrf_k": cfg.rrf_k,
                "min_relevance_score": cfg.min_relevance_score,
                "filter_literature_noise": bool(cfg.filter_literature_noise),
                "max_chunks_per_doc": cfg.max_chunks_per_doc,
                "diversity_min_score_ratio": cfg.diversity_min_score_ratio,
                "enable_bilingual_retrieval": bool(cfg.enable_bilingual_retrieval),
                "pre_rerank_limit": cfg.pre_rerank_limit,
                "pre_rerank_doc_cap": cfg.pre_rerank_doc_cap,
                "crag_high_threshold": cfg.crag_high_threshold,
                "per_item_min_score_floor": cfg.per_item_min_score_floor,
                "per_item_min_ratio": cfg.per_item_min_ratio,
                "enable_crag_retry": bool(cfg.enable_crag_retry),
                "enforce_per_item_floor": bool(cfg.enforce_per_item_floor),
                "mmr_jaccard_threshold": cfg.mmr_jaccard_threshold,
                "enable_adjacent_context": bool(cfg.enable_adjacent_context),
                "soft_family_boost": cfg.soft_family_boost,
                "cross_lingual_secondary_weight": cfg.cross_lingual_secondary_weight,
                "mode_c_preserve_literature_on_empty_gate": bool(
                    cfg.mode_c_preserve_literature_on_empty_gate
                ),
            }
            if cfg is not None
            else None
        ),
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())


def _answer_response(
    grounded: GroundedAnswer,
    *,
    doc_file_names: Mapping[str, str] | None = None,
    display_query: str | None = None,
    resolved_query: str | None = None,
) -> AnswerResponse:
    names = doc_file_names or {}
    routed = _routed_response(
        grounded.query_response,
        fallback_query=display_query if display_query is not None else grounded.query,
    )
    return AnswerResponse(
        query=display_query if display_query is not None else grounded.query,
        resolved_query=resolved_query,
        route=routed.route,
        abstained=grounded.abstained,
        abstention_reason=grounded.abstention_reason,
        answer_text=grounded.answer_text,
        structured_answer_text=grounded.structured_answer_text,
        mechanism_answer_text=grounded.mechanism_answer_text,
        citations=[
            AnswerCitationPayload(
                doc_id=item.doc_id,
                block_id=item.block_id,
                page_no=item.page_no,
                evidence_role=item.evidence_role,
                verified=item.verified,
                file_name=names.get(item.doc_id),
            )
            for item in grounded.citations
        ],
        warnings=list(grounded.warnings),
        query_response=routed,
        verification_status=grounded.verification_status,  # type: ignore[arg-type]
        verification_patch_count=int(grounded.verification_patch_count),
        fallback_mode=routed.fallback_mode,
        analogy_suggestions=list(routed.analogy_suggestions),
    )


def _routed_response(
    response: QueryResponse,
    *,
    fallback_query: str | None = None,
) -> RoutedQueryResponse:
    route = response.route
    gated = response.gated_structured_facts
    fallback_mode = getattr(response, "fallback_mode", None)
    suggestions = list(getattr(response, "analogy_suggestions", None) or [])
    if not fallback_mode and gated is not None:
        fallback_mode = getattr(gated, "fallback_mode", None)
    if not suggestions and gated is not None:
        suggestions = list(getattr(gated, "analogy_suggestions", None) or [])
    if (
        response.abstained
        and route.mode == "A"
        and not suggestions
        and fallback_query
        and fallback_query.strip()
    ):
        found = resolve_taxonomy_analogies(fallback_query)
        if found:
            fallback_mode = "taxonomy_analogy"
            suggestions = found
            if gated is not None and not gated.analogy_suggestions:
                gated = gated.model_copy(
                    update={
                        "fallback_mode": "taxonomy_analogy",
                        "analogy_suggestions": list(found),
                    }
                )
    return RoutedQueryResponse(
        query=response.query,
        route=RouteDecisionPayload(
            mode=route.mode,
            triggered_mode_a=route.triggered_mode_a,
            trigger_reasons=list(route.trigger_reasons),
            has_mechanism_intent=route.has_mechanism_intent,
            routing_enabled=route.routing_enabled,
        ),
        abstained=response.abstained,
        abstention_reason=response.abstention_reason,
        experiment_id=response.experiment_id,
        gated_structured_facts=gated,
        supplementary_context=[
            _evidence_payload(item) for item in response.supplementary_context
        ],
        mechanism_context=[_evidence_payload(item) for item in response.mechanism_context],
        fallback_mode=fallback_mode,
        analogy_suggestions=suggestions,
    )


def _build_mode_d_literature_excerpt(item: Any, lit_q: str) -> str:
    """Build a Mode D literature excerpt preserving full prose and neighbor context."""

    raw_body = (getattr(item, "body_text", "") or "").strip()
    surrounding = (getattr(item, "surrounding_context", "") or "").strip()
    cleaned_body = ""
    if raw_body:
        sentences = _split_highlight_sentences(raw_body)
        non_meta = [s.strip() for s in sentences if s.strip() and not _is_highlight_metadata_sentence(s)]
        if non_meta:
            cleaned_body = clean_mineru_text(" ".join(non_meta), mode="storage").strip()
    if not cleaned_body and raw_body:
        highlights = extract_evidence_highlights([item], lit_q, max_items=1)
        cleaned_body = (
            str(highlights[0]["excerpt"]).strip()
            if highlights and highlights[0].get("excerpt")
            else clean_mineru_text(raw_body, mode="storage").strip()
        )
    if surrounding:
        cleaned_surrounding = clean_mineru_text(surrounding, mode="storage").strip()
        if cleaned_surrounding and cleaned_surrounding not in cleaned_body:
            if cleaned_body:
                return f"{cleaned_body}\n[Adjacent context]\n{cleaned_surrounding}"
            return cleaned_surrounding
    return cleaned_body


def _evidence_payload(item: EvidenceItem) -> EvidenceItemPayload:
    return EvidenceItemPayload(
        chunk_id=item.chunk_id,
        chunk_kind=item.chunk_kind,
        block_type=item.block_type,
        evidence_role=item.evidence_role,
        can_promote_numbers_as_verified_fact=item.can_promote_numbers_as_verified_fact,
        doc_id=item.doc_id,
        block_id=item.block_id,
        doc_type=item.doc_type,
        polymer_family=item.polymer_family,
        canonical_grade=item.canonical_grade,
        page_no=item.page_no,
        bbox_json=item.bbox_json,
        trust_level=item.trust_level,
        scope_tag=item.scope_tag,
        header_context=item.header_context,
        body_text=item.body_text,
        footnote_text=item.footnote_text,
        retrieval_score=item.retrieval_score,
        rerank_score=item.rerank_score,
        channels=list(item.channels),
    )


def _fact_from_searchable_row(row: dict[str, Any]) -> GatedPropertyFact:
    """Render one view row as a direct lookup, not a predicate match."""

    conditions = ConditionEcho(
        test_standard_raw=_text_or_none(row.get("test_standard_raw")),
        test_standard_family=_text_or_none(row.get("test_standard_family")),
        specimen_code=_text_or_none(row.get("specimen_code")),
        condition_state=row.get("condition_state"),
        condition_temp_c=row.get("condition_temp_c"),
        condition_humidity_pct=row.get("condition_humidity_pct"),
        condition_load_mpa=row.get("condition_load_mpa"),
        condition_thickness_mm=row.get("condition_thickness_mm"),
        condition_frequency_hz=row.get("condition_frequency_hz"),
        condition_extra_json=_as_object(row.get("condition_extra_json")),
    )
    citation = CellCitation(
        doc_id=str(row["doc_id"]),
        block_id=str(row["block_id"]),
        evidence_quote=_text_or_none(row.get("evidence_quote")),
        evidence_page=row.get("evidence_page"),
        evidence_bbox=_parse_json(row.get("evidence_bbox")),
        source_row_idx=row.get("source_row_idx"),
        source_col_idx=row.get("source_col_idx"),
        bound_col_header=_text_or_none(row.get("bound_col_header")),
        bound_footnote_markers=_as_list(row.get("bound_footnote_markers")),
    )
    return GatedPropertyFact(
        prop_id=str(row["prop_id"]),
        doc_id=str(row["doc_id"]),
        doc_revision=str(row["doc_revision"]),
        block_id=str(row["block_id"]),
        grade_id=str(row["grade_id"]),
        canonical_grade=str(row["canonical_grade"]),
        polymer_family=str(row["polymer_family"]),
        manufacturer=_text_or_none(row.get("manufacturer")),
        property_category=str(row["property_category"]),
        property_name_std=str(row["property_name_std"]),
        property_name_raw=_text_or_none(row.get("property_name_raw")),
        value_role=str(row["value_role"]),
        raw_value_str=_text_or_none(row.get("raw_value_str")),
        raw_unit=_text_or_none(row.get("raw_unit")),
        value_relation=str(row["value_relation"]),
        si_lower=row.get("si_lower"),
        si_lower_inclusive=bool(row["si_lower_inclusive"]),
        si_upper=row.get("si_upper"),
        si_upper_inclusive=bool(row["si_upper_inclusive"]),
        is_approximate=bool(row["is_approximate"]),
        si_unit=_text_or_none(row.get("si_unit")),
        enum_value_std=_text_or_none(row.get("enum_value_std")),
        trust_level=str(row["trust_level"]),
        review_status=str(row["review_status"]),
        scope_tag=str(row["scope_tag"]),
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=conditions,
        citation=citation,
    )


def _match_grade(
    query: str,
    grade: dict[str, Any],
    aliases: list[dict[str, Any]],
) -> tuple[str, str] | None:
    query_key = alias_key(query)
    canonical = str(grade["canonical_grade"])
    if query_key and query_key == alias_key(canonical):
        return "exact_canonical", canonical
    for alias in aliases:
        if not alias.get("approved"):
            continue
        normalized = str(alias.get("alias_normalized") or "")
        if query_key and query_key == alias_key(normalized):
            return "approved_alias", str(alias.get("alias_text") or normalized)
    if _exact_token_match(query, canonical):
        return "exact_token", " ".join(query.split())
    return None


def _exact_token_match(query: str, canonical: str) -> bool:
    """True only when both surfaces emit the same exact-token set.

    Set equality rejects a truncated prefix (``70G33`` versus ``70G33L``)
    and an extra color token (``NC010``) that was not registered as an alias.
    """

    query_tokens = extract_exact_tokens(query)
    grade_tokens = extract_exact_tokens(canonical)
    if not query_tokens or not grade_tokens:
        return False
    return set(query_tokens) == set(grade_tokens)


def _same_endpoint_origin(url_a: str, url_b: str) -> bool:
    if not url_a or not url_b:
        return False
    parsed_a = urlparse(url_a.strip())
    parsed_b = urlparse(url_b.strip())
    if not parsed_a.scheme or not parsed_a.netloc or not parsed_b.scheme or not parsed_b.netloc:
        return url_a.strip().rstrip("/") == url_b.strip().rstrip("/")
    return (
        parsed_a.scheme.lower() == parsed_b.scheme.lower()
        and parsed_a.netloc.lower() == parsed_b.netloc.lower()
    )


def _has_entity_alias_scope_column(conn: Any) -> bool:
    """Safely detect ``entity_aliases.scope_tag`` without leaving IDLE connections open."""

    if not callable(getattr(conn, "execute", None)):
        return False
    info = getattr(conn, "info", None)
    tx_status = getattr(info, "transaction_status", None)
    autocommit = bool(getattr(conn, "autocommit", False))
    status_name = (
        str(getattr(tx_status, "name", tx_status)).upper()
        if tx_status is not None
        else ""
    )
    was_idle = status_name == "IDLE"
    use_sp = status_name == "INTRANS"
    sp_name = "_polymer_kb_svc_ea_scope_sp"
    sql = (
        "SELECT EXISTS ("
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() "
        "AND table_name = 'entity_aliases' "
        "AND column_name = 'scope_tag'"
        ") AS has_col"
    )
    try:
        if use_sp:
            conn.execute(f"SAVEPOINT {sp_name}")
        cur = conn.execute(sql)
        row = cur.fetchone() if cur is not None and callable(getattr(cur, "fetchone", None)) else None
        raw: Any = None
        if isinstance(row, Mapping):
            if "has_col" in row:
                raw = row["has_col"]
            elif "exists" in row:
                raw = row["exists"]
        elif isinstance(row, (tuple, list)) and row:
            raw = row[0]
        exists = raw if isinstance(raw, bool) else False
        if use_sp:
            with suppress(Exception):
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        elif was_idle and not autocommit:
            with suppress(Exception):
                conn.rollback()
        return exists
    except Exception:  # noqa: BLE001 - safe fallback to pre-009 compatibility
        if use_sp:
            with suppress(Exception):
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        elif was_idle and not autocommit:
            with suppress(Exception):
                conn.rollback()
        return False


def _has_experiment_runs_table(conn: Any) -> bool:
    try:
        row = _fetchone(
            conn,
            "SELECT to_regclass('experiment_runs') AS tbl",
            {},
        )
    except psycopg.Error:
        raise
    except (AttributeError, NotImplementedError, TypeError):
        return False
    return bool(row is not None and row.get("tbl") is not None)


def _grade_scope_clause(
    grade_alias: str,
    *,
    scope: str,
    include_experiment_runs: bool = False,
) -> str:
    mp_in_scope = (
        f"EXISTS ("
        f"SELECT 1 FROM material_properties mp_s "
        f"JOIN raw_documents rd_s ON rd_s.doc_id = mp_s.doc_id "
        f"WHERE mp_s.grade_id = {grade_alias}.grade_id "
        f"AND rd_s.scope_tag = %(scope)s)"
    )
    exp_in_scope = (
        f"EXISTS ("
        f"SELECT 1 FROM experiment_runs er_s "
        f"JOIN raw_documents rd_es ON rd_es.doc_id = er_s.doc_id "
        f"WHERE er_s.grade_id = {grade_alias}.grade_id "
        f"AND rd_es.scope_tag = %(scope)s)"
    )
    in_scope_sql = f"({mp_in_scope} OR {exp_in_scope})" if include_experiment_runs else mp_in_scope
    if scope != "public":
        return in_scope_sql
    not_foreign_mp = (
        f"NOT EXISTS ("
        f"SELECT 1 FROM material_properties mp_f "
        f"JOIN raw_documents rd_f ON rd_f.doc_id = mp_f.doc_id "
        f"WHERE mp_f.grade_id = {grade_alias}.grade_id "
        f"AND rd_f.scope_tag <> %(scope)s)"
    )
    not_foreign_er = (
        f"NOT EXISTS ("
        f"SELECT 1 FROM entity_relations rel_f "
        f"JOIN raw_documents rd_rf ON rd_rf.doc_id = rel_f.doc_id "
        f"WHERE (rel_f.source_grade_id = {grade_alias}.grade_id "
        f"OR rel_f.target_grade_id = {grade_alias}.grade_id) "
        f"AND rd_rf.scope_tag <> %(scope)s)"
    )
    not_foreign_parts = [not_foreign_mp, not_foreign_er]
    if include_experiment_runs:
        not_foreign_parts.append(
            f"NOT EXISTS ("
            f"SELECT 1 FROM experiment_runs er_f "
            f"JOIN raw_documents rd_ef ON rd_ef.doc_id = er_f.doc_id "
            f"WHERE er_f.grade_id = {grade_alias}.grade_id "
            f"AND rd_ef.scope_tag <> %(scope)s)"
        )
    orphan_public = "(" + " AND ".join(not_foreign_parts) + ")"
    return f"({in_scope_sql} OR {orphan_public})"


def _trgm_candidate_is_safe(
    query_text: str,
    canonical_grade: str,
    matched_text: str,
) -> bool:
    """Allow fuzzy typo matches without conflating distinct polymer grade codes."""

    return _trgm_candidate_is_safe_shared(query_text, canonical_grade, matched_text)


def _safe_trgm_fallback(
    conn: Any,
    query_text: str,
    *,
    scope_tag: str,
    polymer_family: str | None,
    manufacturer: str | None,
    limit: int,
) -> list[dict[str, Any]]:
    """Run ``fuzzy_search_grades_trgm`` inside a SAVEPOINT when supported."""

    return _safe_trgm_fallback_shared(
        conn,
        query_text,
        scope_tag=scope_tag,
        polymer_family=polymer_family,
        manufacturer=manufacturer,
        limit=limit,
    )


def _relations_for(
    conn: Any,
    grade_ids: list[str],
    *,
    caller_scope_filter: str | None = None,
    include_experiment_runs: bool = False,
) -> list[EntityRelationSummary]:
    params: dict[str, Any] = {"ids": grade_ids}
    scope_sql = ""
    if caller_scope_filter is not None:
        params["scope"] = caller_scope_filter
        src_clause = _grade_scope_clause(
            "src",
            scope=caller_scope_filter,
            include_experiment_runs=include_experiment_runs,
        )
        tgt_clause = _grade_scope_clause(
            "tgt",
            scope=caller_scope_filter,
            include_experiment_runs=include_experiment_runs,
        )
        doc_scope_sql = (
            " AND (er.doc_id IS NULL OR EXISTS ("
            "SELECT 1 FROM raw_documents rd_er "
            "WHERE rd_er.doc_id = er.doc_id AND rd_er.scope_tag = %(scope)s))"
            if caller_scope_filter == "public"
            else (
                " AND er.doc_id IS NOT NULL AND EXISTS ("
                "SELECT 1 FROM raw_documents rd_er "
                "WHERE rd_er.doc_id = er.doc_id AND rd_er.scope_tag = %(scope)s)"
            )
        )
        scope_sql = f" AND {src_clause} AND {tgt_clause}{doc_scope_sql}"
    rows = _fetchall(
        conn,
        f"""
        SELECT er.relation_id, er.source_grade_id, er.target_grade_id,
               er.relation_type, er.doc_id, er.metadata_json,
               src.canonical_grade AS source_canonical_grade,
               tgt.canonical_grade AS target_canonical_grade
        FROM entity_relations er
        JOIN material_grades src ON src.grade_id = er.source_grade_id
        JOIN material_grades tgt ON tgt.grade_id = er.target_grade_id
        WHERE (er.source_grade_id = ANY(%(ids)s)
               OR er.target_grade_id = ANY(%(ids)s))
        {scope_sql}
        ORDER BY er.relation_id
        """,
        params,
    )
    return [
        EntityRelationSummary(
            relation_id=int(row["relation_id"]),
            source_grade_id=str(row["source_grade_id"]),
            target_grade_id=str(row["target_grade_id"]),
            relation_type=str(row["relation_type"]),
            doc_id=_text_or_none(row.get("doc_id")),
            metadata_json=_as_object(row.get("metadata_json")),
            source_canonical_grade=_text_or_none(row.get("source_canonical_grade")),
            target_canonical_grade=_text_or_none(row.get("target_canonical_grade")),
        )
        for row in rows
    ]


def _fetchall(conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(sql, params)
        return list(cursor.fetchall())


def _fetchone(conn: Any, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
    rows = _fetchall(conn, sql, params)
    if not rows:
        return None
    return rows[0]


def _retrieval_backend() -> str:
    try:
        return get_settings().retrieval_backend
    except Exception:  # noqa: BLE001 - settings failures stay a non-secret label
        return "unknown"


def _probe_milvus() -> tuple[bool, str | None]:
    """Check that the configured collection exists. Do not create it."""

    settings = get_settings()
    store: MilvusIndexStore | None = None
    try:
        store = MilvusIndexStore(
            uri=settings.milvus_uri,
            collection_name=settings.milvus_collection_name,
            timeout=3.0,
        )
        if not store.client.has_collection(store.collection_name):
            return False, "milvus collection is not ready"
        store.client.load_collection(store.collection_name, timeout=3.0)
        return True, None
    except Exception as exc:  # noqa: BLE001 - probe failures degrade readiness
        return False, _redact_detail(str(exc) or exc.__class__.__name__)
    finally:
        if store is not None:
            store.close()


def _redact_detail(text: str) -> str:
    try:
        settings: Any = get_settings()
    except Exception:  # noqa: BLE001 - redaction still returns the scrubbed text
        return redact_secrets(text, settings=object())
    return redact_secrets(text, settings=settings)


_MAX_CATALOG_OFFSET = 1_000_000


def _validate_pagination(limit: int, offset: int) -> None:
    if type(limit) is not int or not (1 <= limit <= 100):
        raise ValueError("limit must be an integer between 1 and 100")
    if type(offset) is not int or not (0 <= offset <= _MAX_CATALOG_OFFSET):
        raise ValueError(f"offset must be an integer between 0 and {_MAX_CATALOG_OFFSET}")


def _sanitize_catalog_text(
    value: str | None,
    *,
    field_name: str,
    max_length: int,
) -> str | None:
    if value is None:
        return None
    if "\x00" in value:
        raise ValueError(f"{field_name} must not contain NUL bytes")
    if len(value) > max_length:
        raise ValueError(f"{field_name} exceeds maximum length of {max_length}")
    stripped = value.strip()
    return stripped or None


def _escape_like_pattern(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _blank_to_none(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _text_or_none(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _parse_json(value: Any) -> Any:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        return json.loads(text)
    return value


def _as_object(value: Any) -> dict[str, Any]:
    parsed = _parse_json(value)
    if parsed is None:
        return {}
    if isinstance(parsed, dict):
        return parsed
    raise TypeError(f"expected a JSON object, got {type(parsed).__name__}")


def _as_list(value: Any) -> list[Any]:
    parsed = _parse_json(value)
    if parsed is None:
        return []
    if isinstance(parsed, list):
        return parsed
    raise TypeError(f"expected a JSON list, got {type(parsed).__name__}")


__all__ = ["PolymerKBService", "build_default_retriever"]
