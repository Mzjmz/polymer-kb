"""Blue/Green V2 Milvus index rebuild script for ``polymer_kb_stress100``.

Reads PostgreSQL ``polymer_kb_stress100`` in STRICT READ-ONLY mode, builds all
Parent-Child V2 parsed chunks and bilingual zero-``N/A`` category-split property
cards, embeds with ``qwen3.7-text-embedding`` (1024-dim, batch_size=20, parallel
workers backed by DashScope local disk cache), creates/populates
``polymer_knowledge_chunks_stress100_v2``, flushes & loads, and binds Milvus
alias ``polymer_stress100_active`` -> ``polymer_knowledge_chunks_stress100_v2``.

SAFETY:
- Refuses to run against frozen PG database ``polymer_kb``.
- Refuses to write to frozen Milvus collection ``polymer_knowledge_chunks``.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from typing import Any
from urllib.parse import quote_plus

import psycopg
from psycopg.rows import dict_row
from pymilvus import MilvusClient

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.config import get_settings
from polymer_kb.sync.milvus_store import DENSE_DIM, MilvusIndexStore
from polymer_kb.sync.property_card import (
    FIELD_BYTE_LIMITS,
    ChunkDocument,
    build_v2_parsed_chunks,
    build_v2_property_card_chunks,
)
from polymer_kb.sync.worker import dashscope_embedder, load_approved_alias_registry

DEFAULT_PG_DB = "polymer_kb_stress100"
DEFAULT_COLLECTION = "polymer_knowledge_chunks_stress100_v2"
DEFAULT_ALIAS = "polymer_stress100_active"
DEFAULT_EMBEDDING_MODEL = "qwen3.7-text-embedding"
FROZEN_PG_DB = "polymer_kb"
FROZEN_COLLECTION = "polymer_knowledge_chunks"


def _assert_safe_targets(db_name: str, collection_name: str, alias: str) -> None:
    if db_name.strip() == FROZEN_PG_DB:
        raise SystemExit(f"REFUSING to target frozen PostgreSQL DB {FROZEN_PG_DB!r}")
    if collection_name.strip() == FROZEN_COLLECTION:
        raise SystemExit(f"REFUSING to write frozen Milvus collection {FROZEN_COLLECTION!r}")
    if alias.strip() == FROZEN_COLLECTION:
        raise SystemExit(f"REFUSING to hijack frozen Milvus collection name {FROZEN_COLLECTION!r}")


def _docker_milvus_mem() -> str:
    try:
        out = subprocess.check_output(
            [
                "docker",
                "stats",
                "--no-stream",
                "--format",
                "{{.Name}}\t{{.MemUsage}}\t{{.MemPerc}}",
                "polymer-kb-milvus",
            ],
            text=True,
            timeout=15,
        )
        return out.strip()
    except Exception as exc:  # noqa: BLE001
        return f"unavailable ({exc})"


_OPTIONAL_PROP_COLUMNS: tuple[str, ...] = (
    "condition_load_kg",
    "condition_direction",
)

_PROBE_PROP_COLUMNS_SQL = """
SELECT attname
FROM pg_catalog.pg_attribute
WHERE attrelid = to_regclass('material_properties')
  AND attnum > 0
  AND NOT attisdropped
  AND attname = ANY(%s)
