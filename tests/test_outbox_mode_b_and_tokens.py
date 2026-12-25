"""S3-02: dual-track outbox worker, reconcile, exact tokens, and scope filters.

Live Milvus and PostgreSQL are used, but every row and chunk is prefixed
``s302-`` and the index collection is ``s302_test_chunks``. The two real papers
already stored in PostgreSQL are snapshotted and must stay unchanged.
"""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from polymer_kb.clients.dashscope import EmbeddingResponse
from polymer_kb.config import get_settings
from polymer_kb.db.connection import connect
from polymer_kb.domain.identity import extract_exact_tokens
from polymer_kb.ingestion.conflicts import (
    enqueue_property_card_outbox,
    property_card_chunk_id,
    supersede_document_revision,
)
from polymer_kb.ingestion.review_cli import reject_property
from polymer_kb.sync.filter_builder import MilvusFilterBuilder, RetrievalFilter
from polymer_kb.sync.milvus_store import MilvusIndexStore
from polymer_kb.sync.pg_fallback import PgLocalFallbackStore
from polymer_kb.sync.property_card import ChunkDocument, build_parsed_chunk
from polymer_kb.sync.reconcile import (
    check_reconcile,
    repair_reconcile,
)
from polymer_kb.sync.reconcile import main as reconcile_main
from polymer_kb.sync.worker import (
    MilvusSyncWorker,
    dashscope_embedder,
    load_approved_alias_registry,
)
from polymer_kb.sync.worker import main as worker_main

_ROOT = Path(__file__).resolve().parents[1]
_COLLECTION = "s302_test_chunks"
_REAL_DOCS = ("doc_44f9075302d6", "doc_366c0edd881c")
_PREFIX = "s302-"


def hash_embed(texts: Sequence[str]) -> list[list[float]]:
    """Deterministic 1024-d vectors. This never calls DashScope."""

    vectors: list[list[float]] = []
    for text in texts:
        block = hashlib.sha256(text.encode("utf-8")).digest()
        raw = bytearray()
        while len(raw) < 1024 * 4:
            raw.extend(block)
            block = hashlib.sha256(block).digest()
        values: list[float] = []
        for index in range(1024):
            chunk = bytes(raw[index * 4 : (index + 1) * 4])
            number = int.from_bytes(chunk, "little") / 4294967295
            values.append(number * 2 - 1)
        norm = math.sqrt(sum(value * value for value in values)) or 1.0
        vectors.append([value / norm for value in values])
    return vectors


class _Recording:
    """Counts index writes while still applying them to the inner store."""

    def __init__(self, inner: MilvusIndexStore) -> None:
        self.inner = inner
        self.deleted: list[str] = []
        self.upserted: list[str] = []

    def delete_chunks(self, chunk_ids: Sequence[str]) -> None:
        self.deleted.extend(chunk_ids)
        self.inner.delete_chunks(chunk_ids)

    def upsert_chunks(self, chunks: Sequence[ChunkDocument]) -> None:
        self.upserted.extend(chunk.chunk_id for chunk in chunks)
        self.inner.upsert_chunks(chunks)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _worker(
    store: Any,
    embed: Any = None,
    **kwargs: Any,
) -> MilvusSyncWorker:
    kwargs.setdefault("doc_id_prefix", _PREFIX)
    return MilvusSyncWorker(
        get_settings().database_url,
        store,
        hash_embed if embed is None else embed,
        **kwargs,
    )


def _insert_doc(
    conn: Any,
    doc_id: str,
    *,
    status: str = "ready_for_index",
    latest: bool = True,
    doc_type: str = "PAPER",
    family: str = "PA66",
    group: str | None = None,
    revision: str = "v1",
    scope: str = "public",
) -> None:
    conn.execute(
        """
        INSERT INTO raw_documents (
            doc_id, sha256, revision_group_key, doc_revision, is_latest_revision,
            doc_type, polymer_family, manufacturer, scope_tag, parse_status
        ) VALUES (
            %(doc_id)s, %(sha)s, %(group)s, %(revision)s, %(latest)s,
            %(doc_type)s, %(family)s, 's302-lab', %(scope)s, %(status)s
        )
        """,
        {
            "doc_id": doc_id,
            "sha": _sha("doc:" + doc_id),
            "group": group or f"{doc_id}-group",
            "revision": revision,
            "latest": latest,
            "doc_type": doc_type,
            "family": family,
            "scope": scope,
            "status": status,
        },
    )


def _insert_block(
    conn: Any,
    block_id: str,
    doc_id: str,
    *,
    block_type: str = "text",
    text: str = "paper prose",
    footnote: str | None = None,
    page: int = 1,
    order: int = 0,
    active: bool = True,
) -> None:
    grid = None
    if block_type == "table":
        grid = Jsonb(
            {
                "has_valid_header": True,
                "header_row_count": 1,
                "cells": [[{"text": "Property"}, {"text": "Value"}]],
            }
        )
    conn.execute(
        """
        INSERT INTO parsed_blocks (
            block_id, doc_id, parser_run_id, is_active_parse, page_no,
            reading_order_idx, block_type, section_path, content_text,
            table_grid_json, linked_footnote_text, content_hash
        ) VALUES (
            %(block_id)s, %(doc_id)s, 's302', %(active)s, %(page)s,
            %(order)s, %(block_type)s, 'Body', %(text)s,
            %(grid)s, %(footnote)s, %(content_hash)s
        )
        """,
        {
            "block_id": block_id,
            "doc_id": doc_id,
            "active": active,
            "page": page,
            "order": order,
            "block_type": block_type,
            "text": text,
            "grid": grid,
            "footnote": footnote,
            "content_hash": _sha("block:" + block_id),
        },
    )


def _enqueue_parsed(conn: Any, block_id: str, doc_id: str, op_type: str = "UPSERT") -> int:
    row = conn.execute(
        """
        INSERT INTO milvus_sync_outbox (chunk_id, chunk_kind, doc_id, op_type)
        VALUES (%s, 'parsed_chunk', %s, %s)
        RETURNING seq_id
        """,
        (block_id, doc_id, op_type),
    ).fetchone()
    assert row is not None
    return int(row[0])


def _insert_grade(conn: Any, grade_id: str, canonical: str) -> None:
    conn.execute(
        """
        INSERT INTO material_grades (
            grade_id, canonical_grade, polymer_family, manufacturer
        ) VALUES (%s, %s, 'PA66', 's302-DuPont')
        """,
        (grade_id, canonical),
    )


