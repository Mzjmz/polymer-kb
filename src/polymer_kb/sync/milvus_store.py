"""Milvus 2.5+ hybrid index for ``polymer_knowledge_chunks`` (PRD §3.4).

Verified against live Milvus ``2.5.4``: ``searchable_text`` uses the built-in
``{"type": "chinese"}`` analyzer, which tokenizes Chinese and English.
``{"type": "whitespace"}`` is rejected by that server. ``exact_tokens`` uses
``{"tokenizer": "whitespace"}`` so ``70G33`` does not match ``70G33L``.
BM25 output fields are omitted on upsert; Milvus fills them from the functions.
"""

from __future__ import annotations

import atexit
import contextlib
import inspect
import logging
import math
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Literal, Protocol

# ``pymilvus.settings`` calls ``dotenv.load_dotenv()`` at import time, which
# silently leaks project ``.env`` values into ``os.environ`` and breaks callers
# that explicitly isolate settings via ``Settings(_env_file=None)``.
# Temporarily stub ``dotenv.load_dotenv`` to avoid racing with concurrent threads.
try:
    import dotenv as _dotenv_mod

    _orig_load_dotenv = _dotenv_mod.load_dotenv
    _dotenv_mod.load_dotenv = lambda *_args, **_kwargs: False
except ImportError:  # pragma: no cover - dotenv ships with pymilvus
    _dotenv_mod = None
    _orig_load_dotenv = None

try:
    from pymilvus import (
        AnnSearchRequest,
        DataType,
        Function,
        FunctionType,
        MilvusClient,
        RRFRanker,
    )
finally:
    if _dotenv_mod is not None and _orig_load_dotenv is not None:
        _dotenv_mod.load_dotenv = _orig_load_dotenv

from polymer_kb.domain.identity import extract_search_exact_tokens
from polymer_kb.sync.filter_builder import (
    MilvusFilterBuilder,
    RetrievalFilter,
    escape_milvus_string,
)
from polymer_kb.sync.property_card import (
    FIELD_BYTE_LIMITS,
    ChunkDocument,
    chunk_from_mapping,
    prepare_chunk_document,
    truncate_utf8_bytes,
)

logger = logging.getLogger(__name__)

DENSE_DIM = 1024
_CHANNEL_EXECUTOR = ThreadPoolExecutor(
    max_workers=6,
    thread_name_prefix="milvus-channel",
)
_BM25_SUB_EXECUTOR = ThreadPoolExecutor(
    max_workers=8,
    thread_name_prefix="milvus-bm25-sub",
)


def _shutdown_channel_executors() -> None:
    for executor in (_CHANNEL_EXECUTOR, _BM25_SUB_EXECUTOR):
        with contextlib.suppress(RuntimeError, OSError):
            executor.shutdown(wait=False, cancel_futures=True)


atexit.register(_shutdown_channel_executors)


def _resolve_channel_timeout(raw_timeout: float | None) -> float:
    if raw_timeout is None:
        return 35.0
    return max(5.0, float(raw_timeout) + 5.0)
_TEXT_MATCH_NON_RETRY_MARKERS = (
    "timeout",
    "timed out",
    "deadline",
    "unavailable",
    "connection",
    "unauthenticated",
    "permission denied",
)
_TEXT_MATCH_EXPR_ERROR_MARKERS = (
    "text_match",
    "syntax",
    "parse",
    "invalid expression",
    "invalid expr",
    "expr",
    "failed to create query plan",
    "enable_match",
    "not match enabled",
    "match is not enabled",
    "unsupported",
)
_DEFAULT_SCOPE_TAG_MAX_LENGTH = 64
CHANNEL_DENSE = "dense"
CHANNEL_BM25 = "bm25"
CHANNEL_EXACT = "exact"
_COLLECTION_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,254}$")
_NOT_READY_MARKERS = (
    "not loaded",
    "collection not found",
    "can't find collection",
    "cannot find collection",
    "not exist",
)
_TEXT_FIELDS = (
    "chunk_id",
    "chunk_kind",
    "block_type",
    "doc_id",
    "block_id",
    "doc_type",
    "polymer_family",
    "canonical_grade",
    "page_no",
    "bbox_json",
    "trust_level",
    "is_searchable",
    "scope_tag",
    "header_context",
    "body_text",
    "footnote_text",
    "searchable_text",
    "exact_tokens",
)
_TEXT_FIELDS_V2 = (
    *_TEXT_FIELDS,
    "parent_block_id",
    "chunk_lang",
    "is_noise",
    "searchable_text_zh",
    "searchable_text_en",
)
_FROZEN_COLLECTION_NAME = "polymer_knowledge_chunks"
_EMBEDDING_MODEL_DESC_RE = re.compile(r"embedding_model=([A-Za-z0-9._-]+)")
_CJK_QUERY_RE = re.compile(r"[\u4e00-\u9fff]")
_EN_WORD_QUERY_RE = re.compile(r"[A-Za-z]{2,}|\b[A-Za-z]-?\d+\b")

MilvusMetricsObserver = Callable[[str, float, str | None], None]
_MILVUS_METRICS_LOCK = threading.Lock()
_MILVUS_METRICS_OBSERVERS: list[MilvusMetricsObserver] = []


def register_milvus_metrics_observer(
    observer: MilvusMetricsObserver,
) -> Callable[[], None]:
    """Register a lightweight zero-IO observer for Milvus search latency and errors."""

    with _MILVUS_METRICS_LOCK:
        _MILVUS_METRICS_OBSERVERS.append(observer)

    def _unregister() -> None:
        with _MILVUS_METRICS_LOCK, contextlib.suppress(ValueError):
            _MILVUS_METRICS_OBSERVERS.remove(observer)

    return _unregister


def _notify_milvus_metrics(
    operation: str,
    duration_s: float,
    *,
    error_type: str | None = None,
) -> None:
    with _MILVUS_METRICS_LOCK:
        observers = tuple(_MILVUS_METRICS_OBSERVERS)
    for observer in observers:
        with contextlib.suppress(Exception):
            observer(operation, duration_s, error_type)


@dataclass(frozen=True, slots=True)
class SearchHit:
    """One hybrid-search hit. ``channels`` names the paths that produced it."""

    chunk_id: str
    score: float
    chunk_kind: str
    block_type: str
    doc_id: str
    block_id: str
    doc_type: str
    polymer_family: str
    canonical_grade: str
    page_no: int
    bbox_json: str
    trust_level: str
    is_searchable: bool
    scope_tag: str
    header_context: str
    body_text: str
    footnote_text: str
    searchable_text: str
    exact_tokens: str
    channels: tuple[str, ...]


class VectorIndexBackend(Protocol):
    """Shared surface for Milvus and the PostgreSQL fallback."""

    def ensure_ready(self) -> None: ...

    def upsert_chunks(self, chunks: Sequence[ChunkDocument]) -> None: ...

    def delete_chunks(self, chunk_ids: Sequence[str]) -> None: ...

    def get_chunks(self, chunk_ids: Sequence[str]) -> list[ChunkDocument]: ...

    def list_chunk_ids(
        self,
        retrieval_filter: RetrievalFilter | None = None,
        *,
        chunk_kind: str | None = None,
    ) -> list[str]: ...

    def hybrid_search(
        self,
        query_text: str,
        *,
        query_vector: Sequence[float] | None = None,
        retrieval_filter: RetrievalFilter | None = None,
        top_k: int = 10,
        use_dense: bool = True,
        use_bm25: bool = True,
        use_exact: bool = True,
        rrf_k: int = 60,
        alias_registry: Mapping[str, Any] | None = None,
    ) -> list[SearchHit]: ...

    def channel_search(
        self,
        query_text: str,
        *,
        query_vector: Sequence[float] | None = None,
        retrieval_filter: RetrievalFilter | None = None,
        dense_limit: int = 40,
        bm25_limit: int = 40,
        exact_limit: int = 20,
        use_dense: bool = True,
        use_bm25: bool = True,
        use_exact: bool = True,
        alias_registry: Mapping[str, Any] | None = None,
        consistency_level: str | None = None,
    ) -> dict[str, list[SearchHit]]: ...

    def close(self) -> None: ...


