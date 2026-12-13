"""Parse MinerU output into L2 blocks, table grids, and continuation merges."""

from polymer_kb.ingestion.block_builder import ParsedBlockDraft, build_parsed_blocks
from polymer_kb.ingestion.table_grid import (
    bind_page_footnotes,
    extract_footnote_markers,
    parse_table_html,
)
from polymer_kb.ingestion.table_merge import merge_continuation_tables

__all__ = [
    "ParsedBlockDraft",
    "bind_page_footnotes",
    "build_parsed_blocks",
    "extract_footnote_markers",
    "merge_continuation_tables",
    "parse_table_html",
]
