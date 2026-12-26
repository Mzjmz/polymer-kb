"""Serial dual-track outbox worker (PRD §4.3).

Pending rows for one ``chunk_id`` are locked with ``FOR UPDATE SKIP LOCKED``,
folded to ``max(seq_id)``, and applied as one Milvus upsert or delete. Claimed
ids are embedded in mini-batches; a failed batch rolls back and each chunk is
retried alone. Branch 0 leaves ``pending`` / ``parsed`` / ``extracted``
documents untouched, and those chunks sort after indexable work so they cannot
stall ``drain``. Pass ``doc_ids`` or ``doc_id_prefix`` to drain one slice
without reading other documents' outbox rows.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row

from polymer_kb.clients.dashscope import DEFAULT_EMBEDDING_MODEL, DashScopeClient
from polymer_kb.config import get_settings
from polymer_kb.db.connection import connect
from polymer_kb.runtime import redact_secrets as _runtime_redact_secrets
from polymer_kb.sync.milvus_store import DENSE_DIM, VectorIndexBackend
from polymer_kb.sync.property_card import (
    ChunkDocument,
    build_parsed_chunk,
    build_property_card_chunk,
    build_v2_parsed_chunks,
    build_v2_property_card_chunks,
)

Embedder = Callable[[Sequence[str]], Sequence[Sequence[float]]]

logger = logging.getLogger(__name__)

_NOT_READY = frozenset({"pending", "parsed", "extracted"})
_ERROR_LIMIT = 2000
DEFAULT_V2_EMBEDDING_MODEL = "qwen3.7-text-embedding"
_V2_COLLECTION_NAMES = frozenset({"polymer_stress100_active"})


def _looks_like_v2_collection_name(collection_name: str | None) -> bool:
    if not isinstance(collection_name, str):
        return False
    normalized = collection_name.strip().casefold()
    return bool(normalized) and (
        normalized in _V2_COLLECTION_NAMES or normalized.endswith("_v2")
    )


def _explicit_env_embedding_model(settings: Any) -> str | None:
    fields_set = getattr(settings, "model_fields_set", frozenset())
    if not isinstance(fields_set, (set, frozenset)) or "embedding_model" not in fields_set:
        return None
    raw = getattr(settings, "embedding_model", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def resolve_embedding_model_for_store(
    store: Any,
    settings: Any,
    *,
    explicit_cli_model: str | None,
    strict_mode: bool = False,
    collection_name_hint: str | None = None,
    context: str = "worker",
) -> str:
    """Resolve effective embedding model without silently falling back to v3 on V2."""

    cli_model = (
        explicit_cli_model.strip() or None
        if isinstance(explicit_cli_model, str)
        else None
    )
    env_model = _explicit_env_embedding_model(settings)
    if (
        hasattr(store, "is_v2_schema")
        and getattr(store, "collection_embedding_model", None) is None
        and not bool(getattr(store, "_ready", False))
    ):
        ensure_ready = getattr(store, "ensure_ready", None)
        if callable(ensure_ready):
            ensure_ready()
    is_v2_schema = _is_v2_store(store)
    stored_raw = getattr(store, "collection_embedding_model", None)
    stored_model = stored_raw.strip() or None if isinstance(stored_raw, str) else None
    effective_name = getattr(store, "collection_name", None) or collection_name_hint or ""
    is_v2_target = is_v2_schema or _looks_like_v2_collection_name(effective_name)

    if cli_model is not None:
        if stored_model is not None and stored_model.casefold() != cli_model.casefold():
            raise ValueError(
                f"Index collection {effective_name!r} uses embedding_model={stored_model!r}, "
                f"but {context} is configured with {cli_model!r}; pass --embedding-model "
                f"{stored_model} or rebuild the collection."
            )
        if is_v2_target and stored_model is None:
            if strict_mode:
                raise ValueError(
                    f"V2 index collection {effective_name!r} is missing embedding_model metadata; "
                    f"refusing {context} write in --strict-embedding-model mode "
                    f"(expected={cli_model!r})."
                )
            logger.warning(
                "V2 index collection %r is missing embedding_model metadata; proceeding with "
                "embedding_model=%r (pass --strict-embedding-model to fail closed).",
                effective_name,
                cli_model,
            )
        return cli_model

    if is_v2_target:
        if stored_model is not None:
            if env_model is not None and env_model.casefold() != stored_model.casefold():
                raise ValueError(
                    f"Index collection {effective_name!r} uses embedding_model={stored_model!r}, "
                    f"but settings explicitly configure {env_model!r}; pass --embedding-model "
                    f"{stored_model} or align EMBEDDING_MODEL."
                )
            return stored_model
        if strict_mode:
            raise ValueError(
                f"V2 index collection {effective_name!r} is missing embedding_model metadata; "
                f"refusing {context} write in --strict-embedding-model mode without explicit "
                f"--embedding-model."
            )
        if env_model is not None:
            logger.warning(
                "V2 index collection %r is missing embedding_model metadata; proceeding with "
                "explicit settings embedding_model=%r (pass --strict-embedding-model to fail closed).",
                effective_name,
                env_model,
            )
            return env_model
        logger.warning(
            "V2 index collection %r is missing embedding_model metadata and no "
            "--embedding-model / EMBEDDING_MODEL was specified; defaulting to V2 model %r "
            "(refusing silent fallback to text-embedding-v3).",
            effective_name,
            DEFAULT_V2_EMBEDDING_MODEL,
        )
        return DEFAULT_V2_EMBEDDING_MODEL

    if stored_model is not None:
        if env_model is not None and env_model.casefold() != stored_model.casefold():
            raise ValueError(
                f"Index collection {effective_name!r} uses embedding_model={stored_model!r}, "
                f"but settings explicitly configure {env_model!r}; pass --embedding-model "
                f"{stored_model} or align EMBEDDING_MODEL."
            )
        return stored_model
    return str(getattr(settings, "embedding_model", DEFAULT_EMBEDDING_MODEL))


def dashscope_embedder(
    client: DashScopeClient,
    *,
    model_id: str = DEFAULT_EMBEDDING_MODEL,
    dimensions: int = 1024,
    batch_size: int = 10,
) -> Embedder:
    """Embed with ``client.embed_texts`` in bounded slices.

    ``text-embedding-v3`` caps batches at 10 texts; ``qwen3*`` embedding models
    (such as ``qwen3.7-text-embedding``) support up to 20 texts per batch.
    Empty strings never reach DashScope. Callers that know the chunk id should
    pass that id instead of an empty string; a remaining blank becomes ``"_"``.
    """

    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")
    if isinstance(dimensions, bool) or not isinstance(dimensions, int) or dimensions < 1:
        raise ValueError("dimensions must be a positive integer")
    max_batch = 20 if model_id.strip().casefold().startswith("qwen3") else 10
    limit = min(batch_size, max_batch)

    def embed(texts: Sequence[str]) -> list[list[float]]:
        if isinstance(texts, str):
            raise TypeError("texts must be a sequence of strings")
        safe: list[str] = []
        for text in texts:
            if not isinstance(text, str):
                raise TypeError("texts must be a sequence of strings")
            safe.append(text if text.strip() else "_")
        vectors: list[list[float]] = []
        for start in range(0, len(safe), limit):
            batch = safe[start : start + limit]
            response = client.embed_texts(batch, model_id=model_id, dimensions=dimensions)
            got = response.vectors
            if len(got) != len(batch):
                raise RuntimeError("DashScope embedding count does not match the batch")
            for vector in got:
                if len(vector) != dimensions:
                    raise RuntimeError(
                        f"DashScope embedding length {len(vector)} != {dimensions}"
                    )
                vectors.append([float(item) for item in vector])
        return vectors

    return embed


@dataclass(slots=True)
class SyncBatchSummary:
    """Counts for one ``run_once`` or for every batch ``drain`` absorbed."""

    claimed_chunks: int = 0
    folded_events: int = 0
    deferred_branch0: int = 0
    upserted_parsed_chunks: int = 0
    deleted_parsed_chunks: int = 0
    upserted_property_cards: int = 0
    deleted_property_cards: int = 0
    failed_chunks: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "claimed_chunks": self.claimed_chunks,
            "folded_events": self.folded_events,
            "deferred_branch0": self.deferred_branch0,
            "upserted_parsed_chunks": self.upserted_parsed_chunks,
            "deleted_parsed_chunks": self.deleted_parsed_chunks,
            "upserted_property_cards": self.upserted_property_cards,
            "deleted_property_cards": self.deleted_property_cards,
            "failed_chunks": self.failed_chunks,
            "errors": list(self.errors),
        }

    def absorb(self, other: SyncBatchSummary) -> None:
        self.claimed_chunks += other.claimed_chunks
        self.folded_events += other.folded_events
        self.deferred_branch0 += other.deferred_branch0
        self.upserted_parsed_chunks += other.upserted_parsed_chunks
        self.deleted_parsed_chunks += other.deleted_parsed_chunks
        self.upserted_property_cards += other.upserted_property_cards
        self.deleted_property_cards += other.deleted_property_cards
        self.failed_chunks += other.failed_chunks
        self.errors.extend(other.errors)


def normalize_doc_scope(
    doc_ids: Sequence[str] | None,
    doc_id_prefix: str | None,
) -> tuple[tuple[str, ...] | None, str | None]:
    """Return a tuple of doc ids and a literal prefix. Empty prefix is unset."""

    if isinstance(doc_ids, str):
        raise TypeError("doc_ids must be a sequence of strings")
    if doc_ids is None:
        ids: tuple[str, ...] | None = None
    else:
        ids = tuple(doc_ids)
        if any(not isinstance(item, str) or item == "" for item in ids):
            raise ValueError("doc_ids must be non-empty strings")
    if doc_id_prefix is None:
        prefix = None
    elif not isinstance(doc_id_prefix, str):
        raise TypeError("doc_id_prefix must be a string or None")
    else:
        prefix = doc_id_prefix or None
    return ids, prefix


def document_scope_clause(
    doc_ids: tuple[str, ...] | None,
    doc_id_prefix: str | None,
    column: str,
) -> tuple[str, dict[str, Any]]:
    """SQL fragment that limits ``column`` to the optional doc scope."""

    clauses: list[str] = []
    params: dict[str, Any] = {}
    if doc_ids is not None:
        clauses.append(f"{column} = ANY(%(scope_doc_ids)s)")
        params["scope_doc_ids"] = list(doc_ids)
    if doc_id_prefix is not None:
        clauses.append(f"{column} LIKE %(scope_prefix)s ESCAPE '\\'")
        params["scope_prefix"] = _like_prefix(doc_id_prefix)
    if not clauses:
        return "", {}
    return " AND " + " AND ".join(clauses), params


_EA_SCOPE_COL_SQL = """
SELECT EXISTS (
    SELECT 1
    FROM information_schema.columns
    WHERE table_schema = ANY(current_schemas(false))
      AND table_name = 'entity_aliases'
      AND column_name = 'scope_tag'
) AS has_col
"""


def _has_entity_alias_scope_column(conn: Any) -> bool:
    """Safely detect ``entity_aliases.scope_tag`` without leaving IDLE connections open."""

    cursor_fn = getattr(conn, "cursor", None)
    if not callable(cursor_fn):
        return False
    status = _conn_tx_status(conn)
    autocommit = bool(getattr(conn, "autocommit", False))
    was_idle = status == 0
    use_sp = status == 2
    sp_name = "_polymer_kb_worker_ea_scope_sp"
    try:
        if use_sp:
            with conn.cursor() as sp_cur:
                sp_cur.execute(f"SAVEPOINT {sp_name}")
        row = _fetchone(conn, _EA_SCOPE_COL_SQL)
        raw: Any = None
        if isinstance(row, Mapping):
            if "has_col" in row:
                raw = row["has_col"]
            elif "exists" in row:
                raw = row["exists"]
        exists = raw if isinstance(raw, bool) else False
        if use_sp:
            with suppress(Exception), conn.cursor() as sp_cur:
                sp_cur.execute(f"RELEASE SAVEPOINT {sp_name}")
        elif was_idle and not autocommit:
            with suppress(Exception):
                rollback = getattr(conn, "rollback", None)
                if callable(rollback):
                    rollback()
        return exists
    except Exception:  # noqa: BLE001 - safe fallback to pre-009 compatibility
        if use_sp:
            with suppress(Exception), conn.cursor() as sp_cur:
                sp_cur.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                sp_cur.execute(f"RELEASE SAVEPOINT {sp_name}")
        elif was_idle and not autocommit:
            with suppress(Exception):
                rollback = getattr(conn, "rollback", None)
                if callable(rollback):
                    rollback()
        return False


def load_approved_alias_registry(
    conn: Connection[Any],
    *,
    scope_tag: str | None = None,
) -> dict[str, list[str]]:
    """Approved alias text to canonical grades, for ``extract_exact_tokens``.

    When ``scope_tag`` is provided, strictly isolates aliases to that tenant
    scope (using ``entity_aliases.scope_tag`` on post-009 schemas, or falling
    back to document-grade scope association on pre-009 schemas).
    """

    if scope_tag is None:
        rows = _fetchall(
            conn,
            """
            SELECT ea.alias_text, ea.alias_normalized, mg.canonical_grade
            FROM entity_aliases ea
            JOIN material_grades mg ON mg.grade_id = ea.grade_id
            WHERE ea.approved IS TRUE
            ORDER BY ea.alias_text, ea.alias_normalized, mg.canonical_grade
            """,
        )
    elif _has_entity_alias_scope_column(conn):
        rows = _fetchall(
            conn,
            """
            SELECT ea.alias_text, ea.alias_normalized, mg.canonical_grade
            FROM entity_aliases ea
            JOIN material_grades mg ON mg.grade_id = ea.grade_id
            WHERE ea.approved IS TRUE
              AND ea.scope_tag = %(scope_tag)s
            ORDER BY ea.alias_text, ea.alias_normalized, mg.canonical_grade
            """,
            {"scope_tag": scope_tag},
        )
    else:
        rows = _fetchall(
            conn,
            """
            SELECT ea.alias_text, ea.alias_normalized, mg.canonical_grade
            FROM entity_aliases ea
            JOIN material_grades mg ON mg.grade_id = ea.grade_id
            WHERE ea.approved IS TRUE
              AND EXISTS (
                  SELECT 1
                  FROM material_properties mp
                  JOIN raw_documents rd ON rd.doc_id = mp.doc_id
                  WHERE mp.grade_id = ea.grade_id
                    AND rd.scope_tag = %(scope_tag)s
              )
            ORDER BY ea.alias_text, ea.alias_normalized, mg.canonical_grade
            """,
            {"scope_tag": scope_tag},
        )
    registry: dict[str, list[str]] = {}
    for row in rows:
        canonical = str(row["canonical_grade"])
        for key in (row["alias_text"], row["alias_normalized"]):
            if not isinstance(key, str) or key.strip() == "":
                continue
            bucket = registry.setdefault(key, [])
            if canonical not in bucket:
                bucket.append(canonical)
    return registry


def redact_secrets(text: str) -> str:
    """Remove configured secrets, DB/Redis passwords, URL userinfo, and bearer tokens."""

    return _runtime_redact_secrets(text, settings=get_settings())


def embed_in_batches(
    embed_fn: Embedder,
    texts: Sequence[str],
    batch_size: int,
) -> list[list[float]]:
    """Call ``embed_fn`` in slices and require one 1024-d vector per text."""

    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError("embed_batch_size must be a positive integer")
    vectors: list[list[float]] = []
    for start in range(0, len(texts), batch_size):
        batch = list(texts[start : start + batch_size])
        got = embed_fn(batch)
        if len(got) != len(batch):
            raise RuntimeError("embed_fn returned the wrong number of vectors")
        for vector in got:
            values = [float(item) for item in vector]
            if len(values) != DENSE_DIM:
                raise ValueError(
                    f"dense vector must have {DENSE_DIM} dimensions, got {len(values)}"
                )
            vectors.append(values)
    return vectors


def attach_dense_vectors(
    embed_fn: Embedder,
    chunks: Sequence[ChunkDocument],
    *,
    batch_size: int,
) -> list[ChunkDocument]:
    """Embed each chunk's searchable text, falling back to ``chunk_id``."""

    texts = [_embed_text(chunk) for chunk in chunks]
    vectors = embed_in_batches(embed_fn, texts, batch_size)
    return [
        replace(chunk, dense_vector=vector)
        for chunk, vector in zip(chunks, vectors, strict=True)
    ]


