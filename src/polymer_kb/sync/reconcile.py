"""Dual-track index reconciliation (PRD §4.3).

Expected ids come from PostgreSQL: active parsed blocks, and property cards that
still have typical or nominal searchable rows. Actual ids come from the index.
``--check`` reports the drift. ``--repair`` deletes extras, upserts missings,
and checks again.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.config import get_settings
from polymer_kb.db.connection import connect
from polymer_kb.ingestion.conflicts import property_card_chunk_id
from polymer_kb.sync.milvus_store import VectorIndexBackend
from polymer_kb.sync.property_card import (
    ChunkDocument,
    build_v2_parsed_chunks,
    build_v2_property_card_chunks,
)
from polymer_kb.sync.worker import (
    Embedder,
    _explicit_env_embedding_model,
    _is_v2_store,
    attach_dense_vectors,
    dashscope_embedder,
    document_scope_clause,
    load_admissible_parsed_chunk,
    load_admissible_property_card,
    load_approved_alias_registry,
    normalize_doc_scope,
    redact_secrets,
    resolve_embedding_model_for_store,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ReconcileReport:
    """Per-track expected, actual, missing, and extra chunk ids."""

    expected_parsed_chunks: int
    actual_parsed_chunks: int
    missing_parsed_chunks: list[str]
    extra_parsed_chunks: list[str]
    expected_property_cards: int
    actual_property_cards: int
    missing_property_cards: list[str]
    extra_property_cards: list[str]
    repaired_upserts: int = 0
    repaired_deletes: int = 0

    @property
    def total_diff(self) -> int:
        return (
            len(self.missing_parsed_chunks)
            + len(self.extra_parsed_chunks)
            + len(self.missing_property_cards)
            + len(self.extra_property_cards)
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "expected_parsed_chunks": self.expected_parsed_chunks,
            "actual_parsed_chunks": self.actual_parsed_chunks,
            "missing_parsed_chunks": list(self.missing_parsed_chunks),
            "extra_parsed_chunks": list(self.extra_parsed_chunks),
            "expected_property_cards": self.expected_property_cards,
            "actual_property_cards": self.actual_property_cards,
            "missing_property_cards": list(self.missing_property_cards),
            "extra_property_cards": list(self.extra_property_cards),
            "repaired_upserts": self.repaired_upserts,
            "repaired_deletes": self.repaired_deletes,
            "total_diff": self.total_diff,
        }


def _get_scoped_alias_registry(
    conn: Connection[Any],
    scope_tag: str | None,
    cache: dict[str, dict[str, list[str]]],
) -> dict[str, list[str]]:
    normalized = str(scope_tag or "public")
    cached = cache.get(normalized)
    if cached is not None:
        return cached
    loaded = load_approved_alias_registry(conn, scope_tag=normalized)
    cache[normalized] = loaded
    return loaded


def check_reconcile(
    conn: Connection[Any],
    index_store: VectorIndexBackend,
    *,
    doc_ids: Sequence[str] | None = None,
    doc_id_prefix: str | None = None,
) -> ReconcileReport:
    """Compare PostgreSQL's two live tracks with the index (V1 or V2 aware)."""

    ids, prefix = normalize_doc_scope(doc_ids, doc_id_prefix)
    if _is_v2_store(index_store):
        scope_cache: dict[str, dict[str, list[str]]] = {}
        expected_parsed = set(
            _expected_parsed_v2(conn, ids, prefix, None, scope_registry_cache=scope_cache)
        )
        expected_cards = set(
            _expected_cards_v2(conn, ids, prefix, None, scope_registry_cache=scope_cache)
        )
    else:
        expected_parsed = set(_expected_parsed(conn, ids, prefix))
        expected_cards = set(_expected_cards(conn, ids, prefix))
    actual_parsed = _actual_ids(
        index_store,
        chunk_kind="parsed_chunk",
        doc_ids=ids,
        doc_id_prefix=prefix,
    )
    actual_cards = _actual_ids(
        index_store,
        chunk_kind="property_card",
        doc_ids=ids,
        doc_id_prefix=prefix,
    )
    return ReconcileReport(
        expected_parsed_chunks=len(expected_parsed),
        actual_parsed_chunks=len(actual_parsed),
        missing_parsed_chunks=sorted(expected_parsed - actual_parsed),
        extra_parsed_chunks=sorted(actual_parsed - expected_parsed),
        expected_property_cards=len(expected_cards),
        actual_property_cards=len(actual_cards),
        missing_property_cards=sorted(expected_cards - actual_cards),
        extra_property_cards=sorted(actual_cards - expected_cards),
    )


