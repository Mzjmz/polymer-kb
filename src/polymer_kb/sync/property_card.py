"""Property-card text and chunk documents for the hybrid index (PRD §3.4).

Milvus ``VARCHAR(max_length)`` counts UTF-8 bytes, so a Chinese paper overflows
a character-based limit. Content fields are truncated on a code-point boundary.
``exact_tokens`` is truncated only on whitespace so a grade is never cut into
a shorter prefix (``70G33L`` must not become ``70G33``).
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.domain.identity import extract_exact_tokens
from polymer_kb.domain.text_clean import clean_mineru_text
from polymer_kb.ingestion.conflicts import property_card_chunk_id

FIELD_BYTE_LIMITS: dict[str, int] = {
    "chunk_id": 110,
    "searchable_text": 8192,
    "exact_tokens": 2048,
    "header_context": 1024,
    "body_text": 6144,
    "footnote_text": 2048,
    "bbox_json": 2048,
    "chunk_kind": 24,
    "block_type": 24,
    "doc_id": 64,
    "block_id": 110,
    "doc_type": 20,
    "polymer_family": 32,
    "canonical_grade": 128,
    "trust_level": 24,
    "scope_tag": 64,
}

_CONTENT_FIELDS = (
    "searchable_text",
    "header_context",
    "body_text",
    "footnote_text",
    "bbox_json",
)
_IDENTITY_FIELDS = (
    "chunk_id",
    "chunk_kind",
    "block_type",
    "doc_id",
    "block_id",
    "doc_type",
    "polymer_family",
    "canonical_grade",
    "trust_level",
    "scope_tag",
)
_CHUNK_KINDS = frozenset({"parsed_chunk", "property_card"})
_BLOCK_TYPES = frozenset({"text", "table", "formula", "card"})
_DOC_TYPES = frozenset({"TDS", "PAPER", "PATENT", "LAB_EXPERIMENT", "PROJECT_REPORT"})
_FAMILIES = POLYMER_FAMILIES
_TRUST_LEVELS = frozenset({"model_extracted", "expert_verified", "raw_fact"})
_CARD_ROLES = frozenset({"typical", "nominal"})
_CARD_STATUSES = frozenset({"auto_approved", "approved"})
_PARSED_BLOCK_TYPES = {
    "text": "text",
    "table": "table",
    "formula": "formula",
    "heading": "text",
    "footnote": "text",
}


@dataclass(frozen=True, slots=True)
class ChunkDocument:
    """One ``polymer_knowledge_chunks`` row, without the BM25 output fields.

    ``sparse_bm25`` and ``sparse_exact`` are filled by Milvus functions and are
    not stored on this object. ``dense_vector`` stays ``None`` until an
    embedding is attached for upsert.
    """

    chunk_id: str
    chunk_kind: str
    block_type: str
    doc_id: str
    block_id: str
    doc_type: str
    polymer_family: str
    canonical_grade: str
    page_no: int
    bbox_json: str
    trust_level: str
    is_searchable: bool
    scope_tag: str
    header_context: str
    body_text: str
    footnote_text: str
    searchable_text: str
    exact_tokens: str
    dense_vector: list[float] | None = None


def truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Cut ``text`` to at most ``max_bytes`` UTF-8 bytes without splitting a character."""

    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
        raise TypeError("max_bytes must be an int")
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")
    if text is None:
        return ""
    raw = text if isinstance(text, str) else str(text)
    encoded = raw.encode("utf-8")
    if len(encoded) <= max_bytes:
        return raw
    clipped = encoded[:max_bytes]
    while clipped:
        try:
            return clipped.decode("utf-8")
        except UnicodeDecodeError:
            clipped = clipped[:-1]
    return ""


def truncate_exact_tokens(text: str, max_bytes: int = FIELD_BYTE_LIMITS["exact_tokens"]) -> str:
    """Drop trailing tokens until ``text`` fits. Never slice inside a token."""

    raw = "" if text is None else str(text)
    if len(raw.encode("utf-8")) <= max_bytes:
        return raw
    kept: list[str] = []
    used = 0
    for token in raw.split(" "):
        if token == "":
            continue
        extra = len(token.encode("utf-8")) + (1 if kept else 0)
        if used + extra > max_bytes:
            break
        kept.append(token)
        used += extra
    return " ".join(kept)