"""


def _probe_material_property_columns(conn: Any) -> set[str]:
    rows = conn.execute(
        _PROBE_PROP_COLUMNS_SQL,
        (list(_OPTIONAL_PROP_COLUMNS),),
    ).fetchall()
    cols: set[str] = set()
    for row in rows:
        name = row.get("attname") if isinstance(row, dict) else row[0]
        if isinstance(name, str) and name in _OPTIONAL_PROP_COLUMNS:
            cols.add(name)
    return cols


def _build_property_select_sql(existing_optional_columns: Collection[str]) -> str:
    present = set(existing_optional_columns)
    optional_exprs = ",\n                   ".join(
        f"mp.{col}" if col in present else f"NULL AS {col}"
        for col in _OPTIONAL_PROP_COLUMNS
    )
    return f"""
            SELECT mp.prop_id, mp.doc_id, mp.block_id, mp.grade_id,
                   mp.property_category, mp.property_name_std, mp.value_role,
                   mp.raw_value_str, mp.raw_unit, mp.value_relation,
                   mp.si_lower, mp.si_upper, mp.si_unit, mp.enum_value_std,
                   mp.test_standard_raw, mp.test_standard_family,
                   mp.specimen_code, mp.condition_state, mp.condition_temp_c,
                   mp.condition_humidity_pct, mp.condition_load_mpa,
                   mp.condition_thickness_mm, mp.condition_frequency_hz,
                   mp.condition_extra_json,
                   {optional_exprs},
                   mp.evidence_page, mp.trust_level, mp.review_status,
                   mp.conflict_group_id, mp.is_latest_revision,
                   mg.canonical_grade, mg.polymer_family AS grade_polymer_family,
                   mg.manufacturer AS grade_manufacturer
            FROM material_properties mp
            JOIN raw_documents rd ON rd.doc_id = mp.doc_id
            JOIN material_grades mg ON mg.grade_id = mp.grade_id
            WHERE mp.value_role IN ('typical', 'nominal')
              AND mp.review_status IN ('auto_approved', 'approved')
              AND mp.conflict_group_id IS NULL
              AND mp.is_latest_revision = TRUE
              AND rd.is_latest_revision = TRUE
              AND rd.parse_status = 'ready_for_index'
            ORDER BY mp.doc_id, mp.grade_id, mp.property_name_std, mp.prop_id
            """


def _load_stress100_snapshot(dsn: str) -> tuple[
    dict[str, dict[str, Any]],
    list[dict[str, Any]],
    dict[tuple[str, str], list[dict[str, Any]]],
    dict[str, list[str]],
]:
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        conn.execute("SET default_transaction_read_only = on")
        doc_rows = conn.execute(
            """
            SELECT doc_id, doc_type, polymer_family, manufacturer, scope_tag,
                   file_name, parse_status, is_latest_revision
            FROM raw_documents
            WHERE is_latest_revision = TRUE
            ORDER BY doc_id
            """
        ).fetchall()
        docs_by_id = {str(r["doc_id"]): dict(r) for r in doc_rows}

        blocks = conn.execute(
            """
            SELECT pb.block_id, pb.doc_id, pb.page_no, pb.reading_order_idx,
                   pb.block_type, pb.section_path, pb.bbox, pb.content_text,
                   pb.content_latex, pb.table_grid_json, pb.linked_footnote_text,
                   pb.merge_audit_json
            FROM parsed_blocks pb
            JOIN raw_documents rd ON rd.doc_id = pb.doc_id
            WHERE pb.is_active_parse = TRUE
              AND rd.is_latest_revision = TRUE
              AND rd.parse_status = 'ready_for_index'
            ORDER BY pb.doc_id, pb.reading_order_idx, pb.block_id
            """
        ).fetchall()
        block_list = [dict(r) for r in blocks]

        optional_cols = _probe_material_property_columns(conn)
        prop_sql = _build_property_select_sql(optional_cols)
        prop_rows = conn.execute(prop_sql).fetchall()
        grouped_props: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for row in prop_rows:
            key = (str(row["grade_id"]), str(row["doc_id"]))
            grouped_props[key].append(dict(row))

        aliases = load_approved_alias_registry(conn)
    return docs_by_id, block_list, grouped_props, aliases


def _audit_chunks(chunks: list[ChunkDocument]) -> dict[str, Any]:
    kind_counts = Counter(c.chunk_kind for c in chunks)
    type_counts = Counter(c.block_type for c in chunks)
    lang_counts = Counter(c.chunk_lang for c in chunks)
    noise_count = sum(1 for c in chunks if c.is_noise)
    card_na_count = sum(
        1 for c in chunks if c.chunk_kind == "property_card" and "N/A" in c.body_text
    )
    bad_bbox = 0
    for c in chunks:
        try:
            json.loads(c.bbox_json)
        except json.JSONDecodeError:
            bad_bbox += 1
    oversize_ids = sum(
        1 for c in chunks if len(c.chunk_id.encode("utf-8")) > FIELD_BYTE_LIMITS["chunk_id"]
    )
    text_children = sum(1 for c in chunks if re.search(r"#c\d+$", c.chunk_id))
    table_children = sum(1 for c in chunks if re.search(r"#t\d+$", c.chunk_id))
    card_children = sum(1 for c in chunks if "#cat_" in c.chunk_id)
    fp_check = next(
        (c.is_noise for c in chunks if c.chunk_id == "doc_d363c9a5c2c3_p2_text_437523a75412"),
        None,
    )
    return {
        "total_chunks": len(chunks),
        "by_kind": dict(kind_counts),
        "by_block_type": dict(type_counts),
        "by_lang": dict(lang_counts),
        "is_noise_count": noise_count,
        "is_noise_pct": round(100.0 * noise_count / max(1, len(chunks)), 2),
        "card_na_count": card_na_count,
        "corrupted_bbox_json_count": bad_bbox,
        "oversize_chunk_id_count": oversize_ids,
        "fp_sample_is_noise": fp_check,
        "parent_child_slices": {
            "text_children": text_children,
            "table_children": table_children,
            "card_category_children": card_children,
        },
    }


def _embed_all_parallel(
    chunks: list[ChunkDocument],
    client: DashScopeClient,
    *,
    model_id: str,
    batch_size: int = 20,
    max_workers: int = 5,
) -> tuple[list[ChunkDocument], float]:
    t0 = time.perf_counter()
    texts = [
        (c.searchable_text or c.body_text or c.chunk_id).strip() or c.chunk_id
        for c in chunks
    ]
    unique_texts = list(dict.fromkeys(texts))
    batches = [
        unique_texts[i : i + batch_size]
        for i in range(0, len(unique_texts), batch_size)
    ]
    print(
        f"[embed] model={model_id} total_chunks={len(chunks)} unique_texts={len(unique_texts)} "
        f"batches={len(batches)} batch_size={batch_size} workers={max_workers}",
        flush=True,
    )
    embed_fn = dashscope_embedder(
        client, model_id=model_id, dimensions=DENSE_DIM, batch_size=batch_size
    )
    vec_by_text: dict[str, list[float]] = {}
    done_batches = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        fut_to_batch = {pool.submit(embed_fn, batch): batch for batch in batches}
        for fut in as_completed(fut_to_batch):
            batch = fut_to_batch[fut]
            vecs = fut.result()
            for txt, vec in zip(batch, vecs, strict=True):
                vec_by_text[txt] = vec
            done_batches += 1
            if done_batches % 50 == 0 or done_batches == len(batches):
                elapsed = time.perf_counter() - t0
                print(
                    f"[embed] progress {done_batches}/{len(batches)} batches "
                    f"({elapsed:.1f}s)",
                    flush=True,
                )
    attached = [
        replace(chunk, dense_vector=vec_by_text[txt])
        for chunk, txt in zip(chunks, texts, strict=True)
    ]
    return attached, round(time.perf_counter() - t0, 2)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-db", default=DEFAULT_PG_DB)
    parser.add_argument("--collection", default=DEFAULT_COLLECTION)
    parser.add_argument("--alias", default=DEFAULT_ALIAS)
    parser.add_argument("--embedding-model", default=DEFAULT_EMBEDDING_MODEL)
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument("--max-workers", type=int, default=5)
    parser.add_argument("--recreate", action="store_true", help="Drop & recreate target V2 collection")
    args = parser.parse_args()

    _assert_safe_targets(args.pg_db, args.collection, args.alias)
    settings = get_settings()
    if not settings.dashscope_api_key:
        raise SystemExit("DASHSCOPE_API_KEY is required for live embedding")

    t_start = time.perf_counter()
    dsn = (
        f"postgresql://{quote_plus(settings.pg_user)}:{quote_plus(settings.pg_password)}"
        f"@{settings.pg_host}:{settings.pg_port}/{args.pg_db}"
    )

    raw_client = MilvusClient(uri=settings.milvus_uri, timeout=30)
    try:
        frozen_before = raw_client.get_collection_stats(FROZEN_COLLECTION).get("row_count")
        print(f"[safety] frozen {FROZEN_COLLECTION} row_count_before={frozen_before}", flush=True)
        if args.recreate and raw_client.has_collection(args.collection):
            print(f"[milvus] dropping existing {args.collection}", flush=True)
            raw_client.drop_collection(args.collection)
    finally:
        raw_client.close()

    print(f"[pg] loading read-only snapshot from {args.pg_db} ...", flush=True)
    docs_by_id, block_list, grouped_props, aliases = _load_stress100_snapshot(dsn)
    print(
        f"[pg] docs={len(docs_by_id)} active_blocks={len(block_list)} "
        f"card_groups={len(grouped_props)} aliases={len(aliases)}",
        flush=True,
    )

    chunks: list[ChunkDocument] = []
    for block in block_list:
        doc = docs_by_id.get(str(block["doc_id"]))
        if doc is None:
            continue
        chunks.extend(build_v2_parsed_chunks(block, doc, alias_registry=aliases))

    for (grade_id, doc_id), rows in sorted(grouped_props.items()):
        doc = docs_by_id.get(doc_id)
        if doc is None:
            continue
        first = rows[0]
        canonical_grade = str(first.get("canonical_grade") or grade_id)
        family = str(first.get("grade_polymer_family") or doc.get("polymer_family") or "MULTI")
        manufacturer = first.get("grade_manufacturer") or doc.get("manufacturer")
        chunks.extend(
            build_v2_property_card_chunks(
                rows,
                grade_id=grade_id,
                canonical_grade=canonical_grade,
                doc_id=doc_id,
                polymer_family=family,
                doc_type=str(doc.get("doc_type") or "TDS"),
                manufacturer=str(manufacturer) if manufacturer else None,
                scope_tag=str(doc.get("scope_tag") or "public"),
                alias_registry=aliases,
            )
        )

    audit = _audit_chunks(chunks)
    print(f"[audit] {json.dumps(audit, ensure_ascii=False)}", flush=True)
    if audit["card_na_count"] != 0:
        raise SystemExit(f"Audit failed: card_na_count={audit['card_na_count']}")
    if audit["corrupted_bbox_json_count"] != 0:
        raise SystemExit(f"Audit failed: corrupted_bbox_json_count={audit['corrupted_bbox_json_count']}")
    if audit["oversize_chunk_id_count"] != 0:
        raise SystemExit(f"Audit failed: oversize_chunk_id_count={audit['oversize_chunk_id_count']}")

    ds_client = DashScopeClient(
        settings.llm_cache_dir,
        api_key=settings.dashscope_api_key,
        base_url=settings.dashscope_base_url,
        rerank_url=settings.dashscope_rerank_url,
        rerank_api_format=settings.rerank_api_format,
    )
    attached, embed_s = _embed_all_parallel(
        chunks,
        ds_client,
        model_id=args.embedding_model,
        batch_size=args.batch_size,
        max_workers=args.max_workers,
    )

    t_upsert = time.perf_counter()
    store = MilvusIndexStore(
        settings.milvus_uri,
        collection_name=args.collection,
        schema_version="v2",
        expected_embedding_model=args.embedding_model,
        timeout=60,
    )
    try:
        store.ensure_ready(force=True)
        total = len(attached)
        for start in range(0, total, 128):
            store.upsert_chunks(attached[start : start + 128])
            if ((start // 128) + 1) % 40 == 0 or start + 128 >= total:
                print(f"[milvus] upserted {min(start + 128, total)}/{total}", flush=True)
        store.flush()
        store.ensure_ready(force=True)
        store.bind_alias(args.alias, args.collection)
        alias_info = store.describe_alias(args.alias)
        col_stats = store.client.get_collection_stats(args.collection)
        frozen_after = store.client.get_collection_stats(FROZEN_COLLECTION).get("row_count")
    finally:
        store.close()
    upsert_s = round(time.perf_counter() - t_upsert, 2)
    total_s = round(time.perf_counter() - t_start, 2)
    mem = _docker_milvus_mem()

    report = {
        "pg_db": args.pg_db,
        "collection": args.collection,
        "alias": args.alias,
        "alias_info": alias_info,
        "embedding_model": args.embedding_model,
        "collection_stats": col_stats,
        "frozen_collection": FROZEN_COLLECTION,
        "frozen_row_count_before": frozen_before,
        "frozen_row_count_after": frozen_after,
        "audit": audit,
        "timing_s": {
            "embed_s": embed_s,
            "upsert_flush_alias_s": upsert_s,
            "total_s": total_s,
        },
        "milvus_docker_mem": mem,
    }
    print(f"[done] {json.dumps(report, ensure_ascii=False, indent=2)}", flush=True)
    if frozen_before != frozen_after:
        raise SystemExit(
            f"SAFETY VIOLATION: frozen {FROZEN_COLLECTION} changed {frozen_before} -> {frozen_after}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