def _is_v2_store(index_store: Any) -> bool:
    """Ensure stores exposing ``is_v2_schema`` are initialized before reading it."""

    if not hasattr(index_store, "is_v2_schema"):
        return False
    if not bool(getattr(index_store, "is_v2_schema", False)) and not bool(
        getattr(index_store, "_ready", False)
    ):
        ensure_ready = getattr(index_store, "ensure_ready", None)
        if callable(ensure_ready):
            ensure_ready()
    return bool(getattr(index_store, "is_v2_schema", False))


def _milvus_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _milvus_like_prefix(prefix: str) -> str:
    # Milvus 2.5.4 rejects \_ and \% inside LIKE expressions (error 1100);
    # escape only \ and " and rely on exact Python post-filtering.
    escaped = prefix.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}%"'


def _plan_chunks(plan: Any) -> tuple[ChunkDocument, ...]:
    """Read ``plan.chunks`` (V2) or legacy singular ``plan.chunk`` (V1/test stubs)."""

    chunks = getattr(plan, "chunks", None)
    if chunks is not None:
        return tuple(chunks)
    single = getattr(plan, "chunk", None)
    return (single,) if single is not None else ()


def _parent_match_prefixes(parent_ids: Sequence[str]) -> tuple[set[str], tuple[str, ...]]:
    exact = {pid for pid in parent_ids if pid}
    prefixes = {f"{pid}#" for pid in exact}
    return exact, tuple(sorted(prefixes))