def repair_reconcile(
    conn: Connection[Any],
    index_store: VectorIndexBackend,
    embed_fn: Embedder,
    *,
    doc_ids: Sequence[str] | None = None,
    doc_id_prefix: str | None = None,
    embed_batch_size: int = 10,
) -> ReconcileReport:
    """Delete extras, upsert missings, and return the post-repair report."""

    ids, prefix = normalize_doc_scope(doc_ids, doc_id_prefix)
    scope_cache: dict[str, dict[str, list[str]]] = {}
    if _is_v2_store(index_store):
        expected_parsed_map = _expected_parsed_v2(
            conn,
            ids,
            prefix,
            None,
            scope_registry_cache=scope_cache,
        )
        expected_cards_map = _expected_cards_v2(
            conn,
            ids,
            prefix,
            None,
            scope_registry_cache=scope_cache,
        )
        actual_parsed = _actual_ids(
            index_store,
            chunk_kind="parsed_chunk",
            doc_ids=ids,
            doc_id_prefix=prefix,
        )
        actual_cards = _actual_ids(
            index_store,
            chunk_kind="property_card",
            doc_ids=ids,
            doc_id_prefix=prefix,
        )
        missing_parsed = sorted(set(expected_parsed_map) - actual_parsed)
        extra_parsed = sorted(actual_parsed - set(expected_parsed_map))
        missing_cards = sorted(set(expected_cards_map) - actual_cards)
        extra_cards = sorted(actual_cards - set(expected_cards_map))
        extras = [*extra_parsed, *extra_cards]
        built = [
            *(expected_parsed_map[cid] for cid in missing_parsed),
            *(expected_cards_map[cid] for cid in missing_cards),
        ]
    else:
        before = check_reconcile(
            conn,
            index_store,
            doc_ids=doc_ids,
            doc_id_prefix=doc_id_prefix,
        )
        extras = [*before.extra_parsed_chunks, *before.extra_property_cards]
        built = _build_missing(
            conn,
            before,
            _expected_cards(conn, ids, prefix),
            None,
            scope_registry_cache=scope_cache,
        )
    embedded = attach_dense_vectors(embed_fn, built, batch_size=embed_batch_size)
    if extras:
        index_store.delete_chunks(extras)
    if embedded:
        index_store.upsert_chunks(embedded)
    after = check_reconcile(
        conn,
        index_store,
        doc_ids=doc_ids,
        doc_id_prefix=doc_id_prefix,
    )
    return replace(
        after,
        repaired_upserts=len(embedded),
        repaired_deletes=len(extras),
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry. ``--check`` returns 2 on drift. ``--repair`` returns 1 on error."""

    parser = _parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        report = _run_cli(args)
    except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
        print(redact_secrets(f"{type(exc).__name__}: {exc}"), file=sys.stderr)
        return 1
    _emit(report, json_mode=args.json)
    if args.repair:
        return 0 if report.total_diff == 0 else 1
    return 0 if report.total_diff == 0 else 2


def _expected_parsed(
    conn: Connection[Any],
    doc_ids: tuple[str, ...] | None,
    doc_id_prefix: str | None,
) -> dict[str, str]:
    scope_sql, scope_params = document_scope_clause(doc_ids, doc_id_prefix, "rd.doc_id")
    rows = _fetchall(
        conn,
        f"""
        SELECT pb.block_id, rd.doc_id
        FROM parsed_blocks pb
        JOIN raw_documents rd ON rd.doc_id = pb.doc_id
        WHERE rd.parse_status = 'ready_for_index'
          AND rd.is_latest_revision IS TRUE
          AND pb.is_active_parse IS TRUE
          {scope_sql}
        ORDER BY pb.block_id
        """,
        scope_params,
    )
    return {str(row["block_id"]): str(row["doc_id"]) for row in rows}


def _expected_parsed_v2(
    conn: Connection[Any],
    doc_ids: tuple[str, ...] | None,
    doc_id_prefix: str | None,
    registry: dict[str, list[str]] | None = None,
    *,
    scope_registry_cache: dict[str, dict[str, list[str]]] | None = None,
) -> dict[str, ChunkDocument]:
    scope_sql, scope_params = document_scope_clause(doc_ids, doc_id_prefix, "rd.doc_id")
    rows = _fetchall(
        conn,
        f"""
        SELECT pb.*,
               rd.doc_type AS doc_type,
               rd.polymer_family AS polymer_family,
               rd.manufacturer AS manufacturer,
               rd.scope_tag AS scope_tag,
               rd.file_name AS file_name
        FROM parsed_blocks pb
        JOIN raw_documents rd ON rd.doc_id = pb.doc_id
        WHERE rd.parse_status = 'ready_for_index'
          AND rd.is_latest_revision IS TRUE
          AND pb.is_active_parse IS TRUE
          {scope_sql}
        ORDER BY pb.block_id
        """,
        scope_params,
    )
    cache = scope_registry_cache if scope_registry_cache is not None else {}
    expected: dict[str, ChunkDocument] = {}
    for row in rows:
        effective_registry = (
            registry
            if registry is not None
            else _get_scoped_alias_registry(conn, row.get("scope_tag"), cache)
        )
        for chunk in build_v2_parsed_chunks(row, row, alias_registry=effective_registry):
            expected[chunk.chunk_id] = chunk
    return expected


def _expected_cards_v2(
    conn: Connection[Any],
    doc_ids: tuple[str, ...] | None,
    doc_id_prefix: str | None,
    registry: dict[str, list[str]] | None = None,
    *,
    scope_registry_cache: dict[str, dict[str, list[str]]] | None = None,
) -> dict[str, ChunkDocument]:
    scope_sql, scope_params = document_scope_clause(doc_ids, doc_id_prefix, "rd.doc_id")
    rows = _fetchall(
        conn,
        f"""
        SELECT v.*,
               rd.doc_type AS _rd_doc_type,
               rd.scope_tag AS _rd_scope_tag,
               mg.canonical_grade AS _mg_canonical_grade,
               mg.polymer_family AS _mg_polymer_family,
               mg.manufacturer AS _mg_manufacturer
        FROM v_searchable_properties v
        JOIN raw_documents rd ON rd.doc_id = v.doc_id
        JOIN material_grades mg ON mg.grade_id = v.grade_id
        WHERE rd.parse_status = 'ready_for_index'
          AND rd.is_latest_revision IS TRUE
          AND v.value_role IN ('typical', 'nominal')
          {scope_sql}
        ORDER BY v.grade_id, v.doc_id, v.prop_id
        """,
        scope_params,
    )
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        key = (str(row["grade_id"]), str(row["doc_id"]))
        grouped.setdefault(key, []).append(row)
    cache = scope_registry_cache if scope_registry_cache is not None else {}
    expected: dict[str, ChunkDocument] = {}
    for (grade_id, doc_id), group_rows in grouped.items():
        first = group_rows[0]
        doc_scope = str(first["_rd_scope_tag"] or "public")
        effective_registry = (
            registry
            if registry is not None
            else _get_scoped_alias_registry(conn, doc_scope, cache)
        )
        manufacturer = first["_mg_manufacturer"]
        cards = build_v2_property_card_chunks(
            group_rows,
            grade_id=grade_id,
            doc_id=doc_id,
            canonical_grade=str(first["_mg_canonical_grade"]),
            doc_type=str(first["_rd_doc_type"]),
            polymer_family=str(first["_mg_polymer_family"]),
            scope_tag=doc_scope,
            alias_registry=effective_registry,
            manufacturer=None if manufacturer is None else str(manufacturer),
        )
        for card in cards:
            expected[card.chunk_id] = card
    return expected


def _expected_cards(
    conn: Connection[Any],
    doc_ids: tuple[str, ...] | None,
    doc_id_prefix: str | None,
) -> dict[str, tuple[str, str]]:
    scope_sql, scope_params = document_scope_clause(doc_ids, doc_id_prefix, "rd.doc_id")
    rows = _fetchall(
        conn,
        f"""
        SELECT DISTINCT v.grade_id, v.doc_id
        FROM v_searchable_properties v
        JOIN raw_documents rd ON rd.doc_id = v.doc_id
        WHERE rd.parse_status = 'ready_for_index'
          AND rd.is_latest_revision IS TRUE
          AND v.value_role IN ('typical', 'nominal')
          {scope_sql}
        ORDER BY v.grade_id, v.doc_id
        """,
        scope_params,
    )
    pairs: dict[str, tuple[str, str]] = {}
    for row in rows:
        grade_id = str(row["grade_id"])
        doc_id = str(row["doc_id"])
        pairs[property_card_chunk_id(grade_id, doc_id)] = (grade_id, doc_id)
    return pairs


def _actual_ids(
    index_store: VectorIndexBackend,
    *,
    chunk_kind: str,
    doc_ids: tuple[str, ...] | None,
    doc_id_prefix: str | None,
) -> set[str]:
    if doc_ids is None and doc_id_prefix is None:
        return set(index_store.list_chunk_ids(chunk_kind=chunk_kind))
    meta_fn = getattr(index_store, "list_chunk_metadata", None)
    if callable(meta_fn):
        rows = meta_fn(
            chunk_kind=chunk_kind,
            doc_ids=doc_ids,
            doc_id_prefix=doc_id_prefix,
        )
        allowed = None if doc_ids is None else set(doc_ids)
        scoped: set[str] = set()
        for row in rows:
            did = str(row.get("doc_id") or "")
            cid = str(row.get("chunk_id") or "")
            if not cid:
                continue
            if allowed is not None and did not in allowed:
                continue
            if doc_id_prefix is not None and not did.startswith(doc_id_prefix):
                continue
            scoped.add(cid)
        return scoped
    client = getattr(index_store, "client", None)
    collection_name = getattr(index_store, "collection_name", None)
    if client is not None and isinstance(collection_name, str) and collection_name:
        if hasattr(index_store, "ensure_ready"):
            index_store.ensure_ready()
        parts: list[str] = []
        if chunk_kind:
            escaped_kind = chunk_kind.replace("\\", "\\\\").replace('"', '\\"')
            parts.append(f'chunk_kind == "{escaped_kind}"')
        if doc_ids is not None:
            allowed_list = sorted({str(d) for d in doc_ids if d})
            if not allowed_list:
                return set()
            rendered = ", ".join(
                '"' + d.replace("\\", "\\\\").replace('"', '\\"') + '"' for d in allowed_list
            )
            parts.append(f"doc_id in [{rendered}]")
        if doc_id_prefix is not None and doc_id_prefix:
            escaped_prefix = doc_id_prefix.replace("\\", "\\\\").replace('"', '\\"')
            parts.append(f'doc_id like "{escaped_prefix}%"')
        expr = " and ".join(parts) if parts else 'chunk_id != ""'
        allowed = None if doc_ids is None else set(doc_ids)
        scoped = set()
        iterator = client.query_iterator(
            collection_name=collection_name,
            batch_size=1000,
            filter=expr,
            output_fields=["chunk_id", "doc_id"],
            consistency_level="Strong",
        )
        try:
            while True:
                page = iterator.next()
                if not page:
                    break
                for row in page:
                    cid = str(row.get("chunk_id") or "")
                    did = str(row.get("doc_id") or "")
                    if not cid:
                        continue
                    if allowed is not None and did not in allowed:
                        continue
                    if doc_id_prefix is not None and not did.startswith(doc_id_prefix):
                        continue
                    scoped.add(cid)
        finally:
            iterator.close()
        return scoped
    found = index_store.list_chunk_ids(chunk_kind=chunk_kind)
    if not found:
        return set()
    allowed = None if doc_ids is None else set(doc_ids)
    scoped = set()
    for chunk in index_store.get_chunks(found):
        if allowed is not None and chunk.doc_id not in allowed:
            continue
        if doc_id_prefix is not None and not chunk.doc_id.startswith(doc_id_prefix):
            continue
        scoped.add(chunk.chunk_id)
    return scoped


def _build_missing(
    conn: Connection[Any],
    report: ReconcileReport,
    card_pairs: dict[str, tuple[str, str]],
    registry: dict[str, list[str]] | None = None,
    *,
    scope_registry_cache: dict[str, dict[str, list[str]]] | None = None,
) -> list[ChunkDocument]:
    cache = scope_registry_cache if scope_registry_cache is not None else {}
    block_scopes: dict[str, str] = {}
    doc_scopes: dict[str, str] = {}
    if registry is None and report.missing_parsed_chunks:
        scope_rows = _fetchall(
            conn,
            """
            SELECT pb.block_id, rd.scope_tag
            FROM parsed_blocks pb
            JOIN raw_documents rd ON rd.doc_id = pb.doc_id
            WHERE pb.block_id = ANY(%(block_ids)s)
            """,
            {"block_ids": list(report.missing_parsed_chunks)},
        )
        for row in scope_rows:
            block_scopes[str(row["block_id"])] = str(row.get("scope_tag") or "public")
    if registry is None and report.missing_property_cards:
        missing_doc_ids = sorted(
            {
                card_pairs[cid][1]
                for cid in report.missing_property_cards
                if cid in card_pairs
            }
        )
        if missing_doc_ids:
            doc_rows = _fetchall(
                conn,
                """
                SELECT doc_id, scope_tag
                FROM raw_documents
                WHERE doc_id = ANY(%(doc_ids)s)
                """,
                {"doc_ids": missing_doc_ids},
            )
            for row in doc_rows:
                doc_scopes[str(row["doc_id"])] = str(row.get("scope_tag") or "public")

    chunks: list[ChunkDocument] = []
    for chunk_id in report.missing_parsed_chunks:
        effective_registry = (
            registry
            if registry is not None
            else _get_scoped_alias_registry(conn, block_scopes.get(chunk_id), cache)
        )
        chunk = load_admissible_parsed_chunk(conn, chunk_id, effective_registry)
        if chunk is not None:
            chunks.append(chunk)
    for chunk_id in report.missing_property_cards:
        pair = card_pairs.get(chunk_id)
        if pair is None:
            continue
        grade_id, doc_id = pair
        effective_registry = (
            registry
            if registry is not None
            else _get_scoped_alias_registry(conn, doc_scopes.get(doc_id), cache)
        )
        card = load_admissible_property_card(
            conn,
            grade_id=grade_id,
            doc_id=doc_id,
            alias_registry=effective_registry,
        )
        if card is not None:
            chunks.append(card)
    return chunks


def _fetchall(
    conn: Connection[Any],
    sql: str,
    params: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(sql, params or {})
        return [dict(row) for row in cursor.fetchall()]


def _run_cli(args: argparse.Namespace) -> ReconcileReport:
    from polymer_kb.sync import create_index_store

    settings = get_settings()
    explicit_cli_model = (
        args.embedding_model.strip() or None
        if isinstance(args.embedding_model, str)
        else None
    )
    explicit_env_model = _explicit_env_embedding_model(settings)
    expected_for_store = explicit_cli_model or explicit_env_model
    store = create_index_store(
        settings,
        collection_name=args.collection_name,
        database_url=args.database_url,
        expected_embedding_model=expected_for_store,
    )
    try:
        with connect(args.database_url) as conn:
            if args.check:
                return check_reconcile(conn, store, doc_ids=args.doc_id)
            return _repair_with_dashscope(
                conn,
                store,
                args,
                embedding_model=explicit_cli_model,
            )
    finally:
        store.close()


def _repair_with_dashscope(
    conn: Connection[Any],
    store: VectorIndexBackend,
    args: argparse.Namespace,
    *,
    embedding_model: str | None = None,
) -> ReconcileReport:
    settings = get_settings()
    strict_mode = bool(getattr(args, "strict_embedding_model", False))
    if strict_mode and hasattr(store, "strict_embedding_model"):
        store.strict_embedding_model = True
    if hasattr(store, "ensure_ready"):
        store.ensure_ready()
    resolved_embedding_model = resolve_embedding_model_for_store(
        store,
        settings,
        explicit_cli_model=embedding_model,
        strict_mode=strict_mode,
        collection_name_hint=getattr(args, "collection_name", None),
        context="reconcile repair",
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
    try:
        return repair_reconcile(
            conn,
            store,
            dashscope_embedder(client, model_id=resolved_embedding_model),
            doc_ids=args.doc_id,
        )
    finally:
        client.close()


def _emit(report: ReconcileReport, *, json_mode: bool) -> None:
    payload = report.as_dict()
    if json_mode:
        import json

        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return
    print(
        "parsed expected={expected_parsed_chunks} actual={actual_parsed_chunks} "
        "missing={missing_parsed} extra={extra_parsed} "
        "cards expected={expected_property_cards} actual={actual_property_cards} "
        "missing={missing_cards} extra={extra_cards} "
        "repaired_upserts={repaired_upserts} repaired_deletes={repaired_deletes} "
        "total_diff={total_diff}".format(
            missing_parsed=len(payload["missing_parsed_chunks"]),
            extra_parsed=len(payload["extra_parsed_chunks"]),
            missing_cards=len(payload["missing_property_cards"]),
            extra_cards=len(payload["extra_property_cards"]),
            **payload,
        )
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polymer_kb.sync.reconcile",
        description="Compare PostgreSQL with the hybrid index and optionally repair it.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="report drift; exit 2 when it is non-zero")
    mode.add_argument("--repair", action="store_true", help="delete extras, upsert missings, and recheck")
    parser.add_argument("--collection-name", default=None)
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--embedding-model", default=None)
    parser.add_argument(
        "--strict-embedding-model",
        action="store_true",
        help="fail closed when repairing a V2 collection lacking embedding_model metadata",
    )
    parser.add_argument("--doc-id", action="append", default=None)
    parser.add_argument("--json", action="store_true")
    return parser


if __name__ == "__main__":
    sys.exit(main())