def _insert_alias(
    conn: Any,
    grade_id: str,
    alias: str,
    *,
    approved: bool,
    scope_tag: str = "public",
) -> None:
    has_scope_row = conn.execute(
        """
        SELECT EXISTS (
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = ANY(current_schemas(false))
              AND table_name = 'entity_aliases'
              AND column_name = 'scope_tag'
        )
        """
    ).fetchone()
    if has_scope_row and bool(has_scope_row[0]):
        conn.execute(
            """
            INSERT INTO entity_aliases (
                grade_id, alias_text, alias_normalized, alias_type, approved, scope_tag
            ) VALUES (%s, %s, %s, 'grade_alias', %s, %s)
            """,
            (grade_id, alias, alias.upper(), approved, scope_tag),
        )
        return
    conn.execute(
        """
        INSERT INTO entity_aliases (
            grade_id, alias_text, alias_normalized, alias_type, approved
        ) VALUES (%s, %s, %s, 'grade_alias', %s)
        """,
        (grade_id, alias, alias.upper(), approved),
    )


def _insert_property(
    conn: Any,
    *,
    prop_id: str,
    doc_id: str,
    block_id: str,
    grade_id: str,
    role: str = "typical",
    status: str = "auto_approved",
    group_id: str | None = None,
    raw: str = "185",
    si: float = 185.0,
    verifier_passed: bool | None = None,
) -> None:
    trust = "expert_verified" if status == "approved" else "model_extracted"
    report = None if verifier_passed is None else Jsonb({"passed": verifier_passed})
    conn.execute(
        """
        INSERT INTO material_properties (
            prop_id, doc_id, block_id, grade_id,
            property_category, property_name_std, property_name_raw,
            value_role, raw_value_str, raw_unit, value_relation,
            si_lower, si_lower_inclusive, si_upper, si_upper_inclusive,
            is_approximate, si_unit,
            test_standard_raw, test_standard_family, specimen_code,
            condition_state, condition_temp_c, condition_humidity_pct,
            condition_load_mpa, condition_thickness_mm, condition_frequency_hz,
            evidence_quote, evidence_page,
            trust_level, review_status, conflict_group_id, is_latest_revision,
            verifier_report_json
        ) VALUES (
            %(prop_id)s, %(doc_id)s, %(block_id)s, %(grade_id)s,
            'Mechanical', 'tensile_strength', 'Tensile Strength',
            %(role)s, %(raw)s, 'MPa', 'exact',
            %(si)s, TRUE, %(si)s, TRUE,
            FALSE, 'MPa',
            'ISO 527-2', 'ISO 527', '1A',
            'dry', 23, 50, 1.8, 4, 50,
            %(quote)s, 3,
            %(trust)s, %(status)s, %(group_id)s, TRUE,
            %(report)s
        )
        """,
        {
            "prop_id": prop_id,
            "doc_id": doc_id,
            "block_id": block_id,
            "grade_id": grade_id,
            "role": role,
            "raw": raw,
            "quote": raw,
            "si": si,
            "trust": trust,
            "status": status,
            "group_id": group_id,
            "report": report,
        },
    )


def _outbox(conn: Any, doc_id: str) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """
            SELECT seq_id, chunk_id, chunk_kind, op_type, status, retry_count,
                   last_error, processed_at
            FROM milvus_sync_outbox
            WHERE doc_id = %s
            ORDER BY seq_id
            """,
            (doc_id,),
        )
        return [dict(row) for row in cursor.fetchall()]


def _doc_fields(doc_id: str, *, doc_type: str = "PAPER", scope: str = "public") -> dict[str, str]:
    return {
        "doc_id": doc_id,
        "doc_type": doc_type,
        "polymer_family": "PA66",
        "scope_tag": scope,
    }


def _with_vector(chunk: ChunkDocument) -> ChunkDocument:
    text = chunk.searchable_text if chunk.searchable_text.strip() else chunk.chunk_id
    return replace(chunk, dense_vector=hash_embed([text])[0])


def _parsed(block_id: str, doc_id: str, text: str, **overrides: Any) -> ChunkDocument:
    block: dict[str, Any] = {
        "block_id": block_id,
        "block_type": "text",
        "page_no": 1,
        "content_text": text,
        "section_path": "Body",
        "bbox": [],
    }
    block.update(overrides)
    return build_parsed_chunk(block, _doc_fields(doc_id))


def _real_snapshot() -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    doc_columns = (
        "doc_id",
        "parse_status",
        "is_latest_revision",
        "sha256",
        "milvus_synced_at",
    )
    event_columns = (
        "seq_id",
        "doc_id",
        "chunk_id",
        "chunk_kind",
        "op_type",
        "status",
        "retry_count",
        "last_error",
        "processed_at",
    )
    with connect() as conn, conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            f"""
            SELECT {", ".join(doc_columns)}
            FROM raw_documents
            WHERE doc_id = ANY(%s)
            ORDER BY doc_id
            """,
            (list(_REAL_DOCS),),
        )
        docs = [tuple(row[column] for column in doc_columns) for row in cursor.fetchall()]
        cursor.execute(
            f"""
            SELECT {", ".join(event_columns)}
            FROM milvus_sync_outbox
            WHERE doc_id = ANY(%s)
            ORDER BY seq_id
            """,
            (list(_REAL_DOCS),),
        )
        events = [tuple(row[column] for column in event_columns) for row in cursor.fetchall()]
    return tuple(docs), tuple(events)


def _purge_pg() -> None:
    statements = (
        """
        DELETE FROM review_queue
        WHERE doc_id LIKE 's302-%'
           OR COALESCE(prop_id, '') LIKE 's302-%'
           OR COALESCE(block_id, '') LIKE 's302-%'
        """,
        """
        DELETE FROM milvus_sync_outbox
        WHERE doc_id LIKE 's302-%'
           OR chunk_id LIKE 's302-%'
           OR chunk_id LIKE 'card_s302-%'
        """,
        """
        DELETE FROM material_properties
        WHERE doc_id LIKE 's302-%'
           OR prop_id LIKE 's302-%'
           OR grade_id LIKE 's302-%'
           OR block_id LIKE 's302-%'
        """,
        """
        DELETE FROM parsed_blocks
        WHERE doc_id LIKE 's302-%' OR block_id LIKE 's302-%'
        """,
        """
        DELETE FROM entity_relations
        WHERE COALESCE(doc_id, '') LIKE 's302-%'
           OR source_grade_id LIKE 's302-%'
           OR target_grade_id LIKE 's302-%'
        """,
        """
        DELETE FROM entity_aliases
        WHERE grade_id LIKE 's302-%'
           OR alias_text LIKE 's302-%'
           OR alias_normalized LIKE 'S302-%'
        """,
        """
        DELETE FROM raw_documents
        WHERE doc_id LIKE 's302-%' OR revision_group_key LIKE 's302-%'
        """,
        """
        DELETE FROM material_grades
        WHERE grade_id LIKE 's302-%' OR canonical_grade LIKE 's302-%'
        """,
    )
    with connect() as conn:
        for statement in statements:
            conn.execute(statement)
        exists = conn.execute("SELECT to_regclass('public.pg_fallback_chunks')").fetchone()
        if exists is not None and exists[0] is not None:
            conn.execute(
                """
                DELETE FROM pg_fallback_chunks
                WHERE starts_with(doc_id, 's302-')
                   OR starts_with(chunk_id, 's302-')
                   OR starts_with(block_id, 's302-')
                   OR starts_with(chunk_id, 'card_s302-')
                   OR starts_with(scope_tag, 's302-')
                """
            )
        conn.commit()