def _find_matching_v2_chunk_ids(
    index_store: Any,
    parent_ids: Sequence[str],
) -> list[str]:
    """Find exact and V2 child chunk IDs (``#c*``, ``#t*``, ``#cat_*``) for ``parent_ids``."""

    from polymer_kb.sync.property_card import FIELD_BYTE_LIMITS, truncate_utf8_bytes

    exact, prefixes = _parent_match_prefixes(parent_ids)
    if not exact:
        return []
    chunk_id_limit = FIELD_BYTE_LIMITS["chunk_id"]
    long_parents = [pid for pid in exact if len(pid.encode("utf-8")) > 80]

    def _matches_truncated_card_child(cid: str, parent_bid: str) -> bool:
        if not long_parents or parent_bid or "#" not in cid:
            return False
        head, _sep, tail = cid.partition("#")
        if not tail.startswith("cat_"):
            return False
        max_prefix_bytes = chunk_id_limit - len(f"#{tail}".encode())
        if max_prefix_bytes <= 0:
            return False
        return any(head == truncate_utf8_bytes(pid[:96], max_prefix_bytes) for pid in long_parents)

    found: set[str] = set()
    client = getattr(index_store, "client", None)
    collection_name = getattr(index_store, "collection_name", None)
    if client is not None and isinstance(collection_name, str) and collection_name:
        if hasattr(index_store, "ensure_ready"):
            index_store.ensure_ready()
        sorted_exact = sorted(exact)
        for start in range(0, len(sorted_exact), 32):
            batch = sorted_exact[start : start + 32]
            id_list = ", ".join(_milvus_str(pid) for pid in batch)
            expr_parts = [
                f"chunk_id in [{id_list}]",
                f"parent_block_id in [{id_list}]",
            ]
            for pid in batch:
                expr_parts.append(f"chunk_id like {_milvus_like_prefix(pid + '#')}")
                if len(pid.encode("utf-8")) > 80:
                    min_prefix = truncate_utf8_bytes(pid[:96], 80)
                    if min_prefix and min_prefix != pid:
                        expr_parts.append(f"chunk_id like {_milvus_like_prefix(min_prefix)}")
            expr = " or ".join(expr_parts)
            iterator = client.query_iterator(
                collection_name=collection_name,
                batch_size=1000,
                filter=expr,
                output_fields=["chunk_id", "parent_block_id"],
                consistency_level="Strong",
            )
            try:
                while True:
                    page = iterator.next()
                    if not page:
                        break
                    for row in page:
                        cid = str(row.get("chunk_id") or "")
                        parent_bid = str(row.get("parent_block_id") or "")
                        if cid and (
                            cid in exact
                            or parent_bid in exact
                            or cid.startswith(prefixes)
                            or _matches_truncated_card_child(cid, parent_bid)
                        ):
                            found.add(cid)
            finally:
                iterator.close()
        return sorted(found)

    # Generic fallback for fake/in-memory stores (including PostgreSQL fallback).
    for cid in index_store.list_chunk_ids():
        if cid in exact or cid.startswith(prefixes) or _matches_truncated_card_child(cid, ""):
            found.add(cid)
    return sorted(found)


def _delete_v2_parents_and_children(
    index_store: Any,
    parent_ids: Sequence[str],
    *,
    keep_ids: frozenset[str] = frozenset(),
) -> list[str]:
    """Delete V2 parent and child chunk IDs not present in ``keep_ids``.

    When ``keep_ids`` is empty and ``index_store.delete_chunks_by_parent_ids``
    is callable, delegates directly in a single call with zero redundant scans.
    """

    unique_parents = sorted({pid for pid in parent_ids if pid})
    if not unique_parents:
        return []
    if not keep_ids:
        by_parent = getattr(index_store, "delete_chunks_by_parent_ids", None)
        if callable(by_parent):
            deleted_count = by_parent(unique_parents)
            if isinstance(deleted_count, int) and deleted_count <= 0:
                return []
            return unique_parents
    matched = _find_matching_v2_chunk_ids(index_store, unique_parents)
    to_delete = [cid for cid in matched if cid not in keep_ids]
    if to_delete:
        index_store.delete_chunks(to_delete)
    return to_delete


def load_admissible_parsed_chunk(
    conn: Connection[Any],
    chunk_id: str,
    alias_registry: Mapping[str, Any] | None,
) -> ChunkDocument | None:
    """Build a parsed chunk when the document and block are both indexable.

    ``None`` means the caller should delete the id. This never reads
    ``v_searchable_properties``.
    """

    doc, block = _parsed_rows(conn, chunk_id)
    if not _document_ready(doc) or block is None or block["is_active_parse"] is not True:
        return None
    return build_parsed_chunk(block, doc, alias_registry=alias_registry)


def load_admissible_parsed_chunks_v2(
    conn: Connection[Any],
    chunk_id: str,
    alias_registry: Mapping[str, Any] | None,
) -> list[ChunkDocument]:
    """Build all V2 child chunks for an active admissible ``parsed_blocks`` row."""

    doc, block = _parsed_rows(conn, chunk_id)
    if not _document_ready(doc) or block is None or block["is_active_parse"] is not True:
        return []
    return build_v2_parsed_chunks(block, doc, alias_registry=alias_registry)


def load_admissible_property_card(
    conn: Connection[Any],
    *,
    grade_id: str | None,
    doc_id: str,
    alias_registry: Mapping[str, Any] | None,
) -> ChunkDocument | None:
    """Rebuild a property card from typical/nominal searchable rows.

    ``None`` means no admissible card remains and the id should be deleted.
    """

    doc = _fetchone(
        conn,
        "SELECT * FROM raw_documents WHERE doc_id = %(doc_id)s",
        {"doc_id": doc_id},
    )
    if not _document_ready(doc) or not isinstance(grade_id, str) or grade_id.strip() == "":
        return None
    grade = _fetchone(
        conn,
        """
        SELECT grade_id, canonical_grade, polymer_family, manufacturer
        FROM material_grades
        WHERE grade_id = %(grade_id)s
        """,
        {"grade_id": grade_id},
    )
    if grade is None:
        return None
    rows = _fetchall(
        conn,
        """
        SELECT v.*
        FROM v_searchable_properties v
        WHERE v.grade_id = %(grade_id)s
          AND v.doc_id = %(doc_id)s
          AND v.value_role IN ('typical', 'nominal')
        """,
        {"grade_id": grade_id, "doc_id": doc_id},
    )
    if not rows:
        return None
    return build_property_card_chunk(
        rows,
        grade_id=grade_id,
        doc_id=doc_id,
        canonical_grade=str(grade["canonical_grade"]),
        doc_type=str(doc["doc_type"]),
        polymer_family=str(grade["polymer_family"]),
        scope_tag=str(doc["scope_tag"] or "public"),
        alias_registry=alias_registry,
        manufacturer=None if grade["manufacturer"] is None else str(grade["manufacturer"]),
    )


