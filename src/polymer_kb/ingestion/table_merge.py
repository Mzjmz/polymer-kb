"""Cross-page continuation merges that refuse look-alike table templates.

PRD §4.1. Identical column headers are a new template, not evidence that the
next page continues the previous table. With ``enable_headerless_table_merge``
left at its default ``False``, a later page merges only when nothing between
the tables is a heading, a new caption, or body text, the column counts match,
the later page is the next page, and that page carries an explicit continuation
marker. A caption may keep its title, such as ``Table 1. Mechanical Properties
(continued)``, when that marker is present and table numbers on the two
captions do not disagree. Body text and headings between the tables still
block the merge. A table that remains headerless is marked
``headerless_table_unmerged`` and is not treated as extracted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any

from polymer_kb.ingestion.table_grid import merge_table_grids, render_table_html, render_table_text

_CONTINUATION_RE = re.compile(
    r"(?i)(?:\bcontinued\b|\bcont'd\b|\bcont’d\b|\bcont\.|续表|[（(]\s*续\s*[）)])"
)
_TABLE_NUMBER_RE = re.compile(r"(?i)(?:\b(?:table|tab)\.?\s*|表\s*)(\d+)")
_LABEL_NOISE_RE = re.compile(r"(?i)\b(?:table|tab)\b|表|[\d.()\-—:：]+")


@dataclass(frozen=True, slots=True)
class _MergeDecision:
    reason: str
    marker: str | None


def merge_continuation_tables(
    blocks: list[Any],
    *,
    enable_headerless_table_merge: bool = False,
) -> list[Any]:
    """Merge explicit continuations and flag headerless tables that stay split.

    Blocks that sit between two merged pages (footnotes, a continuation label)
    stay in the result after the merged table. Same-page tables are never
    merged. After the pass, every remaining table with
    ``has_valid_header is False`` gets ``safe_deferral``.
    """

    result: list[Any] = []
    index = 0
    total = len(blocks)
    while index < total:
        current = blocks[index]
        index += 1
        if getattr(current, "block_type", None) != "table":
            result.append(current)
            continue
        carried: list[Any] = []
        while index < total:
            scan = index
            between: list[Any] = []
            while scan < total and getattr(blocks[scan], "block_type", None) != "table":
                between.append(blocks[scan])
                scan += 1
            if scan >= total:
                break
            decision = _continuation_decision(
                current,
                blocks[scan],
                between,
                enable_headerless_table_merge=enable_headerless_table_merge,
            )
            if decision is None:
                break
            current = _merge_pair(current, blocks[scan], decision)
            carried.extend(between)
            index = scan + 1
        result.append(current)
        result.extend(carried)
    _apply_safe_deferral(result)
    return result


def _continuation_decision(
    prev: Any,
    nxt: Any,
    between: list[Any],
    *,
    enable_headerless_table_merge: bool,
) -> _MergeDecision | None:
    if _first_page(nxt) != _last_page(prev) + 1:
        return None
    columns = _column_count(prev)
    if columns == 0 or columns != _column_count(nxt):
        return None
    if any(_interrupts(block) for block in between):
        return None
    if _caption_rejects_merge(prev, nxt):
        return None
    marker = _find_marker(nxt, between)
    if marker is not None:
        return _MergeDecision("explicit_continuation_marker", marker)
    if enable_headerless_table_merge and not _has_valid_header(nxt):
        return _MergeDecision("headerless_table_merge", None)
    return None


def _merge_pair(prev: Any, nxt: Any, decision: _MergeDecision) -> Any:
    parent_grid = prev.table_grid_json or {}
    child_grid = nxt.table_grid_json or {}
    merged_grid, dropped = merge_table_grids(parent_grid, child_grid)
    pages = _union_ints(getattr(prev, "page_span", None) or [prev.page_no], getattr(nxt, "page_span", None) or [nxt.page_no])
    previous_audit = getattr(prev, "merge_audit_json", None) or {}
    previous_dropped = int(previous_audit.get("deduped_header_rows") or 0)
    audit = {
        "decision": "merged",
        "reason": decision.reason,
        "marker": decision.marker,
        "column_count": int(merged_grid["num_cols"]),
        "deduped_header_rows": previous_dropped + dropped,
        "pages": pages,
    }
    return replace(
        prev,
        page_span=pages,
        bbox=[*list(prev.bbox or []), *list(nxt.bbox or [])],
        content_html=render_table_html(merged_grid),
        content_text=render_table_text(merged_grid),
        table_grid_json=merged_grid,
        linked_footnote_ids=_union_str(prev.linked_footnote_ids, nxt.linked_footnote_ids),
        linked_footnote_text=_union_text(prev.linked_footnote_text, nxt.linked_footnote_text),
        is_cross_page_merged=True,
        merge_audit_json=audit,
        safe_deferral=False,
        deferral_reason=None,
    )


def _apply_safe_deferral(blocks: list[Any]) -> None:
    for block in blocks:
        if getattr(block, "block_type", None) != "table":
            continue
        grid = getattr(block, "table_grid_json", None) or {}
        if grid.get("has_valid_header") is False:
            block.safe_deferral = True
            block.deferral_reason = "headerless_table_unmerged"
        else:
            block.safe_deferral = False
            block.deferral_reason = None


def _caption_rejects_merge(prev: Any, nxt: Any) -> bool:
    """Reject a new title, or a continuation whose table number disagrees.

    ``Table 1. Mechanical Properties (continued)`` and ``表 1 环氧树脂力学性能（续）``
    stay mergeable. ``Table 2 (continued)`` after ``Table 1`` does not. A
    non-empty caption with no continuation marker is a new table title.
    """

    caption = str(getattr(nxt, "caption", None) or "").strip()
    if not caption or _CONTINUATION_RE.search(caption) is None:
        return bool(caption)
    previous = _table_number(str(getattr(prev, "caption", None) or ""))
    current = _table_number(caption)
    return previous is not None and current is not None and previous != current


def _table_number(caption: str) -> int | None:
    match = _TABLE_NUMBER_RE.search(caption)
    if match is None:
        return None
    return int(match.group(1))


def _interrupts(block: Any) -> bool:
    if getattr(block, "block_type", None) == "footnote":
        return False
    text = _block_text(block)
    if getattr(block, "block_type", None) == "heading":
        return not _is_continuation_label(text)
    if not text.strip():
        return False
    return not _is_continuation_label(text)


def _is_continuation_label(text: str) -> bool:
    if not text.strip() or _CONTINUATION_RE.search(text) is None:
        return False
    residual = _CONTINUATION_RE.sub(" ", text)
    residual = _LABEL_NOISE_RE.sub(" ", residual)
    return residual.strip() == ""


def _find_marker(nxt: Any, between: list[Any]) -> str | None:
    chunks = [str(getattr(nxt, "caption", None) or "")]
    chunks.extend(_block_text(block) for block in between)
    chunks.append(str(getattr(nxt, "content_text", None) or ""))
    chunks.append(str(getattr(nxt, "content_html", None) or ""))
    for chunk in chunks:
        match = _CONTINUATION_RE.search(chunk)
        if match is not None:
            return match.group(0)
    return None


def _has_valid_header(block: Any) -> bool:
    grid = getattr(block, "table_grid_json", None) or {}
    return grid.get("has_valid_header") is True


def _column_count(block: Any) -> int:
    grid = getattr(block, "table_grid_json", None) or {}
    return int(grid.get("num_cols") or 0)


def _first_page(block: Any) -> int:
    pages = getattr(block, "page_span", None) or [getattr(block, "page_no", 1)]
    return min(int(page) for page in pages)


def _last_page(block: Any) -> int:
    pages = getattr(block, "page_span", None) or [getattr(block, "page_no", 1)]
    return max(int(page) for page in pages)


def _block_text(block: Any) -> str:
    parts = [
        getattr(block, "caption", None),
        getattr(block, "content_text", None),
        getattr(block, "content_latex", None),
    ]
    return "\n".join(str(part) for part in parts if isinstance(part, str) and part.strip())


def _union_ints(left: list[Any], right: list[Any]) -> list[int]:
    pages: list[int] = []
    for page in [*left, *right]:
        number = int(page)
        if number not in pages:
            pages.append(number)
    return pages


def _union_str(left: list[str] | None, right: list[str] | None) -> list[str]:
    merged: list[str] = []
    for item in [*(left or []), *(right or [])]:
        if item not in merged:
            merged.append(item)
    return merged


def _union_text(left: str | None, right: str | None) -> str | None:
    parts: list[str] = []
    for piece in (left, right):
        if not piece:
            continue
        for line in str(piece).split("\n"):
            text = line.strip()
            if text and text not in parts:
                parts.append(text)
    if not parts:
        return None
    return "\n".join(parts)
