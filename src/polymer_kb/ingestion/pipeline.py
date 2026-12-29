"""Stage 2 ingestion from a MinerU payload through the Milvus outbox.

L1 ``raw_documents``, L2 ``parsed_blocks``, L3 verification, and L4 grades run
in the caller transaction. This module does not commit. The CLI commits only
after ``ingest_pdf_file`` returns.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import re
import sys
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Literal

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from polymer_kb.clients.dashscope import (
    CacheMissInOfflineModeError,
    DashScopeClient,
    DashScopeConfigError,
    DashScopeError,
    NonZeroTemperatureError,
)
from polymer_kb.clients.mineru import MinerUClient
from polymer_kb.config import get_settings
from polymer_kb.contracts.egress import egress_scope_context
from polymer_kb.db.connection import connect
from polymer_kb.domain.families import POLYMER_FAMILIES, PolymerFamily
from polymer_kb.domain.identity import extract_exact_tokens
from polymer_kb.domain.properties import PROPERTY_VOCABULARY
from polymer_kb.ingestion.block_builder import ParsedBlockDraft, build_parsed_blocks
from polymer_kb.ingestion.conflicts import (
    _atomic,
    enqueue_property_card_outbox,
    persist_verified_properties,
    reconcile_conflict_groups_and_partition,
    supersede_document_revision,
)
from polymer_kb.ingestion.extractor import BlockExtractionResult, extract_block_properties
from polymer_kb.ingestion.grade_resolver import (
    DocumentGradeContext,
    GradeStore,
    alias_key,
    clean_grade_surface,
)
from polymer_kb.ingestion.tds_layout_adapters import extract_tds_plaintext_kv_tables
from polymer_kb.ingestion.verifier import VerifiedPropertyDraft, verify_block_extraction

DocType = Literal["TDS", "PAPER", "PATENT", "LAB_EXPERIMENT", "PROJECT_REPORT"]
TextExtractMode = Literal["auto", "all", "none"]

_DOC_TYPES = frozenset({"TDS", "PAPER", "PATENT", "LAB_EXPERIMENT", "PROJECT_REPORT"})
_FAMILIES = POLYMER_FAMILIES
_TEXT_MODES = frozenset({"auto", "all", "none"})
_VALID_CONDITION_STATES = frozenset({"dry", "conditioned", "unspecified"})
_SAFE_DEFER_REASONS = frozenset(
    {
        "headerless_table_unmerged",
        "table_caption_condition_deferred",
        "unknown_property",
    }
)
_GENERIC_HEADER_KEYS = frozenset(
    {
        "value",
        "values",
        "typical",
        "typ",
        "min",
        "max",
        "nominal",
        "nom",
        "dry",
        "dam",
        "cond",
        "conditioned",
        "property",
        "properties",
        "unit",
        "units",
        "standard",
        "standards",
        "method",
        "methods",
        "test method",
        "item",
        "name",
        "parameter",
        "典型值",
        "干态",
        "湿态",
        "属性",
        "单位",
        "标准",
    }
)
_MEASUREMENT_RE = re.compile(
    r"(?i)(?<!\d)\d+(?:\.\d+)?\s*"
    r"(?:MPa|GPa|psi|kJ/m|J/m|°C|℃|ppm/K|g/cm|Ω·cm|Ohm|%)"
)
_FLAME_RE = re.compile(r"(?i)\b(?:UL\s*94|V-0|V-1|V-2|5VA|5VB|HB)\b")
_STANDARD_SIGNAL_RE = re.compile(r"(?i)(?:\bISO\b|\bASTM\b|GB/T)")
_CITATION_RE = re.compile(r"(?i)(?:\bet\s+al\b|\bdoi\b|\bvol\.\b|\bpp\.\b|\[\d+\])")
_AFFILIATION_RE = re.compile(
    r"(?i)(?:\buniversity\b|\bdepartment\b|\binstitute\b|\blaboratory\b|\be-?mail\b|@)"
)
_SHA_RE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class DocumentMetadata:
    """Caller-supplied identity for one ingested document."""

    doc_id: str | None = None
    sha256: str | None = None
    revision_group_key: str | None = None
    doc_revision: str = "v1"
    doc_type: DocType = "PAPER"
    polymer_family: PolymerFamily = "MULTI"
    manufacturer: str | None = None
    scope_tag: str = "public"
    source_url: str | None = None
    file_name: str | None = None
    primary_canonical_grade: str | None = None
    parser_fingerprint: str | None = None

    def __post_init__(self) -> None:
        if self.doc_type not in _DOC_TYPES:
            raise ValueError(f"unsupported doc_type: {self.doc_type!r}")
        if self.polymer_family not in _FAMILIES:
            raise ValueError(f"unsupported polymer_family: {self.polymer_family!r}")
        if not isinstance(self.scope_tag, str):
            raise TypeError("scope_tag must be a string")
        if "\x00" in self.scope_tag:
            raise ValueError("scope_tag must not contain NUL bytes")
        if len(self.scope_tag) > 64:
            raise ValueError("scope_tag exceeds 64 characters")
        if not self.scope_tag.strip():
            raise ValueError("scope_tag must not be blank")


@dataclass(frozen=True, slots=True)
class IngestionResult:
    """Counts from one uncommitted Stage 2 ingestion."""

    doc_id: str
    sha256: str
    revision_group_key: str
    doc_revision: str
    parser_fingerprint: str | None
    parse_status: str
    blocks_total: int
    tables_total: int
    tables_merged: int
    headerless_safe_deferrals: int
    blocks_extracted: int
    candidates_extracted: int
    properties_inserted: int
    auto_approved_count: int
    pending_review_count: int
    conflict_count: int
    safe_deferral_count: int
    grades_created: int
    outbox_parsed_chunk_count: int
    outbox_property_card_count: int
    superseded_doc_ids: list[str]
    extraction_parse_failures: int = 0

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready copy of this result."""

        return asdict(self)


class CrossTenantOverwriteError(ValueError):
    """Raised when an ingestion attempts to overwrite a document in another tenant scope."""


_EA_SCOPE_COL_SQL = """
SELECT EXISTS (
    SELECT 1
    FROM information_schema.columns
    WHERE table_schema = current_schema()
      AND table_name = 'entity_aliases'
      AND column_name = 'scope_tag'
) AS has_col
"""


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
    sp_name = "_polymer_kb_pipe_ea_scope_sp"
    try:
        if use_sp:
            conn.execute(f"SAVEPOINT {sp_name}")
        cur = conn.execute(_EA_SCOPE_COL_SQL)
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