def load_admissible_property_cards_v2(
    conn: Connection[Any],
    *,
    grade_id: str | None,
    doc_id: str,
    alias_registry: Mapping[str, Any] | None,
) -> list[ChunkDocument]:
    """Rebuild all category-split V2 property cards for ``(grade_id, doc_id)``."""

    doc = _fetchone(
        conn,
        "SELECT * FROM raw_documents WHERE doc_id = %(doc_id)s",
        {"doc_id": doc_id},
    )
    if not _document_ready(doc) or not isinstance(grade_id, str) or grade_id.strip() == "":
        return []
    grade = _fetchone(
        conn,
        """
        SELECT grade_id, canonical_grade, polymer_family, manufacturer
        FROM material_grades
        WHERE grade_id = %(grade_id)s
        """,
        {"grade_id": grade_id},
    )
    if grade is None:
        return []
    rows = _fetchall(
        conn,
        """
        SELECT v.*
        FROM v_searchable_properties v
        WHERE v.grade_id = %(grade_id)s
          AND v.doc_id = %(doc_id)s
          AND v.value_role IN ('typical', 'nominal')
        """,
        {"grade_id": grade_id, "doc_id": doc_id},
    )
    if not rows:
        return []
    return build_v2_property_card_chunks(
        rows,
        grade_id=grade_id,
        doc_id=doc_id,
        canonical_grade=str(grade["canonical_grade"]),
        doc_type=str(doc["doc_type"]),
        polymer_family=str(grade["polymer_family"]),
        scope_tag=str(doc["scope_tag"] or "public"),
        alias_registry=alias_registry,
        manufacturer=None if grade["manufacturer"] is None else str(grade["manufacturer"]),
    )


def _conn_tx_status(conn: Any) -> int | None:
    """Return psycopg3 ``TransactionStatus`` int value, or ``None`` for bare mocks."""

    info = getattr(conn, "info", None)
    status = getattr(info, "transaction_status", None) if info is not None else None
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    if hasattr(conn, "in_transaction"):
        return 2 if bool(conn.in_transaction) else 0
    return None


def _conn_is_idle(conn: Any) -> bool:
    status = _conn_tx_status(conn)
    return status in (None, 0)


def _conn_needs_rollback(conn: Any) -> bool:
    status = _conn_tx_status(conn)
    return status in (2, 3)


def _rollback_if_needed(conn: Any) -> None:
    if conn is None or not _conn_needs_rollback(conn):
        return
    rollback = getattr(conn, "rollback", None)
    if callable(rollback):
        rollback()


def _safe_run_in_tx(conn: Any, fn: Callable[[], Any]) -> Any:
    tx = getattr(conn, "transaction", None)
    if callable(tx):
        with tx():
            return fn()
    return fn()