class MilvusIndexStore:
    """Dense + BM25 + exact-token index on one Milvus collection."""

    def __init__(
        self,
        uri: str,
        collection_name: str = "polymer_knowledge_chunks",
        *,
        dense_dim: int = DENSE_DIM,
        timeout: float = 30,
        search_consistency_level: str = "Bounded",
        schema_version: Literal["v1", "v2"] = "v1",
        expected_embedding_model: str | None = None,
        strict_embedding_model: bool = False,
    ) -> None:
        if dense_dim != DENSE_DIM:
            raise ValueError(f"dense_dim must be {DENSE_DIM}")
        if not isinstance(collection_name, str) or not _COLLECTION_NAME.fullmatch(collection_name):
            raise ValueError(f"invalid Milvus collection name: {collection_name!r}")
        if not isinstance(search_consistency_level, str) or not search_consistency_level.strip():
            raise ValueError("search_consistency_level must be a non-empty string")
        if schema_version not in {"v1", "v2"}:
            raise ValueError(f"schema_version must be 'v1' or 'v2', got {schema_version!r}")
        self.collection_name = collection_name
        self.dense_dim = dense_dim
        self.schema_version: Literal["v1", "v2"] = schema_version
        self._is_v2_schema: bool = schema_version == "v2"
        self.expected_embedding_model: str | None = (
            expected_embedding_model.strip() or None
            if isinstance(expected_embedding_model, str)
            else None
        )
        self.strict_embedding_model: bool = bool(strict_embedding_model)
        self.collection_embedding_model: str | None = None
        self._timeout = timeout
        self._search_consistency_level = search_consistency_level
        self._ready = False
        self._ready_lock = threading.RLock()
        self._scope_tag_max_length: int = _DEFAULT_SCOPE_TAG_MAX_LENGTH
        self._client: MilvusClient | None = MilvusClient(uri=uri, timeout=timeout)

    @property
    def is_v2_schema(self) -> bool:
        """Whether the active collection/alias uses the V2 dual-column BM25 schema."""

        return bool(getattr(self, "_is_v2_schema", False))

    def _output_fields(self) -> list[str]:
        return list(_TEXT_FIELDS_V2 if self.is_v2_schema else _TEXT_FIELDS)

    @staticmethod
    def _validate_alias_name(alias: str) -> str:
        if not isinstance(alias, str) or not _COLLECTION_NAME.fullmatch(alias):
            raise ValueError(f"invalid Milvus alias name: {alias!r}")
        return alias

    def describe_alias(self, alias: str) -> dict[str, Any] | None:
        """Return alias metadata, or ``None`` if the alias does not exist."""

        self._validate_alias_name(alias)
        # Milvus forbids sharing a name between a physical collection and an alias.
        # Calling client.describe_alias() on a physical collection name logs a full
        # pymilvus RPC ERROR traceback before raising MilvusException; pre-check
        # list_collections() when available. Propagate timeout/connection/auth
        # (and any non-compatibility) errors immediately to avoid double-waiting.
        fatal_markers = (
            "timeout",
            "timed out",
            "deadline",
            "unavailable",
            "connection",
            "unauthenticated",
            "permission denied",
            "failed to connect",
        )
        list_collections = getattr(self.client, "list_collections", None)
        if callable(list_collections):
            list_kwargs: dict[str, Any] = {}
            raw_timeout = getattr(self, "_timeout", None)
            if not isinstance(raw_timeout, bool) and isinstance(raw_timeout, (int, float)):
                try:
                    timeout_val = float(raw_timeout)
                except OverflowError:
                    timeout_val = math.nan
                if math.isfinite(timeout_val) and timeout_val > 0.0:
                    try:
                        params = inspect.signature(list_collections).parameters
                    except (TypeError, ValueError):
                        params = {}
                    if "timeout" in params or any(
                        param.kind == inspect.Parameter.VAR_KEYWORD
                        for param in params.values()
                    ):
                        list_kwargs["timeout"] = timeout_val
            try:
                existing_collections: Any = list_collections(**list_kwargs)
            except Exception as exc:
                text = str(exc).casefold()
                if isinstance(exc, (TimeoutError, ConnectionError)) or any(
                    marker in text for marker in fatal_markers
                ):
                    raise
                if not isinstance(exc, (TypeError, NotImplementedError, AttributeError)):
                    raise
                existing_collections = None
            if (
                isinstance(existing_collections, (list, tuple, set, frozenset))
                and alias in existing_collections
            ):
                return None
        try:
            raw = self.client.describe_alias(alias)
        except Exception as exc:
            text = str(exc).casefold()
            if any(marker in text for marker in ("not found", "does not exist", "can't find", "cannot find", "not exist")):
                return None
            raise
        if isinstance(raw, Mapping):
            return dict(raw)
        return None

    def list_aliases(self, collection_name: str | None = None) -> list[str]:
        """List aliases bound to ``collection_name`` (or this store's collection)."""

        target = collection_name or self.collection_name
        if not isinstance(target, str) or not _COLLECTION_NAME.fullmatch(target):
            raise ValueError(f"invalid Milvus collection name: {target!r}")
        raw = self.client.list_aliases(collection_name=target)
        if isinstance(raw, Mapping):
            aliases = raw.get("aliases")
            if isinstance(aliases, Sequence) and not isinstance(aliases, (str, bytes)):
                return [str(item) for item in aliases]
            return []
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            return [str(item) for item in raw]
        return []

    @staticmethod
    def _reject_frozen(name: str, role: str) -> None:
        if name == _FROZEN_COLLECTION_NAME:
            raise ValueError(f"refusing to mutate frozen v1 {role} {_FROZEN_COLLECTION_NAME!r}")

    def bind_alias(self, alias: str, collection_name: str | None = None) -> None:
        """Atomically create or repoint ``alias`` to ``collection_name``."""

        self._validate_alias_name(alias)
        target = collection_name or self.collection_name
        if not isinstance(target, str) or not _COLLECTION_NAME.fullmatch(target):
            raise ValueError(f"invalid Milvus collection name: {target!r}")
        self._reject_frozen(alias, "alias")
        self._reject_frozen(target, "collection")
        try:
            self.client.alter_alias(collection_name=target, alias=alias)
        except Exception as exc:
            text = str(exc).casefold()
            if not any(
                marker in text
                for marker in ("not found", "does not exist", "can't find", "cannot find", "not exist")
            ):
                raise
            self.client.create_alias(collection_name=target, alias=alias)

    def drop_alias(self, alias: str) -> None:
        """Drop ``alias`` if present."""

        self._validate_alias_name(alias)
        self._reject_frozen(alias, "alias")
        if self.describe_alias(alias) is not None:
            self.client.drop_alias(alias)

    @property
    def client(self) -> MilvusClient:
        if self._client is None:
            raise RuntimeError("Milvus client is closed")
        return self._client

    def ensure_ready(self, *, force: bool = False) -> None:
        """Create the collection when it is missing, then load it.

        A successful load is cached. ``force`` reloads after a not-ready error.
        """

        with self._ready_lock:
            if self._ready and not force:
                return
            client = self.client
            if not client.has_collection(self.collection_name):
                expected_model = getattr(self, "expected_embedding_model", None)
                if getattr(self, "schema_version", "v1") == "v2":
                    description = (
                        f"polymer_kb v2 dual-bm25; embedding_model={expected_model}"
                        if expected_model
                        else "polymer_kb v2 dual-bm25"
                    )
                    create_kwargs: dict[str, Any] = {
                        "collection_name": self.collection_name,
                        "schema": _collection_schema_v2(description=description),
                        "index_params": _index_params_v2(client),
                        "consistency_level": "Strong",
                        "timeout": self._timeout,
                    }
                    if expected_model:
                        create_kwargs["properties"] = {"embedding_model": expected_model}
                    client.create_collection(**create_kwargs)
                    self._is_v2_schema = True
                    self.collection_embedding_model = expected_model
                else:
                    client.create_collection(
                        collection_name=self.collection_name,
                        schema=_collection_schema(),
                        index_params=_index_params(client),
                        consistency_level="Strong",
                        timeout=self._timeout,
                    )
                    self._is_v2_schema = False
                    self.collection_embedding_model = None
                self._scope_tag_max_length = _DEFAULT_SCOPE_TAG_MAX_LENGTH
            else:
                default_v2 = getattr(self, "schema_version", "v1") == "v2"
                scope_limit, is_v2, stored_model = _inspect_collection_metadata(
                    client, self.collection_name, default_is_v2=default_v2
                )
                self._scope_tag_max_length = scope_limit
                self._is_v2_schema = is_v2
                self.collection_embedding_model = stored_model
                expected_model = getattr(self, "expected_embedding_model", None)
                if (
                    expected_model
                    and stored_model
                    and expected_model.strip().casefold() != stored_model.strip().casefold()
                ):
                    raise ValueError(
                        f"Milvus collection {self.collection_name!r} uses "
                        f"embedding_model={stored_model!r}, but client is configured "
                        f"with {expected_model!r}; refusing silent vector-space mismatch."
                    )
                if is_v2 and expected_model and stored_model is None:
                    if getattr(self, "strict_embedding_model", False):
                        raise ValueError(
                            f"Milvus V2 collection {self.collection_name!r} is missing "
                            f"embedding_model metadata; refusing access in strict mode "
                            f"(expected={expected_model!r})."
                        )
                    logger.warning(
                        "Milvus V2 collection %r is missing embedding_model metadata; "
                        "proceeding with expected_embedding_model=%r (pass "
                        "strict_embedding_model=True to fail closed).",
                        self.collection_name,
                        expected_model,
                    )
            client.load_collection(self.collection_name, timeout=self._timeout)
            self._ready = True

    def _run_with_ready_retry(self, fn: Callable[[], Any]) -> Any:
        """Run ``fn`` after ``ensure_ready``, reloading once if the collection is stale."""

        self.ensure_ready()
        try:
            return fn()
        except Exception as exc:
            if not _is_collection_not_ready(exc):
                raise
            with self._ready_lock:
                self._ready = False
                self.ensure_ready(force=True)
            return fn()

    def upsert_chunks(self, chunks: Sequence[ChunkDocument]) -> None:
        if not chunks:
            return

        def _run() -> None:
            rows = [
                _milvus_row(chunk, self.dense_dim, is_v2=self.is_v2_schema)
                for chunk in chunks
            ]
            limit = self._scope_tag_max_length
            for row in rows:
                scope_tag = str(row["scope_tag"])
                byte_len = len(scope_tag.encode("utf-8"))
                if byte_len > limit:
                    raise ValueError(
                        f"scope_tag {scope_tag!r} is {byte_len} UTF-8 bytes, exceeding "
                        f"existing Milvus collection {self.collection_name!r} "
                        f"max_length={limit}; use a shorter project_code "
                        f"(<= 24 ASCII chars) or recreate/re-sync the collection to "
                        f"adopt the 64-byte schema"
                    )
            client = self.client
            for start in range(0, len(rows), 128):
                client.upsert(
                    self.collection_name,
                    rows[start : start + 128],
                    timeout=self._timeout,
                )

        self._run_with_ready_retry(_run)

    def delete_chunks(self, chunk_ids: Sequence[str]) -> None:
        ids = _id_list(chunk_ids)
        if not ids:
            return

        def _run() -> None:
            self.client.delete(self.collection_name, ids=ids, timeout=self._timeout)

        self._run_with_ready_retry(_run)

    def delete_chunks_by_parent_ids(self, parent_block_ids: Sequence[str]) -> int:
        """Delete chunks belonging to ``parent_block_ids``, exact ``chunk_id``, or ``<id>#*``.

        On Milvus V2 collections, category-split property cards
        (``card_grade_...#cat_*``) have ``parent_block_id=""``, so prefix
        matching via ``chunk_id like "<id>#%"`` (with exact Python post-filter
        because Milvus 2.5.4 treats ``_`` as a single-char wildcard and rejects
        ``\\_``) guarantees zero ghost cards remain.
        """

        ids = _id_list(parent_block_ids)
        if not ids:
            return 0

        def _run() -> int:
            matched: list[str] = []
            seen: set[str] = set()
            is_v2 = self.is_v2_schema
            batch_size = 32 if is_v2 else 100
            out_fields = ["chunk_id", "parent_block_id"] if is_v2 else ["chunk_id"]
            chunk_id_limit = FIELD_BYTE_LIMITS["chunk_id"]
            for start in range(0, len(ids), batch_size):
                batch = ids[start : start + batch_size]
                batch_set = set(batch)
                prefixes = tuple(f"{item}#" for item in batch)
                long_items = [
                    item for item in batch if len(item.encode("utf-8")) > 80
                ]
                rendered = ", ".join(f'"{escape_milvus_string(item)}"' for item in batch)
                if is_v2:
                    like_parts: list[str] = []
                    for item in batch:
                        like_parts.append(f'chunk_id like "{escape_milvus_string(item)}#%"')
                        if len(item.encode("utf-8")) > 80:
                            min_prefix = truncate_utf8_bytes(item[:96], 80)
                            if min_prefix and min_prefix != item:
                                like_parts.append(
                                    f'chunk_id like "{escape_milvus_string(min_prefix)}%"'
                                )
                    like_clauses = " or ".join(like_parts)
                    expr = (
                        f"(parent_block_id in [{rendered}] "
                        f"or chunk_id in [{rendered}] "
                        f"or {like_clauses})"
                    )
                else:
                    expr = f"chunk_id in [{rendered}]"
                iterator = self.client.query_iterator(
                    collection_name=self.collection_name,
                    batch_size=1000,
                    filter=expr,
                    output_fields=out_fields,
                    consistency_level="Strong",
                    timeout=self._timeout,
                )
                try:
                    while True:
                        page = iterator.next()
                        if not page:
                            break
                        for row in page:
                            cid = str(row["chunk_id"])
                            if cid in seen:
                                continue
                            if is_v2:
                                parent_val = str(row.get("parent_block_id") or "")
                                direct_match = (
                                    parent_val in batch_set
                                    or cid in batch_set
                                    or cid.startswith(prefixes)
                                )
                                truncated_card_match = False
                                if not direct_match and long_items and not parent_val and "#" in cid:
                                    head, _sep, tail = cid.partition("#")
                                    if tail.startswith("cat_"):
                                        max_prefix_bytes = chunk_id_limit - len(
                                            f"#{tail}".encode()
                                        )
                                        if max_prefix_bytes > 0:
                                            truncated_card_match = any(
                                                head
                                                == truncate_utf8_bytes(item[:96], max_prefix_bytes)
                                                for item in long_items
                                            )
                                if not direct_match and not truncated_card_match:
                                    continue
                            seen.add(cid)
                            matched.append(cid)
                finally:
                    iterator.close()
            for start in range(0, len(matched), 100):
                self.client.delete(
                    self.collection_name,
                    ids=matched[start : start + 100],
                    timeout=self._timeout,
                )
            return len(matched)

        return int(self._run_with_ready_retry(_run))

    def delete_chunks_by_doc_id(self, doc_id: str) -> int:
        """Delete all chunks whose ``doc_id`` equals ``doc_id``."""

        if not isinstance(doc_id, str) or not doc_id.strip():
            raise ValueError("doc_id must be a non-empty string")
        expr = MilvusFilterBuilder().eq("doc_id", doc_id).build()

        def _run() -> int:
            matched: list[str] = []
            seen: set[str] = set()
            iterator = self.client.query_iterator(
                collection_name=self.collection_name,
                batch_size=1000,
                filter=expr,
                output_fields=["chunk_id"],
                consistency_level="Strong",
                timeout=self._timeout,
            )
            try:
                while True:
                    page = iterator.next()
                    if not page:
                        break
                    for row in page:
                        cid = str(row["chunk_id"])
                        if cid not in seen:
                            seen.add(cid)
                            matched.append(cid)
            finally:
                iterator.close()
            for start in range(0, len(matched), 100):
                self.client.delete(
                    self.collection_name,
                    ids=matched[start : start + 100],
                    timeout=self._timeout,
                )
            return len(matched)

        return int(self._run_with_ready_retry(_run))

    def flush(self) -> None:
        """Seal segments on demand. Reads use Strong consistency without this."""

        self.ensure_ready()
        self.client.flush(self.collection_name, timeout=self._timeout)

    def get_chunks(self, chunk_ids: Sequence[str]) -> list[ChunkDocument]:
        ids = _id_list(chunk_ids)
        if not ids:
            return []

        def _run() -> list[ChunkDocument]:
            found: dict[str, Mapping[str, Any]] = {}
            fields = [*self._output_fields(), "dense_vector"]
            client = self.client
            for start in range(0, len(ids), 100):
                batch = ids[start : start + 100]
                rows = client.query(
                    collection_name=self.collection_name,
                    ids=batch,
                    output_fields=fields,
                    consistency_level="Strong",
                    timeout=self._timeout,
                )
                for row in rows:
                    found[str(row["chunk_id"])] = row
            return [
                chunk_from_mapping(found[chunk_id]) for chunk_id in ids if chunk_id in found
            ]

        return self._run_with_ready_retry(_run)

    def list_chunk_ids(
        self,
        retrieval_filter: RetrievalFilter | None = None,
        *,
        chunk_kind: str | None = None,
    ) -> list[str]:
        def _run() -> list[str]:
            parts: list[str] = []
            if retrieval_filter is not None:
                _check_filter(retrieval_filter)
                parts.append(self._effective_filter_expr(retrieval_filter))
            if chunk_kind is not None:
                parts.append(MilvusFilterBuilder().eq("chunk_kind", chunk_kind).build())
            expr = " and ".join(parts) if parts else 'chunk_id != ""'
            iterator = self.client.query_iterator(
                collection_name=self.collection_name,
                batch_size=1000,
                filter=expr,
                output_fields=["chunk_id"],
                consistency_level="Strong",
                timeout=self._timeout,
            )
            found: list[str] = []
            try:
                while True:
                    page = iterator.next()
                    if not page:
                        break
                    found.extend(str(row["chunk_id"]) for row in page)
            finally:
                iterator.close()
            return sorted(set(found))

        return self._run_with_ready_retry(_run)

    def list_chunk_metadata(
        self,
        *,
        chunk_kind: str | None = None,
        doc_ids: Sequence[str] | None = None,
        doc_id_prefix: str | None = None,
    ) -> list[dict[str, str]]:
        """Lightweight ``(chunk_id, doc_id)`` scan that never fetches ``dense_vector``."""

        def _run() -> list[dict[str, str]]:
            parts: list[str] = []
            if chunk_kind is not None:
                parts.append(MilvusFilterBuilder().eq("chunk_kind", chunk_kind).build())
            if doc_ids is not None:
                allowed = sorted({str(d) for d in doc_ids if d})
                if not allowed:
                    return []
                rendered = ", ".join(f'"{escape_milvus_string(d)}"' for d in allowed)
                parts.append(f"doc_id in [{rendered}]")
            if doc_id_prefix is not None and doc_id_prefix:
                parts.append(f'doc_id like "{escape_milvus_string(doc_id_prefix)}%"')
            expr = " and ".join(parts) if parts else 'chunk_id != ""'
            iterator = self.client.query_iterator(
                collection_name=self.collection_name,
                batch_size=1000,
                filter=expr,
                output_fields=["chunk_id", "doc_id"],
                consistency_level="Strong",
                timeout=self._timeout,
            )
            allowed_set = None if doc_ids is None else set(doc_ids)
            out: list[dict[str, str]] = []
            seen: set[str] = set()
            try:
                while True:
                    page = iterator.next()
                    if not page:
                        break
                    for row in page:
                        cid = str(row.get("chunk_id") or "")
                        did = str(row.get("doc_id") or "")
                        if not cid or cid in seen:
                            continue
                        if allowed_set is not None and did not in allowed_set:
                            continue
                        if doc_id_prefix is not None and not did.startswith(doc_id_prefix):
                            continue
                        seen.add(cid)
                        out.append({"chunk_id": cid, "doc_id": did})
            finally:
                iterator.close()
            out.sort(key=lambda item: item["chunk_id"])
            return out

        return self._run_with_ready_retry(_run)

    def hybrid_search(
        self,
        query_text: str,
        *,
        query_vector: Sequence[float] | None = None,
        retrieval_filter: RetrievalFilter | None = None,
        top_k: int = 10,
        use_dense: bool = True,
        use_bm25: bool = True,
        use_exact: bool = True,
        rrf_k: int = 60,
        alias_registry: Mapping[str, Any] | None = None,
        consistency_level: str | None = None,
    ) -> list[SearchHit]:
        if not isinstance(query_text, str):
            raise TypeError("query_text must be a string")
        if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1:
            raise ValueError("top_k must be a positive int")
        if isinstance(rrf_k, bool) or not isinstance(rrf_k, int) or rrf_k < 1:
            raise ValueError("rrf_k must be a positive int")
        _check_filter(retrieval_filter)
        eff_consistency = (
            consistency_level if consistency_level is not None else "Strong"
        )

        def _run() -> list[SearchHit]:
            return self._hybrid_search_loaded(
                query_text,
                query_vector=query_vector,
                retrieval_filter=retrieval_filter,
                top_k=top_k,
                use_dense=use_dense,
                use_bm25=use_bm25,
                use_exact=use_exact,
                rrf_k=rrf_k,
                alias_registry=alias_registry,
                consistency_level=eff_consistency,
            )

        started = time.perf_counter()
        err_type: str | None = None
        try:
            return self._run_with_ready_retry(_run)
        except Exception as exc:
            err_type = type(exc).__name__
            raise
        finally:
            _notify_milvus_metrics(
                "hybrid_search",
                time.perf_counter() - started,
                error_type=err_type,
            )

    def _effective_filter_expr(
        self,
        retrieval_filter: RetrievalFilter | None,
        *,
        exclude_noise: bool | None = None,
    ) -> str:
        filt = retrieval_filter or RetrievalFilter()
        eff_exclude = (
            bool(exclude_noise)
            if exclude_noise is not None
            else (filt.exclude_noise is True)
        )
        if not self.is_v2_schema:
            if filt.exclude_noise is True:
                # Never emit is_noise filter on V1 collections lacking that field.
                filt = RetrievalFilter(
                    is_searchable=filt.is_searchable,
                    caller_scope_filter=filt.caller_scope_filter,
                    chunk_kinds=filt.chunk_kinds,
                    block_ids=filt.block_ids,
                    chunk_ids=filt.chunk_ids,
                    doc_id=filt.doc_id,
                    doc_type=filt.doc_type,
                    polymer_family=filt.polymer_family,
                    canonical_grade=filt.canonical_grade,
                    trust_level=filt.trust_level,
                    exclude_noise=None,
                )
            return filt.to_milvus_expr()
        if eff_exclude and filt.exclude_noise is not True:
            filt = RetrievalFilter(
                is_searchable=filt.is_searchable,
                caller_scope_filter=filt.caller_scope_filter,
                chunk_kinds=filt.chunk_kinds,
                block_ids=filt.block_ids,
                chunk_ids=filt.chunk_ids,
                doc_id=filt.doc_id,
                doc_type=filt.doc_type,
                polymer_family=filt.polymer_family,
                canonical_grade=filt.canonical_grade,
                trust_level=filt.trust_level,
                exclude_noise=True,
            )
        return filt.to_milvus_expr()

    @staticmethod
    def _v2_bm25_fields(query_text: str) -> tuple[str, ...]:
        has_cjk = bool(_CJK_QUERY_RE.search(query_text))
        has_en = bool(_EN_WORD_QUERY_RE.search(query_text))
        if has_cjk and has_en:
            return ("sparse_bm25_zh", "sparse_bm25_en")
        if has_en and not has_cjk:
            return ("sparse_bm25_en",)
        return ("sparse_bm25_zh",)

    def _hybrid_search_loaded(
        self,
        query_text: str,
        *,
        query_vector: Sequence[float] | None,
        retrieval_filter: RetrievalFilter | None,
        top_k: int,
        use_dense: bool,
        use_bm25: bool,
        use_exact: bool,
        rrf_k: int,
        alias_registry: Mapping[str, Any] | None,
        consistency_level: str = "Strong",
    ) -> list[SearchHit]:
        expr = self._effective_filter_expr(retrieval_filter)
        out_fields = self._output_fields()
        vector = _query_vector(query_vector, self.dense_dim) if use_dense else None
        exact_query = ""
        if use_exact:
            exact_query = " ".join(
                extract_search_exact_tokens(query_text, alias_registry)
            )
        requests: list[tuple[str, AnnSearchRequest]] = []
        if use_dense and vector is not None:
            requests.append(
                (
                    CHANNEL_DENSE,
                    AnnSearchRequest(
                        data=[vector],
                        anns_field="dense_vector",
                        param={"metric_type": "COSINE", "params": {"ef": max(64, top_k)}},
                        limit=top_k,
                        expr=expr,
                    ),
                )
            )
        if use_bm25 and query_text.strip():
            bm25_fields = (
                self._v2_bm25_fields(query_text) if self.is_v2_schema else ("sparse_bm25",)
            )
            for bfield in bm25_fields:
                requests.append(
                    (
                        CHANNEL_BM25,
                        AnnSearchRequest(
                            data=[query_text],
                            anns_field=bfield,
                            param={"metric_type": "BM25"},
                            limit=top_k,
                            expr=expr,
                        ),
                    )
                )
        if use_exact and exact_query:
            requests.append(
                (
                    CHANNEL_EXACT,
                    AnnSearchRequest(
                        data=[exact_query],
                        anns_field="sparse_exact",
                        param={"metric_type": "BM25"},
                        limit=top_k,
                        expr=expr,
                    ),
                )
            )
        if not requests:
            return []
        channels = tuple(dict.fromkeys(name for name, _request in requests))
        client = self.client
        if len(requests) == 1:
            name, request = requests[0]
            raw = client.search(
                collection_name=self.collection_name,
                data=request.data,
                anns_field=request.anns_field,
                search_params=request.param,
                filter=expr,
                limit=top_k,
                output_fields=out_fields,
                consistency_level=consistency_level,
                timeout=self._timeout,
            )
            return _hits_from_results(raw, (name,))
        raw = client.hybrid_search(
            collection_name=self.collection_name,
            reqs=[request for _name, request in requests],
            ranker=RRFRanker(k=rrf_k),
            limit=top_k,
            output_fields=out_fields,
            consistency_level=consistency_level,
            timeout=self._timeout,
        )
        return _hits_from_results(raw, channels)

    def channel_search(
        self,
        query_text: str,
        *,
        query_vector: Sequence[float] | None = None,
        retrieval_filter: RetrievalFilter | None = None,
        dense_limit: int = 40,
        bm25_limit: int = 40,
        exact_limit: int = 20,
        use_dense: bool = True,
        use_bm25: bool = True,
        use_exact: bool = True,
        alias_registry: Mapping[str, Any] | None = None,
        consistency_level: str | None = None,
        exclude_noise: bool | None = None,
    ) -> dict[str, list[SearchHit]]:
        if not isinstance(query_text, str):
            raise TypeError("query_text must be a string")
        for name, value in (
            ("dense_limit", dense_limit),
            ("bm25_limit", bm25_limit),
            ("exact_limit", exact_limit),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive int")
        _check_filter(retrieval_filter)
        eff_consistency = (
            consistency_level
            if consistency_level is not None
            else self._search_consistency_level
        )

        def _run() -> dict[str, list[SearchHit]]:
            return self._channel_search_loaded(
                query_text,
                query_vector=query_vector,
                retrieval_filter=retrieval_filter,
                dense_limit=dense_limit,
                bm25_limit=bm25_limit,
                exact_limit=exact_limit,
                use_dense=use_dense,
                use_bm25=use_bm25,
                use_exact=use_exact,
                alias_registry=alias_registry,
                consistency_level=eff_consistency,
                exclude_noise=exclude_noise,
            )

        started = time.perf_counter()
        err_type: str | None = None
        try:
            return self._run_with_ready_retry(_run)
        except Exception as exc:
            err_type = type(exc).__name__
            raise
        finally:
            _notify_milvus_metrics(
                "channel_search",
                time.perf_counter() - started,
                error_type=err_type,
            )

    def _channel_search_loaded(
        self,
        query_text: str,
        *,
        query_vector: Sequence[float] | None,
        retrieval_filter: RetrievalFilter | None,
        dense_limit: int,
        bm25_limit: int,
        exact_limit: int,
        use_dense: bool,
        use_bm25: bool,
        use_exact: bool,
        alias_registry: Mapping[str, Any] | None,
        consistency_level: str,
        exclude_noise: bool | None = None,
    ) -> dict[str, list[SearchHit]]:
        expr = self._effective_filter_expr(
            retrieval_filter, exclude_noise=exclude_noise
        )
        out_fields = self._output_fields()
        vector = _query_vector(query_vector, self.dense_dim) if use_dense else None
        exact_tokens = (
            extract_search_exact_tokens(query_text, alias_registry) if use_exact else []
        )
        exact_query = " ".join(exact_tokens)
        results: dict[str, list[SearchHit]] = {
            CHANNEL_DENSE: [],
            CHANNEL_BM25: [],
            CHANNEL_EXACT: [],
        }
        client = self.client
        channel_timeout = _resolve_channel_timeout(self._timeout)
        effective_rpc_timeout = (
            self._timeout if self._timeout is not None else channel_timeout
        )

        def _run_dense() -> list[SearchHit]:
            assert vector is not None
            raw = client.search(
                collection_name=self.collection_name,
                data=[vector],
                anns_field="dense_vector",
                search_params={
                    "metric_type": "COSINE",
                    "params": {"ef": max(64, dense_limit)},
                },
                filter=expr,
                limit=dense_limit,
                output_fields=out_fields,
                consistency_level=consistency_level,
                timeout=effective_rpc_timeout,
            )
            return _hits_from_results(raw, (CHANNEL_DENSE,))

        def _run_bm25() -> list[SearchHit]:
            if not self.is_v2_schema:
                raw = client.search(
                    collection_name=self.collection_name,
                    data=[query_text],
                    anns_field="sparse_bm25",
                    search_params={"metric_type": "BM25"},
                    filter=expr,
                    limit=bm25_limit,
                    output_fields=out_fields,
                    consistency_level=consistency_level,
                    timeout=effective_rpc_timeout,
                )
                return _hits_from_results(raw, (CHANNEL_BM25,))
            def _search_bm25_field(bfield: str) -> list[SearchHit]:
                raw = client.search(
                    collection_name=self.collection_name,
                    data=[query_text],
                    anns_field=bfield,
                    search_params={"metric_type": "BM25"},
                    filter=expr,
                    limit=bm25_limit,
                    output_fields=out_fields,
                    consistency_level=consistency_level,
                    timeout=effective_rpc_timeout,
                )
                return _hits_from_results(raw, (CHANNEL_BM25,))

            fields = self._v2_bm25_fields(query_text)
            if len(fields) == 1:
                return _search_bm25_field(fields[0])
            # Mixed ZH+EN query: run both analyzers in parallel on a dedicated
            # sub-executor (never re-enter _CHANNEL_EXECUTOR) and fuse by rank-RRF (k=25).
            futs = [_BM25_SUB_EXECUTOR.submit(_search_bm25_field, bf) for bf in fields]
            deadline = time.monotonic() + channel_timeout
            try:
                branch_lists = [
                    f.result(timeout=max(0.0, deadline - time.monotonic()))
                    for f in futs
                ]
            except TimeoutError as exc:
                logger.warning(
                    "Milvus BM25 sub-channel search timed out after %.1fs for "
                    "collection %r; cancelling remaining sub-futures.",
                    channel_timeout,
                    self.collection_name,
                )
                for f in futs:
                    f.cancel()
                raise TimeoutError(
                    f"Milvus BM25 sub-channel search timed out after "
                    f"{channel_timeout:.1f}s for collection {self.collection_name!r}"
                ) from exc
            except BaseException:
                for f in futs:
                    f.cancel()
                raise
            rrf_k_bm25 = 25
            rrf_scores: dict[str, float] = {}
            hit_by_id: dict[str, SearchHit] = {}
            for b_hits in branch_lists:
                for rank_1, hit in enumerate(b_hits, start=1):
                    cid = hit.chunk_id
                    rrf_scores[cid] = rrf_scores.get(cid, 0.0) + 1.0 / (rrf_k_bm25 + rank_1)
                    if cid not in hit_by_id:
                        hit_by_id[cid] = hit
            ordered_ids = sorted(rrf_scores, key=lambda cid: -rrf_scores[cid])[:bm25_limit]
            return [
                SearchHit(
                    chunk_id=hit_by_id[cid].chunk_id,
                    score=rrf_scores[cid],
                    chunk_kind=hit_by_id[cid].chunk_kind,
                    block_type=hit_by_id[cid].block_type,
                    doc_id=hit_by_id[cid].doc_id,
                    block_id=hit_by_id[cid].block_id,
                    doc_type=hit_by_id[cid].doc_type,
                    polymer_family=hit_by_id[cid].polymer_family,
                    canonical_grade=hit_by_id[cid].canonical_grade,
                    page_no=hit_by_id[cid].page_no,
                    bbox_json=hit_by_id[cid].bbox_json,
                    trust_level=hit_by_id[cid].trust_level,
                    is_searchable=hit_by_id[cid].is_searchable,
                    scope_tag=hit_by_id[cid].scope_tag,
                    header_context=hit_by_id[cid].header_context,
                    body_text=hit_by_id[cid].body_text,
                    footnote_text=hit_by_id[cid].footnote_text,
                    searchable_text=hit_by_id[cid].searchable_text,
                    exact_tokens=hit_by_id[cid].exact_tokens,
                    channels=(CHANNEL_BM25,),
                )
                for cid in ordered_ids
            ]

        def _run_exact() -> list[SearchHit]:
            escaped = _escape_text_match(exact_query)
            match_clause = f"TEXT_MATCH(exact_tokens, '{escaped}')"
            exact_expr = f"{expr} and {match_clause}" if expr else match_clause
            try:
                raw = client.search(
                    collection_name=self.collection_name,
                    data=[exact_query],
                    anns_field="sparse_exact",
                    search_params={"metric_type": "BM25"},
                    filter=exact_expr,
                    limit=exact_limit,
                    output_fields=out_fields,
                    consistency_level=consistency_level,
                    timeout=effective_rpc_timeout,
                )
            except Exception as exc:
                if not _is_text_match_expr_error(exc):
                    raise
                logger.warning(
                    "TEXT_MATCH filter failed on collection %s for query %r; "
                    "retrying sparse_exact with base filter: %s",
                    self.collection_name,
                    exact_query,
                    exc,
                )
                raw = client.search(
                    collection_name=self.collection_name,
                    data=[exact_query],
                    anns_field="sparse_exact",
                    search_params={"metric_type": "BM25"},
                    filter=expr,
                    limit=exact_limit,
                    output_fields=out_fields,
                    consistency_level=consistency_level,
                    timeout=effective_rpc_timeout,
                )
            return _hits_from_results(raw, (CHANNEL_EXACT,))

        tasks: list[tuple[str, Callable[[], list[SearchHit]]]] = []
        if use_dense and vector is not None:
            tasks.append((CHANNEL_DENSE, _run_dense))
        if use_bm25 and query_text.strip():
            tasks.append((CHANNEL_BM25, _run_bm25))
        if use_exact and exact_query:
            tasks.append((CHANNEL_EXACT, _run_exact))

        if not tasks:
            return results
        if len(tasks) == 1:
            name, fn = tasks[0]
            results[name] = fn()
            return results

        futures = {name: _CHANNEL_EXECUTOR.submit(fn) for name, fn in tasks}
        deadline = time.monotonic() + channel_timeout
        try:
            for name, future in futures.items():
                results[name] = future.result(
                    timeout=max(0.0, deadline - time.monotonic())
                )
        except TimeoutError as exc:
            logger.warning(
                "Milvus channel_search timed out after %.1fs for collection %r; "
                "cancelling remaining channel futures.",
                channel_timeout,
                self.collection_name,
            )
            for future in futures.values():
                future.cancel()
            raise TimeoutError(
                f"Milvus channel_search timed out after {channel_timeout:.1f}s "
                f"for collection {self.collection_name!r}"
            ) from exc
        except BaseException:
            for future in futures.values():
                future.cancel()
            raise
        return results

    def close(self) -> None:
        with self._ready_lock:
            self._ready = False
            client = self._client
            self._client = None
        if client is not None:
            client.close()


def _is_text_match_expr_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return False
    text = str(exc).casefold()
    if any(marker in text for marker in _TEXT_MATCH_NON_RETRY_MARKERS):
        return False
    return any(marker in text for marker in _TEXT_MATCH_EXPR_ERROR_MARKERS)


def _escape_text_match(value: str) -> str:
    """Escape a string literal inside Milvus ``TEXT_MATCH(field, '...')``."""

    return (
        value.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("\x00", "")
    )


def _is_collection_not_ready(exc: BaseException) -> bool:
    text = str(exc).casefold()
    return any(marker in text for marker in _NOT_READY_MARKERS)


def _extract_collection_embedding_model(desc: Mapping[str, Any]) -> str | None:
    """Extract ``embedding_model`` from Milvus collection properties or description."""

    props = desc.get("properties")
    if isinstance(props, Mapping):
        raw_prop = props.get("embedding_model")
        if isinstance(raw_prop, str) and raw_prop.strip():
            return raw_prop.strip()
    description = desc.get("description")
    if isinstance(description, str) and description:
        match = _EMBEDDING_MODEL_DESC_RE.search(description)
        if match is not None:
            return match.group(1).strip() or None
    return None


def _inspect_collection_metadata(
    client: Any,
    collection_name: str,
    *,
    default_is_v2: bool = False,
) -> tuple[int, bool, str | None]:
    """Return ``(scope_tag_max_length, is_v2_schema, embedding_model)``."""

    describe = getattr(client, "describe_collection", None)
    if not callable(describe):
        return _DEFAULT_SCOPE_TAG_MAX_LENGTH, default_is_v2, None
    desc = describe(collection_name)
    if not isinstance(desc, Mapping):
        return _DEFAULT_SCOPE_TAG_MAX_LENGTH, default_is_v2, None
    stored_model = _extract_collection_embedding_model(desc)
    fields = desc.get("fields")
    if not isinstance(fields, Sequence) or isinstance(fields, (str, bytes)):
        return _DEFAULT_SCOPE_TAG_MAX_LENGTH, default_is_v2, stored_model
    field_names: set[str] = set()
    scope_limit = _DEFAULT_SCOPE_TAG_MAX_LENGTH
    for field in fields:
        if not isinstance(field, Mapping):
            continue
        name = field.get("name")
        if isinstance(name, str):
            field_names.add(name)
        if name != "scope_tag":
            continue
        params = field.get("params")
        raw_max = params.get("max_length") if isinstance(params, Mapping) else None
        if raw_max is None:
            raw_max = field.get("max_length")
        if raw_max is not None and not isinstance(raw_max, bool):
            try:
                parsed = int(raw_max)
                if parsed > 0:
                    scope_limit = parsed
            except (TypeError, ValueError):
                pass
    is_v2 = {"sparse_bm25_zh", "sparse_bm25_en", "is_noise"}.issubset(field_names)
    return scope_limit, is_v2, stored_model


def _inspect_collection_schema(
    client: Any,
    collection_name: str,
    *,
    default_is_v2: bool = False,
) -> tuple[int, bool]:
    """Return ``(scope_tag_max_length, is_v2_schema)`` for an existing collection/alias."""

    scope_limit, is_v2, _stored_model = _inspect_collection_metadata(
        client, collection_name, default_is_v2=default_is_v2
    )
    return scope_limit, is_v2


def _inspect_scope_tag_max_length(client: Any, collection_name: str) -> int:
    """Return the existing collection's ``scope_tag`` byte limit, or default 64."""

    limit, _is_v2 = _inspect_collection_schema(client, collection_name)
    return limit


def _collection_schema() -> Any:
    schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=False)
    schema.add_field("chunk_id", DataType.VARCHAR, is_primary=True, max_length=110)
    schema.add_field("dense_vector", DataType.FLOAT_VECTOR, dim=DENSE_DIM)
    schema.add_field(
        "searchable_text",
        DataType.VARCHAR,
        max_length=8192,
        enable_analyzer=True,
        analyzer_params={"type": "chinese"},
    )
    schema.add_field("sparse_bm25", DataType.SPARSE_FLOAT_VECTOR)
    schema.add_field(
        "exact_tokens",
        DataType.VARCHAR,
        max_length=2048,
        enable_analyzer=True,
        analyzer_params={"tokenizer": "whitespace"},
        enable_match=True,
    )
    schema.add_field("sparse_exact", DataType.SPARSE_FLOAT_VECTOR)
    schema.add_field("header_context", DataType.VARCHAR, max_length=1024)
    schema.add_field("body_text", DataType.VARCHAR, max_length=6144)
    schema.add_field("footnote_text", DataType.VARCHAR, max_length=2048)
    schema.add_field("chunk_kind", DataType.VARCHAR, max_length=24)
    schema.add_field("block_type", DataType.VARCHAR, max_length=24)
    schema.add_field("doc_id", DataType.VARCHAR, max_length=64)
    schema.add_field("block_id", DataType.VARCHAR, max_length=110)
    schema.add_field("doc_type", DataType.VARCHAR, max_length=20)
    schema.add_field("polymer_family", DataType.VARCHAR, max_length=32)
    schema.add_field("canonical_grade", DataType.VARCHAR, max_length=128)
    schema.add_field("page_no", DataType.INT32)
    schema.add_field("bbox_json", DataType.VARCHAR, max_length=2048)
    schema.add_field("trust_level", DataType.VARCHAR, max_length=24)
    schema.add_field("is_searchable", DataType.BOOL)
    schema.add_field("scope_tag", DataType.VARCHAR, max_length=_DEFAULT_SCOPE_TAG_MAX_LENGTH)
    schema.add_function(
        Function(
            name="bm25_searchable",
            function_type=FunctionType.BM25,
            input_field_names=["searchable_text"],
            output_field_names=["sparse_bm25"],
        )
    )
    schema.add_function(
        Function(
            name="bm25_exact",
            function_type=FunctionType.BM25,
            input_field_names=["exact_tokens"],
            output_field_names=["sparse_exact"],
        )
    )
    return schema


