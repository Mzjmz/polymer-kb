"""Dual-track index reconciliation (PRD §4.3).

Expected ids come from PostgreSQL: active parsed blocks, and property cards that
still have typical or nominal searchable rows. Actual ids come from the index.
``--check`` reports the drift. ``--repair`` deletes extras, upserts missings,
and checks again.
"""

from __future__ import annotations

import argparse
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
from polymer_kb.sync.property_card import ChunkDocument
from polymer_kb.sync.worker import (
    Embedder,
    attach_dense_vectors,
    dashscope_embedder,
    document_scope_clause,
    load_admissible_parsed_chunk,
    load_admissible_property_card,
    load_approved_alias_registry,
    normalize_doc_scope,
    redact_secrets,
)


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


def check_reconcile(
    conn: Connection[Any],
    index_store: VectorIndexBackend,
    *,
    doc_ids: Sequence[str] | None = None,
    doc_id_prefix: str | None = None,
) -> ReconcileReport:
    """Compare PostgreSQL's two live tracks with the index."""

    ids, prefix = normalize_doc_scope(doc_ids, doc_id_prefix)
    parsed_pairs = _expected_parsed(conn, ids, prefix)
    card_pairs = _expected_cards(conn, ids, prefix)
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
    expected_parsed = set(parsed_pairs)
    expected_cards = set(card_pairs)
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

    before = check_reconcile(
        conn,
        index_store,
        doc_ids=doc_ids,
        doc_id_prefix=doc_id_prefix,
    )
    extras = [*before.extra_parsed_chunks, *before.extra_property_cards]
    ids, prefix = normalize_doc_scope(doc_ids, doc_id_prefix)
    registry = load_approved_alias_registry(conn)
    built = _build_missing(conn, before, _expected_cards(conn, ids, prefix), registry)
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
    found = index_store.list_chunk_ids(chunk_kind=chunk_kind)
    if doc_ids is None and doc_id_prefix is None:
        return set(found)
    if not found:
        return set()
    allowed = None if doc_ids is None else set(doc_ids)
    scoped: set[str] = set()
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
    registry: dict[str, list[str]],
) -> list[ChunkDocument]:
    chunks: list[ChunkDocument] = []
    for chunk_id in report.missing_parsed_chunks:
        chunk = load_admissible_parsed_chunk(conn, chunk_id, registry)
        if chunk is not None:
            chunks.append(chunk)
    for chunk_id in report.missing_property_cards:
        pair = card_pairs.get(chunk_id)
        if pair is None:
            continue
        grade_id, doc_id = pair
        card = load_admissible_property_card(
            conn,
            grade_id=grade_id,
            doc_id=doc_id,
            alias_registry=registry,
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
    store = create_index_store(
        settings,
        collection_name=args.collection_name,
        database_url=args.database_url,
    )
    try:
        with connect(args.database_url) as conn:
            if args.check:
                return check_reconcile(conn, store, doc_ids=args.doc_id)
            return _repair_with_dashscope(conn, store, args)
    finally:
        store.close()


def _repair_with_dashscope(
    conn: Connection[Any],
    store: VectorIndexBackend,
    args: argparse.Namespace,
) -> ReconcileReport:
    settings = get_settings()
    client = DashScopeClient(
        settings.llm_cache_dir,
        api_key=settings.dashscope_api_key,
        base_url=settings.dashscope_base_url,
    )
    try:
        return repair_reconcile(
            conn,
            store,
            dashscope_embedder(client),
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
    parser.add_argument("--doc-id", action="append", default=None)
    parser.add_argument("--json", action="store_true")
    return parser


if __name__ == "__main__":
    sys.exit(main())