class MilvusSyncWorker:
    """Fold the outbox into ``index_store`` in embed-sized mini-batches.

    ``run_once`` and ``_apply_each`` use a strict 3-phase decoupled protocol so
    long DashScope embedding calls and Milvus gRPC writes run while PostgreSQL
    is strictly ``IDLE`` (no ``idle in transaction`` snapshot or ``FOR UPDATE``
    locks).
    """

    def __init__(
        self,
        database_url: str,
        index_store: VectorIndexBackend,
        embed_fn: Embedder,
        *,
        max_retries: int = 5,
        embed_batch_size: int = 10,
        doc_ids: Sequence[str] | None = None,
        doc_id_prefix: str | None = None,
    ) -> None:
        if not isinstance(database_url, str) or database_url == "":
            raise ValueError("database_url is required")
        if not callable(embed_fn):
            raise TypeError("embed_fn must be callable")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 1:
            raise ValueError("max_retries must be a positive integer")
        if (
            isinstance(embed_batch_size, bool)
            or not isinstance(embed_batch_size, int)
            or embed_batch_size < 1
        ):
            raise ValueError("embed_batch_size must be a positive integer")
        ids, prefix = normalize_doc_scope(doc_ids, doc_id_prefix)
        self.database_url = database_url
        self.index_store = index_store
        self.embed_fn = embed_fn
        self.max_retries = max_retries
        self.embed_batch_size = embed_batch_size
        self.doc_ids = ids
        self.doc_id_prefix = prefix
        self._cached_is_v2: bool | None = None

    def _is_v2_cached(self) -> bool:
        if self._cached_is_v2 is None:
            self._cached_is_v2 = _is_v2_store(self.index_store)
        return self._cached_is_v2

    def run_once(self, *, max_chunks: int = 100) -> SyncBatchSummary:
        """Lock and fold up to ``max_chunks`` pending chunk ids."""

        summary = SyncBatchSummary()
        if isinstance(max_chunks, bool) or not isinstance(max_chunks, int) or max_chunks < 1:
            return summary
        with connect(self.database_url) as conn:
            with conn.transaction():
                chunk_ids = self._select_chunk_ids(conn, max_chunks)
            scope_registry_cache: dict[str, dict[str, list[str]]] = {}
            size = self.embed_batch_size
            for start in range(0, len(chunk_ids), size):
                slice_ids = chunk_ids[start : start + size]
                applied_ids: list[str] = []
                locked_ids: list[str] = []
                entered_in_tx = not _conn_is_idle(conn)
                self._cached_is_v2 = None
                try:
                    # Phase 1: acquire advisory locks and plan inside short top-level PG tx(s).
                    plans, locked_ids = self._plan_batch_decoupled(
                        conn,
                        slice_ids,
                        None,
                        scope_registry_cache=scope_registry_cache,
                    )
                except Exception:
                    self._release_session_locks(conn, locked_ids, skip_rollback=entered_in_tx)
                    self._cached_is_v2 = None
                    raise
                try:
                    # Phase 2: execute DashScope embedding + Milvus gRPC with PG strictly IDLE.
                    self._execute_plans_remote(plans, applied_ids=applied_ids)
                    # Phase 3: mark outbox rows done in a fresh short top-level PG tx.
                    if plans:
                        with conn.transaction():
                            for plan in plans:
                                _finish_plan(conn, plan)
                except Exception as exc:  # noqa: BLE001 - retry each chunk decoupled
                    if applied_ids:
                        logger.warning(
                            "PG/Milvus split-brain window in run_once batch: Milvus applied %s "
                            "before PG commit failed (%s: %s). Outbox rows remain retriable; "
                            "Milvus upsert/delete is idempotent on retry.",
                            applied_ids,
                            type(exc).__name__,
                            redact_secrets(str(exc)),
                        )
                    self._release_session_locks(conn, locked_ids, skip_rollback=entered_in_tx)
                    locked_ids = []
                    self._cached_is_v2 = None
                    self._apply_each(
                        conn,
                        slice_ids,
                        None,
                        summary,
                        scope_registry_cache=scope_registry_cache,
                    )
                    continue
                finally:
                    self._release_session_locks(conn, locked_ids, skip_rollback=entered_in_tx)
                    self._cached_is_v2 = None
                for plan in plans:
                    _account_success(summary, _Outcome(plan.action, plan.folded))
        return summary

    def drain(
        self,
        *,
        max_chunks_per_batch: int = 100,
        max_batches: int = 1000,
        doc_ids: Sequence[str] | None = None,
    ) -> SyncBatchSummary:
        """Repeat ``run_once`` until a batch does no upsert, delete, or retry.

        Branch 0 deferrals stay pending, so a batch that only defers stops the
        loop instead of spinning on the same rows. When ``doc_ids`` is given,
        only pending outbox rows for those documents are drained for this call.
        """

        total = SyncBatchSummary()
        if (
            isinstance(max_batches, bool)
            or not isinstance(max_batches, int)
            or max_batches < 1
        ):
            return total
        override_ids: tuple[str, ...] | None = None
        if doc_ids is not None:
            override_ids, _ = normalize_doc_scope(doc_ids, None)
        previous_doc_ids = self.doc_ids
        if override_ids is not None:
            self.doc_ids = override_ids
        try:
            for _ in range(max_batches):
                batch = self.run_once(max_chunks=max_chunks_per_batch)
                total.absorb(batch)
                if _acted(batch) == 0:
                    break
        finally:
            self.doc_ids = previous_doc_ids
        return total

    def _select_chunk_ids(self, conn: Connection[Any], max_chunks: int) -> list[str]:
        scope_sql, scope_params = document_scope_clause(
            self.doc_ids,
            self.doc_id_prefix,
            "o.doc_id",
        )
        params: dict[str, Any] = {
            "max_retries": self.max_retries,
            "max_chunks": max_chunks,
            **scope_params,
        }
        # Indexable chunks (ready, failed, missing) sort ahead of Branch 0.
        # A full page of unfinished documents must not stop drain() early.
        rows = _fetchall(
            conn,
            f"""
            SELECT o.chunk_id
            FROM milvus_sync_outbox o
            LEFT JOIN raw_documents rd ON rd.doc_id = o.doc_id
            WHERE o.status = 'pending'
              AND o.retry_count < %(max_retries)s
              {scope_sql}
            GROUP BY o.chunk_id
            ORDER BY MAX(
                CASE
                    WHEN rd.parse_status IN ('pending', 'parsed', 'extracted') THEN 1
                    ELSE 0
                END
            ) ASC, MIN(o.seq_id) ASC
            LIMIT %(max_chunks)s
            """,
            params,
        )
        return [str(row["chunk_id"]) for row in rows]

    def _acquire_session_lock(
        self,
        conn: Any,
        chunk_id: str,
        *,
        xact_scoped: bool = False,
    ) -> bool | None:
        """Acquire a non-blocking advisory lock (must be called inside ``conn.transaction()``)."""

        if conn is None:
            return None
        fn_name = "pg_try_advisory_xact_lock" if xact_scoped else "pg_try_advisory_lock"
        row = _fetchone(
            conn,
            f"""
            SELECT {fn_name}(hashtext(%(chunk_id)s)::bigint) AS locked
            """,
            {"chunk_id": chunk_id},
        )
        if not isinstance(row, Mapping) or "locked" not in row:
            return None
        return bool(row["locked"])

    def _release_session_locks(
        self,
        conn: Any,
        chunk_ids: Sequence[str],
        *,
        skip_rollback: bool = False,
    ) -> None:
        """Release session-level advisory locks cleanly even after ``INERROR``."""

        if conn is None or not chunk_ids:
            return
        if not skip_rollback:
            try:
                _rollback_if_needed(conn)
            except Exception as exc:  # noqa: BLE001 - still attempt unlock and log loudly
                logger.error(
                    "Failed to rollback connection before releasing advisory locks %s: %s",
                    list(chunk_ids),
                    redact_secrets(str(exc)),
                )
        try:
            def _unlock_all() -> None:
                for chunk_id in reversed(chunk_ids):
                    conn.execute(
                        "SELECT pg_advisory_unlock(hashtext(%(chunk_id)s)::bigint)",
                        {"chunk_id": chunk_id},
                    )

            if skip_rollback:
                _unlock_all()
            else:
                _safe_run_in_tx(conn, _unlock_all)
        except Exception as exc:  # noqa: BLE001 - never swallow leaked advisory lock errors
            logger.error(
                "Failed to release session advisory locks for chunk_ids=%s: %s",
                list(chunk_ids),
                redact_secrets(str(exc)),
            )

    def _load_pending_unlocked(
        self,
        conn: Connection[Any],
        chunk_id: str,
    ) -> list[dict[str, Any]] | None:
        params = {"chunk_id": chunk_id, "max_retries": self.max_retries}
        rows = _fetchall(
            conn,
            """
            SELECT seq_id, chunk_id, chunk_kind, doc_id, grade_id, op_type,
                   retry_count, status
            FROM milvus_sync_outbox
            WHERE chunk_id = %(chunk_id)s
              AND status = 'pending'
              AND retry_count < %(max_retries)s
            ORDER BY seq_id ASC
            """,
            params,
        )
        if not rows:
            return None
        return rows

    def _plan_batch_decoupled(
        self,
        conn: Connection[Any],
        chunk_ids: Sequence[str],
        registry: Mapping[str, Any] | None,
        *,
        collected_seq_ids: list[int] | None = None,
        scope_registry_cache: dict[str, dict[str, list[str]]] | None = None,
    ) -> tuple[list[_ChunkPlan], list[str]]:
        """Phase 1: acquire advisory locks and plan inside short PG transactions.

        When ``conn`` starts ``IDLE`` (production ``autocommit=False`` connections),
        session-level ``pg_try_advisory_lock`` is acquired *inside* Phase 1a's
        ``with conn.transaction():`` so exiting commits immediately back to
        ``IDLE`` (zero implicit transaction left open across Phase 2).
        When an external caller already opened a transaction, uses
        ``pg_try_advisory_xact_lock`` so locks release automatically with the
        caller's transaction and never leak session locks.
        """

        sorted_ids = sorted(chunk_ids)
        if not sorted_ids:
            return [], []

        entered_in_tx = not _conn_is_idle(conn)
        locked_ids: list[str] = []
        acquired_ids: list[str] = []
        pending_by_chunk: list[tuple[str, list[dict[str, Any]], bool]] = []

        try:
            # Phase 1a: advisory locks + pending rows + Branch-0 readiness in ONE short tx.
            with conn.transaction():
                for chunk_id in sorted_ids:
                    lock_state = self._acquire_session_lock(
                        conn,
                        chunk_id,
                        xact_scoped=entered_in_tx,
                    )
                    if lock_state is False:
                        continue
                    acquired_ids.append(chunk_id)
                    if lock_state is True and not entered_in_tx:
                        locked_ids.append(chunk_id)
                for chunk_id in acquired_ids:
                    rows = self._load_pending_unlocked(conn, chunk_id)
                    if not rows:
                        continue
                    if collected_seq_ids is not None:
                        collected_seq_ids.extend(int(row["seq_id"]) for row in rows)
                    latest = max(rows, key=lambda row: int(row["seq_id"]))
                    doc_id = str(latest["doc_id"])
                    doc = _fetchone(
                        conn,
                        "SELECT parse_status FROM raw_documents WHERE doc_id = %(doc_id)s",
                        {"doc_id": doc_id},
                    )
                    is_defer = doc is not None and str(doc["parse_status"]) in _NOT_READY
                    pending_by_chunk.append((chunk_id, rows, is_defer))

            if not pending_by_chunk:
                return [], locked_ids

            # Probe V2 schema OUTSIDE any PG transaction (conn is IDLE on regular path),
            # and ONLY if at least one chunk is ready.
            has_ready = any(not is_defer for _cid, _rows, is_defer in pending_by_chunk)
            if has_ready:
                self._is_v2_cached()

            # Phase 1b: construct full ChunkPlans in a fresh short tx (zero remote IO inside tx).
            plans: list[_ChunkPlan] = []
            with conn.transaction():
                for _chunk_id, rows, is_defer in pending_by_chunk:
                    if is_defer:
                        latest = max(rows, key=lambda row: int(row["seq_id"]))
                        plans.append(
                            _ChunkPlan(
                                action="defer",
                                chunk=None,
                                folded=len(rows),
                                chunk_id=str(latest["chunk_id"]),
                                doc_id=str(latest["doc_id"]),
                                max_seq=int(latest["seq_id"]),
                                seq_ids=tuple(int(row["seq_id"]) for row in rows),
                            )
                        )
                        continue
                    if scope_registry_cache is not None:
                        plan = self._plan_from_rows(
                            conn,
                            rows,
                            registry,
                            scope_registry_cache=scope_registry_cache,
                        )
                    else:
                        plan = self._plan_from_rows(conn, rows, registry)
                    plans.append(plan)
            return plans, locked_ids
        except BaseException:
            if locked_ids:
                self._release_session_locks(conn, locked_ids, skip_rollback=entered_in_tx)
            raise

    def _execute_plans_remote(
        self,
        plans: Sequence[_ChunkPlan],
        *,
        applied_ids: list[str] | None = None,
    ) -> None:
        """Phase 2: run embedding HTTP + Milvus gRPC writes with NO PG tx open."""

        upserts = [chunk for plan in plans for chunk in _plan_chunks(plan)]
        delete_ids = [plan.chunk_id for plan in plans if plan.action.startswith("delete")]
        if not upserts and not delete_ids:
            return
        is_v2 = self._cached_is_v2
        if is_v2 is None:
            is_v2 = self._is_v2_cached()
        if upserts:
            embedded = attach_dense_vectors(
                self.embed_fn,
                upserts,
                batch_size=self.embed_batch_size,
            )
            self.index_store.upsert_chunks(embedded)
            if applied_ids is not None:
                applied_ids.extend(chunk.chunk_id for chunk in embedded)
        if is_v2:
            if delete_ids:
                deleted = _delete_v2_parents_and_children(self.index_store, delete_ids)
                if applied_ids is not None:
                    applied_ids.extend(deleted)
            for plan in plans:
                plan_chunks = _plan_chunks(plan)
                if plan_chunks:
                    keep = frozenset(ch.chunk_id for ch in plan_chunks)
                    stale = _delete_v2_parents_and_children(
                        self.index_store, [plan.chunk_id], keep_ids=keep
                    )
                    if applied_ids is not None and stale:
                        applied_ids.extend(stale)
        elif delete_ids:
            self.index_store.delete_chunks(delete_ids)
            if applied_ids is not None:
                applied_ids.extend(delete_ids)

    def _apply_batch(
        self,
        conn: Connection[Any],
        chunk_ids: Sequence[str],
        registry: Mapping[str, Any],
        *,
        applied_ids: list[str] | None = None,
    ) -> list[_Outcome]:
        """Deprecated legacy single-transaction helper retained for unit tests only.

        DO NOT invoke inside an active PostgreSQL transaction in production:
        remote embedding and Milvus RPCs must run decoupled via ``run_once`` or
        ``_apply_each`` so PostgreSQL stays ``IDLE``.
        """

        plans: list[_ChunkPlan] = []
        self._cached_is_v2 = None
        try:
            for chunk_id in sorted(chunk_ids):
                rows = self._lock_pending(conn, chunk_id)
                if rows is None:
                    continue
                plans.append(self._plan_from_rows(conn, rows, registry))
            self._execute_plans_remote(plans, applied_ids=applied_ids)
            for plan in plans:
                _finish_plan(conn, plan)
            return [_Outcome(plan.action, plan.folded) for plan in plans]
        finally:
            self._cached_is_v2 = None

    def _apply_each(
        self,
        conn: Connection[Any],
        chunk_ids: Sequence[str],
        registry: Mapping[str, Any] | None,
        summary: SyncBatchSummary,
        *,
        scope_registry_cache: dict[str, dict[str, list[str]]] | None = None,
    ) -> None:
        for chunk_id in chunk_ids:
            seq_ids: list[int] = []
            applied_ids: list[str] = []
            locked_ids: list[str] = []
            entered_in_tx = not _conn_is_idle(conn)
            self._cached_is_v2 = None
            try:
                plans, locked_ids = self._plan_batch_decoupled(
                    conn,
                    [chunk_id],
                    registry,
                    collected_seq_ids=seq_ids,
                    scope_registry_cache=scope_registry_cache,
                )
                if not plans:
                    continue
                self._execute_plans_remote(plans, applied_ids=applied_ids)
                with conn.transaction():
                    for plan in plans:
                        _finish_plan(conn, plan)
                for plan in plans:
                    _account_success(summary, _Outcome(plan.action, plan.folded))
            except Exception as exc:
                if applied_ids:
                    logger.warning(
                        "PG/Milvus split-brain window for chunk_ids=%s: Milvus applied before "
                        "PG commit failed (%s: %s). Outbox rows remain retriable; "
                        "Milvus upsert/delete is idempotent on retry.",
                        applied_ids,
                        type(exc).__name__,
                        redact_secrets(str(exc)),
                    )
                if not seq_ids:
                    raise
                _account_failure(summary, seq_ids, exc)
                if not entered_in_tx:
                    with suppress(Exception):
                        _rollback_if_needed(conn)
                with conn.transaction():
                    _bump_retry(conn, seq_ids, exc, self.max_retries)
            finally:
                self._release_session_locks(conn, locked_ids, skip_rollback=entered_in_tx)
                self._cached_is_v2 = None

    def _process_locked(
        self,
        conn: Connection[Any],
        chunk_id: str,
        registry: Mapping[str, Any],
        seq_ids: list[int],
        *,
        applied_ids: list[str] | None = None,
    ) -> _Outcome:
        rows = self._lock_pending(conn, chunk_id)
        if rows is None:
            return _Outcome("skip", 0)
        seq_ids.extend(int(row["seq_id"]) for row in rows)
        self._cached_is_v2 = None
        try:
            plan = self._plan_from_rows(conn, rows, registry)
            self._commit_plan(conn, plan, applied_ids=applied_ids)
            return _Outcome(plan.action, plan.folded)
        finally:
            self._cached_is_v2 = None

    def _lock_pending(self, conn: Connection[Any], chunk_id: str) -> list[dict[str, Any]] | None:
        locked = _fetchone(
            conn,
            """
            SELECT pg_try_advisory_xact_lock(hashtext(%(chunk_id)s)::bigint) AS locked
            """,
            {"chunk_id": chunk_id},
        )
        if locked is None or not locked["locked"]:
            return None
        params = {"chunk_id": chunk_id, "max_retries": self.max_retries}
        rows = _fetchall(
            conn,
            """
            SELECT seq_id, chunk_id, chunk_kind, doc_id, grade_id, op_type,
                   retry_count, status
            FROM milvus_sync_outbox
            WHERE chunk_id = %(chunk_id)s
              AND status = 'pending'
              AND retry_count < %(max_retries)s
            ORDER BY seq_id ASC
            FOR UPDATE SKIP LOCKED
            """,
            params,
        )
        total = _fetchone(
            conn,
            """
            SELECT COUNT(*) AS n
            FROM milvus_sync_outbox
            WHERE chunk_id = %(chunk_id)s
              AND status = 'pending'
              AND retry_count < %(max_retries)s
            """,
            params,
        )
        if total is None or int(total["n"]) != len(rows) or not rows:
            return None
        return rows

    def _plan_from_rows(
        self,
        conn: Connection[Any],
        rows: Sequence[Mapping[str, Any]],
        registry: Mapping[str, Any] | None,
        *,
        scope_registry_cache: dict[str, dict[str, list[str]]] | None = None,
    ) -> _ChunkPlan:
        latest = max(rows, key=lambda row: int(row["seq_id"]))
        max_seq = int(latest["seq_id"])
        chunk_id = str(latest["chunk_id"])
        kind = str(latest["chunk_kind"])
        doc_id = str(latest["doc_id"])
        grade_id = latest["grade_id"]
        grade_text = grade_id if isinstance(grade_id, str) else None
        seq_ids = tuple(int(row["seq_id"]) for row in rows)
        doc = _fetchone(
            conn,
            "SELECT * FROM raw_documents WHERE doc_id = %(doc_id)s",
            {"doc_id": doc_id},
        )
        base = {
            "folded": len(rows),
            "chunk_id": chunk_id,
            "doc_id": doc_id,
            "max_seq": max_seq,
            "seq_ids": seq_ids,
        }
        if doc is not None and str(doc["parse_status"]) in _NOT_READY:
            return _ChunkPlan(action="defer", chunk=None, **base)
        doc_scope = str((doc.get("scope_tag") if doc is not None else None) or "public")
        effective_registry: Mapping[str, Any]
        if scope_registry_cache is not None:
            cached_registry = scope_registry_cache.get(doc_scope)
            if cached_registry is None:
                cached_registry = load_approved_alias_registry(conn, scope_tag=doc_scope)
                scope_registry_cache[doc_scope] = cached_registry
            effective_registry = cached_registry
        elif registry is None:
            effective_registry = load_approved_alias_registry(conn, scope_tag=doc_scope)
        else:
            effective_registry = registry
        is_v2 = self._is_v2_cached()
        if kind == "parsed_chunk":
            if is_v2:
                v2_chunks = load_admissible_parsed_chunks_v2(conn, chunk_id, effective_registry)
                if not v2_chunks:
                    return _ChunkPlan(action="delete_parsed", chunk=None, **base)
                return _ChunkPlan(
                    action="upsert_parsed",
                    chunk=v2_chunks[0],
                    chunks=tuple(v2_chunks),
                    **base,
                )
            chunk = load_admissible_parsed_chunk(conn, chunk_id, effective_registry)
            if chunk is None:
                return _ChunkPlan(action="delete_parsed", chunk=None, **base)
            return _ChunkPlan(
                action="upsert_parsed",
                chunk=chunk,
                chunks=(chunk,),
                **base,
            )
        if kind == "property_card":
            if is_v2:
                v2_cards = load_admissible_property_cards_v2(
                    conn,
                    grade_id=grade_text,
                    doc_id=doc_id,
                    alias_registry=effective_registry,
                )
                if not v2_cards:
                    return _ChunkPlan(action="delete_card", chunk=None, **base)
                return _ChunkPlan(
                    action="upsert_card",
                    chunk=v2_cards[0],
                    chunks=tuple(v2_cards),
                    **base,
                )
            card = load_admissible_property_card(
                conn,
                grade_id=grade_text,
                doc_id=doc_id,
                alias_registry=effective_registry,
            )
            if card is None:
                return _ChunkPlan(action="delete_card", chunk=None, **base)
            return _ChunkPlan(
                action="upsert_card",
                chunk=card,
                chunks=(card,),
                **base,
            )
        raise ValueError(f"unsupported chunk_kind: {kind!r}")

    def _commit_plan(
        self,
        conn: Connection[Any],
        plan: _ChunkPlan,
        *,
        applied_ids: list[str] | None = None,
    ) -> None:
        if plan.action == "defer":
            return
        is_v2 = self._is_v2_cached()
        plan_chunks = _plan_chunks(plan)
        if not plan_chunks:
            if is_v2:
                deleted = _delete_v2_parents_and_children(self.index_store, [plan.chunk_id])
                if applied_ids is not None:
                    applied_ids.extend(deleted)
            else:
                self.index_store.delete_chunks([plan.chunk_id])
                if applied_ids is not None:
                    applied_ids.append(plan.chunk_id)
        else:
            prepared = attach_dense_vectors(
                self.embed_fn,
                plan_chunks,
                batch_size=self.embed_batch_size,
            )
            self.index_store.upsert_chunks(prepared)
            if applied_ids is not None:
                applied_ids.extend(ch.chunk_id for ch in prepared)
            if is_v2:
                keep = frozenset(ch.chunk_id for ch in plan_chunks)
                stale = _delete_v2_parents_and_children(
                    self.index_store, [plan.chunk_id], keep_ids=keep
                )
                if applied_ids is not None and stale:
                    applied_ids.extend(stale)
        _finish_plan(conn, plan)

    def _upsert(self, chunk: ChunkDocument) -> None:
        prepared = attach_dense_vectors(
            self.embed_fn,
            [chunk],
            batch_size=self.embed_batch_size,
        )
        self.index_store.upsert_chunks(prepared)