def _index_params(client: MilvusClient) -> Any:
    params = client.prepare_index_params()
    params.add_index(
        field_name="dense_vector",
        index_name="dense_vector_hnsw",
        index_type="HNSW",
        metric_type="COSINE",
        params={"M": 16, "efConstruction": 200},
    )
    params.add_index(
        field_name="sparse_bm25",
        index_name="sparse_bm25_inverted",
        index_type="SPARSE_INVERTED_INDEX",
        metric_type="BM25",
    )
    params.add_index(
        field_name="sparse_exact",
        index_name="sparse_exact_inverted",
        index_type="SPARSE_INVERTED_INDEX",
        metric_type="BM25",
    )
    return params


def _collection_schema_v2(*, description: str = "") -> Any:
    """Milvus 2.5.4 V2 schema with dual-column ZH/EN BM25 and ``is_noise`` pre-filter."""

    schema = MilvusClient.create_schema(
        auto_id=False,
        enable_dynamic_field=False,
        description=description,
    )
    schema.add_field("chunk_id", DataType.VARCHAR, is_primary=True, max_length=110)
    schema.add_field("dense_vector", DataType.FLOAT_VECTOR, dim=DENSE_DIM)
    schema.add_field("searchable_text", DataType.VARCHAR, max_length=8192)
    schema.add_field(
        "searchable_text_zh",
        DataType.VARCHAR,
        max_length=8192,
        enable_analyzer=True,
        analyzer_params={"type": "chinese"},
    )
    schema.add_field("sparse_bm25_zh", DataType.SPARSE_FLOAT_VECTOR)
    schema.add_field(
        "searchable_text_en",
        DataType.VARCHAR,
        max_length=8192,
        enable_analyzer=True,
        analyzer_params={"type": "english"},
    )
    schema.add_field("sparse_bm25_en", DataType.SPARSE_FLOAT_VECTOR)
    schema.add_field(
        "exact_tokens",
        DataType.VARCHAR,
        max_length=2048,
        enable_analyzer=True,
        analyzer_params={"tokenizer": "whitespace"},
        enable_match=True,
    )
    schema.add_field("sparse_exact", DataType.SPARSE_FLOAT_VECTOR)
    schema.add_field("header_context", DataType.VARCHAR, max_length=1024)
    schema.add_field("body_text", DataType.VARCHAR, max_length=6144)
    schema.add_field("footnote_text", DataType.VARCHAR, max_length=2048)
    schema.add_field("chunk_kind", DataType.VARCHAR, max_length=24)
    schema.add_field("block_type", DataType.VARCHAR, max_length=24)
    schema.add_field("doc_id", DataType.VARCHAR, max_length=64)
    schema.add_field("block_id", DataType.VARCHAR, max_length=110)
    schema.add_field("parent_block_id", DataType.VARCHAR, max_length=110)
    schema.add_field("chunk_lang", DataType.VARCHAR, max_length=16)
    schema.add_field("is_noise", DataType.BOOL)
    schema.add_field("doc_type", DataType.VARCHAR, max_length=20)
    schema.add_field("polymer_family", DataType.VARCHAR, max_length=32)
    schema.add_field("canonical_grade", DataType.VARCHAR, max_length=128)
    schema.add_field("page_no", DataType.INT32)
    schema.add_field("bbox_json", DataType.VARCHAR, max_length=2048)
    schema.add_field("trust_level", DataType.VARCHAR, max_length=24)
    schema.add_field("is_searchable", DataType.BOOL)
    schema.add_field("scope_tag", DataType.VARCHAR, max_length=_DEFAULT_SCOPE_TAG_MAX_LENGTH)
    schema.add_function(
        Function(
            name="bm25_searchable_zh",
            function_type=FunctionType.BM25,
            input_field_names=["searchable_text_zh"],
            output_field_names=["sparse_bm25_zh"],
        )
    )
    schema.add_function(
        Function(
            name="bm25_searchable_en",
            function_type=FunctionType.BM25,
            input_field_names=["searchable_text_en"],
            output_field_names=["sparse_bm25_en"],
        )
    )
    schema.add_function(
        Function(
            name="bm25_exact",
            function_type=FunctionType.BM25,
            input_field_names=["exact_tokens"],
            output_field_names=["sparse_exact"],
        )
    )
    return schema