def _residue() -> dict[str, int]:
    checks = {
        "docs": """
            SELECT COUNT(*) FROM raw_documents
            WHERE doc_id LIKE 's302-%' OR revision_group_key LIKE 's302-%'
        """,
        "blocks": """
            SELECT COUNT(*) FROM parsed_blocks
            WHERE doc_id LIKE 's302-%' OR block_id LIKE 's302-%'
        """,
        "props": """
            SELECT COUNT(*) FROM material_properties
            WHERE doc_id LIKE 's302-%' OR prop_id LIKE 's302-%'
               OR grade_id LIKE 's302-%' OR block_id LIKE 's302-%'
        """,
        "queue": """
            SELECT COUNT(*) FROM review_queue
            WHERE doc_id LIKE 's302-%'
               OR COALESCE(prop_id, '') LIKE 's302-%'
               OR COALESCE(block_id, '') LIKE 's302-%'
        """,
        "outbox": """
            SELECT COUNT(*) FROM milvus_sync_outbox
            WHERE doc_id LIKE 's302-%'
               OR chunk_id LIKE 's302-%'
               OR chunk_id LIKE 'card_s302-%'
        """,
        "grades": """
            SELECT COUNT(*) FROM material_grades
            WHERE grade_id LIKE 's302-%' OR canonical_grade LIKE 's302-%'
        """,
        "aliases": """
            SELECT COUNT(*) FROM entity_aliases
            WHERE grade_id LIKE 's302-%'
               OR alias_text LIKE 's302-%'
               OR alias_normalized LIKE 'S302-%'
        """,
        "relations": """
            SELECT COUNT(*) FROM entity_relations
            WHERE COALESCE(doc_id, '') LIKE 's302-%'
               OR source_grade_id LIKE 's302-%'
               OR target_grade_id LIKE 's302-%'
        """,
    }
    leftover: dict[str, int] = {}
    with connect() as conn:
        for name, sql in checks.items():
            count = int(conn.execute(sql).fetchone()[0])
            if count:
                leftover[name] = count
        exists = conn.execute("SELECT to_regclass('public.pg_fallback_chunks')").fetchone()
        if exists is not None and exists[0] is not None:
            count = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM pg_fallback_chunks
                    WHERE starts_with(doc_id, 's302-')
                       OR starts_with(chunk_id, 's302-')
                       OR starts_with(block_id, 's302-')
                       OR starts_with(chunk_id, 'card_s302-')
                       OR starts_with(scope_tag, 's302-')
                    """
                ).fetchone()[0]
            )
            if count:
                leftover["fallback"] = count
    return leftover


def _wipe_milvus(store: MilvusIndexStore) -> None:
    if not store.client.has_collection(_COLLECTION):
        return
    ids: list[str] = []
    for kind in ("parsed_chunk", "property_card"):
        ids.extend(store.list_chunk_ids(chunk_kind=kind))
    unique = sorted(set(ids))
    if unique:
        store.delete_chunks(unique)


@pytest.fixture(scope="module", autouse=True)
def milvus_store() -> Iterator[MilvusIndexStore]:
    store = MilvusIndexStore(uri=get_settings().milvus_uri, collection_name=_COLLECTION)
    try:
        if store.client.has_collection(_COLLECTION):
            store.client.drop_collection(_COLLECTION)
        store.ensure_ready()
        yield store
    finally:
        remaining: list[str] = []
        try:
            if store.collection_name == _COLLECTION and store.client.has_collection(_COLLECTION):
                store.client.drop_collection(_COLLECTION)
            remaining = list(store.client.list_collections())
        finally:
            store.close()
        assert _COLLECTION not in remaining


@pytest.fixture(autouse=True)
def _isolated(milvus_store: MilvusIndexStore) -> Iterator[None]:
    _purge_pg()
    _wipe_milvus(milvus_store)
    before = _real_snapshot()
    try:
        yield
    finally:
        try:
            _wipe_milvus(milvus_store)
        finally:
            _purge_pg()
        assert _residue() == {}
        assert _real_snapshot() == before


def test_branch0_defers_without_milvus_writes(milvus_store: MilvusIndexStore) -> None:
    seeded_id = ""
    seeded_text = ""
    doc_ids: list[str] = []
    with connect() as conn:
        for status in ("pending", "parsed", "extracted"):
            doc_id = f"s302-b0-{status}"
            block_id = f"{doc_id}-b"
            doc_ids.append(doc_id)
            _insert_doc(conn, doc_id, status=status)
            _insert_block(conn, block_id, doc_id, text=f"s302-branch0-{status}")
            _enqueue_parsed(conn, block_id, doc_id)
            if status == "pending":
                seeded_id = block_id
                seeded = _with_vector(_parsed(block_id, doc_id, "s302-branch0-sentinel"))
                seeded_text = seeded.searchable_text
                milvus_store.upsert_chunks([seeded])
    recorded = _Recording(milvus_store)
    summary = _worker(recorded).drain(max_batches=4)
    assert summary.deferred_branch0 == 3
    assert summary.claimed_chunks == 3
    assert summary.folded_events == 3
    assert summary.upserted_parsed_chunks == 0
    assert summary.deleted_parsed_chunks == 0
    assert summary.upserted_property_cards == 0
    assert summary.deleted_property_cards == 0
    assert summary.failed_chunks == 0
    assert summary.errors == []
    assert recorded.deleted == []
    assert recorded.upserted == []
    stored = milvus_store.get_chunks([seeded_id])
    assert len(stored) == 1
    assert stored[0].searchable_text == seeded_text
    other_ids = [f"{doc_id}-b" for doc_id in doc_ids if f"{doc_id}-b" != seeded_id]
    assert milvus_store.get_chunks(other_ids) == []
    with connect() as conn:
        for doc_id in doc_ids:
            rows = _outbox(conn, doc_id)
            assert len(rows) == 1
            assert rows[0]["status"] == "pending"
            assert rows[0]["retry_count"] == 0
            assert rows[0]["processed_at"] is None


def test_branch0_does_not_starve_later_ready_chunks(
    milvus_store: MilvusIndexStore,
) -> None:
    ready_id = "s302-starve-ready"
    ready_block = f"{ready_id}-b"
    held: list[str] = []
    with connect() as conn:
        for index, status in enumerate(("pending", "parsed", "extracted")):
            doc_id = f"s302-starve-b0-{index}"
            block_id = f"{doc_id}-b"
            held.append(doc_id)
            _insert_doc(conn, doc_id, status=status)
            _insert_block(conn, block_id, doc_id, text=f"held {status}")
            _enqueue_parsed(conn, block_id, doc_id)
        _insert_doc(conn, ready_id)
        _insert_block(conn, ready_block, ready_id, text="ready prose must sync")
        _enqueue_parsed(conn, ready_block, ready_id)
    summary = _worker(milvus_store).drain(max_chunks_per_batch=2)
    assert summary.upserted_parsed_chunks == 1
    assert summary.deferred_branch0 == 3
    assert summary.deleted_parsed_chunks == 0
    assert summary.failed_chunks == 0
    stored = milvus_store.get_chunks([ready_block])
    assert [chunk.chunk_id for chunk in stored] == [ready_block]
    with connect() as conn:
        assert _outbox(conn, ready_id)[0]["status"] == "done"
        for doc_id in held:
            row = _outbox(conn, doc_id)[0]
            assert row["status"] == "pending"
            assert row["processed_at"] is None


def test_ready_chunks_embed_in_one_batch(milvus_store: MilvusIndexStore) -> None:
    calls: list[list[str]] = []

    def embed(texts: Sequence[str]) -> list[list[float]]:
        calls.append(list(texts))
        return hash_embed(texts)

    block_ids: list[str] = []
    with connect() as conn:
        for index in range(5):
            doc_id = f"s302-batch-{index}"
            block_id = f"{doc_id}-b"
            block_ids.append(block_id)
            _insert_doc(conn, doc_id)
            _insert_block(conn, block_id, doc_id, text=f"batch prose {index}")
            _enqueue_parsed(conn, block_id, doc_id)
    summary = _worker(milvus_store, embed, embed_batch_size=10).run_once()
    assert summary.upserted_parsed_chunks == 5
    assert summary.failed_chunks == 0
    assert len(calls) == 1
    assert len(calls[0]) == 5
    assert {chunk.chunk_id for chunk in milvus_store.get_chunks(block_ids)} == set(block_ids)


def test_ready_enqueue_rolls_back_as_one_transaction() -> None:
    doc_id = "s302-atomic"
    block_id = f"{doc_id}-b"
    with connect() as conn:
        _insert_doc(conn, doc_id, status="extracted")
        _insert_block(conn, block_id, doc_id, text="not ready yet")
    with connect() as conn:
        try:
            with conn.transaction():
                conn.execute(
                    """
                    UPDATE raw_documents
                    SET parse_status = 'ready_for_index', updated_at = NOW()
                    WHERE doc_id = %s
                    """,
                    (doc_id,),
                )
                _enqueue_parsed(conn, block_id, doc_id)
                raise RuntimeError("rollback the ready transition")
        except RuntimeError:
            pass
    with connect() as conn:
        status = conn.execute(
            "SELECT parse_status FROM raw_documents WHERE doc_id = %s",
            (doc_id,),
        ).fetchone()
        count = conn.execute(
            "SELECT COUNT(*) FROM milvus_sync_outbox WHERE doc_id = %s",
            (doc_id,),
        ).fetchone()
    assert status is not None and status[0] == "extracted"
    assert count is not None and int(count[0]) == 0


def test_branch1_syncs_paper_prose_and_table_footnotes(
    milvus_store: MilvusIndexStore,
) -> None:
    doc_id = "s302-b1-paper"
    hold_id = "s302-b1-hold"
    prose_id = f"{doc_id}-prose"
    table_id = f"{doc_id}-table"
    hold_block = f"{hold_id}-b"
    footnote = "1) DAM = dry as molded; 23C/50%RH"
    with connect() as conn:
        _insert_doc(conn, doc_id, status="extracted", doc_type="PAPER", family="MULTI")
        _insert_block(
            conn,
            prose_id,
            doc_id,
            text="Glass fiber raises tensile modulus and lowers notched impact.",
        )
        _insert_block(
            conn,
            table_id,
            doc_id,
            block_type="table",
            text="Property | Value\nHDT | 220",
            footnote=footnote,
            page=2,
            order=1,
        )
        _insert_doc(conn, hold_id, status="ready_for_index")
        _insert_block(conn, hold_block, hold_id, text="held back by doc_ids scope")
        _enqueue_parsed(conn, hold_block, hold_id)
        with conn.transaction():
            conn.execute(
                """
                UPDATE raw_documents
                SET parse_status = 'ready_for_index', updated_at = NOW()
                WHERE doc_id = %s
                """,
                (doc_id,),
            )
            _enqueue_parsed(conn, prose_id, doc_id)
            _enqueue_parsed(conn, table_id, doc_id)
    summary = _worker(milvus_store, doc_ids=[doc_id]).drain()
    assert summary.upserted_parsed_chunks == 2
    assert summary.deleted_parsed_chunks == 0
    assert summary.deleted_property_cards == 0
    assert summary.deferred_branch0 == 0
    assert summary.failed_chunks == 0
    stored = {chunk.chunk_id: chunk for chunk in milvus_store.get_chunks([prose_id, table_id])}
    assert set(stored) == {prose_id, table_id}
    assert stored[prose_id].is_searchable is True
    assert stored[prose_id].chunk_kind == "parsed_chunk"
    assert stored[table_id].footnote_text == footnote
    assert stored[table_id].is_searchable is True
    with connect() as conn:
        view_count = conn.execute(
            "SELECT COUNT(*) FROM v_searchable_properties WHERE doc_id = %s",
            (doc_id,),
        ).fetchone()
        prose_rows = _outbox(conn, doc_id)
        hold_rows = _outbox(conn, hold_id)
    assert view_count is not None and int(view_count[0]) == 0
    assert {row["status"] for row in prose_rows} == {"done"}
    assert hold_rows[0]["status"] == "pending"
    assert milvus_store.get_chunks([hold_block]) == []
    again = _worker(milvus_store, doc_ids=[doc_id]).run_once()
    assert again.claimed_chunks == 0
    assert again.deleted_parsed_chunks == 0
    assert {chunk.chunk_id for chunk in milvus_store.get_chunks([prose_id, table_id])} == {
        prose_id,
        table_id,
    }


def test_branch1_deletes_failed_and_stale_revisions(milvus_store: MilvusIndexStore) -> None:
    cases = (
        ("s302-b1-failed", "failed", True),
        ("s302-b1-oldrev", "ready_for_index", False),
    )
    with connect() as conn:
        for doc_id, status, latest in cases:
            block_id = f"{doc_id}-b"
            _insert_doc(conn, doc_id, status=status, latest=latest)
            _insert_block(conn, block_id, doc_id, text=doc_id)
            _enqueue_parsed(conn, block_id, doc_id, "UPSERT")
    for doc_id, _status, _latest in cases:
        milvus_store.upsert_chunks(
            [_with_vector(_parsed(f"{doc_id}-b", doc_id, doc_id))]
        )
    summary = _worker(milvus_store).run_once()
    assert summary.deleted_parsed_chunks == 2
    assert summary.upserted_parsed_chunks == 0
    assert milvus_store.get_chunks([f"{doc_id}-b" for doc_id, _, _ in cases]) == []
    with connect() as conn:
        for doc_id, _status, _latest in cases:
            rows = _outbox(conn, doc_id)
            assert rows[0]["status"] == "done"
            assert rows[0]["op_type"] == "UPSERT"


def test_branch2_card_keeps_typical_nominal_and_reject_deletes_last(
    milvus_store: MilvusIndexStore,
) -> None:
    doc_id = "s302-b2-card"
    block_id = f"{doc_id}-b"
    grade_id = "s302-g-card"
    card_id = property_card_chunk_id(grade_id, doc_id)
    with connect() as conn:
        _insert_doc(conn, doc_id, doc_type="TDS")
        _insert_grade(conn, grade_id, "s302-Zytel 70G33L")
        _insert_block(conn, block_id, doc_id, block_type="table", text="Tensile | 185")
        _insert_property(
            conn,
            prop_id="s302-p-typical",
            doc_id=doc_id,
            block_id=block_id,
            grade_id=grade_id,
            role="typical",
            raw="185",
            si=185.0,
        )
        _insert_property(
            conn,
            prop_id="s302-p-nominal",
            doc_id=doc_id,
            block_id=block_id,
            grade_id=grade_id,
            role="nominal",
            raw="186",
            si=186.0,
        )
        _insert_property(
            conn,
            prop_id="s302-p-min",
            doc_id=doc_id,
            block_id=block_id,
            grade_id=grade_id,
            role="min",
            raw="11.11",
            si=11.11,
        )
        _insert_property(
            conn,
            prop_id="s302-p-max",
            doc_id=doc_id,
            block_id=block_id,
            grade_id=grade_id,
            role="max",
            raw="22.22",
            si=22.22,
        )
        _insert_property(
            conn,
            prop_id="s302-p-pending",
            doc_id=doc_id,
            block_id=block_id,
            grade_id=grade_id,
            role="typical",
            status="pending_review",
            raw="33.33",
            si=33.33,
        )
        _insert_property(
            conn,
            prop_id="s302-p-conflict",
            doc_id=doc_id,
            block_id=block_id,
            grade_id=grade_id,
            role="typical",
            status="conflict",
            group_id="s302-cg",
            raw="44.44",
            si=44.44,
            verifier_passed=False,
        )
        enqueue_property_card_outbox(conn, grade_id, doc_id, "UPSERT")
    summary = _worker(milvus_store, doc_ids=[doc_id]).drain()
    assert summary.upserted_property_cards == 1
    assert summary.deleted_property_cards == 0
    card = milvus_store.get_chunks([card_id])[0]
    text = card.searchable_text
    assert card.is_searchable is True
    assert card.chunk_kind == "property_card"
    for snippet in (
        "role=typical",
        "role=nominal",
        "std=ISO 527-2",
        "family=ISO 527",
        "specimen=1A",
        "state=dry",
        "temp=23C",
        "rh=50%",
        "load=1.8MPa",
        "thick=4mm",
        "freq=50Hz",
        "[p.3, model_extracted]",
        "185",
        "186",
    ):
        assert snippet in text
    for banned in ("role=min", "role=max", "11.11", "22.22", "33.33", "44.44"):
        assert banned not in text
    with connect() as conn:
        reject_property(conn, "s302-p-nominal", reviewer_note="s302 drop nominal")
    _worker(milvus_store, doc_ids=[doc_id]).drain()
    narrowed = milvus_store.get_chunks([card_id])[0].searchable_text
    assert "185" in narrowed
    assert "role=typical" in narrowed
    assert "186" not in narrowed
    assert "role=nominal" not in narrowed
    with connect() as conn:
        reject_property(conn, "s302-p-typical", reviewer_note="s302 drop last")
        pending = [
            row for row in _outbox(conn, doc_id) if row["status"] == "pending"
        ]
    assert pending[-1]["op_type"] == "UPSERT"
    assert pending[-1]["chunk_kind"] == "property_card"
    _worker(milvus_store, doc_ids=[doc_id]).drain()
    assert milvus_store.get_chunks([card_id]) == []
    with connect() as conn:
        assert all(row["status"] == "done" for row in _outbox(conn, doc_id))


def test_serial_fold_upsert_then_delete_removes_the_chunk(
    milvus_store: MilvusIndexStore,
) -> None:
    doc_id = "s302-fold"
    block_id = f"{doc_id}-b"
    with connect() as conn:
        _insert_doc(conn, doc_id)
        _insert_block(conn, block_id, doc_id, text="retire this block", active=True)
        first = _enqueue_parsed(conn, block_id, doc_id, "UPSERT")
        conn.execute(
            "UPDATE parsed_blocks SET is_active_parse = FALSE WHERE block_id = %s",
            (block_id,),
        )
        second = _enqueue_parsed(conn, block_id, doc_id, "DELETE")
    milvus_store.upsert_chunks([_with_vector(_parsed(block_id, doc_id, "retire this block"))])
    summary = _worker(milvus_store, doc_ids=[doc_id]).run_once()
    assert summary.claimed_chunks == 1
    assert summary.folded_events == 2
    assert summary.deleted_parsed_chunks == 1
    assert summary.upserted_parsed_chunks == 0
    assert milvus_store.get_chunks([block_id]) == []
    with connect() as conn:
        rows = _outbox(conn, doc_id)
    assert [row["seq_id"] for row in rows] == [first, second]
    assert [row["op_type"] for row in rows] == ["UPSERT", "DELETE"]
    assert {row["status"] for row in rows} == {"done"}


def test_supersede_revision_folds_old_chunks_out(milvus_store: MilvusIndexStore) -> None:
    group = "s302-rev-super"
    old_doc = "s302-super-v1"
    new_doc = "s302-super-v2"
    grade_id = "s302-g-super"
    old_block = f"{old_doc}-b"
    new_block = f"{new_doc}-b"
    old_card = property_card_chunk_id(grade_id, old_doc)
    new_card = property_card_chunk_id(grade_id, new_doc)
    with connect() as conn:
        _insert_grade(conn, grade_id, "s302-super-grade")
        _insert_doc(conn, old_doc, doc_type="TDS", group=group, revision="v1")
        _insert_block(conn, old_block, old_doc, text="old revision prose")
        _insert_property(
            conn,
            prop_id="s302-p-super-old",
            doc_id=old_doc,
            block_id=old_block,
            grade_id=grade_id,
            raw="100",
            si=100.0,
        )
        _enqueue_parsed(conn, old_block, old_doc)
        enqueue_property_card_outbox(conn, grade_id, old_doc, "UPSERT")
    _worker(milvus_store, doc_ids=[old_doc, new_doc]).drain()
    assert {chunk.chunk_id for chunk in milvus_store.get_chunks([old_block, old_card])} == {
        old_block,
        old_card,
    }
    with connect() as conn:
        _insert_doc(conn, new_doc, doc_type="TDS", group=group, revision="v2")
        _insert_block(conn, new_block, new_doc, text="new revision prose")
        _insert_property(
            conn,
            prop_id="s302-p-super-new",
            doc_id=new_doc,
            block_id=new_block,
            grade_id=grade_id,
            raw="180",
            si=180.0,
        )
        supersede_document_revision(conn, group, new_doc)
        _enqueue_parsed(conn, new_block, new_doc)
    summary = _worker(milvus_store, doc_ids=[old_doc, new_doc]).drain()
    assert summary.deleted_parsed_chunks >= 1
    assert summary.deleted_property_cards >= 1
    assert summary.upserted_parsed_chunks >= 1
    assert summary.upserted_property_cards >= 1
    found = {
        chunk.chunk_id
        for chunk in milvus_store.get_chunks([old_block, new_block, old_card, new_card])
    }
    assert old_block not in found
    assert old_card not in found
    assert new_block in found
    assert new_card in found
    new_text = milvus_store.get_chunks([new_card])[0].searchable_text
    assert "180" in new_text
    with connect() as conn:
        latest = conn.execute(
            "SELECT is_latest_revision FROM raw_documents WHERE doc_id = %s",
            (old_doc,),
        ).fetchone()
        assert latest is not None and latest[0] is False
        assert all(row["status"] == "done" for row in _outbox(conn, old_doc))
        assert all(row["status"] == "done" for row in _outbox(conn, new_doc))


def test_reconcile_check_and_repair_restore_both_tracks(
    milvus_store: MilvusIndexStore,
) -> None:
    doc_id = "s302-recon"
    prose_id = f"{doc_id}-prose"
    table_id = f"{doc_id}-table"
    grade_id = "s302-g-recon"
    card_id = property_card_chunk_id(grade_id, doc_id)
    footnote = "1) measured dry as molded"
    orphan_parsed = "s302-recon-orphan-parsed"
    orphan_card = "s302-recon-orphan-card"
    with connect() as conn:
        _insert_doc(conn, doc_id, doc_type="TDS")
        _insert_grade(conn, grade_id, "s302-recon-grade")
        _insert_block(conn, prose_id, doc_id, text="reconcile prose")
        _insert_block(
            conn,
            table_id,
            doc_id,
            block_type="table",
            text="Property | Value",
            footnote=footnote,
            page=4,
            order=1,
        )
        _insert_property(
            conn,
            prop_id="s302-p-recon",
            doc_id=doc_id,
            block_id=table_id,
            grade_id=grade_id,
        )
        with conn.transaction():
            _enqueue_parsed(conn, prose_id, doc_id)
            _enqueue_parsed(conn, table_id, doc_id)
            enqueue_property_card_outbox(conn, grade_id, doc_id, "UPSERT")
    _worker(milvus_store, doc_ids=[doc_id]).drain()
    with connect() as conn:
        clean = check_reconcile(conn, milvus_store, doc_ids=[doc_id])
    assert clean.total_diff == 0
    assert clean.expected_parsed_chunks == 2
    assert clean.expected_property_cards == 1
    assert reconcile_main(
        ["--check", "--collection-name", _COLLECTION, "--doc-id", doc_id, "--json"]
    ) == 0
    orphan_chunk = _with_vector(_parsed(orphan_parsed, doc_id, "orphan prose"))
    orphan_property = replace(
        orphan_chunk,
        chunk_id=orphan_card,
        chunk_kind="property_card",
        block_type="card",
        block_id="",
        canonical_grade="s302-orphan-grade",
    )
    milvus_store.upsert_chunks([orphan_chunk, _with_vector(orphan_property)])
    milvus_store.delete_chunks([table_id, card_id])
    with connect() as conn:
        drifted = check_reconcile(conn, milvus_store, doc_ids=[doc_id])
    assert drifted.missing_parsed_chunks == [table_id]
    assert drifted.extra_parsed_chunks == [orphan_parsed]
    assert drifted.missing_property_cards == [card_id]
    assert drifted.extra_property_cards == [orphan_card]
    assert drifted.total_diff == 4
    assert reconcile_main(
        ["--check", "--collection-name", _COLLECTION, "--doc-id", doc_id, "--json"]
    ) == 2
    batches: list[list[str]] = []

    def spy(texts: Sequence[str]) -> list[list[float]]:
        batches.append(list(texts))
        return hash_embed(texts)

    with connect() as conn:
        repaired = repair_reconcile(
            conn,
            milvus_store,
            spy,
            doc_ids=[doc_id],
            embed_batch_size=10,
        )
    assert repaired.total_diff == 0
    assert repaired.repaired_deletes == 2
    assert repaired.repaired_upserts == 2
    assert len(batches) == 1
    assert len(batches[0]) == 2
    restored = milvus_store.get_chunks([table_id, card_id, prose_id])
    by_id = {chunk.chunk_id: chunk for chunk in restored}
    assert by_id[table_id].footnote_text == footnote
    assert card_id in by_id
    assert prose_id in by_id
    assert milvus_store.get_chunks([orphan_parsed, orphan_card]) == []
    assert reconcile_main(
        ["--check", "--collection-name", _COLLECTION, "--doc-id", doc_id, "--json"]
    ) == 0


def test_exact_tokens_do_not_match_grade_prefixes(milvus_store: MilvusIndexStore) -> None:
    assert extract_exact_tokens("70G33") == ["70G33"]
    assert extract_exact_tokens("70G33L") == ["70G33L"]
    assert "70G33" not in extract_exact_tokens("70G33L")
    long_doc = "s302-tok-long"
    short_doc = "s302-tok-short"
    alias_doc = "s302-tok-alias"
    long_block = f"{long_doc}-b"
    short_block = f"{short_doc}-b"
    alias_block = f"{alias_doc}-b"
    with connect() as conn:
        for doc_id, text in (
            (long_doc, "Only grade 70G33L is listed."),
            (short_doc, "Only grade 70G33 is listed."),
            (alias_doc, "See s302-foo beside s302-secret today."),
        ):
            _insert_doc(conn, doc_id)
            _insert_block(conn, f"{doc_id}-b", doc_id, text=text)
            _enqueue_parsed(conn, f"{doc_id}-b", doc_id)
        _insert_grade(conn, "s302-g-alias", "s302-Zytel 70G33L")
        _insert_grade(conn, "s302-g-hidden", "s302-Hidden 99Z99")
        _insert_property(
            conn,
            prop_id="s302-p-alias",
            doc_id=alias_doc,
            block_id=alias_block,
            grade_id="s302-g-alias",
        )
        _insert_alias(conn, "s302-g-alias", "s302-foo", approved=True)
        _insert_alias(conn, "s302-g-hidden", "s302-secret", approved=False)
    _worker(milvus_store).drain()
    long_hits = {
        hit.chunk_id
        for hit in milvus_store.hybrid_search(
            "70G33L",
            use_dense=False,
            use_bm25=False,
            use_exact=True,
        )
    }
    short_hits = {
        hit.chunk_id
        for hit in milvus_store.hybrid_search(
            "70G33",
            use_dense=False,
            use_bm25=False,
            use_exact=True,
        )
    }
    assert long_block in long_hits
    assert short_block not in long_hits
    assert alias_block in long_hits
    assert short_block in short_hits
    assert long_block not in short_hits
    assert alias_block not in short_hits
    with connect() as conn:
        registry = load_approved_alias_registry(conn, scope_tag="public")
    stored = milvus_store.get_chunks([alias_block])[0]
    assert stored.exact_tokens == " ".join(
        extract_exact_tokens(stored.searchable_text, registry)
    )
    assert "70G33L" in stored.exact_tokens.split(" ")
    assert "99Z99" not in stored.exact_tokens.split(" ")


def test_filter_escaping_and_caller_scope(milvus_store: MilvusIndexStore) -> None:
    escaped = MilvusFilterBuilder().eq("canonical_grade", 'A"B\\C').build()
    assert escaped == 'canonical_grade == "A\\"B\\\\C"'
    quoted_doc = 's302-q"x'
    quoted_block = f"{quoted_doc}-b"
    public_doc = "s302-scope-public"
    lab_doc = "s302-scope-lab"
    public_block = f"{public_doc}-b"
    lab_block = f"{lab_doc}-b"
    with connect() as conn:
        _insert_doc(conn, quoted_doc)
        _insert_block(conn, quoted_block, quoted_doc, text="row s302QUOTEDROW")
        _enqueue_parsed(conn, quoted_block, quoted_doc)
        _insert_doc(conn, public_doc, scope="public")
        _insert_block(conn, public_block, public_doc, text="s302SCOPEWORD public")
        _enqueue_parsed(conn, public_block, public_doc)
        _insert_doc(conn, lab_doc, scope="s302-lab")
        _insert_block(conn, lab_block, lab_doc, text="s302SCOPEWORD lab")
        _enqueue_parsed(conn, lab_block, lab_doc)
    _worker(milvus_store).drain()
    quoted_hits = milvus_store.hybrid_search(
        "s302QUOTEDROW",
        retrieval_filter=RetrievalFilter(doc_id=quoted_doc),
        use_dense=False,
        use_bm25=False,
        use_exact=True,
    )
    assert {hit.chunk_id for hit in quoted_hits} == {quoted_block}
    assert (
        milvus_store.hybrid_search(
            "s302QUOTEDROW",
            retrieval_filter=RetrievalFilter(doc_id="s302-other"),
            use_dense=False,
            use_bm25=False,
            use_exact=True,
        )
        == []
    )
    public_hits = {
        hit.chunk_id
        for hit in milvus_store.hybrid_search(
            "s302SCOPEWORD",
            retrieval_filter=RetrievalFilter(caller_scope_filter="public"),
            use_dense=False,
            use_bm25=False,
            use_exact=True,
        )
    }
    lab_hits = {
        hit.chunk_id
        for hit in milvus_store.hybrid_search(
            "s302SCOPEWORD",
            retrieval_filter=RetrievalFilter(caller_scope_filter="s302-lab"),
            use_dense=False,
            use_bm25=False,
            use_exact=True,
        )
    }
    assert public_block in public_hits
    assert lab_block not in public_hits
    assert lab_hits == {lab_block}


def test_pg_fallback_worker_and_reconcile_reach_zero_diff() -> None:
    doc_id = "s302-fallback"
    prose_id = f"{doc_id}-prose"
    table_id = f"{doc_id}-table"
    grade_id = "s302-g-fallback"
    card_id = property_card_chunk_id(grade_id, doc_id)
    footnote = "fallback footnote stays"
    store = PgLocalFallbackStore(database_url=get_settings().database_url)
    try:
        with connect() as conn:
            _insert_doc(conn, doc_id, doc_type="TDS")
            _insert_grade(conn, grade_id, "s302-fallback-grade")
            _insert_block(conn, prose_id, doc_id, text="fallback prose")
            _insert_block(
                conn,
                table_id,
                doc_id,
                block_type="table",
                text="Property | Value",
                footnote=footnote,
                order=1,
            )
            _insert_property(
                conn,
                prop_id="s302-p-fallback",
                doc_id=doc_id,
                block_id=table_id,
                grade_id=grade_id,
            )
            _enqueue_parsed(conn, prose_id, doc_id)
            _enqueue_parsed(conn, table_id, doc_id)
            enqueue_property_card_outbox(conn, grade_id, doc_id, "UPSERT")
        _worker(store, doc_ids=[doc_id]).drain()
        with connect() as conn:
            clean = check_reconcile(conn, store, doc_ids=[doc_id])
        assert clean.total_diff == 0
        store.delete_chunks([table_id, card_id])
        with connect() as conn:
            repaired = repair_reconcile(conn, store, hash_embed, doc_ids=[doc_id])
        assert repaired.total_diff == 0
        assert repaired.repaired_deletes == 0
        assert repaired.repaired_upserts == 2
        restored = {chunk.chunk_id: chunk for chunk in store.get_chunks([table_id, card_id])}
        assert restored[table_id].footnote_text == footnote
        assert card_id in restored
    finally:
        store.close()
    _purge_pg()
    assert _residue() == {}


def test_chunk_failure_is_isolated_and_redacted(
    milvus_store: MilvusIndexStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "sk-test-dash-s302"
    other = "sk-test-mineru-s302"
    monkeypatch.setattr(
        "polymer_kb.sync.worker.get_settings",
        lambda: SimpleNamespace(dashscope_api_key=secret, mineru_api_key=other),
    )
    fail_doc = "s302-fail"
    ok_doc = "s302-ok"
    fail_block = f"{fail_doc}-b"
    ok_block = f"{ok_doc}-b"

    def embed(texts: Sequence[str]) -> list[list[float]]:
        if any("TRIGGER-FAIL" in text for text in texts):
            raise RuntimeError(f"embed blew up token={secret} miner={other}")
        return hash_embed(texts)

    with connect() as conn:
        _insert_doc(conn, fail_doc)
        _insert_block(conn, fail_block, fail_doc, text="TRIGGER-FAIL this chunk")
        _enqueue_parsed(conn, fail_block, fail_doc)
        _insert_doc(conn, ok_doc)
        _insert_block(conn, ok_block, ok_doc, text="healthy prose survives")
        _enqueue_parsed(conn, ok_block, ok_doc)
    summary = _worker(milvus_store, embed, max_retries=1).run_once()
    assert summary.failed_chunks == 1
    assert summary.upserted_parsed_chunks == 1
    rendered = " ".join(summary.errors)
    assert secret not in rendered
    assert other not in rendered
    assert "[REDACTED]" in rendered
    with connect() as conn:
        failed = _outbox(conn, fail_doc)[0]
        healthy = _outbox(conn, ok_doc)[0]
    assert failed["status"] == "failed"
    assert failed["retry_count"] == 1
    assert secret not in (failed["last_error"] or "")
    assert other not in (failed["last_error"] or "")
    assert "[REDACTED]" in (failed["last_error"] or "")
    assert healthy["status"] == "done"
    assert {chunk.chunk_id for chunk in milvus_store.get_chunks([ok_block, fail_block])} == {
        ok_block
    }
    again = _worker(milvus_store, embed, max_retries=1).run_once()
    assert again.claimed_chunks == 0
    assert again.failed_chunks == 0


def test_dashscope_embedder_batches_and_guards_empty_strings() -> None:
    class _Fake:
        def __init__(self) -> None:
            self.batches: list[list[str]] = []

        def embed_texts(
            self,
            texts: Sequence[str],
            model_id: str = "text-embedding-v3",
            dimensions: int = 1024,
        ) -> EmbeddingResponse:
            assert len(texts) <= 10
            assert all(isinstance(text, str) and text.strip() for text in texts)
            self.batches.append(list(texts))
            return EmbeddingResponse(
                vectors=[[0.01] * dimensions for _text in texts],
                model_id=model_id,
                dimensions=dimensions,
                cache_hits=0,
                cache_misses=len(texts),
            )

    fake = _Fake()
    embed = dashscope_embedder(fake, batch_size=50)
    texts = ["", "  ", *[f"t{index}" for index in range(23)]]
    vectors = embed(texts)
    assert len(vectors) == 25
    assert [len(batch) for batch in fake.batches] == [10, 10, 5]
    assert fake.batches[0][0] == "_"
    assert all(text.strip() for batch in fake.batches for text in batch)
    smaller = _Fake()
    short = dashscope_embedder(smaller, batch_size=4)
    assert len(short(["a", "b", "c", "d", "e"])) == 5
    assert [len(batch) for batch in smaller.batches] == [4, 1]


def test_cli_help_exit_codes_and_lazy_exports(capsys: pytest.CaptureFixture[str]) -> None:
    from polymer_kb import sync as sync_pkg

    assert sync_pkg.MilvusSyncWorker is MilvusSyncWorker
    assert sync_pkg.dashscope_embedder is dashscope_embedder
    report_type = sync_pkg.ReconcileReport
    assert report_type is not None
    assert sync_pkg.check_reconcile is check_reconcile
    assert sync_pkg.repair_reconcile is repair_reconcile
    for module, flags in (
        ("polymer_kb.sync.worker", ("--once", "--drain", "--doc-id")),
        ("polymer_kb.sync.reconcile", ("--check", "--repair", "--doc-id")),
    ):
        completed = subprocess.run(
            [sys.executable, "-W", "always", "-m", module, "--help"],
            check=False,
            capture_output=True,
            text=True,
            cwd=_ROOT,
        )
        assert completed.returncode == 0, completed.stderr
        assert "found in sys.modules" not in completed.stderr
        assert "found in sys.modules" not in completed.stdout
        for flag in flags:
            assert flag in completed.stdout
    code = worker_main(
        [
            "--once",
            "--doc-id",
            "s302-cli-absent",
            "--collection-name",
            _COLLECTION,
            "--json",
            "--max-chunks",
            "10",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["claimed_chunks"] == 0
    assert payload["failed_chunks"] == 0
    assert reconcile_main(
        [
            "--check",
            "--collection-name",
            _COLLECTION,
            "--doc-id",
            "s302-cli-absent",
            "--json",
        ]
    ) == 0

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("s302 repair failed")

    def _still_dirty(*_args: Any, **_kwargs: Any) -> Any:
        return report_type(
            expected_parsed_chunks=1,
            actual_parsed_chunks=0,
            missing_parsed_chunks=["s302-still-missing"],
            extra_parsed_chunks=[],
            expected_property_cards=0,
            actual_property_cards=0,
            missing_property_cards=[],
            extra_property_cards=[],
        )

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr("polymer_kb.sync.reconcile.repair_reconcile", _boom)
        assert reconcile_main(
            ["--repair", "--collection-name", _COLLECTION, "--doc-id", "s302-cli-repair"]
        ) == 1
        monkeypatch.setattr("polymer_kb.sync.reconcile.repair_reconcile", _still_dirty)
        assert reconcile_main(
            ["--repair", "--collection-name", _COLLECTION, "--doc-id", "s302-cli-repair"]
        ) == 1
    finally:
        monkeypatch.undo()


def test_mode_b_raw_table_context_and_header_footnote_survive_rerank() -> None:
    """PRD §6.1: Mode B raw_table_context and header/footnote-protected truncation."""

    from polymer_kb.query import HybridRetriever, format_rerank_document
    from polymer_kb.sync.milvus_store import SearchHit

    header = "H" * 300
    footnote = "F" * 350
    body = "B" * 6000
    hit = SearchHit(
        chunk_id="s302-rerank-table",
        score=0.4,
        chunk_kind="parsed_chunk",
        block_type="table",
        doc_id="s302-doc-rerank",
        block_id="s302-rerank-table",
        doc_type="PAPER",
        polymer_family="PA66",
        canonical_grade="",
        page_no=1,
        bbox_json="[]",
        trust_level="raw_fact",
        is_searchable=True,
        scope_tag="public",
        header_context=header,
        body_text=body,
        footnote_text=footnote,
        searchable_text=header + body + footnote,
        exact_tokens="",
        channels=("dense",),
    )
    rendered = format_rerank_document(hit)
    assert f"[Header]\n{header}" in rendered
    assert f"[Footnote]\n{footnote}" in rendered
    assert "B" * 2300 in rendered
    assert "B" * 2301 not in rendered
    assert rendered.index("[Header]") < rendered.index("[Body]") < rendered.index("[Footnote]")

    seen: list[str] = []

    def rerank(
        _query: str,
        documents: Sequence[str],
        _top_n: int | None,
    ) -> list[tuple[int, float]]:
        seen.extend(documents)
        return [(0, 0.91)]

    class _Store:
        def hybrid_search(self, query_text: str, **kwargs: Any) -> list[SearchHit]:
            return [hit]

    def embed(texts: Sequence[str]) -> list[list[float]]:
        return [[0.0] * 1023 + [1.0] for _ in texts]

    response = HybridRetriever(
        _Store(),
        embed,
        rerank_fn=rerank,
        database_url=None,
        conn=None,
    ).query("为什么玻纤会提高拉伸模量、降低冲击强度？", alias_registry={})
    assert response.route.mode == "B"
    assert response.route.triggered_mode_a is False
    assert len(response.mechanism_context) == 1
    item = response.mechanism_context[0]
    assert item.evidence_role == "raw_table_context"
    assert item.can_promote_numbers_as_verified_fact is False
    assert item.chunk_id == "s302-rerank-table"
    assert f"[Header]\n{header}" in seen[0]
    assert f"[Footnote]\n{footnote}" in seen[0]
    assert "B" * 2300 in seen[0]
    assert "B" * 2301 not in seen[0]