@dataclass(frozen=True, slots=True)
class _ChunkPlan:
    action: str
    folded: int
    chunk_id: str
    doc_id: str
    max_seq: int
    seq_ids: tuple[int, ...]
    chunk: ChunkDocument | None
    chunks: tuple[ChunkDocument, ...] = ()


@dataclass(frozen=True, slots=True)
class _Outcome:
    action: str
    folded: int


def _acted(summary: SyncBatchSummary) -> int:
    return (
        summary.upserted_parsed_chunks
        + summary.deleted_parsed_chunks
        + summary.upserted_property_cards
        + summary.deleted_property_cards
        + summary.failed_chunks
    )


class ExpertPropertyProtectedError(ValueError):
    """Raised when retiring a document would supersede active expert-verified rows."""

    def __init__(
        self,
        message: str,
        *,
        doc_id: str | None = None,
        prop_ids: Sequence[str] = (),
    ) -> None:
        super().__init__(message)
        self.doc_id = doc_id
        self.prop_ids = tuple(str(pid) for pid in prop_ids)


def retire_document_for_deletion(
    conn: Connection[Any],
    doc_id: str,
    *,
    force_supersede_expert: bool = False,
    index_store: VectorIndexBackend | None = None,
) -> dict[str, Any]:
    """Soft-retire ``doc_id`` without triggering ``ON DELETE CASCADE`` on the outbox.

    ``sql/001_init_schema.sql`` constrains ``raw_documents.parse_status`` to
    ``('pending', 'parsed', 'extracted', 'ready_for_index', 'failed')`` and does
    not allow ``'deleted'``. Instead, this helper marks
    ``is_latest_revision = FALSE`` (and moves unready ``parse_status`` values to
    ``'failed'`` so the outbox worker does not defer DELETEs as Branch 0),
    deactivates every ``parsed_blocks`` row, supersedes ``material_properties``
    rows, dismisses open review items, reconciles peer conflict groups, and
    enqueues ``DELETE`` outbox events for all parsed chunks and property cards
    of ``doc_id`` so Milvus never retains ghost vectors.

    When draining those ``DELETE`` events against a V2 ``index_store``, the
    worker automatically cascades deletion to every child chunk (``#c*``,
    ``#t*``, ``#cat_*``). ``index_store`` is retained strictly for signature
    backward compatibility and is intentionally NOT mutated before PostgreSQL
    commits: deleting Milvus prior to commit would cause permanent data loss
    if the enclosing transaction rolls back. Does not commit.
    """

    from polymer_kb.ingestion.conflicts import (
        enqueue_property_card_outbox,
        reconcile_conflict_groups_and_partition,
    )

    _ = index_store  # Milvus cleanup runs strictly post-commit via outbox worker.
    doc = _fetchone(
        conn,
        """
        SELECT doc_id, parse_status, is_latest_revision
        FROM raw_documents
        WHERE doc_id = %(doc_id)s
        FOR UPDATE
        """,
        {"doc_id": doc_id},
    )
    if doc is None:
        raise ValueError(f"doc_id {doc_id!r} not found")
    all_props = _fetchall(
        conn,
        """
        SELECT prop_id, grade_id, property_name_std, trust_level,
               review_status, is_latest_revision
        FROM material_properties
        WHERE doc_id = %(doc_id)s
        ORDER BY prop_id
        FOR UPDATE
        """,
        {"doc_id": doc_id},
    )
    blocks = _fetchall(
        conn,
        """
        SELECT block_id
        FROM parsed_blocks
        WHERE doc_id = %(doc_id)s
          AND is_active_parse = TRUE
        ORDER BY block_id
        FOR UPDATE
        """,
        {"doc_id": doc_id},
    )
    non_terminal_active_props = [
        row
        for row in all_props
        if row.get("is_latest_revision") is True
        and str(row.get("review_status") or "") not in {"rejected", "superseded"}
    ]
    open_review_row = _fetchone(
        conn,
        """
        SELECT 1 AS has_open
        FROM review_queue
        WHERE doc_id = %(doc_id)s
          AND status = 'open'
        LIMIT 1
        """,
        {"doc_id": doc_id},
    )
    if (
        doc.get("is_latest_revision") is False
        and str(doc.get("parse_status") or "") == "failed"
        and not blocks
        and not non_terminal_active_props
        and open_review_row is None
    ):
        return {
            "doc_id": doc_id,
            "already_retired": True,
            "retired_blocks": 0,
            "superseded_properties": 0,
            "deleted_parsed_chunk_events": 0,
            "deleted_property_card_events": 0,
            "touched_peer_cards": [],
            "immediate_deleted_v2_chunks": 0,
        }
    active_experts = [
        str(row["prop_id"])
        for row in non_terminal_active_props
        if (
            row.get("trust_level") == "expert_verified"
            or row.get("review_status") == "approved"
        )
    ]
    if not force_supersede_expert and active_experts:
        listed = ", ".join(active_experts)
        raise ExpertPropertyProtectedError(
            f"cannot retire doc_id={doc_id!r} with active expert_verified/approved "
            f"properties [{listed}] when force_supersede_expert=False; "
            "pass force_supersede_expert=True to retire them atomically.",
            doc_id=doc_id,
            prop_ids=active_experts,
        )
    conn.execute(
        """
        UPDATE raw_documents
        SET is_latest_revision = FALSE,
            parse_status = %(parse_status)s,
            updated_at = NOW()
        WHERE doc_id = %(doc_id)s
        """,
        {"doc_id": doc_id, "parse_status": "failed"},
    )
    block_ids = [str(row["block_id"]) for row in blocks]
    if block_ids:
        conn.execute(
            """
            UPDATE parsed_blocks
            SET is_active_parse = FALSE
            WHERE doc_id = %(doc_id)s
              AND is_active_parse = TRUE
            """,
            {"doc_id": doc_id},
        )
    doc_grades = sorted({str(row["grade_id"]) for row in all_props})
    to_supersede = [
        row
        for row in non_terminal_active_props
        if (
            force_supersede_expert
            or (
                row.get("trust_level") != "expert_verified"
                and row.get("review_status") != "approved"
            )
        )
    ]
    superseded_ids = [str(row["prop_id"]) for row in to_supersede]
    if superseded_ids:
        conn.execute(
            """
            UPDATE material_properties
            SET review_status = 'superseded',
                is_latest_revision = FALSE,
                conflict_group_id = NULL,
                updated_at = NOW()
            WHERE prop_id = ANY(%(prop_ids)s)
            """,
            {"prop_ids": superseded_ids},
        )
    conn.execute(
        """
        UPDATE review_queue
        SET status = 'dismissed',
            reviewer_note = 'document_deleted',
            resolved_at = NOW()
        WHERE doc_id = %(doc_id)s
          AND status = 'open'
        """,
        {"doc_id": doc_id},
    )
    for block_id in block_ids:
        conn.execute(
            """
            INSERT INTO milvus_sync_outbox (
                chunk_id, chunk_kind, doc_id, grade_id, op_type
            ) VALUES (
                %(chunk_id)s, 'parsed_chunk', %(doc_id)s, NULL, 'DELETE'
            )
            """,
            {"chunk_id": block_id, "doc_id": doc_id},
        )
    for grade_id in doc_grades:
        enqueue_property_card_outbox(conn, grade_id, doc_id, "DELETE")
    partitions = {
        (str(row["grade_id"]), str(row["property_name_std"])) for row in to_supersede
    }
    peer_cards: list[tuple[str, str]] = []
    if partitions:
        summary = reconcile_conflict_groups_and_partition(conn, partitions)
        peer_cards = [
            (grade_id, card_doc_id)
            for grade_id, card_doc_id in sorted(summary.touched_cards)
            if card_doc_id != doc_id
        ]
        for grade_id, card_doc_id in peer_cards:
            enqueue_property_card_outbox(conn, grade_id, card_doc_id, "UPSERT")
    return {
        "doc_id": doc_id,
        "already_retired": False,
        "retired_blocks": len(block_ids),
        "superseded_properties": len(superseded_ids),
        "deleted_parsed_chunk_events": len(block_ids),
        "deleted_property_card_events": len(doc_grades),
        "touched_peer_cards": peer_cards,
        "immediate_deleted_v2_chunks": 0,
    }