def _index_params_v2(client: MilvusClient) -> Any:
    params = client.prepare_index_params()
    params.add_index(
        field_name="dense_vector",
        index_name="dense_vector_hnsw",
        index_type="HNSW",
        metric_type="COSINE",
        params={"M": 16, "efConstruction": 200},
    )
    params.add_index(
        field_name="sparse_bm25_zh",
        index_name="sparse_bm25_zh_inverted",
        index_type="SPARSE_INVERTED_INDEX",
        metric_type="BM25",
        params={"bm25_k1": 1.2, "bm25_b": 0.4},
    )
    params.add_index(
        field_name="sparse_bm25_en",
        index_name="sparse_bm25_en_inverted",
        index_type="SPARSE_INVERTED_INDEX",
        metric_type="BM25",
        params={"bm25_k1": 1.2, "bm25_b": 0.4},
    )
    params.add_index(
        field_name="sparse_exact",
        index_name="sparse_exact_inverted",
        index_type="SPARSE_INVERTED_INDEX",
        metric_type="BM25",
    )
    return params


def _milvus_row(chunk: ChunkDocument, dense_dim: int, *, is_v2: bool = False) -> dict[str, Any]:
    prepared = prepare_chunk_document(chunk)
    vector = prepared.dense_vector
    if vector is None:
        raise ValueError(f"dense_vector is required for {prepared.chunk_id}")
    if len(vector) != dense_dim:
        raise ValueError(f"dense_vector must have {dense_dim} dimensions, got {len(vector)}")
    row: dict[str, Any] = {
        "chunk_id": prepared.chunk_id,
        "dense_vector": [float(item) for item in vector],
        "searchable_text": prepared.searchable_text,
        "exact_tokens": prepared.exact_tokens,
        "header_context": prepared.header_context,
        "body_text": prepared.body_text,
        "footnote_text": prepared.footnote_text,
        "chunk_kind": prepared.chunk_kind,
        "block_type": prepared.block_type,
        "doc_id": prepared.doc_id,
        "block_id": prepared.block_id,
        "doc_type": prepared.doc_type,
        "polymer_family": prepared.polymer_family,
        "canonical_grade": prepared.canonical_grade,
        "page_no": int(prepared.page_no),
        "bbox_json": prepared.bbox_json,
        "trust_level": prepared.trust_level,
        "is_searchable": prepared.is_searchable,
        "scope_tag": prepared.scope_tag,
    }
    if is_v2:
        row["parent_block_id"] = prepared.parent_block_id
        row["chunk_lang"] = prepared.chunk_lang
        row["is_noise"] = prepared.is_noise
        row["searchable_text_zh"] = prepared.searchable_text_zh or prepared.searchable_text
        row["searchable_text_en"] = prepared.searchable_text_en
    return row


