"""Map a MinerU payload onto L2 parsed-block drafts.

PRD §3.1 / §3.2 / §4.1. ``content_list`` and ``middle.json`` both become
``text`` / ``table`` / ``formula`` / ``footnote`` / ``heading`` drafts. Tables
are gridded, footnotes are bound by page position, and continuations pass
through :func:`merge_continuation_tables`. ``block_id`` comes from
:func:`polymer_kb.domain.identity.assign_block_ids`; ``reading_order_idx`` is
only a sequence number.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from polymer_kb.domain.identity import assign_block_ids
from polymer_kb.domain.text_clean import clean_mineru_text
from polymer_kb.ingestion.table_grid import (
    _leading_marker,
    bind_page_footnotes,
    empty_table_grid,
    parse_table_html,
    render_table_text,
)
from polymer_kb.ingestion.table_merge import merge_continuation_tables

_HEADING_TYPES = frozenset({"title", "heading"})
_TEXT_TYPES = frozenset({"text", "list", "index", "ref_text"})
_TABLE_TYPES = frozenset({"table"})
_FORMULA_TYPES = frozenset({"equation", "interline_equation", "formula"})
_FOOTNOTE_TYPES = frozenset({"footnote", "table_footnote", "page_footnote"})
_SKIP_TYPES = frozenset({"image", "header", "footer", "page_number", "aside_text", "discarded"})
_FOOTNOTE_TEXT_MAX = 300


@dataclass(slots=True)
class ParsedBlockDraft:
    """One L2 block before it is written to ``parsed_blocks``."""

    doc_id: str
    parser_run_id: str
    block_type: str
    page_no: int
    bbox: list[dict[str, Any]] = field(default_factory=list)
    page_span: list[int] = field(default_factory=list)
    reading_order_idx: int = 0
    block_id: str = ""
    section_path: str | None = None
    content_text: str | None = None
    content_html: str | None = None
    content_latex: str | None = None
    table_grid_json: dict[str, Any] | None = None
    linked_footnote_ids: list[str] = field(default_factory=list)
    linked_footnote_text: str | None = None
    is_cross_page_merged: bool = False
    merge_audit_json: dict[str, Any] | None = None
    content_hash: str = ""
    is_active_parse: bool = True
    safe_deferral: bool = False
    deferral_reason: str | None = None
    caption: str | None = None
    source_key: str = ""
    forced_table_key: str | None = None
    heading_level: int | None = None


def build_parsed_blocks(
    doc_id: str,
    parser_run_id: str,
    mineru_payload: Any,
    *,
    enable_headerless_table_merge: bool = False,
) -> list[ParsedBlockDraft]:
    """Turn a MinerU ``content_list`` or ``middle.json`` into L2 drafts.

    ``page_idx`` is 0-based, matching MinerU. The same payload yields the same
    ``block_id`` values. Headerless tables that are not merged are marked
    ``safe_deferral`` with reason ``headerless_table_unmerged``.
    """

    payload = _unwrap_payload(mineru_payload)
    drafts = _drafts_from_payload(doc_id, parser_run_id, payload)
    _assign_section_paths(drafts)
    tables = [draft for draft in drafts if draft.block_type == "table"]
    bind_page_footnotes(tables, _note_candidates(drafts))
    merged = merge_continuation_tables(
        drafts,
        enable_headerless_table_merge=enable_headerless_table_merge,
    )
    if _clean_non_table_drafts(merged):
        _assign_section_paths(merged)
    _finalize(doc_id, merged)
    return merged


def _clean_non_table_drafts(drafts: list[ParsedBlockDraft]) -> bool:
    """Clean MinerU artifacts after footnote binding and table merging."""

    heading_changed = False
    for draft in drafts:
        if draft.block_type in ("text", "heading"):
            if draft.content_text is not None:
                cleaned = clean_mineru_text(draft.content_text, mode="storage")
                if draft.block_type == "heading" and cleaned != draft.content_text:
                    heading_changed = True
                draft.content_text = cleaned
        elif draft.block_type == "footnote":
            if draft.content_text is not None:
                draft.content_text = clean_mineru_text(draft.content_text, mode="footnote")
        elif draft.block_type == "table" and draft.linked_footnote_text:
            draft.linked_footnote_text = clean_mineru_text(
                draft.linked_footnote_text, mode="footnote"
            )
    return heading_changed


def _note_candidates(drafts: list[ParsedBlockDraft]) -> list[ParsedBlockDraft]:
    """Footnotes plus short text blocks that open with a footnote marker.

    The text block itself keeps its type and id. Binding only links a note
    when that marker actually occurs in the table.
    """

    notes: list[ParsedBlockDraft] = []
    for draft in drafts:
        if draft.block_type == "footnote":
            notes.append(draft)
            continue
        if draft.block_type != "text":
            continue
        text = (draft.content_text or "").strip()
        if not text or len(text) >= _FOOTNOTE_TEXT_MAX:
            continue
        if _leading_marker(text) is None:
            continue
        notes.append(draft)
    return notes


def _drafts_from_payload(
    doc_id: str,
    parser_run_id: str,
    payload: Any,
) -> list[ParsedBlockDraft]:
    if isinstance(payload, list):
        return _from_content_list(doc_id, parser_run_id, payload, {})
    if isinstance(payload, dict) and isinstance(payload.get("content_list"), list):
        return _from_content_list(
            doc_id,
            parser_run_id,
            payload["content_list"],
            _page_size_map(payload),
        )
    if isinstance(payload, dict) and isinstance(payload.get("pdf_info"), list):
        return _from_middle(doc_id, parser_run_id, payload)
    raise ValueError("mineru_payload must be a content_list or middle.json document")


def _from_content_list(
    doc_id: str,
    parser_run_id: str,
    items: list[Any],
    page_sizes: dict[int, list[float]],
) -> list[ParsedBlockDraft]:
    drafts: list[ParsedBlockDraft] = []
    keys = _KeyFactory()
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "").lower()
        if kind in _SKIP_TYPES:
            continue
        page_idx = _page_idx(item.get("page_idx"), 0)
        page_no = page_idx + 1
        page_size = _page_size(item.get("page_size")) or page_sizes.get(page_idx)
        coords = _coords(item.get("bbox"))
        box = _box(page_no, coords, page_size)
        if kind in _TABLE_TYPES:
            drafts.extend(
                _table_bundle(
                    doc_id,
                    parser_run_id,
                    page_no,
                    box,
                    _html_text(item.get("table_body") or item.get("html")),
                    _text_list(item.get("table_caption")),
                    _text_list(item.get("table_footnote")),
                    keys,
                )
            )
            continue
        if kind in _FORMULA_TYPES:
            latex = _first_text(item.get("latex"), item.get("text"), item.get("content"))
            _append_formula(drafts, doc_id, parser_run_id, page_no, box, latex, keys)
            continue
        if kind in _FOOTNOTE_TYPES:
            text = _first_text(item.get("text"), item.get("content"))
            _append_footnote(drafts, doc_id, parser_run_id, page_no, box, text, None, keys)
            continue
        if kind in _HEADING_TYPES or (kind in _TEXT_TYPES and _heading_level(item) is not None):
            text = _content_list_text(item)
            level = _heading_level(item) or 1
            _append_heading(drafts, doc_id, parser_run_id, page_no, box, text, level, keys)
            continue
        if kind in _TEXT_TYPES or kind == "":
            text = _content_list_text(item)
            _append_text(drafts, doc_id, parser_run_id, page_no, box, text, keys)
    return drafts


def _from_middle(doc_id: str, parser_run_id: str, payload: dict[str, Any]) -> list[ParsedBlockDraft]:
    drafts: list[ParsedBlockDraft] = []
    keys = _KeyFactory()
    for index, page in enumerate(payload.get("pdf_info") or []):
        if not isinstance(page, dict):
            continue
        page_idx = _page_idx(page.get("page_idx"), index)
        page_no = page_idx + 1
        page_size = _page_size(page.get("page_size"))
        for block in page.get("para_blocks") or []:
            if isinstance(block, dict):
                _append_middle_block(
                    drafts,
                    doc_id,
                    parser_run_id,
                    page_no,
                    page_size,
                    block,
                    keys,
                )
    return drafts


def _append_middle_block(
    drafts: list[ParsedBlockDraft],
    doc_id: str,
    parser_run_id: str,
    page_no: int,
    page_size: list[float] | None,
    block: dict[str, Any],
    keys: _KeyFactory,
) -> None:
    kind = str(block.get("type") or "").lower()
    if kind in _SKIP_TYPES:
        return
    box = _box(page_no, _coords(block.get("bbox")), page_size)
    if kind in _TABLE_TYPES:
        html_text = "\n".join(_gather_html(block))
        captions = _subblock_text(block, {"table_caption", "caption"})
        footnotes = _subblock_entries(block, {"table_footnote", "footnote"})
        drafts.extend(
            _table_bundle(
                doc_id,
                parser_run_id,
                page_no,
                box,
                html_text,
                captions,
                [],
                keys,
                footnote_entries=[(text, coords, page_size) for text, coords in footnotes],
                page_size=page_size,
            )
        )
        return
    if kind in _FORMULA_TYPES:
        _append_formula(drafts, doc_id, parser_run_id, page_no, box, _lines_text(block), keys)
        return
    if kind in _FOOTNOTE_TYPES:
        _append_footnote(
            drafts,
            doc_id,
            parser_run_id,
            page_no,
            box,
            _lines_text(block),
            None,
            keys,
        )
        return
    if kind in _HEADING_TYPES:
        level = _heading_level(block) or 1
        _append_heading(drafts, doc_id, parser_run_id, page_no, box, _lines_text(block), level, keys)
        return
    if kind in _TEXT_TYPES:
        _append_text(drafts, doc_id, parser_run_id, page_no, box, _lines_text(block), keys)


def _table_bundle(
    doc_id: str,
    parser_run_id: str,
    page_no: int,
    box: list[dict[str, Any]],
    html_text: str,
    captions: list[str],
    footnote_texts: list[str],
    keys: _KeyFactory,
    footnote_entries: list[tuple[str, list[float] | None, list[float] | None]] | None = None,
    page_size: list[float] | None = None,
) -> list[ParsedBlockDraft]:
    grid = parse_table_html(html_text) if html_text.strip() else empty_table_grid()
    caption = " ".join(captions).strip() or None
    table = ParsedBlockDraft(
        doc_id=doc_id,
        parser_run_id=parser_run_id,
        block_type="table",
        page_no=page_no,
        page_span=[page_no],
        bbox=box,
        content_html=html_text or None,
        content_text=render_table_text(grid),
        table_grid_json=grid,
        caption=caption,
        source_key=keys.next("tbl"),
    )
    if not table.content_html:
        table.content_html = render_table_text(grid)
    drafts = [table]
    for offset, text in enumerate(footnote_texts):
        note_box = _offset_box(box, offset, page_size)
        _append_footnote(drafts, doc_id, parser_run_id, page_no, note_box, text, table.source_key, keys)
    for offset, (text, coords, entry_page_size) in enumerate(
        footnote_entries or [],
        start=len(footnote_texts),
    ):
        if coords is None:
            note_box = _offset_box(box, offset, page_size)
        else:
            note_box = _box(page_no, coords, entry_page_size or page_size)
        _append_footnote(drafts, doc_id, parser_run_id, page_no, note_box, text, table.source_key, keys)
    return drafts


def _append_text(
    drafts: list[ParsedBlockDraft],
    doc_id: str,
    parser_run_id: str,
    page_no: int,
    box: list[dict[str, Any]],
    text: str,
    keys: _KeyFactory,
) -> None:
    cleaned = text.strip()
    if not cleaned:
        return
    drafts.append(
        ParsedBlockDraft(
            doc_id=doc_id,
            parser_run_id=parser_run_id,
            block_type="text",
            page_no=page_no,
            page_span=[page_no],
            bbox=box,
            content_text=cleaned,
            source_key=keys.next("txt"),
        )
    )


def _append_heading(
    drafts: list[ParsedBlockDraft],
    doc_id: str,
    parser_run_id: str,
    page_no: int,
    box: list[dict[str, Any]],
    text: str,
    level: int,
    keys: _KeyFactory,
) -> None:
    cleaned = text.strip()
    if not cleaned:
        return
    drafts.append(
        ParsedBlockDraft(
            doc_id=doc_id,
            parser_run_id=parser_run_id,
            block_type="heading",
            page_no=page_no,
            page_span=[page_no],
            bbox=box,
            content_text=cleaned,
            heading_level=level,
            source_key=keys.next("hd"),
        )
    )


def _append_formula(
    drafts: list[ParsedBlockDraft],
    doc_id: str,
    parser_run_id: str,
    page_no: int,
    box: list[dict[str, Any]],
    latex: str,
    keys: _KeyFactory,
) -> None:
    cleaned = latex.strip()
    if not cleaned:
        return
    drafts.append(
        ParsedBlockDraft(
            doc_id=doc_id,
            parser_run_id=parser_run_id,
            block_type="formula",
            page_no=page_no,
            page_span=[page_no],
            bbox=box,
            content_text=cleaned,
            content_latex=cleaned,
            source_key=keys.next("eq"),
        )
    )


def _append_footnote(
    drafts: list[ParsedBlockDraft],
    doc_id: str,
    parser_run_id: str,
    page_no: int,
    box: list[dict[str, Any]],
    text: str,
    forced_table_key: str | None,
    keys: _KeyFactory,
) -> None:
    cleaned = text.strip()
    if not cleaned:
        return
    drafts.append(
        ParsedBlockDraft(
            doc_id=doc_id,
            parser_run_id=parser_run_id,
            block_type="footnote",
            page_no=page_no,
            page_span=[page_no],
            bbox=box,
            content_text=cleaned,
            source_key=keys.next("fn"),
            forced_table_key=forced_table_key,
        )
    )


def _assign_section_paths(drafts: list[ParsedBlockDraft]) -> None:
    stack: list[tuple[int, str]] = []
    for draft in drafts:
        if draft.block_type == "heading":
            level = draft.heading_level or 1
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, draft.content_text or ""))
        path = " > ".join(text for _level, text in stack if text)
        draft.section_path = path or None


def _finalize(doc_id: str, drafts: list[ParsedBlockDraft]) -> None:
    id_inputs = [
        {
            "doc_id": doc_id,
            "page_no": draft.page_no,
            "block_type": draft.block_type,
            "content": _identity_content(draft),
            "bbox": draft.bbox or _box(draft.page_no, None, None),
        }
        for draft in drafts
    ]
    assigned = assign_block_ids(id_inputs, doc_id=doc_id)
    for draft, block_id in zip(drafts, assigned, strict=True):
        draft.block_id = block_id
    key_to_id = {draft.source_key: draft.block_id for draft in drafts if draft.source_key}
    for index, draft in enumerate(drafts):
        draft.reading_order_idx = index
        if draft.block_type == "table":
            draft.linked_footnote_ids = [
                key_to_id.get(key, key) for key in draft.linked_footnote_ids
            ]
        draft.content_hash = _content_hash(draft)


def _identity_content(draft: ParsedBlockDraft) -> str:
    if draft.block_type == "table":
        return draft.content_html or draft.content_text or ""
    if draft.block_type == "formula":
        return draft.content_latex or draft.content_text or ""
    return draft.content_text or draft.content_latex or draft.content_html or ""


def _content_hash(draft: ParsedBlockDraft) -> str:
    payload = {
        "block_type": draft.block_type,
        "content_html": draft.content_html,
        "content_latex": draft.content_latex,
        "content_text": draft.content_text,
        "linked_footnote_ids": draft.linked_footnote_ids,
        "linked_footnote_text": draft.linked_footnote_text,
        "table_grid_json": draft.table_grid_json,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _unwrap_payload(payload: Any) -> Any:
    inner = getattr(payload, "payload", None)
    fingerprint = getattr(payload, "parser_fingerprint", None)
    if inner is not None and isinstance(fingerprint, str):
        return inner
    return payload


class _KeyFactory:
    def __init__(self) -> None:
        self._n = 0

    def next(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}-{self._n}"


def _content_list_text(item: dict[str, Any]) -> str:
    if isinstance(item.get("list_items"), list):
        parts = [str(entry).strip() for entry in item["list_items"] if str(entry).strip()]
        if parts:
            return "\n".join(parts)
    return _first_text(item.get("text"), item.get("content"))


def _heading_level(item: dict[str, Any]) -> int | None:
    raw = item.get("text_level", item.get("level"))
    if raw is None:
        return None
    try:
        level = int(raw)
    except (TypeError, ValueError):
        return None
    if level < 1:
        return None
    return level


def _page_idx(raw: Any, default: int) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _page_size(raw: Any) -> list[float] | None:
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        try:
            return [float(raw[0]), float(raw[1])]
        except (TypeError, ValueError):
            return None
    return None


def _page_size_map(payload: dict[str, Any]) -> dict[int, list[float]]:
    sizes: dict[int, list[float]] = {}
    raw = payload.get("page_sizes")
    if isinstance(raw, dict):
        for key, value in raw.items():
            parsed = _page_size(value)
            if parsed is None:
                continue
            try:
                sizes[int(key)] = parsed
            except (TypeError, ValueError):
                continue
    pages = payload.get("pages")
    if isinstance(pages, list):
        for index, page in enumerate(pages):
            if not isinstance(page, dict):
                continue
            parsed = _page_size(page.get("page_size"))
            if parsed is None:
                continue
            sizes[_page_idx(page.get("page_idx"), index)] = parsed
    return sizes


def _coords(raw: Any) -> list[float] | None:
    if isinstance(raw, dict) and isinstance(raw.get("coords"), (list, tuple)):
        raw = raw["coords"]
    if isinstance(raw, (list, tuple)) and len(raw) >= 4:
        try:
            return [float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3])]
        except (TypeError, ValueError):
            return None
    return None


def _box(
    page_no: int,
    coords: list[float] | None,
    page_size: list[float] | None,
) -> list[dict[str, Any]]:
    box: dict[str, Any] = {
        "page": page_no,
        "coords": coords or [0.0, 0.0, 0.0, 0.0],
    }
    if page_size is not None:
        box["page_size"] = page_size
    return [box]


def _offset_box(
    box: list[dict[str, Any]],
    offset: int,
    page_size: list[float] | None,
) -> list[dict[str, Any]]:
    source = box[0] if box else {"page": 1, "coords": [0.0, 0.0, 0.0, 0.0]}
    coords = list(source.get("coords") or [0.0, 0.0, 0.0, 0.0])
    y1 = float(coords[3]) if len(coords) >= 4 else 0.0
    x0 = float(coords[0]) if coords else 0.0
    x1 = float(coords[2]) if len(coords) >= 3 else 0.0
    top = y1 + 4.0 + offset * 16.0
    return _box(int(source.get("page") or 1), [x0, top, x1, top + 12.0], page_size or _page_size(source.get("page_size")))


def _html_text(raw: Any) -> str:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        return "\n".join(str(item) for item in raw if isinstance(item, str))
    return ""


def _text_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        text = raw.strip()
        return [text] if text else []
    if not isinstance(raw, list):
        return []
    texts: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            texts.append(item.strip())
        elif isinstance(item, dict):
            text = _first_text(item.get("text"), item.get("content"))
            if text:
                texts.append(text)
    return texts


def _first_text(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _lines_text(node: dict[str, Any]) -> str:
    parts: list[str] = []
    for line in node.get("lines") or []:
        if not isinstance(line, dict):
            continue
        chunk = "".join(_span_text(span) for span in line.get("spans") or [] if isinstance(span, dict))
        if chunk.strip():
            parts.append(chunk.strip())
    if parts:
        return " ".join(parts).strip()
    return _first_text(node.get("content"), node.get("text"), node.get("latex"))


def _span_text(span: dict[str, Any]) -> str:
    return _first_text(span.get("content"), span.get("text"), span.get("latex"))


def _gather_html(node: Any) -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        html_text = node.get("html")
        if isinstance(html_text, str) and "<table" in html_text.casefold():
            found.append(html_text)
        for key in ("blocks", "lines", "spans"):
            for child in node.get(key) or []:
                found.extend(_gather_html(child))
    elif isinstance(node, list):
        for child in node:
            found.extend(_gather_html(child))
    return found


def _subblock_text(block: dict[str, Any], kinds: set[str]) -> list[str]:
    texts: list[str] = []
    for child in block.get("blocks") or []:
        if not isinstance(child, dict):
            continue
        if str(child.get("type") or "").lower() not in kinds:
            continue
        text = _lines_text(child)
        if text:
            texts.append(text)
    return texts


def _subblock_entries(
    block: dict[str, Any],
    kinds: set[str],
) -> list[tuple[str, list[float] | None]]:
    entries: list[tuple[str, list[float] | None]] = []
    for child in block.get("blocks") or []:
        if not isinstance(child, dict):
            continue
        if str(child.get("type") or "").lower() not in kinds:
            continue
        text = _lines_text(child)
        if not text:
            continue
        entries.append((text, _coords(child.get("bbox"))))
    return entries