def _account_success(summary: SyncBatchSummary, outcome: _Outcome) -> None:
    if outcome.action == "skip":
        return
    summary.claimed_chunks += 1
    summary.folded_events += outcome.folded
    if outcome.action == "defer":
        summary.deferred_branch0 += 1
    elif outcome.action == "upsert_parsed":
        summary.upserted_parsed_chunks += 1
    elif outcome.action == "delete_parsed":
        summary.deleted_parsed_chunks += 1
    elif outcome.action == "upsert_card":
        summary.upserted_property_cards += 1
    elif outcome.action == "delete_card":
        summary.deleted_property_cards += 1
    else:
        raise ValueError(f"unsupported chunk outcome: {outcome.action!r}")


def _account_failure(summary: SyncBatchSummary, seq_ids: Sequence[int], exc: Exception) -> None:
    summary.claimed_chunks += 1
    summary.folded_events += len(seq_ids)
    summary.failed_chunks += 1
    summary.errors.append(_error_text(exc))


def _bump_retry(
    conn: Connection[Any],
    seq_ids: Sequence[int],
    exc: Exception,
    max_retries: int,
) -> None:
    conn.execute(
        """
        UPDATE milvus_sync_outbox
        SET retry_count = retry_count + 1,
            last_error = %(last_error)s,
            status = CASE
                WHEN retry_count + 1 >= %(max_retries)s THEN 'failed'
                ELSE 'pending'
            END
        WHERE seq_id = ANY(%(seq_ids)s)
          AND status = 'pending'
        """,
        {
            "seq_ids": list(seq_ids),
            "last_error": _error_text(exc),
            "max_retries": max_retries,
        },
    )


