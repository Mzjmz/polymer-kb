"""Parse MinerU output into L2 blocks and verify extracted properties."""

from polymer_kb.ingestion.block_builder import ParsedBlockDraft, build_parsed_blocks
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

__all__ = [
    "AliasRecord",
    "BlockExtractionResult",
    "DocumentGradeContext",
    "ExtractedPropertyCandidate",
    "GradeRecord",
    "GradeResolution",
    "GradeStore",
    "ParsedBlockDraft",
    "VerifiedPropertyDraft",
    "VerifierReport",
    "bind_page_footnotes",
    "build_parsed_blocks",
    "extract_block_properties",
    "extract_footnote_markers",
    "make_grade_id",
    "merge_continuation_tables",
    "parse_table_html",
    "resolve_or_create_grade_id",
    "verify_block_extraction",
    "verify_extracted_candidate",
]