def _list_expr(retrieval_filter: RetrievalFilter | None, chunk_kind: str | None) -> str:
    _check_filter(retrieval_filter)
    parts: list[str] = []
    if retrieval_filter is not None:
        parts.append(retrieval_filter.to_milvus_expr())
    if chunk_kind is not None:
        parts.append(MilvusFilterBuilder().eq("chunk_kind", chunk_kind).build())
    if not parts:
        return 'chunk_id != ""'
    return " and ".join(parts)


def _check_filter(retrieval_filter: RetrievalFilter | None) -> None:
    if retrieval_filter is not None and not isinstance(retrieval_filter, RetrievalFilter):
        raise TypeError("retrieval_filter must be a RetrievalFilter")


def _query_vector(query_vector: Sequence[float] | None, dense_dim: int) -> list[float] | None:
    if query_vector is None:
        return None
    if isinstance(query_vector, (str, bytes)):
        raise TypeError("query_vector must be a sequence of floats")
    vector = [float(item) for item in query_vector]
    if len(vector) != dense_dim:
        raise ValueError(f"query_vector must have {dense_dim} dimensions, got {len(vector)}")
    return vector


def _id_list(chunk_ids: Sequence[str]) -> list[str]:
    if isinstance(chunk_ids, (str, bytes)):
        raise TypeError("chunk_ids must be a sequence of strings")
    ids: list[str] = []
    for chunk_id in chunk_ids:
        if not isinstance(chunk_id, str) or chunk_id == "":
            raise ValueError("chunk_ids must be non-empty strings")
        ids.append(chunk_id)
    return ids


