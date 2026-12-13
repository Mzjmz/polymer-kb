"""Parse MinerU output into L2 blocks and verify extracted properties."""

from typing import Any

from polymer_kb.ingestion.block_builder import ParsedBlockDraft, build_parsed_blocks
from polymer_kb.ingestion.conflicts import (
    ConflictCheckSummary,
    ExpertConflictBlockedError,
    PropertyRowSnapshot,
    check_expert_approval_conflicts,
    is_double_null_numeric,
    persist_verified_properties,
    reconcile_conflict_groups_and_partition,
    same_conflict_key,
    supersede_document_revision,
    values_conflict,
)
from polymer_kb.ingestion.extractor import (
    BlockExtractionResult,
    ExtractedPropertyCandidate,
    extract_block_properties,
)
from polymer_kb.ingestion.grade_resolver import (
    AliasRecord,
    DocumentGradeContext,
    GradeRecord,
    GradeResolution,
    GradeStore,
    make_grade_id,
    resolve_or_create_grade_id,
)
from polymer_kb.ingestion.table_grid import (
    bind_page_footnotes,
    extract_footnote_markers,
    parse_table_html,
)
from polymer_kb.ingestion.table_merge import merge_continuation_tables
from polymer_kb.ingestion.verifier import (
    VerifiedPropertyDraft,
    VerifierReport,
    verify_block_extraction,
    verify_extracted_candidate,
)

_REVIEW_EXPORTS = (
    "ReviewActionResult",
    "approve_property",
    "edit_approve_property",
    "list_review_queue",
    "main",
    "reject_property",
)
_PIPELINE_EXPORTS = (
    "DocumentMetadata",
    "IngestionResult",
    "ingest_mineru_payload",
    "ingest_pdf_file",
    "load_grade_store_from_db",
    "sync_grade_store_to_db",
)

__all__ = [
    "AliasRecord",
    "BlockExtractionResult",
    "ConflictCheckSummary",
    "DocumentGradeContext",
    "ExpertConflictBlockedError",
    "ExtractedPropertyCandidate",
    "GradeRecord",
    "GradeResolution",
    "GradeStore",
    "ParsedBlockDraft",
    "PropertyRowSnapshot",
    "VerifiedPropertyDraft",
    "VerifierReport",
    "bind_page_footnotes",
    "build_parsed_blocks",
    "check_expert_approval_conflicts",
    "extract_block_properties",
    "extract_footnote_markers",
    "is_double_null_numeric",
    "make_grade_id",
    "merge_continuation_tables",
    "parse_table_html",
    "persist_verified_properties",
    "reconcile_conflict_groups_and_partition",
    "resolve_or_create_grade_id",
    "same_conflict_key",
    "supersede_document_revision",
    "values_conflict",
    "verify_block_extraction",
    "verify_extracted_candidate",
]
__all__.extend(_REVIEW_EXPORTS)
__all__.extend(_PIPELINE_EXPORTS)


def __getattr__(name: str) -> Any:
    """Load CLI modules on first use so ``python -m`` does not double-import them."""

    if name in _REVIEW_EXPORTS:
        from polymer_kb.ingestion import review_cli

        value = getattr(review_cli, name)
        globals()[name] = value
        return value
    if name in _PIPELINE_EXPORTS:
        from polymer_kb.ingestion import pipeline

        value = getattr(pipeline, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