def prepare_chunk_document(chunk: ChunkDocument) -> ChunkDocument:
    """Return ``chunk`` with content fields inside the PRD byte limits.

    Identity fields that do not fit raise ``ValueError`` instead of being
    shortened, because shortening a primary key or a grade would change which
    row the index points at.
    """

    if not isinstance(chunk, ChunkDocument):
        raise TypeError("chunk must be a ChunkDocument")
    updates: dict[str, Any] = {}
    for name in _CONTENT_FIELDS:
        limit = FIELD_BYTE_LIMITS[name]
        value = getattr(chunk, name)
        if not isinstance(value, str):
            raise TypeError(f"{name} must be a string")
        clipped = truncate_utf8_bytes(value, limit)
        if clipped != value:
            updates[name] = clipped
    if not isinstance(chunk.exact_tokens, str):
        raise TypeError("exact_tokens must be a string")
    bounded_exact = truncate_exact_tokens(chunk.exact_tokens)
    if bounded_exact != chunk.exact_tokens:
        updates["exact_tokens"] = bounded_exact
    _validate_identity(chunk)
    _validate_page(chunk.page_no)
    _validate_enums(chunk)
    if type(chunk.is_searchable) is not bool:
        raise TypeError("is_searchable must be a bool")
    if chunk.dense_vector is not None:
        _validate_dense_vector(chunk.dense_vector)
    if not updates:
        return chunk
    return replace(chunk, **updates)


def format_si_bounds(row: Any) -> str:
    """Render the SI interval without turning a missing bound into ``0``."""

    relation = _text(row, "value_relation")
    lower = _as_float(_get(row, "si_lower"))
    upper = _as_float(_get(row, "si_upper"))
    if relation == "enum":
        return _or_na(_text(row, "enum_value_std"))
    if relation == "exact":
        return _fmt_num(lower)
    if relation == "approx":
        rendered = _fmt_num(lower)
        return rendered if rendered == "N/A" else f"~{rendered}"
    if relation in {"range_closed", "plus_minus"}:
        left = _fmt_num(lower)
        right = _fmt_num(upper)
        if left == "N/A" or right == "N/A":
            return "N/A"
        return f"[{left}, {right}]"
    if relation == "gt":
        rendered = _fmt_num(lower)
        return rendered if rendered == "N/A" else f">{rendered}"
    if relation == "gte":
        rendered = _fmt_num(lower)
        return rendered if rendered == "N/A" else f">={rendered}"
    if relation == "lt":
        rendered = _fmt_num(upper)
        return rendered if rendered == "N/A" else f"<{rendered}"
    if relation == "lte":
        rendered = _fmt_num(upper)
        return rendered if rendered == "N/A" else f"<={rendered}"
    return "N/A"


def render_property_card_line(row: Any) -> str:
    """Render one property row with the PRD §3.4 full-condition template."""

    return (
        f"{_or_na(_text(row, 'property_name_std'))}: "
        f"{_or_na(_text(row, 'raw_value_str'))} {_or_na(_text(row, 'raw_unit'))} "
        f"(SI: {format_si_bounds(row)} {_or_na(_text(row, 'si_unit'))}) | "
        f"role={_or_na(_text(row, 'value_role'))} | "
        f"std={_or_na(_text(row, 'test_standard_raw'))} "
        f"(family={_or_na(_text(row, 'test_standard_family'))}, "
        f"specimen={_or_na(_text(row, 'specimen_code'))}) | "
        f"state={_or_na(_text(row, 'condition_state'))}, "
        f"temp={_fmt_num(_as_float(_get(row, 'condition_temp_c')))}C, "
        f"rh={_fmt_num(_as_float(_get(row, 'condition_humidity_pct')))}%, "
        f"load={_fmt_num(_as_float(_get(row, 'condition_load_mpa')))}MPa, "
        f"thick={_fmt_num(_as_float(_get(row, 'condition_thickness_mm')))}mm, "
        f"freq={_fmt_num(_as_float(_get(row, 'condition_frequency_hz')))}Hz | "
        f"[p.{_fmt_page(_get(row, 'evidence_page'))}, {_or_na(_text(row, 'trust_level'))}]"
    )


def render_property_card_text(
    rows: Sequence[Any],
    *,
    canonical_grade: str,
    doc_id: str,
    polymer_family: str | None = None,
    manufacturer: str | None = None,
) -> str | None:
    """Join admissible card lines. ``None`` means the card must be deleted.

    Only ``typical`` / ``nominal`` rows that are already searchable
    (``auto_approved`` or ``approved``, no conflict group, latest revision)
    are rendered. ``min``, ``max``, ``unspecified``, and any review state
    other than the two released states are left out. Missing conditions are
    ``N/A`` and are never written as ``0``.
    """

    _require_text("canonical_grade", canonical_grade)
    _require_text("doc_id", doc_id)
    if polymer_family is not None and not isinstance(polymer_family, str):
        raise TypeError("polymer_family must be a string or None")
    if manufacturer is not None and not isinstance(manufacturer, str):
        raise TypeError("manufacturer must be a string or None")
    admissible = [row for row in rows if _card_row_admissible(row)]
    if not admissible:
        return None
    ordered = sorted(admissible, key=_card_sort_key)
    return "\n".join(render_property_card_line(row) for row in ordered)