def _assert_no_cross_tenant_document_overwrite(
    conn: Connection[Any],
    *,
    doc_id: str,
    sha256: str,
    scope_tag: str,
) -> None:
    """Block overwriting an existing ``raw_documents`` row owned by another ``scope_tag``."""

    rows = _fetchall(
        conn,
        """
        SELECT doc_id, sha256, scope_tag
        FROM raw_documents
        WHERE doc_id = %(doc_id)s OR sha256 = %(sha256)s
        FOR UPDATE
        """,
        {"doc_id": doc_id, "sha256": sha256},
    )
    for existing in rows:
        existing_scope = existing.get("scope_tag")
        if existing_scope is not None and str(existing_scope) != scope_tag:
            raise CrossTenantOverwriteError(
                f"refusing cross-tenant overwrite for doc_id={doc_id!r} / "
                f"sha256={sha256[:12]!r}: existing scope_tag={existing_scope!r} "
                f"!= requested scope_tag={scope_tag!r}"
            )


def load_grade_store_from_db(
    conn: Connection[Any],
    *,
    scope_tag: str | None = None,
) -> GradeStore:
    """Hydrate grades and aliases already stored in PostgreSQL."""

    store = GradeStore()
    for row in _fetchall(
        conn,
        """
        SELECT grade_id, canonical_grade, polymer_family, manufacturer,
               base_grade_code, color_variant_code, exact_tokens
        FROM material_grades
        ORDER BY grade_id
        """,
    ):
        store.register_grade(
            grade_id=row["grade_id"],
            canonical_grade=row["canonical_grade"],
            polymer_family=row["polymer_family"],
            manufacturer=row["manufacturer"],
            base_grade_code=row["base_grade_code"],
            color_variant_code=row["color_variant_code"],
            exact_tokens=row["exact_tokens"],
        )
    has_scope_col = scope_tag is not None and _has_entity_alias_scope_column(conn)
    if has_scope_col:
        alias_rows = _fetchall(
            conn,
            """
            SELECT alias_text, grade_id, alias_type, approved, scope_tag
            FROM entity_aliases
            WHERE scope_tag = %(scope_tag)s
            ORDER BY alias_id
            """,
            {"scope_tag": scope_tag},
        )
    else:
        alias_rows = _fetchall(
            conn,
            """
            SELECT alias_text, grade_id, alias_type, approved
            FROM entity_aliases
            ORDER BY alias_id
            """,
        )
    for row in alias_rows:
        if store.get(row["grade_id"]) is None:
            continue
        raw_alias_scope = row.get("scope_tag")
        alias_scope = (
            str(raw_alias_scope).strip() or None
            if raw_alias_scope is not None
            else (scope_tag if has_scope_col else None)
        )
        store.register_alias(
            row["alias_text"],
            row["grade_id"],
            approved=bool(row["approved"]),
            alias_type=row["alias_type"] or "grade_alias",
            scope_tag=alias_scope,
        )
    return store


def sync_grade_store_to_db(
    conn: Connection[Any],
    store: GradeStore,
    *,
    scope_tag: str = "public",
) -> list[str]:
    """Insert grades and aliases that are not already stored.

    Existing ``grade_id`` or ``canonical_grade`` rows are left in place.
    A canonical name owned by a different ``grade_id`` raises ``ValueError``
    instead of inserting a property that would fail the foreign key.
    Returns the ``grade_id`` values inserted by this call.
    """

    clean_scope = str(scope_tag or "public").strip() or "public"
    exported = store.export_rows(scope_tag=clean_scope)
    grades = exported["material_grades"]
    inserted: list[str] = []
    if grades:
        existing = _fetchall(
            conn,
            """
            SELECT grade_id, canonical_grade
            FROM material_grades
            WHERE grade_id = ANY(%(ids)s)
               OR canonical_grade = ANY(%(names)s)
            """,
            {
                "ids": [row["grade_id"] for row in grades],
                "names": [row["canonical_grade"] for row in grades],
            },
        )
        by_id = {row["grade_id"]: row for row in existing}
        by_name = {row["canonical_grade"]: row for row in existing}
        for row in grades:
            current = by_id.get(row["grade_id"]) or by_name.get(row["canonical_grade"])
            if current is not None:
                if current["grade_id"] != row["grade_id"]:
                    raise ValueError(
                        f"canonical grade {row['canonical_grade']!r} already belongs to "
                        f"{current['grade_id']!r}"
                    )
                continue
            new_id = _insert_grade(conn, row)
            if new_id is not None:
                inserted.append(new_id)
                by_id[new_id] = row
                by_name[row["canonical_grade"]] = row
    has_scope_col = _has_entity_alias_scope_column(conn)
    for alias in exported["entity_aliases"]:
        row = dict(alias)
        raw_scope = row.get("scope_tag")
        if not (isinstance(raw_scope, str) and raw_scope.strip()):
            row["scope_tag"] = clean_scope
        _insert_alias(conn, row, has_scope_col=has_scope_col)
    return inserted


def ingest_mineru_payload(
    conn: Connection[Any],
    mineru_payload: Any,
    metadata: DocumentMetadata,
    *,
    dashscope_client: DashScopeClient,
    parser_run_id: str | None = None,
    enable_headerless_table_merge: bool | None = None,
    extract_text_blocks: TextExtractMode = "auto",
    model_id: str = "qwen-plus",
    prompt_version: str = "ext-v2",
    schema_version: str = "mp-v2",
    allow_paper_plus_minus: bool = False,
) -> IngestionResult:
    """Run L1 through the outbox for one MinerU payload. Does not commit."""

    if extract_text_blocks not in _TEXT_MODES:
        raise ValueError(f"unsupported extract_text_blocks: {extract_text_blocks!r}")
    sha, doc_id, group, revision = _identity(metadata, mineru_payload)
    fingerprint = _optional_text(metadata.parser_fingerprint, limit=64)
    run_id = (parser_run_id or "").strip() or uuid.uuid4().hex
    if len(run_id) > 64:
        raise ValueError("parser_run_id exceeds 64 characters")
    merge_headerless = (
        get_settings().enable_headerless_table_merge
        if enable_headerless_table_merge is None
        else enable_headerless_table_merge
    )
    # Block building and LLM extraction stay outside the write savepoint so a
    # slow table call does not hold PostgreSQL locks.
    blocks = build_parsed_blocks(
        doc_id,
        run_id,
        mineru_payload,
        enable_headerless_table_merge=merge_headerless,
        doc_type=metadata.doc_type,
    )
    clean_scope_tag = _optional_text(metadata.scope_tag, limit=64)
    store = load_grade_store_from_db(conn, scope_tag=clean_scope_tag)
    primary_id = _register_primary(store, metadata)
    with egress_scope_context(clean_scope_tag):
        drafts, extracted, candidates, parse_failures = _extract_documents_blocks(
            blocks,
            store,
            metadata,
            primary_id,
            dashscope_client,
            extract_text_blocks=extract_text_blocks,
            model_id=model_id,
            prompt_version=prompt_version,
            schema_version=schema_version,
            allow_paper_plus_minus=allow_paper_plus_minus,
        )
    with _atomic(conn):
        return _ingest_mineru_payload(
            conn,
            metadata,
            sha=sha,
            doc_id=doc_id,
            group=group,
            revision=revision,
            fingerprint=fingerprint,
            blocks=blocks,
            store=store,
            drafts=drafts,
            extracted=extracted,
            candidates=candidates,
            parse_failures=parse_failures,
        )