def _finish_plan(conn: Connection[Any], plan: _ChunkPlan) -> None:
    if plan.action == "defer":
        return
    _mark_done(conn, plan.chunk_id, plan.max_seq, plan.seq_ids)
    if plan.chunk is not None:
        _touch_synced(conn, plan.doc_id)


def _mark_done(
    conn: Connection[Any],
    chunk_id: str,
    max_seq: int,
    seq_ids: Sequence[int],
) -> None:
    conn.execute(
        """
        UPDATE milvus_sync_outbox
        SET status = 'done',
            processed_at = NOW(),
            last_error = NULL
        WHERE chunk_id = %(chunk_id)s
          AND status = 'pending'
          AND seq_id <= %(max_seq)s
          AND seq_id = ANY(%(seq_ids)s)
        """,
        {"chunk_id": chunk_id, "max_seq": max_seq, "seq_ids": list(seq_ids)},
    )


def _touch_synced(conn: Connection[Any], doc_id: str) -> None:
    conn.execute(
        """
        UPDATE raw_documents
        SET milvus_synced_at = NOW(),
            updated_at = NOW()
        WHERE doc_id = %(doc_id)s
        """,
        {"doc_id": doc_id},
    )


def _error_text(exc: Exception) -> str:
    text = redact_secrets(f"{type(exc).__name__}: {exc}")
    if len(text) > _ERROR_LIMIT:
        return text[:_ERROR_LIMIT]
    return text


def _embed_text(chunk: ChunkDocument) -> str:
    if chunk.searchable_text.strip():
        return chunk.searchable_text
    if chunk.chunk_id.strip():
        return chunk.chunk_id
    return "_"


def _document_ready(doc: Mapping[str, Any] | None) -> bool:
    return (
        doc is not None
        and str(doc["parse_status"]) == "ready_for_index"
        and doc["is_latest_revision"] is True
    )


def _parsed_rows(
    conn: Connection[Any],
    chunk_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    block = _fetchone(
        conn,
        "SELECT * FROM parsed_blocks WHERE block_id = %(block_id)s",
        {"block_id": chunk_id},
    )
    if block is None:
        return None, None
    doc = _fetchone(
        conn,
        "SELECT * FROM raw_documents WHERE doc_id = %(doc_id)s",
        {"doc_id": block["doc_id"]},
    )
    return doc, block


def _like_prefix(prefix: str) -> str:
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"


def _fetchall(
    conn: Connection[Any],
    sql: str,
    params: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(sql, dict(params or {}))
        return [dict(row) for row in cursor.fetchall()]


def _fetchone(
    conn: Connection[Any],
    sql: str,
    params: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    rows = _fetchall(conn, sql, params)
    return rows[0] if rows else None


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry. Returns 1 when a chunk fails or the process raises."""

    parser = _parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if isinstance(args.max_chunks, bool) or args.max_chunks < 1:
        parser.error("--max-chunks must be a positive integer")
    try:
        summary = _run_cli(args)
    except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
        print(redact_secrets(f"{type(exc).__name__}: {exc}"), file=sys.stderr)
        return 1
    _emit(summary, json_mode=args.json)
    return 1 if summary.failed_chunks else 0


def _run_cli(args: argparse.Namespace) -> SyncBatchSummary:
    from polymer_kb.sync import create_index_store

    settings = get_settings()
    explicit_cli_model = (
        args.embedding_model.strip() or None
        if isinstance(args.embedding_model, str)
        else None
    )
    explicit_env_model = _explicit_env_embedding_model(settings)
    expected_for_store = explicit_cli_model or explicit_env_model
    strict_mode = bool(getattr(args, "strict_embedding_model", False))
    store = create_index_store(
        settings,
        collection_name=args.collection_name,
        database_url=args.database_url,
        expected_embedding_model=expected_for_store,
    )
    if strict_mode and hasattr(store, "strict_embedding_model"):
        store.strict_embedding_model = True
    client: DashScopeClient | None = None
    try:
        if hasattr(store, "ensure_ready"):
            store.ensure_ready()
        effective_embedding_model = resolve_embedding_model_for_store(
            store,
            settings,
            explicit_cli_model=explicit_cli_model,
            strict_mode=strict_mode,
            collection_name_hint=args.collection_name,
            context="worker",
        )
        client = DashScopeClient(
            settings.llm_cache_dir,
            api_key=settings.dashscope_api_key,
            base_url=settings.dashscope_base_url,
            tenant_prefix=getattr(settings, "llm_cache_tenant_prefix", ""),
            circuit_breaker_threshold=getattr(
                settings, "gateway_circuit_breaker_threshold", 5
            ),
            circuit_breaker_reset_s=getattr(
                settings, "gateway_circuit_breaker_reset_s", 30.0
            ),
            share_circuit_breaker=True,
        )
        worker = MilvusSyncWorker(
            args.database_url or settings.database_url,
            store,
            dashscope_embedder(client, model_id=effective_embedding_model),
            doc_ids=args.doc_id,
        )
        if args.drain:
            return worker.drain(max_chunks_per_batch=args.max_chunks)
        return worker.run_once(max_chunks=args.max_chunks)
    finally:
        if client is not None:
            client.close()
        store.close()


def _emit(summary: SyncBatchSummary, *, json_mode: bool) -> None:
    payload = summary.as_dict()
    if json_mode:
        import json

        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return
    print(
        "claimed={claimed_chunks} folded={folded_events} "
        "deferred={deferred_branch0} upserted_parsed={upserted_parsed_chunks} "
        "deleted_parsed={deleted_parsed_chunks} "
        "upserted_cards={upserted_property_cards} "
        "deleted_cards={deleted_property_cards} failed={failed_chunks}".format(**payload)
    )
    for error in payload["errors"]:
        print(error, file=sys.stderr)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polymer_kb.sync.worker",
        description="Fold milvus_sync_outbox into the hybrid index.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="process one batch")
    mode.add_argument("--drain", action="store_true", help="process until the scoped queue is idle")
    parser.add_argument("--max-chunks", type=int, default=100)
    parser.add_argument("--doc-id", action="append", default=None)
    parser.add_argument("--collection-name", default=None)
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--embedding-model", default=None)
    parser.add_argument(
        "--strict-embedding-model",
        action="store_true",
        help="fail closed when a V2 collection lacks embedding_model metadata",
    )
    parser.add_argument("--json", action="store_true")
    return parser


if __name__ == "__main__":
    sys.exit(main())