def build_property_card_chunk(
    rows: Sequence[Any],
    *,
    grade_id: str,
    doc_id: str,
    canonical_grade: str,
    doc_type: str,
    polymer_family: str,
    scope_tag: str,
    alias_registry: Mapping[str, Any] | None = None,
    manufacturer: str | None = None,
) -> ChunkDocument | None:
    """Build one property card, or ``None`` when no admissible row remains."""

    text = render_property_card_text(
        rows,
        canonical_grade=canonical_grade,
        doc_id=doc_id,
        polymer_family=polymer_family,
        manufacturer=manufacturer,
    )
    if text is None:
        return None
    admissible = [row for row in rows if _card_row_admissible(row)]
    if admissible and all(_text(row, "trust_level") == "expert_verified" for row in admissible):
        trust_level = "expert_verified"
    else:
        trust_level = "model_extracted"
    pages = [
        page
        for row in admissible
        if (page := _page_int(_get(row, "evidence_page"))) is not None
    ]
    page_no = min(pages) if pages else 0
    body_text = truncate_utf8_bytes(text, FIELD_BYTE_LIMITS["body_text"])
    header_bits = [canonical_grade, polymer_family]
    if manufacturer and manufacturer.strip():
        header_bits.append(manufacturer.strip())
    header_bits.append(doc_id)
    header_context = truncate_utf8_bytes(
        " | ".join(header_bits),
        FIELD_BYTE_LIMITS["header_context"],
    )
    searchable_text = truncate_utf8_bytes(
        f"{header_context}\n{body_text}",
        FIELD_BYTE_LIMITS["searchable_text"],
    )
    # canonical_grade is already the first header field, so scanning
    # searchable_text alone matches a prefixed scan with no duplicate tokens.
    exact_tokens = truncate_exact_tokens(
        " ".join(extract_exact_tokens(searchable_text, alias_registry))
    )
    return prepare_chunk_document(
        ChunkDocument(
            chunk_id=property_card_chunk_id(grade_id, doc_id),
            chunk_kind="property_card",
            block_type="card",
            doc_id=doc_id,
            block_id="",
            doc_type=doc_type,
            polymer_family=polymer_family,
            canonical_grade=canonical_grade,
            page_no=page_no,
            bbox_json="[]",
            trust_level=trust_level,
            is_searchable=True,
            scope_tag=scope_tag,
            header_context=header_context,
            body_text=body_text,
            footnote_text="",
            searchable_text=searchable_text,
            exact_tokens=exact_tokens,
        )
    )


