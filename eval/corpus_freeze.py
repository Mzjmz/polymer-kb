"""Freeze the 12-PDF eval corpus and build the E0 PyPDF baseline index.

Once ``data/eval/corpus_manifest.lock.json`` has ``frozen: true``, this module
refuses to call MinerU or rewrite the corpus. ``--verify-only`` checks PDF
hashes, parse-cache hashes, PostgreSQL rows, and both Milvus collections
without opening a MinerU client.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from psycopg.rows import dict_row
from pypdf import PdfReader

from eval.tds_generator import TDS_DOCUMENTS, generate_tds_pdfs
from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.clients.mineru import MinerUClient
from polymer_kb.config import get_settings
from polymer_kb.db.connection import connect
from polymer_kb.domain.identity import extract_exact_tokens
from polymer_kb.ingestion.pipeline import DocumentMetadata, ingest_pdf_file
from polymer_kb.sync.milvus_store import MilvusIndexStore
from polymer_kb.sync.property_card import ChunkDocument
from polymer_kb.sync.reconcile import check_reconcile, repair_reconcile
from polymer_kb.sync.worker import (
    MilvusSyncWorker,
    attach_dense_vectors,
    dashscope_embedder,
    redact_secrets,
)

E0_COLLECTION = "polymer_eval_e0_pypdf"
E1_COLLECTION = "polymer_knowledge_chunks"
LOCK_NAME = "corpus_manifest.lock.json"
CHUNK_CHARS = 800
CHUNK_OVERLAP = 120
PAPER_ROOT = Path(r"E:\高分子材料论文")

PAPER_DOCUMENTS: tuple[dict[str, str | None], ...] = (
    {
        "file_name": "004_中国塑料_2026_二乙基次磷酸铝形貌调控及其在阻燃增韧环氧树脂中的应用.pdf",
        "doc_type": "PAPER",
        "polymer_family": "EPOXY",
        "language": "zh",
        "manufacturer": None,
        "primary_canonical_grade": None,
    },
    {
        "file_name": (
            "081_Polymers_2026_High-Performance PA6 Composites Reinforced with "
            "Recycled Aramid Fibers from Fire.pdf"
        ),
        "doc_type": "PAPER",
        "polymer_family": "MULTI",
        "language": "en",
        "manufacturer": None,
        "primary_canonical_grade": None,
    },
    {
        "file_name": "002_中国塑料_2026_无卤阻燃聚碳酸酯作用机理及研究进展.pdf",
        "doc_type": "PAPER",
        "polymer_family": "PC",
        "language": "zh",
        "manufacturer": None,
        "primary_canonical_grade": None,
    },
    {
        "file_name": (
            "014_中国塑料_2026_微胶囊型自修复碳纤维增强环氧基复合材料的成型性能研究.pdf"
        ),
        "doc_type": "PAPER",
        "polymer_family": "EPOXY",
        "language": "zh",
        "manufacturer": None,
        "primary_canonical_grade": None,
    },
    {
        "file_name": "028_中国塑料_2026_氮磷超支化阻燃剂的合成及其在环氧树脂中的应用.pdf",
        "doc_type": "PAPER",
        "polymer_family": "EPOXY",
        "language": "zh",
        "manufacturer": None,
        "primary_canonical_grade": None,
    },
    {
        "file_name": (
            "041_ACSOmega_2026_Polycarbonate Composites Reinforced with "
            "Spartium junceum L. Fibers A Promising.pdf"
        ),
        "doc_type": "PAPER",
        "polymer_family": "PC",
        "language": "en",
        "manufacturer": None,
        "primary_canonical_grade": None,
    },
    {
        "file_name": (
            "080_Polymers_2026_Synergistic Flame Retardancy of Epoxy Resin with "
            "Aminated Multi-Walled Carbon Na.pdf"
        ),
        "doc_type": "PAPER",
        "polymer_family": "EPOXY",
        "language": "en",
        "manufacturer": None,
        "primary_canonical_grade": None,
    },
    {
        "file_name": (
            "082_RSCAdv_2025_A novel DOPO-containing polymer derived from a "
            "main-chain benzoxazine synthesis,.pdf"
        ),
        "doc_type": "PAPER",
        "polymer_family": "EPOXY",
        "language": "en",
        "manufacturer": None,
        "primary_canonical_grade": None,
    },
)


class CorpusFrozenError(RuntimeError):
    """The eval corpus is frozen, so MinerU must not run again."""


class CorpusVerifyError(RuntimeError):
    """A frozen lock does not match the files, PostgreSQL, or Milvus."""


class TdsQualityError(RuntimeError):
    """A generated TDS did not produce the required approved and deferred rows."""


@dataclass(frozen=True, slots=True)
class CorpusSpec:
    file_name: str
    source_kind: str
    doc_type: str
    polymer_family: str
    language: str
    manufacturer: str | None
    primary_canonical_grade: str | None

    def resolve_path(self, tds_dir: Path) -> Path:
        if self.source_kind == "tds":
            return tds_dir / self.file_name
        return PAPER_ROOT / self.file_name


def corpus_specs() -> list[CorpusSpec]:
    """Papers first, in the stage order, then the four generated TDS files."""

    specs = [
        CorpusSpec(
            file_name=str(row["file_name"]),
            source_kind="paper",
            doc_type=str(row["doc_type"]),
            polymer_family=str(row["polymer_family"]),
            language=str(row["language"]),
            manufacturer=None if row["manufacturer"] is None else str(row["manufacturer"]),
            primary_canonical_grade=(
                None
                if row["primary_canonical_grade"] is None
                else str(row["primary_canonical_grade"])
            ),
        )
        for row in PAPER_DOCUMENTS
    ]
    for row in TDS_DOCUMENTS:
        specs.append(
            CorpusSpec(
                file_name=row["file_name"],
                source_kind="tds",
                doc_type=row["doc_type"],
                polymer_family=row["polymer_family"],
                language=row["language"],
                manufacturer=row["manufacturer"],
                primary_canonical_grade=row["primary_canonical_grade"],
            )
        )
    return specs


def lock_path() -> Path:
    settings = get_settings()
    return settings.eval_dir / LOCK_NAME


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def assert_corpus_mutable(path: Path | None = None) -> None:
    """Raise when a frozen lock would be parsed or rewritten."""

    target = path or lock_path()
    if not target.is_file():
        return
    payload = json.loads(target.read_text(encoding="utf-8"))
    if payload.get("frozen") is True or payload.get("mineru_locked") is True:
        raise CorpusFrozenError(
            "corpus_manifest.lock.json is frozen; refusing MinerU re-parse "
            "and refusing to modify the corpus. Pass --verify-only."
        )


def _fetchall(conn: Any, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(sql, params or {})
        return list(cursor.fetchall())


def _ready_doc(conn: Any, pdf_sha: str) -> dict[str, Any] | None:
    rows = _fetchall(
        conn,
        """
        SELECT doc_id, sha256, file_name, parse_status, parser_fingerprint,
               doc_type, polymer_family, manufacturer
        FROM raw_documents
        WHERE sha256 = %(sha)s
          AND parse_status = 'ready_for_index'
          AND is_latest_revision IS TRUE
        """,
        {"sha": pdf_sha},
    )
    return rows[0] if rows else None


def _retire_replaced_file(conn: Any, file_name: str, pdf_sha: str) -> list[str]:
    rows = _fetchall(
        conn,
        """
        SELECT doc_id
        FROM raw_documents
        WHERE file_name = %(name)s
          AND sha256 <> %(sha)s
        """,
        {"name": file_name, "sha": pdf_sha},
    )
    removed: list[str] = []
    for row in rows:
        doc_id = str(row["doc_id"])
        conn.execute("DELETE FROM raw_documents WHERE doc_id = %(doc_id)s", {"doc_id": doc_id})
        removed.append(doc_id)
    return removed


def _cache_entries(cache_root: Path, pdf_sha: str) -> list[dict[str, str]]:
    folder = cache_root / pdf_sha
    if not folder.is_dir():
        raise FileNotFoundError(f"parse cache missing for {pdf_sha}")
    entries: list[dict[str, str]] = []
    for path in sorted(item for item in folder.rglob("*") if item.is_file()):
        entries.append(
            {
                "path": path.relative_to(cache_root).as_posix(),
                "sha256": sha256_file(path),
            }
        )
    if not entries:
        raise FileNotFoundError(f"parse cache empty for {pdf_sha}")
    return entries


def _doc_stats(conn: Any, doc_id: str) -> dict[str, int]:
    row = _fetchall(
        conn,
        """
        SELECT
            (SELECT COUNT(*) FROM parsed_blocks pb
              WHERE pb.doc_id = %(doc_id)s AND pb.is_active_parse IS TRUE) AS blocks_total,
            (SELECT COUNT(*) FROM parsed_blocks pb
              WHERE pb.doc_id = %(doc_id)s AND pb.is_active_parse IS TRUE
                AND pb.block_type = 'table') AS tables_total,
            (SELECT COUNT(*) FROM parsed_blocks pb
              WHERE pb.doc_id = %(doc_id)s AND pb.is_active_parse IS TRUE
                AND pb.block_type = 'table'
                AND COALESCE(pb.table_grid_json->>'has_valid_header', 'false') = 'false'
            ) AS headerless_tables,
            (SELECT COUNT(*) FROM material_properties mp
              WHERE mp.doc_id = %(doc_id)s AND mp.is_latest_revision IS TRUE
                AND mp.review_status = 'auto_approved') AS auto_approved,
            (SELECT COUNT(*) FROM material_properties mp
              WHERE mp.doc_id = %(doc_id)s AND mp.is_latest_revision IS TRUE
                AND mp.review_status = 'pending_review') AS pending_review,
            (SELECT COUNT(*) FROM material_properties mp
              WHERE mp.doc_id = %(doc_id)s AND mp.is_latest_revision IS TRUE
                AND mp.review_status = 'conflict') AS conflict,
            (SELECT COUNT(*) FROM material_properties mp
              WHERE mp.doc_id = %(doc_id)s AND mp.is_latest_revision IS TRUE
                AND mp.value_relation = 'plus_minus_unsupported') AS plus_minus,
            (SELECT COUNT(*) FROM review_queue rq
              WHERE rq.doc_id = %(doc_id)s AND rq.is_safe_deferral IS TRUE
                AND rq.status = 'open') AS safe_deferral,
            (SELECT COUNT(*) FROM v_searchable_properties v
              WHERE v.doc_id = %(doc_id)s) AS searchable_properties
        """,
        {"doc_id": doc_id},
    )[0]
    return {key: int(row[key]) for key in row}


def _ingest_one(
    conn: Any,
    spec: CorpusSpec,
    pdf_path: Path,
    *,
    mineru_client: MinerUClient,
    dashscope_client: DashScopeClient,
) -> dict[str, Any]:
    pdf_sha = sha256_file(pdf_path)
    ready = _ready_doc(conn, pdf_sha)
    removed = _retire_replaced_file(conn, spec.file_name, pdf_sha)
    if ready is not None:
        stats = _doc_stats(conn, str(ready["doc_id"]))
        print(
            f"skip {spec.file_name} doc_id={ready['doc_id']} "
            f"auto_approved={stats['auto_approved']} safe_deferral={stats['safe_deferral']}",
            flush=True,
        )
        return {
            "doc_id": str(ready["doc_id"]),
            "pdf_sha256": pdf_sha,
            "parser_fingerprint": ready["parser_fingerprint"],
            "skipped_existing": True,
            "retired_doc_ids": removed,
            "stats": stats,
        }
    metadata = DocumentMetadata(
        doc_type=spec.doc_type,  # type: ignore[arg-type]
        polymer_family=spec.polymer_family,  # type: ignore[arg-type]
        manufacturer=spec.manufacturer,
        primary_canonical_grade=spec.primary_canonical_grade,
        file_name=spec.file_name,
        scope_tag="public",
    )
    result = ingest_pdf_file(
        conn,
        pdf_path,
        metadata,
        mineru_client=mineru_client,
        dashscope_client=dashscope_client,
    )
    stats = _doc_stats(conn, result.doc_id)
    print(
        f"ingested {spec.file_name} doc_id={result.doc_id} "
        f"blocks={stats['blocks_total']} auto_approved={stats['auto_approved']} "
        f"pending={stats['pending_review']} safe_deferral={stats['safe_deferral']} "
        f"headerless={stats['headerless_tables']} plus_minus={stats['plus_minus']}",
        flush=True,
    )
    return {
        "doc_id": result.doc_id,
        "pdf_sha256": pdf_sha,
        "parser_fingerprint": result.parser_fingerprint,
        "skipped_existing": False,
        "retired_doc_ids": removed,
        "stats": stats,
    }


def _require_tds_quality(conn: Any, documents: list[dict[str, Any]]) -> None:
    tds = [row for row in documents if row["source_kind"] == "tds"]
    problems: list[str] = []
    headerless = 0
    plus_minus = 0
    for row in tds:
        stats = row["stats"]
        headerless += int(stats["headerless_tables"])
        plus_minus += int(stats["plus_minus"])
        if int(stats["auto_approved"]) < 6:
            problems.append(
                f"{row['file_name']} auto_approved={stats['auto_approved']} < 6"
            )
    ultramid = next(row for row in tds if "ultramid" in row["file_name"])
    if int(ultramid["stats"]["headerless_tables"]) < 1:
        problems.append("Ultramid TDS has no headerless table")
    if int(ultramid["stats"]["safe_deferral"]) < 1:
        problems.append("Ultramid TDS has no open safe_deferral review row")
    if plus_minus < 1:
        problems.append("no plus_minus_unsupported property row in the TDS set")
    if headerless < 1:
        problems.append("no headerless table in the TDS set")
    if problems:
        raise TdsQualityError("; ".join(problems))


def _print_tds_rows(conn: Any, doc_ids: list[str]) -> None:
    rows = _fetchall(
        conn,
        """
        SELECT rd.file_name, g.canonical_grade, mp.property_name_std,
               mp.raw_value_str, mp.raw_unit, mp.review_status, mp.value_relation,
               mp.condition_state, mp.condition_temp_c, mp.condition_humidity_pct,
               mp.condition_load_mpa, mp.condition_thickness_mm, mp.enum_value_std
        FROM material_properties mp
        JOIN material_grades g ON g.grade_id = mp.grade_id
        JOIN raw_documents rd ON rd.doc_id = mp.doc_id
        WHERE mp.doc_id = ANY(%(ids)s)
          AND mp.is_latest_revision IS TRUE
          AND rd.doc_type = 'TDS'
        ORDER BY rd.file_name, g.canonical_grade, mp.property_name_std, mp.raw_value_str
        """,
        {"ids": doc_ids},
    )
    print(f"tds_property_rows={len(rows)}", flush=True)
    for row in rows:
        print(
            " | ".join(
                [
                    str(row["file_name"]),
                    str(row["canonical_grade"]),
                    str(row["property_name_std"]),
                    str(row["raw_value_str"]),
                    str(row["raw_unit"]),
                    str(row["review_status"]),
                    str(row["value_relation"]),
                    str(row["condition_state"]),
                    str(row["condition_load_mpa"]),
                    str(row["condition_thickness_mm"]),
                    str(row["enum_value_std"]),
                ]
            ),
            flush=True,
        )


def _split_page_text(text: str, *, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    folded = " ".join(text.split())
    if not folded:
        return []
    if len(folded) <= size:
        return [folded]
    stride = size - overlap
    if stride < 1:
        raise ValueError("chunk overlap must be smaller than chunk size")
    pieces: list[str] = []
    start = 0
    while start < len(folded):
        piece = folded[start : start + size].strip()
        if piece:
            pieces.append(piece)
        if start + size >= len(folded):
            break
        start += stride
    return pieces


def _e0_chunks(spec: CorpusSpec, pdf_path: Path, doc_id: str) -> list[ChunkDocument]:
    reader = PdfReader(str(pdf_path))
    grade = spec.primary_canonical_grade or ""
    chunks: list[ChunkDocument] = []
    for page_index, page in enumerate(reader.pages, start=1):
        raw = page.extract_text() or ""
        for piece_index, piece in enumerate(_split_page_text(raw)):
            chunk_id = f"e0_{doc_id}_p{page_index:03d}_{piece_index:03d}"
            tokens = " ".join(extract_exact_tokens(piece))
            header = f"{spec.file_name} p{page_index}"
            chunks.append(
                ChunkDocument(
                    chunk_id=chunk_id,
                    chunk_kind="parsed_chunk",
                    block_type="text",
                    doc_id=doc_id,
                    block_id=chunk_id,
                    doc_type=spec.doc_type,
                    polymer_family=spec.polymer_family,
                    canonical_grade=grade,
                    page_no=page_index,
                    bbox_json=json.dumps({"page": page_index}, separators=(",", ":")),
                    trust_level="raw_fact",
                    is_searchable=True,
                    scope_tag="public",
                    header_context=header,
                    body_text=piece,
                    footnote_text="",
                    searchable_text=piece,
                    exact_tokens=tokens,
                )
            )
    if not chunks:
        raise RuntimeError(f"pypdf extracted no text from {spec.file_name}")
    return chunks


def _replace_e0(store: MilvusIndexStore, chunks: list[ChunkDocument], embed_fn: Any) -> int:
    store.ensure_ready()
    existing = store.list_chunk_ids()
    if existing:
        store.delete_chunks(existing)
    embedded = attach_dense_vectors(embed_fn, chunks, batch_size=10)
    store.upsert_chunks(embedded)
    store.flush()
    stored = store.list_chunk_ids(chunk_kind="parsed_chunk")
    if len(stored) != len(chunks):
        raise RuntimeError(
            f"E0 upsert stored {len(stored)} chunks, expected {len(chunks)}"
        )
    return len(stored)


def _sync_until_clean(database_url: str, store: MilvusIndexStore, embed_fn: Any) -> dict[str, Any]:
    worker = MilvusSyncWorker(
        database_url,
        store,
        embed_fn,
        embed_batch_size=10,
    )
    summary = worker.drain(max_chunks_per_batch=80, max_batches=1000)
    if summary.failed_chunks:
        detail = redact_secrets("; ".join(summary.errors[:5]))
        raise RuntimeError(f"outbox drain failed for {summary.failed_chunks} chunks: {detail}")
    with connect(database_url) as conn:
        report = check_reconcile(conn, store)
        if report.total_diff != 0:
            report = repair_reconcile(conn, store, embed_fn, embed_batch_size=10)
    if report.total_diff != 0:
        raise RuntimeError(f"reconcile total_diff={report.total_diff} after repair")
    return report.as_dict()


def _aggregate(documents: list[dict[str, Any]], conn: Any, doc_ids: list[str]) -> dict[str, int]:
    cards = _fetchall(
        conn,
        """
        SELECT COUNT(*) AS property_cards
        FROM (
            SELECT DISTINCT grade_id, doc_id
            FROM v_searchable_properties
            WHERE doc_id = ANY(%(ids)s)
              AND value_role IN ('typical', 'nominal')
        ) cards
        """,
        {"ids": doc_ids},
    )[0]
    totals = {
        "blocks_total": 0,
        "tables_total": 0,
        "headerless_tables": 0,
        "auto_approved": 0,
        "pending_review": 0,
        "conflict": 0,
        "plus_minus_unsupported": 0,
        "safe_deferral": 0,
        "searchable_properties": 0,
    }
    for row in documents:
        stats = row["stats"]
        for key in totals:
            source = "plus_minus" if key == "plus_minus_unsupported" else key
            totals[key] += int(stats[source])
    totals["property_cards"] = int(cards["property_cards"])
    return totals


def _document_record(
    spec: CorpusSpec,
    pdf_path: Path,
    ingested: dict[str, Any],
    cache_files: list[dict[str, str]],
) -> dict[str, Any]:
    stats = ingested["stats"]
    return {
        "file_name": spec.file_name,
        "source_kind": spec.source_kind,
        "language": spec.language,
        "doc_id": ingested["doc_id"],
        "doc_type": spec.doc_type,
        "polymer_family": spec.polymer_family,
        "manufacturer": spec.manufacturer,
        "primary_canonical_grade": spec.primary_canonical_grade,
        "pdf_sha256": ingested["pdf_sha256"],
        "pdf_bytes": pdf_path.stat().st_size,
        "parser_fingerprint": ingested["parser_fingerprint"],
        "parse_status": "ready_for_index",
        "skipped_existing": ingested["skipped_existing"],
        "parse_cache_files": cache_files,
        "blocks_total": stats["blocks_total"],
        "tables_total": stats["tables_total"],
        "headerless_tables": stats["headerless_tables"],
        "auto_approved": stats["auto_approved"],
        "pending_review": stats["pending_review"],
        "conflict": stats["conflict"],
        "plus_minus_unsupported": stats["plus_minus"],
        "safe_deferral": stats["safe_deferral"],
        "searchable_properties": stats["searchable_properties"],
    }


def freeze_corpus() -> dict[str, Any]:
    """Ingest any uncached PDF once, sync Milvus, build E0, and write the lock."""

    assert_corpus_mutable()
    settings = get_settings()
    tds_dir = settings.project_root / "data" / "raw_pdfs" / "tds"
    generate_tds_pdfs(tds_dir, force=False)
    specs = corpus_specs()
    for spec in specs:
        path = spec.resolve_path(tds_dir)
        if not path.is_file():
            raise FileNotFoundError(f"corpus PDF missing: {path}")

    mineru = MinerUClient(
        settings.parsed_cache_dir,
        api_key=settings.mineru_api_key,
        base_url=settings.mineru_api_base_url,
        allow_fake_ip_proxy=(
            getattr(settings, "mineru_allow_fake_ip_proxy", False) is True
        ),
        timeout=300.0,
        max_polls=600,
        poll_interval_s=5.0,
    )
    dashscope = DashScopeClient(
        settings.llm_cache_dir,
        api_key=settings.dashscope_api_key,
        base_url=settings.dashscope_base_url,
    )
    main_store = MilvusIndexStore(
        settings.milvus_uri,
        settings.milvus_collection_name,
        timeout=120,
    )
    e0_store = MilvusIndexStore(settings.milvus_uri, E0_COLLECTION, timeout=120)
    try:
        ingested_rows: list[dict[str, Any]] = []
        for spec in specs:
            print(f"start {spec.file_name}", flush=True)
            with connect(settings.database_url) as conn:
                ingested_rows.append(
                    _ingest_one(
                        conn,
                        spec,
                        spec.resolve_path(tds_dir),
                        mineru_client=mineru,
                        dashscope_client=dashscope,
                    )
                )
        documents: list[dict[str, Any]] = []
        for spec, ingested in zip(specs, ingested_rows, strict=True):
            documents.append(
                {
                    **ingested,
                    "file_name": spec.file_name,
                    "source_kind": spec.source_kind,
                    "spec": spec,
                }
            )
        with connect(settings.database_url) as conn:
            _require_tds_quality(conn, documents)
            _print_tds_rows(conn, [row["doc_id"] for row in documents])
        embed_fn = dashscope_embedder(dashscope, model_id="text-embedding-v3", dimensions=1024)
        reconcile = _sync_until_clean(settings.database_url, main_store, embed_fn)
        e0_chunks: list[ChunkDocument] = []
        for spec, ingested in zip(specs, ingested_rows, strict=True):
            e0_chunks.extend(
                _e0_chunks(spec, spec.resolve_path(tds_dir), str(ingested["doc_id"]))
            )
        e0_count = _replace_e0(e0_store, e0_chunks, embed_fn)
        records: list[dict[str, Any]] = []
        with connect(settings.database_url) as conn:
            for spec, ingested in zip(specs, ingested_rows, strict=True):
                cache_files = _cache_entries(settings.parsed_cache_dir, ingested["pdf_sha256"])
                records.append(
                    _document_record(
                        spec,
                        spec.resolve_path(tds_dir),
                        ingested,
                        cache_files,
                    )
                )
            layer1 = _aggregate(documents, conn, [row["doc_id"] for row in documents])
        payload = {
            "frozen": True,
            "mineru_locked": True,
            "document_count": len(records),
            "e0_collection_name": E0_COLLECTION,
            "e1_to_e4b_collection_name": settings.milvus_collection_name or E1_COLLECTION,
            "e0_chunk_chars": CHUNK_CHARS,
            "e0_chunk_overlap": CHUNK_OVERLAP,
            "e0_chunk_count": e0_count,
            "reconcile_total_diff": int(reconcile["total_diff"]),
            "reconcile": {
                "expected_parsed_chunks": reconcile["expected_parsed_chunks"],
                "actual_parsed_chunks": reconcile["actual_parsed_chunks"],
                "expected_property_cards": reconcile["expected_property_cards"],
                "actual_property_cards": reconcile["actual_property_cards"],
                "total_diff": reconcile["total_diff"],
            },
            "layer1": layer1,
            "documents": records,
        }
        if payload["reconcile_total_diff"] != 0:
            raise RuntimeError("refusing to freeze because reconcile_total_diff is not 0")
        if payload["e1_to_e4b_collection_name"] != E1_COLLECTION:
            payload["e1_to_e4b_collection_name"] = E1_COLLECTION
        target = lock_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        print(
            f"frozen documents={len(records)} e0_chunks={e0_count} "
            f"reconcile_total_diff=0 lock={target}",
            flush=True,
        )
        return payload
    finally:
        mineru.close()
        dashscope.close()
        main_store.close()
        e0_store.close()


def _expected_pdf(spec_row: dict[str, Any], tds_dir: Path) -> Path:
    if spec_row["source_kind"] == "tds":
        return tds_dir / spec_row["file_name"]
    return PAPER_ROOT / spec_row["file_name"]


def verify_frozen_corpus() -> dict[str, Any]:
    """Check the lock against files, PostgreSQL, and Milvus. No MinerU client."""

    target = lock_path()
    if not target.is_file():
        raise CorpusVerifyError("corpus_manifest.lock.json is missing")
    payload = json.loads(target.read_text(encoding="utf-8"))
    if payload.get("frozen") is not True or payload.get("mineru_locked") is not True:
        raise CorpusVerifyError("corpus lock is not frozen")
    documents = payload.get("documents")
    if not isinstance(documents, list) or len(documents) != 12:
        raise CorpusVerifyError("corpus lock must list 12 documents")
    if int(payload.get("reconcile_total_diff", -1)) != 0:
        raise CorpusVerifyError("corpus lock reconcile_total_diff is not 0")
    settings = get_settings()
    tds_dir = settings.project_root / "data" / "raw_pdfs" / "tds"
    doc_ids: list[str] = []
    for row in documents:
        pdf_path = _expected_pdf(row, tds_dir)
        if sha256_file(pdf_path) != row["pdf_sha256"]:
            raise CorpusVerifyError(f"pdf sha256 mismatch for {row['file_name']}")
        cache_root = settings.parsed_cache_dir
        for entry in row["parse_cache_files"]:
            cache_path = cache_root / entry["path"]
            if sha256_file(cache_path) != entry["sha256"]:
                raise CorpusVerifyError(f"parse cache sha256 mismatch for {entry['path']}")
        doc_ids.append(str(row["doc_id"]))
    with connect(settings.database_url) as conn:
        rows = _fetchall(
            conn,
            """
            SELECT doc_id, sha256, parse_status, is_latest_revision
            FROM raw_documents
            WHERE doc_id = ANY(%(ids)s)
            """,
            {"ids": doc_ids},
        )
    by_id = {str(row["doc_id"]): row for row in rows}
    for row in documents:
        stored = by_id.get(str(row["doc_id"]))
        if stored is None:
            raise CorpusVerifyError(f"missing PostgreSQL document {row['doc_id']}")
        if stored["sha256"] != row["pdf_sha256"]:
            raise CorpusVerifyError(f"PostgreSQL sha256 mismatch for {row['doc_id']}")
        if stored["parse_status"] != "ready_for_index" or stored["is_latest_revision"] is not True:
            raise CorpusVerifyError(f"{row['doc_id']} is not ready_for_index")
    main_store = MilvusIndexStore(
        settings.milvus_uri,
        payload.get("e1_to_e4b_collection_name") or E1_COLLECTION,
        timeout=120,
    )
    e0_store = MilvusIndexStore(
        settings.milvus_uri,
        payload.get("e0_collection_name") or E0_COLLECTION,
        timeout=120,
    )
    try:
        with connect(settings.database_url) as conn:
            report = check_reconcile(conn, main_store)
        if report.total_diff != 0:
            raise CorpusVerifyError(f"live reconcile total_diff={report.total_diff}")
        e0_ids = e0_store.list_chunk_ids()
        if not e0_ids:
            raise CorpusVerifyError("E0 collection is empty")
        if len(e0_ids) != int(payload["e0_chunk_count"]):
            raise CorpusVerifyError(
                f"E0 chunk count {len(e0_ids)} != lock {payload['e0_chunk_count']}"
            )
    finally:
        main_store.close()
        e0_store.close()
    print(
        f"verify-only ok documents=12 e0_chunks={payload['e0_chunk_count']} "
        "reconcile_total_diff=0",
        flush=True,
    )
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Freeze or verify the eval PDF corpus")
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Check the frozen lock without calling MinerU",
    )
    args = parser.parse_args(argv)
    try:
        if args.verify_only:
            verify_frozen_corpus()
        else:
            freeze_corpus()
    except Exception as exc:  # noqa: BLE001 - CLI boundary redacts secrets
        print(redact_secrets(f"{type(exc).__name__}: {exc}"), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