def ingest_pdf_file(
    conn: Connection[Any],
    pdf_path: str | Path,
    metadata: DocumentMetadata | None = None,
    *,
    mineru_client: MinerUClient | None = None,
    dashscope_client: DashScopeClient | None = None,
    offline_zip_path: str | Path | None = None,
    parser_run_id: str | None = None,
    enable_headerless_table_merge: bool | None = None,
    extract_text_blocks: TextExtractMode = "auto",
    model_id: str = "qwen-plus",
    prompt_version: str = "ext-v2",
    schema_version: str = "mp-v2",
    allow_paper_plus_minus: bool = False,
) -> IngestionResult:
    """Parse one PDF, or an offline MinerU package, then ingest the payload."""

    path = Path(pdf_path)
    pdf_bytes = path.read_bytes()
    sha = hashlib.sha256(pdf_bytes).hexdigest()
    meta = metadata or DocumentMetadata()
    file_name = meta.file_name or path.name
    meta = replace(meta, sha256=sha, file_name=file_name)
    owned_mineru = mineru_client is None
    owned_dashscope = dashscope_client is None
    settings = get_settings()
    if mineru_client is None:
        mineru_client = MinerUClient(
            settings.parsed_cache_dir,
            api_key=settings.mineru_api_key,
            base_url=settings.mineru_api_base_url,
            allow_fake_ip_proxy=(
                getattr(settings, "mineru_allow_fake_ip_proxy", False) is True
            ),
            scope_tag=meta.scope_tag,
            private_egress_policy=getattr(settings, "gateway_private_egress_policy", None),
            private_egress_allowlist_hosts=getattr(
                settings, "private_egress_allowlist_hosts_tuple", ()
            ),
            deployment_profile=getattr(settings, "gateway_deployment_profile", "local_dev"),
        )
    if dashscope_client is None:
        dashscope_client = DashScopeClient(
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
            scope_tag=meta.scope_tag,
            private_egress_policy=getattr(settings, "gateway_private_egress_policy", None),
            private_egress_allowlist_hosts=getattr(
                settings, "private_egress_allowlist_hosts_tuple", ()
            ),
            deployment_profile=getattr(settings, "gateway_deployment_profile", "local_dev"),
        )
    try:
        with egress_scope_context(meta.scope_tag):
            if offline_zip_path is not None:
                parsed = mineru_client.load_offline_package(
                    offline_zip_path,
                    pdf_sha256=sha,
                )
            else:
                parse_kwargs: dict[str, Any] = {"file_name": file_name}
                try:
                    sig = inspect.signature(mineru_client.parse_pdf).parameters
                    if "scope_tag" in sig or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.values()
                    ):
                        parse_kwargs["scope_tag"] = meta.scope_tag
                except (TypeError, ValueError):
                    pass
                parsed = mineru_client.parse_pdf(pdf_bytes, **parse_kwargs)
            meta = replace(
                meta,
                sha256=parsed.pdf_sha256,
                parser_fingerprint=parsed.parser_fingerprint,
                file_name=file_name,
            )
            return ingest_mineru_payload(
                conn,
                parsed.payload,
                meta,
                dashscope_client=dashscope_client,
                parser_run_id=parser_run_id,
                enable_headerless_table_merge=enable_headerless_table_merge,
                extract_text_blocks=extract_text_blocks,
                model_id=model_id,
                prompt_version=prompt_version,
                schema_version=schema_version,
                allow_paper_plus_minus=allow_paper_plus_minus,
            )
    finally:
        if owned_mineru:
            mineru_client.close()
        if owned_dashscope:
            dashscope_client.close()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry. Returns 0 on success and 1 when ingestion fails."""

    parser = _parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return _run_ingest(args)
    except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
        print(_redact(f"{type(exc).__name__}: {exc}"), file=sys.stderr)
        return 1


def _ingest_mineru_payload(
    conn: Connection[Any],
    metadata: DocumentMetadata,
    *,
    sha: str,
    doc_id: str,
    group: str,
    revision: str,
    fingerprint: str | None,
    blocks: list[ParsedBlockDraft],
    store: GradeStore,
    drafts: list[VerifiedPropertyDraft],
    extracted: int,
    candidates: int,
    parse_failures: Sequence[Mapping[str, Any]] = (),
) -> IngestionResult:
    clean_scope_tag = _optional_text(metadata.scope_tag, limit=64)
    if not clean_scope_tag:
        raise ValueError("scope_tag must not be blank")
    _upsert_document(
        conn,
        doc_id=doc_id,
        sha256=sha,
        revision_group_key=group,
        doc_revision=revision,
        doc_type=metadata.doc_type,
        polymer_family=metadata.polymer_family,
        manufacturer=_optional_text(metadata.manufacturer, limit=100),
        scope_tag=clean_scope_tag,
        parser_fingerprint=fingerprint,
        source_url=metadata.source_url,
        file_name=metadata.file_name,
        parse_status="pending",
    )
    _retire_missing_blocks(conn, doc_id, [block.block_id for block in blocks])
    for block in blocks:
        _upsert_block(conn, block)
    _set_status(conn, doc_id, "parsed")
    # Retire this doc's previous parse, then older revisions, before any new
    # property row is inserted. Otherwise the new value is scored against the
    # row it is about to replace.
    reparse_touched = _retire_reparsed_document(conn, doc_id)
    superseded = _other_revision_ids(conn, group, doc_id)
    if superseded:
        supersede_document_revision(conn, group, doc_id)
    for block in blocks:
        if not block.safe_deferral:
            continue
        reason = block.deferral_reason or "headerless_table_unmerged"
        _open_block_review(
            conn,
            block_id=block.block_id,
            doc_id=doc_id,
            reason_code=reason,
            is_safe=True,
            payload={"block_id": block.block_id, "reason_code": reason},
        )

    for failure in parse_failures:
        reason_code = str(failure.get("reason_code") or "extraction_json_parse_failed")
        is_safe = bool(failure.get("is_safe_deferral", False))
        _open_block_review(
            conn,
            block_id=str(failure.get("block_id") or ""),
            doc_id=doc_id,
            reason_code=reason_code,
            is_safe=is_safe,
            payload=dict(failure),
        )
    _set_status(conn, doc_id, "extracted")
    created = sync_grade_store_to_db(conn, store, scope_tag=clean_scope_tag)
    persistable: list[VerifiedPropertyDraft] = []
    deferred_non_persistable: list[VerifiedPropertyDraft] = []
    for draft in drafts:
        if _is_persistable_draft(draft):
            persistable.append(draft)
        else:
            deferred_non_persistable.append(draft)
    snapshots = persist_verified_properties(conn, persistable) if persistable else []
    deferred_safe_count = 0
    for draft in deferred_non_persistable:
        reason, is_safe = _classify_deferred_draft(draft)
        payload = draft.model_dump(mode="json")
        payload["is_safe_deferral"] = is_safe
        if is_safe and not draft.is_safe_deferral:
            payload["deferred_as_safe"] = True
        inserted = _open_block_review(
            conn,
            block_id=draft.block_id if isinstance(draft.block_id, str) else "",
            doc_id=doc_id,
            reason_code=reason,
            is_safe=is_safe,
            payload=payload,
        )
        if inserted and is_safe:
            deferred_safe_count += 1
    _set_status(conn, doc_id, "ready_for_index")
    parsed_count, card_count = _enqueue_current_outbox(conn, doc_id)
    total_card_outbox = card_count + len(reparse_touched)
    statuses = [snapshot.review_status for snapshot in snapshots]
    return IngestionResult(
        doc_id=doc_id,
        sha256=sha,
        revision_group_key=group,
        doc_revision=revision,
        parser_fingerprint=fingerprint,
        parse_status="ready_for_index",
        blocks_total=len(blocks),
        tables_total=sum(block.block_type == "table" for block in blocks),
        tables_merged=sum(
            block.block_type == "table" and block.is_cross_page_merged for block in blocks
        ),
        headerless_safe_deferrals=sum(block.safe_deferral for block in blocks),
        blocks_extracted=extracted,
        candidates_extracted=candidates,
        properties_inserted=len(snapshots),
        auto_approved_count=statuses.count("auto_approved"),
        pending_review_count=statuses.count("pending_review"),
        conflict_count=statuses.count("conflict"),
        safe_deferral_count=(
            sum(bool(draft.is_safe_deferral) for draft in persistable)
            + deferred_safe_count
        ),
        grades_created=len(created),
        outbox_parsed_chunk_count=parsed_count,
        outbox_property_card_count=total_card_outbox,
        superseded_doc_ids=superseded,
        extraction_parse_failures=len(parse_failures),
    )


def _extract_documents_blocks(
    blocks: Sequence[ParsedBlockDraft],
    store: GradeStore,
    metadata: DocumentMetadata,
    primary_id: str | None,
    dashscope_client: DashScopeClient,
    *,
    extract_text_blocks: TextExtractMode,
    model_id: str,
    prompt_version: str,
    schema_version: str,
    allow_paper_plus_minus: bool = False,
) -> tuple[list[VerifiedPropertyDraft], int, int, list[dict[str, Any]]]:
    drafts: list[VerifiedPropertyDraft] = []
    parse_failures: list[dict[str, Any]] = []
    extracted = 0
    candidates = 0
    extracted_with_candidates: set[str] = set()
    for block in blocks:
        if not _should_extract(block, extract_text_blocks):
            continue
        extracted += 1
        context = _grade_context(block, metadata, primary_id)
        try:
            extraction = extract_block_properties(
                block,
                context,
                dashscope_client,
                model_id=model_id,
                prompt_version=prompt_version,
                schema_version=schema_version,
            )
        except (CacheMissInOfflineModeError, DashScopeConfigError, NonZeroTemperatureError):
            raise
        except DashScopeError as exc:
            extraction = BlockExtractionResult(
                block_id=block.block_id,
                content_hash=block.content_hash,
                candidates=[],
                safe_deferral=True,
                deferral_reason="extraction_failed_deferred",
                from_cache=False,
                cache_key=None,
                extraction_meta_json={"error": type(exc).__name__},
            )
        if extraction.parse_failed:
            is_partial_chunk_failure = (
                extraction.safe_deferral
                and extraction.deferral_reason == "partial_table_chunk_failed"
            ) or bool(extraction.extraction_meta_json.get("failed_chunks"))
            parse_failures.append(
                {
                    "block_id": block.block_id,
                    "reason_code": (
                        "partial_table_chunk_failed"
                        if is_partial_chunk_failure
                        else "extraction_json_parse_failed"
                    ),
                    "error_reason": extraction.error_reason or "llm_json_parse_failed",
                    "is_safe_deferral": is_partial_chunk_failure,
                    "extraction_meta_json": dict(extraction.extraction_meta_json),
                }
            )
        if extraction.deferral_reason == "extraction_failed_deferred":
            verified = verify_block_extraction(
                extraction,
                block,
                context,
                store,
                allow_paper_plus_minus=allow_paper_plus_minus,
                doc_type=metadata.doc_type,
            )
            drafts.extend(
                item.model_copy(
                    update={
                        "reason_codes": ["extraction_failed_deferred"],
                        "is_safe_deferral": True,
                        "review_status": "pending_review",
                    }
                )
                for item in verified
            )
            continue
        if extraction.candidates:
            extracted_with_candidates.add(block.block_id)
        candidates += len(extraction.candidates)
        drafts.extend(
            verify_block_extraction(
                extraction,
                block,
                context,
                store,
                allow_paper_plus_minus=allow_paper_plus_minus,
                doc_type=metadata.doc_type,
            )
        )
    if metadata.doc_type == "TDS" and blocks:
        kv_tables = extract_tds_plaintext_kv_tables(
            blocks,
            doc_id=blocks[0].doc_id,
            doc_type=metadata.doc_type,
        )
        blocks_by_id = {block.block_id: block for block in blocks}
        seen_kv_val_ids: set[str] = set()
        for kv_table in kv_tables:
            for row in kv_table.get("rows") or ():
                val_block_id = str(row.get("value_block_id") or "").strip()
                if (
                    not val_block_id
                    or val_block_id in seen_kv_val_ids
                    or val_block_id in extracted_with_candidates
                ):
                    continue
                val_block = blocks_by_id.get(val_block_id)
                if val_block is None:
                    continue
                seen_kv_val_ids.add(val_block_id)
                label_text = str(row.get("label_text") or row.get("property") or "").strip()
                label_block_id = str(row.get("label_block_id") or "").strip() or None
                cure_schedule = str(row.get("cure_schedule") or "").strip()
                caption_parts = [
                    part
                    for part in (label_text, f"Cure: {cure_schedule}" if cure_schedule else "")
                    if part
                ]
                ext_caption = " | ".join(caption_parts)
                # Derive an isolated extraction cache hash so KV calls never collide with
                # plain-block caches or across different adjacent labels, while keeping
                # val_block.block_id / val_block.content_hash strictly unmodified.
                kv_content_hash = hashlib.sha256(
                    f"{val_block.content_hash}|kv_label:{label_text}|kv_cure:{cure_schedule}".encode()
                ).hexdigest()
                ext_block = replace(
                    val_block,
                    content_hash=kv_content_hash,
                    caption=ext_caption if ext_caption else val_block.caption,
                )
                context = _grade_context(val_block, metadata, primary_id)
                extracted += 1
                try:
                    extraction = extract_block_properties(
                        ext_block,
                        context,
                        dashscope_client,
                        model_id=model_id,
                        prompt_version=prompt_version,
                        schema_version=schema_version,
                    )
                except (CacheMissInOfflineModeError, DashScopeConfigError, NonZeroTemperatureError):
                    raise
                except DashScopeError as exc:
                    parse_failures.append(
                        {
                            "block_id": val_block.block_id,
                            "reason_code": "extraction_failed_deferred",
                            "error_reason": type(exc).__name__,
                            "is_safe_deferral": True,
                            "extraction_meta_json": {
                                "source": "plaintext_kv",
                                "label_block_id": label_block_id,
                                "error": type(exc).__name__,
                            },
                        }
                    )
                    continue
                if not extraction.candidates:
                    continue
                stamped = [
                    cand.model_copy(
                        update={
                            "plaintext_kv_label_text": label_text or None,
                            "plaintext_kv_label_block_id": label_block_id,
                        }
                    )
                    for cand in extraction.candidates
                ]
                extraction = extraction.model_copy(update={"candidates": stamped})
                candidates += len(stamped)
                # Verify strictly against the original unmodified real value block.
                drafts.extend(
                    verify_block_extraction(
                        extraction,
                        val_block,
                        context,
                        store,
                        allow_paper_plus_minus=allow_paper_plus_minus,
                        doc_type=metadata.doc_type,
                    )
                )
    return drafts, extracted, candidates, parse_failures


def _grade_context(
    block: ParsedBlockDraft,
    metadata: DocumentMetadata,
    primary_id: str | None,
) -> DocumentGradeContext:
    return DocumentGradeContext(
        primary_grade_id=primary_id,
        primary_canonical_grade=_optional_text(metadata.primary_canonical_grade),
        is_single_grade_table=_is_single_grade_table(block, primary_id),
        polymer_family=metadata.polymer_family,
        manufacturer=_optional_text(metadata.manufacturer, limit=100),
        doc_id=block.doc_id,
        allow_sample_codes=metadata.doc_type == "PAPER",
        scope_generic_samples_by_doc=metadata.doc_type == "PAPER",
    )


def _register_primary(store: GradeStore, metadata: DocumentMetadata) -> str | None:
    canonical = _optional_text(metadata.primary_canonical_grade)
    if not canonical:
        return None
    record = store.register_grade(
        canonical_grade=canonical,
        polymer_family=metadata.polymer_family,
        manufacturer=_optional_text(metadata.manufacturer, limit=100),
    )
    return record.grade_id


def _is_single_grade_table(block: ParsedBlockDraft, primary_id: str | None) -> bool:
    """True when comparison columns must not inherit the document primary."""

    if not primary_id:
        return False
    if block.block_type != "table":
        return True
    grid = block.table_grid_json or {}
    header_count = int(grid.get("header_row_count") or 0)
    keys: set[str] = set()
    for row in (grid.get("cells") or [])[:header_count]:
        for cell in row:
            text = str(cell.get("text") or "")
            if _is_grade_header(text):
                keys.add(alias_key(text))
    return len(keys) < 2


def _is_grade_header(text: str) -> bool:
    cleaned = clean_grade_surface(text)
    if not cleaned:
        return False
    if cleaned.casefold().rstrip(".") in _GENERIC_HEADER_KEYS:
        return False
    return any(_mixed_token(token) for token in extract_exact_tokens(cleaned))


def _mixed_token(token: str) -> bool:
    return any(char.isalpha() for char in token) and any(char.isdigit() for char in token)


def _should_extract(block: ParsedBlockDraft, mode: TextExtractMode) -> bool:
    if block.block_type == "table":
        return True
    if block.block_type != "text":
        return False
    text = (block.content_text or "").strip()
    if not text or mode == "none":
        return False
    if mode == "all":
        return True
    return _auto_text_signal(text)


def _auto_text_signal(text: str) -> bool:
    measured = _MEASUREMENT_RE.search(text) is not None
    flame = _FLAME_RE.search(text) is not None
    standard = _STANDARD_SIGNAL_RE.search(text) is not None
    if not (measured or flame or standard):
        return False
    if measured or flame:
        return True
    return _CITATION_RE.search(text) is None and _AFFILIATION_RE.search(text) is None


def _identity(
    metadata: DocumentMetadata,
    payload: Any,
) -> tuple[str, str, str, str]:
    supplied = (metadata.sha256 or "").strip().lower()
    if supplied:
        if _SHA_RE.fullmatch(supplied) is None:
            raise ValueError("sha256 must be 64 hex characters")
        sha = supplied
    else:
        sha = _payload_sha256(payload)
    doc_id = _optional_text(metadata.doc_id, limit=64) or f"doc_{sha[:12]}"
    group = _optional_text(metadata.revision_group_key, limit=128) or doc_id
    revision = _optional_text(metadata.doc_revision, limit=32) or "v1"
    if len(doc_id) > 64:
        raise ValueError("doc_id exceeds 64 characters")
    if len(group) > 128:
        raise ValueError("revision_group_key exceeds 128 characters")
    return sha, doc_id, group, revision


def _payload_sha256(payload: Any) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _optional_text(value: str | None, *, limit: int | None = None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if limit is not None and len(text) > limit:
        raise ValueError(f"value exceeds {limit} characters")
    return text


def _acquire_advisory_locks(conn: Any, keys: Sequence[str]) -> None:
    """Acquire sorted transaction-scoped advisory locks on real psycopg connections."""

    if not isinstance(conn, Connection):
        return
    for key in sorted(set(keys)):
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%(k)s, 0))",
            {"k": key},
        )


def _upsert_document(conn: Connection[Any], **row: Any) -> None:
    doc_id = str(row["doc_id"])
    sha256 = str(row["sha256"])
    scope_tag = str(row["scope_tag"])
    _acquire_advisory_locks(
        conn,
        (f"doc_upsert:id:{doc_id}", f"doc_upsert:sha:{sha256}"),
    )
    _assert_no_cross_tenant_document_overwrite(
        conn,
        doc_id=doc_id,
        sha256=sha256,
        scope_tag=scope_tag,
    )
    cur = conn.execute(
        """
        INSERT INTO raw_documents (
            doc_id, sha256, revision_group_key, doc_revision, is_latest_revision,
            doc_type, polymer_family, manufacturer, scope_tag, parser_fingerprint,
            parse_status, source_url, file_name
        ) VALUES (
            %(doc_id)s, %(sha256)s, %(revision_group_key)s, %(doc_revision)s, TRUE,
            %(doc_type)s, %(polymer_family)s, %(manufacturer)s, %(scope_tag)s,
            %(parser_fingerprint)s, %(parse_status)s, %(source_url)s, %(file_name)s
        )
        ON CONFLICT (doc_id) DO UPDATE SET
            sha256 = EXCLUDED.sha256,
            revision_group_key = EXCLUDED.revision_group_key,
            doc_revision = EXCLUDED.doc_revision,
            is_latest_revision = TRUE,
            doc_type = EXCLUDED.doc_type,
            polymer_family = EXCLUDED.polymer_family,
            manufacturer = EXCLUDED.manufacturer,
            scope_tag = EXCLUDED.scope_tag,
            parser_fingerprint = EXCLUDED.parser_fingerprint,
            parse_status = EXCLUDED.parse_status,
            source_url = EXCLUDED.source_url,
            file_name = EXCLUDED.file_name,
            updated_at = NOW()
        WHERE raw_documents.scope_tag = EXCLUDED.scope_tag
        RETURNING doc_id
        """,
        row,
    )
    if isinstance(conn, Connection):
        if cur is None or cur.fetchone() is None:
            raise CrossTenantOverwriteError(
                f"refusing cross-tenant overwrite for doc_id={doc_id!r} "
                f"(scope_tag={scope_tag!r})"
            )
    elif cur is not None:
        rowcount = getattr(cur, "rowcount", None)
        if type(rowcount) is int and rowcount == 0:
            raise CrossTenantOverwriteError(
                f"refusing cross-tenant overwrite for doc_id={doc_id!r} "
                f"(scope_tag={scope_tag!r})"
            )


def _set_status(conn: Connection[Any], doc_id: str, status: str) -> None:
    conn.execute(
        """
        UPDATE raw_documents
        SET parse_status = %(status)s, updated_at = NOW()
        WHERE doc_id = %(doc_id)s
        """,
        {"status": status, "doc_id": doc_id},
    )


def _retire_missing_blocks(
    conn: Connection[Any],
    doc_id: str,
    keep_ids: Sequence[str],
) -> None:
    retired = _fetchall(
        conn,
        """
        SELECT block_id
        FROM parsed_blocks
        WHERE doc_id = %(doc_id)s
          AND NOT (block_id = ANY(%(keep)s))
        ORDER BY block_id
        """,
        {"doc_id": doc_id, "keep": list(keep_ids)},
    )
    if not retired:
        return
    conn.execute(
        """
        UPDATE parsed_blocks
        SET is_active_parse = FALSE
        WHERE doc_id = %(doc_id)s
          AND block_id = ANY(%(ids)s)
        """,
        {"doc_id": doc_id, "ids": [row["block_id"] for row in retired]},
    )
    for row in retired:
        _enqueue_parsed_chunk(conn, row["block_id"], doc_id, "DELETE")


def _table_grid_payload(block: ParsedBlockDraft) -> Any:
    grid = block.table_grid_json
    if grid is None:
        return None
    caption = (block.caption or "").strip() if block.block_type == "table" else ""
    if not caption:
        return grid
    if isinstance(grid, Mapping):
        copied = dict(grid)
        if not str(copied.get("caption") or "").strip():
            copied["caption"] = caption
        return copied
    if isinstance(grid, list):
        return {"cells": list(grid), "caption": caption}
    return grid


def _upsert_block(conn: Connection[Any], block: ParsedBlockDraft) -> None:
    table_grid = _table_grid_payload(block)
    row = {
        "block_id": block.block_id,
        "doc_id": block.doc_id,
        "parser_run_id": block.parser_run_id,
        "page_no": block.page_no,
        "page_span": Jsonb(list(block.page_span or [])),
        "reading_order_idx": block.reading_order_idx,
        "block_type": block.block_type,
        "section_path": block.section_path,
        "bbox": Jsonb(list(block.bbox or [])),
        "content_text": block.content_text,
        "content_html": block.content_html,
        "content_latex": block.content_latex,
        "table_grid_json": Jsonb(table_grid) if table_grid is not None else None,
        "linked_footnote_ids": Jsonb(list(block.linked_footnote_ids or [])),
        "linked_footnote_text": block.linked_footnote_text,
        "is_cross_page_merged": block.is_cross_page_merged,
        "merge_audit_json": Jsonb(block.merge_audit_json)
        if block.merge_audit_json is not None
        else None,
        "content_hash": block.content_hash,
    }
    conn.execute(
        """
        INSERT INTO parsed_blocks (
            block_id, doc_id, parser_run_id, is_active_parse, page_no, page_span,
            reading_order_idx, block_type, section_path, bbox, content_text,
            content_html, content_latex, table_grid_json, linked_footnote_ids,
            linked_footnote_text, is_cross_page_merged, merge_audit_json, content_hash
        ) VALUES (
            %(block_id)s, %(doc_id)s, %(parser_run_id)s, TRUE, %(page_no)s,
            %(page_span)s, %(reading_order_idx)s, %(block_type)s, %(section_path)s,
            %(bbox)s, %(content_text)s, %(content_html)s, %(content_latex)s,
            %(table_grid_json)s, %(linked_footnote_ids)s, %(linked_footnote_text)s,
            %(is_cross_page_merged)s, %(merge_audit_json)s, %(content_hash)s
        )
        ON CONFLICT (block_id) DO UPDATE SET
            parser_run_id = EXCLUDED.parser_run_id,
            is_active_parse = TRUE,
            page_no = EXCLUDED.page_no,
            page_span = EXCLUDED.page_span,
            reading_order_idx = EXCLUDED.reading_order_idx,
            block_type = EXCLUDED.block_type,
            section_path = EXCLUDED.section_path,
            bbox = EXCLUDED.bbox,
            content_text = EXCLUDED.content_text,
            content_html = EXCLUDED.content_html,
            content_latex = EXCLUDED.content_latex,
            table_grid_json = EXCLUDED.table_grid_json,
            linked_footnote_ids = EXCLUDED.linked_footnote_ids,
            linked_footnote_text = EXCLUDED.linked_footnote_text,
            is_cross_page_merged = EXCLUDED.is_cross_page_merged,
            merge_audit_json = EXCLUDED.merge_audit_json,
            content_hash = EXCLUDED.content_hash
        """,
        row,
    )


def _retire_reparsed_document(
    conn: Connection[Any],
    doc_id: str,
    *,
    force_supersede_expert: bool = False,
) -> list[tuple[str, str]]:
    """Supersede a previous parse of ``doc_id`` before new rows are inserted.

    By default, ``expert_verified`` / ``approved`` rows are preserved and only
    model-extracted rows are superseded. Pass ``force_supersede_expert=True``
    to retire those as well. Open review items belonging to retired rows (or
    block-level items) are dismissed with ``reviewer_note='reparsed'``.
    Affected conflict partitions are reconciled and every touched property card
    (including peer documents' cards and retired cards of ``doc_id``) is
    enqueued on ``milvus_sync_outbox``.
    """

    latest = _fetchall(
        conn,
        """
        SELECT prop_id, grade_id, property_name_std, trust_level, review_status
        FROM material_properties
        WHERE doc_id = %(doc_id)s
          AND is_latest_revision = TRUE
        ORDER BY prop_id
        FOR UPDATE
        """,
        {"doc_id": doc_id},
    )
    open_reviews = _fetchall(
        conn,
        """
        SELECT review_id, prop_id
        FROM review_queue
        WHERE doc_id = %(doc_id)s
          AND status = 'open'
        ORDER BY review_id
        FOR UPDATE
        """,
        {"doc_id": doc_id},
    )
    to_retire = (
        latest
        if force_supersede_expert
        else [
            row
            for row in latest
            if row.get("trust_level") != "expert_verified"
            and row.get("review_status") != "approved"
        ]
    )
    retired_ids = [str(row["prop_id"]) for row in to_retire]
    if not to_retire and not open_reviews:
        return []
    if retired_ids:
        conn.execute(
            """
            UPDATE material_properties
            SET review_status = 'superseded',
                is_latest_revision = FALSE,
                conflict_group_id = NULL,
                updated_at = NOW()
            WHERE prop_id = ANY(%(retired_ids)s)
            """,
            {"retired_ids": retired_ids},
        )
    if open_reviews:
        if force_supersede_expert:
            conn.execute(
                """
                UPDATE review_queue
                SET status = 'dismissed',
                    reviewer_note = 'reparsed',
                    resolved_at = NOW()
                WHERE doc_id = %(doc_id)s
                  AND status = 'open'
                """,
                {"doc_id": doc_id},
            )
        else:
            conn.execute(
                """
                UPDATE review_queue
                SET status = 'dismissed',
                    reviewer_note = 'reparsed',
                    resolved_at = NOW()
                WHERE doc_id = %(doc_id)s
                  AND status = 'open'
                  AND (prop_id IS NULL OR prop_id = ANY(%(retired_ids)s))
                """,
                {"doc_id": doc_id, "retired_ids": retired_ids},
            )
    partitions = {
        (str(row["grade_id"]), str(row["property_name_std"])) for row in to_retire
    }
    retired_cards = {(str(row["grade_id"]), doc_id) for row in to_retire}
    touched_cards: set[tuple[str, str]] = set(retired_cards)
    if partitions:
        summary = reconcile_conflict_groups_and_partition(conn, partitions)
        touched_cards.update(summary.touched_cards)
    ordered_cards = sorted(touched_cards)
    for grade_id, card_doc_id in ordered_cards:
        enqueue_property_card_outbox(conn, grade_id, card_doc_id, "UPSERT")
    return ordered_cards


def _nonblank_str(value: Any) -> bool:
    """True when ``value`` is a string containing non-whitespace characters."""

    return isinstance(value, str) and bool(value.strip())


def _is_persistable_draft(draft: VerifiedPropertyDraft) -> bool:
    """True when ``draft`` passes required-ID, vocabulary, and condition-state prechecks."""

    raw_state = "unspecified" if draft.condition_state is None else draft.condition_state
    return (
        _nonblank_str(draft.grade_id)
        and _nonblank_str(draft.block_id)
        and _nonblank_str(draft.doc_id)
        and isinstance(draft.property_name_std, str)
        and draft.property_name_std in PROPERTY_VOCABULARY
        and isinstance(raw_state, str)
        and raw_state in _VALID_CONDITION_STATES
    )


def _classify_deferred_draft(draft: VerifiedPropertyDraft) -> tuple[str, bool]:
    """Return ``(reason_code, is_safe_deferral)`` for a non-persistable draft."""

    raw_state = "unspecified" if draft.condition_state is None else draft.condition_state
    reason_codes = (
        draft.reason_codes
        if isinstance(draft.reason_codes, Sequence)
        and not isinstance(draft.reason_codes, (str, bytes))
        else ()
    )
    if not _nonblank_str(draft.grade_id):
        reason = str(reason_codes[0]) if reason_codes else "unresolved_grade"
        return reason, bool(draft.is_safe_deferral)
    state_ok = isinstance(raw_state, str) and raw_state in _VALID_CONDITION_STATES
    if not _nonblank_str(draft.property_name_std):
        reason = str(reason_codes[0]) if reason_codes else "missing_property_name"
        return reason, bool(draft.is_safe_deferral)
    if (
        not isinstance(draft.property_name_std, str)
        or draft.property_name_std not in PROPERTY_VOCABULARY
    ):
        non_safe_reasons = [
            str(code) for code in reason_codes if code not in _SAFE_DEFER_REASONS
        ]
        if state_ok and not non_safe_reasons:
            return "unknown_property", True
        reason = non_safe_reasons[0] if non_safe_reasons else "invalid_condition_state"
        return reason, bool(draft.is_safe_deferral)
    if not state_ok:
        return "invalid_condition_state", bool(draft.is_safe_deferral)
    reason = str(reason_codes[0]) if reason_codes else "missing_required_identity"
    return reason, bool(draft.is_safe_deferral)


def _open_block_review(
    conn: Connection[Any],
    *,
    block_id: str,
    doc_id: str,
    reason_code: str,
    is_safe: bool,
    payload: Mapping[str, Any],
) -> bool:
    clean_block_id = block_id.strip() if isinstance(block_id, str) else ""
    if not clean_block_id:
        return False
    reason = (reason_code or "unresolved_grade")[:64]
    if _open_block_review_exists(conn, clean_block_id, reason, payload):
        return False
    conn.execute(
        """
        INSERT INTO review_queue (
            prop_id, block_id, doc_id, reason_code, is_safe_deferral,
            status, payload_json
        ) VALUES (
            NULL, %(block_id)s, %(doc_id)s, %(reason)s, %(is_safe)s,
            'open', %(payload)s
        )
        """,
        {
            "block_id": clean_block_id,
            "doc_id": doc_id,
            "reason": reason,
            "is_safe": is_safe,
            "payload": Jsonb(dict(payload)),
        },
    )
    return True


def _open_block_review_exists(
    conn: Connection[Any],
    block_id: str,
    reason: str,
    payload: Mapping[str, Any],
) -> bool:
    """True when an open gradeless review already covers this draft.

    ``headerless_table_unmerged`` stays one row per block. Other gradeless
    drafts stay distinct by property name and raw value, so two deferred
    properties from one block are not collapsed.
    """

    if reason == "headerless_table_unmerged":
        current = _fetchone(
            conn,
            """
            SELECT review_id
            FROM review_queue
            WHERE block_id = %(block_id)s
              AND reason_code = %(reason)s
              AND status = 'open'
              AND prop_id IS NULL
            LIMIT 1
            """,
            {"block_id": block_id, "reason": reason},
        )
        return current is not None
    current = _fetchone(
        conn,
        """
        SELECT review_id
        FROM review_queue
        WHERE block_id = %(block_id)s
          AND reason_code = %(reason)s
          AND status = 'open'
          AND prop_id IS NULL
          AND payload_json->>'property_name_std'
              IS NOT DISTINCT FROM %(property_name_std)s
          AND payload_json->>'raw_value_str'
              IS NOT DISTINCT FROM %(raw_value_str)s
        LIMIT 1
        """,
        {
            "block_id": block_id,
            "reason": reason,
            "property_name_std": _payload_text(payload, "property_name_std"),
            "raw_value_str": _payload_text(payload, "raw_value_str"),
        },
    )
    return current is not None


def _payload_text(payload: Mapping[str, Any], key: str) -> str | None:
    if key not in payload or payload[key] is None:
        return None
    return str(payload[key])


def _other_revision_ids(conn: Connection[Any], group: str, doc_id: str) -> list[str]:
    rows = _fetchall(
        conn,
        """
        SELECT doc_id
        FROM raw_documents
        WHERE revision_group_key = %(group)s
          AND doc_id <> %(doc_id)s
        ORDER BY doc_id
        """,
        {"group": group, "doc_id": doc_id},
    )
    return [row["doc_id"] for row in rows]


def _enqueue_current_outbox(conn: Connection[Any], doc_id: str) -> tuple[int, int]:
    blocks = _fetchall(
        conn,
        """
        SELECT block_id
        FROM parsed_blocks
        WHERE doc_id = %(doc_id)s AND is_active_parse
        ORDER BY reading_order_idx, block_id
        """,
        {"doc_id": doc_id},
    )
    for row in blocks:
        _enqueue_parsed_chunk(conn, row["block_id"], doc_id, "UPSERT")
    grades = _fetchall(
        conn,
        """
        SELECT DISTINCT grade_id
        FROM material_properties
        WHERE doc_id = %(doc_id)s
        ORDER BY grade_id
        """,
        {"doc_id": doc_id},
    )
    for row in grades:
        enqueue_property_card_outbox(conn, row["grade_id"], doc_id, "UPSERT")
    return len(blocks), len(grades)


def _enqueue_parsed_chunk(
    conn: Connection[Any],
    block_id: str,
    doc_id: str,
    op_type: str,
) -> None:
    conn.execute(
        """
        INSERT INTO milvus_sync_outbox (
            chunk_id, chunk_kind, doc_id, grade_id, op_type
        ) VALUES (
            %(chunk_id)s, 'parsed_chunk', %(doc_id)s, NULL, %(op_type)s
        )
        """,
        {"chunk_id": block_id, "doc_id": doc_id, "op_type": op_type},
    )


def _insert_grade(conn: Connection[Any], row: Mapping[str, Any]) -> str | None:
    cursor = conn.execute(
        """
        INSERT INTO material_grades (
            grade_id, canonical_grade, polymer_family, manufacturer,
            base_grade_code, color_variant_code, exact_tokens
        ) VALUES (
            %(grade_id)s, %(canonical_grade)s, %(polymer_family)s, %(manufacturer)s,
            %(base_grade_code)s, %(color_variant_code)s, %(exact_tokens)s
        )
        ON CONFLICT DO NOTHING
        RETURNING grade_id
        """,
        dict(row),
    )
    found = cursor.fetchone()
    if found is None:
        return None
    return str(found[0])


def _insert_alias(
    conn: Connection[Any],
    row: Mapping[str, Any],
    *,
    has_scope_col: bool = False,
) -> None:
    payload = dict(row)
    if has_scope_col:
        payload.setdefault("scope_tag", "public")
        conn.execute(
            """
            INSERT INTO entity_aliases (
                grade_id, alias_text, alias_normalized, alias_type, approved, scope_tag
            ) VALUES (
                %(grade_id)s, %(alias_text)s, %(alias_normalized)s, %(alias_type)s,
                %(approved)s, %(scope_tag)s
            )
            ON CONFLICT (alias_normalized, grade_id) DO NOTHING
            """,
            payload,
        )
        return
    conn.execute(
        """
        INSERT INTO entity_aliases (
            grade_id, alias_text, alias_normalized, alias_type, approved
        ) VALUES (
            %(grade_id)s, %(alias_text)s, %(alias_normalized)s, %(alias_type)s, %(approved)s
        )
        ON CONFLICT (alias_normalized, grade_id) DO NOTHING
        """,
        payload,
    )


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


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polymer_kb.ingestion.pipeline",
        description="Ingest one polymer PDF into PostgreSQL.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    ingest = commands.add_parser("ingest", help="parse and ingest one PDF")
    ingest.add_argument("pdf_path")
    ingest.add_argument("--doc-id", default=None)
    ingest.add_argument("--revision-group", default=None)
    ingest.add_argument("--doc-revision", default="v1")
    ingest.add_argument("--doc-type", choices=sorted(_DOC_TYPES), default="PAPER")
    ingest.add_argument("--polymer-family", choices=sorted(_FAMILIES), default="MULTI")
    ingest.add_argument("--manufacturer", default=None)
    ingest.add_argument("--primary-grade", default=None)
    ingest.add_argument("--scope-tag", default="public")
    ingest.add_argument(
        "--extract-text",
        choices=tuple(sorted(_TEXT_MODES)),
        default="auto",
    )
    ingest.add_argument("--model-id", default="qwen-plus")
    ingest.add_argument("--offline-zip", default=None)
    ingest.add_argument("--database-url", default=None)
    ingest.add_argument("--allow-paper-plus-minus", action="store_true", default=False)
    ingest.add_argument("--json", action="store_true")
    return parser


def _run_ingest(args: argparse.Namespace) -> int:
    metadata = DocumentMetadata(
        doc_id=_blank(args.doc_id),
        revision_group_key=_blank(args.revision_group),
        doc_revision=args.doc_revision,
        doc_type=args.doc_type,
        polymer_family=args.polymer_family,
        manufacturer=_blank(args.manufacturer),
        scope_tag="public" if args.scope_tag is None else args.scope_tag,
        primary_canonical_grade=_blank(args.primary_grade),
    )
    with connect(args.database_url) as conn:
        result = ingest_pdf_file(
            conn,
            args.pdf_path,
            metadata,
            offline_zip_path=args.offline_zip,
            extract_text_blocks=args.extract_text,
            model_id=args.model_id,
            allow_paper_plus_minus=bool(args.allow_paper_plus_minus),
        )
    payload = result.as_dict()
    if args.json:
        print(_redact(json.dumps(payload, ensure_ascii=False, sort_keys=True)))
        return 0
    print(_redact(_summary(payload)))
    return 0


def _summary(payload: Mapping[str, Any]) -> str:
    fields = (
        "doc_id",
        "doc_revision",
        "parse_status",
        "blocks_total",
        "tables_total",
        "tables_merged",
        "properties_inserted",
        "auto_approved_count",
        "pending_review_count",
        "conflict_count",
        "safe_deferral_count",
        "grades_created",
        "outbox_parsed_chunk_count",
        "outbox_property_card_count",
    )
    return " ".join(f"{name}={payload.get(name)}" for name in fields)


def _blank(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _redact(text: str) -> str:
    settings = get_settings()
    redacted = text
    for secret in (settings.mineru_api_key, settings.dashscope_api_key):
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


if __name__ == "__main__":
    sys.exit(main())