def build_parsed_chunk(
    block_row: Any,
    doc_row: Any,
    *,
    alias_registry: Mapping[str, Any] | None = None,
) -> ChunkDocument:
    """Build one parsed block. Table blocks copy ``linked_footnote_text``.

    Milvus ``block_type`` is ``text`` / ``table`` / ``formula`` / ``card``.
    Parsed ``heading`` and ``footnote`` blocks are stored as ``text``.
    """

    raw_type = _text(block_row, "block_type")
    if raw_type not in _PARSED_BLOCK_TYPES:
        raise ValueError(f"unsupported parsed block_type: {raw_type!r}")
    block_type = _PARSED_BLOCK_TYPES[raw_type]
    block_id = _require_text("block_id", _get(block_row, "block_id"))
    doc_id = _require_text("doc_id", _get(doc_row, "doc_id", _get(block_row, "doc_id")))
    doc_type = _require_text("doc_type", _get(doc_row, "doc_type"))
    polymer_family = _require_text("polymer_family", _get(doc_row, "polymer_family"))
    scope_tag = _text(doc_row, "scope_tag") or "public"
    page_no = _get(block_row, "page_no")
    if isinstance(page_no, bool) or not isinstance(page_no, int) or page_no < 1:
        raise ValueError("page_no must be an integer >= 1")
    raw_body = _body_text(block_row, raw_type)
    body_text = truncate_utf8_bytes(
        raw_body,
        FIELD_BYTE_LIMITS["body_text"],
    )
    if block_type == "table":
        footnote_text = truncate_utf8_bytes(
            _string(_get(block_row, "linked_footnote_text")),
            FIELD_BYTE_LIMITS["footnote_text"],
        )
        header_source = _table_header_context(block_row)
    else:
        footnote_text = ""
        header_source = _text(block_row, "section_path")
    header_context = truncate_utf8_bytes(header_source, FIELD_BYTE_LIMITS["header_context"])
    search_header = (
        truncate_utf8_bytes(
            clean_mineru_text(header_source, mode="search"),
            FIELD_BYTE_LIMITS["header_context"],
        )
        if block_type not in ("table", "formula")
        else header_context
    )
    search_body = (
        truncate_utf8_bytes(
            clean_mineru_text(raw_body, mode="search"),
            FIELD_BYTE_LIMITS["body_text"],
        )
        if block_type not in ("table", "formula")
        else body_text
    )
    searchable_text = truncate_utf8_bytes(
        "\n".join(part for part in (search_header, search_body, footnote_text) if part),
        FIELD_BYTE_LIMITS["searchable_text"],
    )
    exact_tokens = truncate_exact_tokens(
        " ".join(extract_exact_tokens(searchable_text, alias_registry))
    )
    return prepare_chunk_document(
        ChunkDocument(
            chunk_id=block_id,
            chunk_kind="parsed_chunk",
            block_type=block_type,
            doc_id=doc_id,
            block_id=block_id,
            doc_type=doc_type,
            polymer_family=polymer_family,
            canonical_grade="",
            page_no=page_no,
            bbox_json=_bbox_json(_get(block_row, "bbox")),
            trust_level="raw_fact",
            is_searchable=True,
            scope_tag=scope_tag,
            header_context=header_context,
            body_text=body_text,
            footnote_text=footnote_text,
            searchable_text=searchable_text,
            exact_tokens=exact_tokens,
        )
    )


def chunk_from_mapping(row: Mapping[str, Any]) -> ChunkDocument:
    """Rebuild a ``ChunkDocument`` from a stored index row."""

    dense = row.get("dense_vector")
    vector: list[float] | None
    if dense is None:
        vector = None
    else:
        vector = [float(item) for item in dense]
    return ChunkDocument(
        chunk_id=str(row.get("chunk_id") or ""),
        chunk_kind=str(row.get("chunk_kind") or ""),
        block_type=str(row.get("block_type") or ""),
        doc_id=str(row.get("doc_id") or ""),
        block_id=str(row.get("block_id") or ""),
        doc_type=str(row.get("doc_type") or ""),
        polymer_family=str(row.get("polymer_family") or ""),
        canonical_grade=str(row.get("canonical_grade") or ""),
        page_no=int(row.get("page_no") or 0),
        bbox_json=str(row.get("bbox_json") or ""),
        trust_level=str(row.get("trust_level") or ""),
        is_searchable=bool(row.get("is_searchable")),
        scope_tag=str(row.get("scope_tag") or ""),
        header_context=str(row.get("header_context") or ""),
        body_text=str(row.get("body_text") or ""),
        footnote_text=str(row.get("footnote_text") or ""),
        searchable_text=str(row.get("searchable_text") or ""),
        exact_tokens=str(row.get("exact_tokens") or ""),
        dense_vector=vector,
    )


def _validate_identity(chunk: ChunkDocument) -> None:
    for name in _IDENTITY_FIELDS:
        value = getattr(chunk, name)
        if not isinstance(value, str):
            raise TypeError(f"{name} must be a string")
        limit = FIELD_BYTE_LIMITS[name]
        size = len(value.encode("utf-8"))
        if size > limit:
            raise ValueError(f"{name} is {size} UTF-8 bytes; limit is {limit}")
    if chunk.chunk_id == "":
        raise ValueError("chunk_id is required")


def _validate_page(page_no: int) -> None:
    if isinstance(page_no, bool) or not isinstance(page_no, int):
        raise TypeError("page_no must be an int")
    if page_no < 0 or page_no > 2_147_483_647:
        raise ValueError("page_no is outside INT32")


def _validate_enums(chunk: ChunkDocument) -> None:
    if chunk.chunk_kind not in _CHUNK_KINDS:
        raise ValueError(f"unsupported chunk_kind: {chunk.chunk_kind!r}")
    if chunk.block_type not in _BLOCK_TYPES:
        raise ValueError(f"unsupported block_type: {chunk.block_type!r}")
    if chunk.doc_type not in _DOC_TYPES:
        raise ValueError(f"unsupported doc_type: {chunk.doc_type!r}")
    if chunk.polymer_family not in _FAMILIES:
        raise ValueError(f"unsupported polymer_family: {chunk.polymer_family!r}")
    if chunk.trust_level not in _TRUST_LEVELS:
        raise ValueError(f"unsupported trust_level: {chunk.trust_level!r}")