def _hits_from_results(raw: Any, channels: tuple[str, ...]) -> list[SearchHit]:
    if not raw:
        return []
    rows = raw[0] if isinstance(raw[0], list) else raw
    hits: list[SearchHit] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        entity = row.get("entity")
        merged: dict[str, Any] = {}
        if isinstance(entity, Mapping):
            merged.update(entity)
        for key, value in row.items():
            if key not in {"entity", "distance", "id", "score"}:
                merged.setdefault(key, value)
        chunk_id = str(merged.get("chunk_id") or row.get("id") or "")
        distance = row.get("distance", row.get("score", 0.0))
        document = chunk_from_mapping({**merged, "chunk_id": chunk_id})
        hits.append(
            SearchHit(
                chunk_id=document.chunk_id,
                score=float(distance or 0.0),
                chunk_kind=document.chunk_kind,
                block_type=document.block_type,
                doc_id=document.doc_id,
                block_id=document.block_id,
                doc_type=document.doc_type,
                polymer_family=document.polymer_family,
                canonical_grade=document.canonical_grade,
                page_no=document.page_no,
                bbox_json=document.bbox_json,
                trust_level=document.trust_level,
                is_searchable=document.is_searchable,
                scope_tag=document.scope_tag,
                header_context=document.header_context,
                body_text=document.body_text,
                footnote_text=document.footnote_text,
                searchable_text=document.searchable_text,
                exact_tokens=document.exact_tokens,
                channels=channels,
            )
        )
    return hits