def _validate_dense_vector(vector: list[float]) -> None:
    if len(vector) != 1024:
        raise ValueError(f"dense_vector must have 1024 dimensions, got {len(vector)}")


def _card_row_admissible(row: Any) -> bool:
    if _text(row, "value_role") not in _CARD_ROLES:
        return False
    if _text(row, "review_status") not in _CARD_STATUSES:
        return False
    group = _get(row, "conflict_group_id", None)
    if group is not None and str(group).strip() != "":
        return False
    latest = _get(row, "is_latest_revision", True)
    return latest is True


def _card_sort_key(row: Any) -> tuple[Any, ...]:
    return (
        _text(row, "property_name_std"),
        _text(row, "value_role"),
        _text(row, "test_standard_raw"),
        _text(row, "test_standard_family"),
        _text(row, "specimen_code"),
        _text(row, "condition_state"),
        _num_sort(_as_float(_get(row, "condition_temp_c"))),
        _num_sort(_as_float(_get(row, "condition_humidity_pct"))),
        _num_sort(_as_float(_get(row, "condition_load_mpa"))),
        _num_sort(_as_float(_get(row, "condition_thickness_mm"))),
        _num_sort(_as_float(_get(row, "condition_frequency_hz"))),
        _num_sort(_page_float(_get(row, "evidence_page"))),
        _text(row, "trust_level"),
        _text(row, "raw_value_str"),
        _text(row, "si_unit"),
        _text(row, "value_relation"),
        _text(row, "prop_id"),
    )


def _body_text(block_row: Any, raw_type: str) -> str:
    content = _string(_get(block_row, "content_text"))
    latex = _string(_get(block_row, "content_latex"))
    if raw_type == "formula":
        return latex or content
    return content


def _table_header_context(block_row: Any) -> str:
    parts: list[str] = []
    section = _text(block_row, "section_path")
    if section:
        parts.append(section)
    caption = _text(block_row, "caption") or _text(block_row, "table_caption")
    if caption:
        parts.append(caption)
    grid = _grid(block_row)
    if grid is not None:
        grid_caption = _string(grid.get("caption") or grid.get("table_caption")).strip()
        if grid_caption and grid_caption not in parts:
            parts.append(grid_caption)
        for line in _header_lines(grid):
            if line and line not in parts:
                parts.append(line)
    return "\n".join(parts)


def _grid(block_row: Any) -> dict[str, Any] | None:
    raw = _get(block_row, "table_grid_json")
    if isinstance(raw, str):
        if not raw.strip():
            return None
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if isinstance(raw, Mapping):
        return dict(raw)
    return None


def _header_lines(grid: Mapping[str, Any]) -> list[str]:
    cells = grid.get("cells")
    if not isinstance(cells, list):
        return []
    header_count = grid.get("header_row_count")
    if isinstance(header_count, bool) or not isinstance(header_count, int):
        header_count = 1 if grid.get("has_valid_header") is True else 0
    header_count = max(header_count, 0)
    lines: list[str] = []
    for row in cells[:header_count]:
        if not isinstance(row, list):
            continue
        texts: list[str] = []
        for cell in row:
            if isinstance(cell, Mapping):
                text = _string(cell.get("text")).strip()
            else:
                text = _string(cell).strip()
            if text:
                texts.append(text)
        if texts:
            lines.append(" | ".join(texts))
    return lines


def _bbox_json(value: Any) -> str:
    if value is None or value == "":
        text = "[]"
    elif isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return truncate_utf8_bytes(text, FIELD_BYTE_LIMITS["bbox_json"])


def _get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(key, default)
    return getattr(row, key, default)


def _string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _text(row: Any, key: str) -> str:
    return _string(_get(row, key)).strip()


def _require_text(name: str, value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    if value.strip() == "":
        raise ValueError(f"{name} is required")
    return value


def _or_na(value: str) -> str:
    return value if value else "N/A"


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
    if not math.isfinite(number):
        return None
    return number


def _fmt_num(value: float | None) -> str:
    if value is None:
        return "N/A"
    if value == 0:
        return "0"
    text = format(value, ".12g")
    if "e" in text or "E" in text:
        return text
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _fmt_page(value: Any) -> str:
    page = _page_int(value)
    if page is None:
        return "N/A"
    return str(page)


def _page_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _page_float(value: Any) -> float | None:
    page = _page_int(value)
    if page is None:
        return None
    return float(page)


def _num_sort(value: float | None) -> tuple[int, float]:
    if value is None:
        return (1, 0.0)
    return (0, value)
