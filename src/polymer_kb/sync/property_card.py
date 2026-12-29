"""Property-card text and chunk documents for the hybrid index (PRD §3.4).

Milvus ``VARCHAR(max_length)`` counts UTF-8 bytes, so a Chinese paper overflows
a character-based limit. Content fields are truncated on a code-point boundary.
``exact_tokens`` is truncated only on whitespace so a grade is never cut into
a shorter prefix (``70G33L`` must not become ``70G33``).
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.domain.identity import extract_exact_tokens
from polymer_kb.domain.properties import PROPERTY_VOCABULARY
from polymer_kb.domain.text_clean import clean_mineru_text
from polymer_kb.ingestion.conflicts import property_card_chunk_id
from polymer_kb.ingestion.table_grid import (
    _SUP_DEG_FOLLOW_RE,
    _classify_inline_superscript,
    extract_footnote_markers,
)

_CAPTION_SUP_RE = re.compile(r"<\s*sup\s*>\s*([^<]+?)\s*<\s*/\s*sup\s*>", re.IGNORECASE)

FIELD_BYTE_LIMITS: dict[str, int] = {
    "chunk_id": 110,
    "searchable_text": 8192,
    "searchable_text_zh": 8192,
    "searchable_text_en": 8192,
    "exact_tokens": 2048,
    "header_context": 1024,
    "body_text": 6144,
    "footnote_text": 2048,
    "bbox_json": 2048,
    "chunk_kind": 24,
    "block_type": 24,
    "doc_id": 64,
    "block_id": 110,
    "parent_block_id": 110,
    "chunk_lang": 16,
    "doc_type": 20,
    "polymer_family": 32,
    "canonical_grade": 128,
    "trust_level": 24,
    "scope_tag": 64,
}

_CONTENT_FIELDS = (
    "searchable_text",
    "searchable_text_zh",
    "searchable_text_en",
    "header_context",
    "body_text",
    "footnote_text",
)
_IDENTITY_FIELDS = (
    "chunk_id",
    "chunk_kind",
    "block_type",
    "doc_id",
    "block_id",
    "parent_block_id",
    "chunk_lang",
    "doc_type",
    "polymer_family",
    "canonical_grade",
    "trust_level",
    "scope_tag",
)
_VALID_CHUNK_LANGS = frozenset({"", "zh", "en", "mixed"})

PROPERTY_ZH_LABELS: Mapping[str, str] = {
    "density": "密度",
    "water_absorption_24h": "24h吸水率",
    "mold_shrinkage": "成型收缩率",
    "tensile_strength": "拉伸强度",
    "tensile_modulus": "拉伸模量",
    "elongation_at_break": "断裂伸长率",
    "flexural_strength": "弯曲强度",
    "flexural_modulus": "弯曲模量",
    "notched_impact_kj_m2": "缺口冲击强度(kJ/m2)",
    "notched_impact_j_m": "悬臂梁缺口冲击强度(J/m)",
    "hdt": "热变形温度(HDT)",
    "glass_transition_temp": "玻璃化转变温度(Tg)",
    "melting_temp": "熔点(Tm)",
    "cte": "线性热膨胀系数(CTE)",
    "volume_resistivity": "体积电阻率",
    "dielectric_constant": "介电常数",
    "ul94_rating": "UL94阻燃等级",
    "melt_flow_rate": "熔体流动速率",
    "limiting_oxygen_index": "极限氧指数",
    "comparative_tracking_index": "相比漏电起痕指数",
    "glow_wire_ignition_temp": "灼热丝起燃温度",
    "glow_wire_flammability_index": "灼热丝可燃性指数",
    "vicat_softening_temp": "维卡软化温度",
    "flexural_strain": "弯曲应变",
    "compressive_strength": "压缩强度",
    "dissipation_factor": "介电损耗因数",
    "unnotched_impact_kj_m2": "无缺口冲击强度(kJ/m2)",
    "unnotched_impact_j_m": "悬臂梁无缺口冲击强度(J/m)",
    "shore_hardness_d": "邵氏D硬度",
    "shore_hardness_a": "邵氏A硬度",
    "surface_resistivity": "表面电阻率",
    "dielectric_strength": "介电强度",
    "thermal_conductivity": "导热系数",
}

_CATEGORY_ORDER = (
    "Physical",
    "Mechanical",
    "Thermal",
    "Processing",
    "Electrical",
    "Flame",
    "Other",
)
_CATEGORY_ZH_LABELS: Mapping[str, str] = {
    "Physical": "物理性能",
    "Mechanical": "力学性能",
    "Thermal": "热性能",
    "Processing": "加工性能",
    "Electrical": "电性能",
    "Flame": "阻燃性能",
    "Other": "其他性能",
}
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
    searchable_text_zh: str = ""
    searchable_text_en: str = ""
    chunk_lang: str = ""
    is_noise: bool = False
    parent_block_id: str = ""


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
    if not isinstance(chunk.bbox_json, str):
        raise TypeError("bbox_json must be a string")
    safe_bbox = _bbox_json(chunk.bbox_json)
    if safe_bbox != chunk.bbox_json:
        updates["bbox_json"] = safe_bbox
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
    if type(chunk.is_noise) is not bool:
        raise TypeError("is_noise must be a bool")
    if chunk.chunk_lang not in _VALID_CHUNK_LANGS:
        raise ValueError(f"unsupported chunk_lang: {chunk.chunk_lang!r}")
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
        searchable_text_zh=str(row.get("searchable_text_zh") or ""),
        searchable_text_en=str(row.get("searchable_text_en") or ""),
        chunk_lang=str(row.get("chunk_lang") or ""),
        is_noise=bool(row.get("is_noise", False)),
        parent_block_id=str(row.get("parent_block_id") or ""),
    )


# ---------------------------------------------------------------------------
# W9-07 V2 Representation Layer
# ---------------------------------------------------------------------------

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_LETTER_RE = re.compile(r"[A-Za-z]")
_EN_WORD_RUN_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9\-_./+']*(?:\s+[A-Za-z0-9][A-Za-z0-9\-_./+%°℃']*)*"
)
_EN_TOKEN_EXTRACT_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9\-_./+']*"
    r"|[0-9]+(?:\.[0-9]+)?(?:\s*(?:MPa|GPa|kPa|Pa|kJ/m2|J/m2|J/m|g/cm3|kg/m3|wt%|vol%|%|°C|℃|K|mm|cm|um|nm|Hz|kHz|MHz|GHz))?"
)
_NOISE_REF_HEADER_RE = re.compile(r"\breferences\b|参考文献|■\s*references", re.IGNORECASE)
_NOISE_REF_HEADING_BODY_RE = re.compile(
    r"^(?:■\s*)?(?:references|参考文献)(?:\s*[（(]\d+[)）])?\s*[:：]?\s*$",
    re.IGNORECASE,
)
_NOISE_BIB_ENTRY_RE = re.compile(r"^\s*(?:\[\d+\]|\(\d+\))\s+[A-Z][A-Za-z\-]+[,.\s]")
_NOISE_BIB_HINT_RE = re.compile(r"et al\.|DOI|\[(?:J|D|M|C|P|S|R|EB/OL)\]", re.IGNORECASE)
_NOISE_CJK_BIB_ENTRY_RE = re.compile(r"^\s*(?:\[\d+\]|\(\d+\))\s*[\u4e00-\u9fff]")
_NOISE_CJK_BIB_HINT_RE = re.compile(
    r"\[(?:J|D|M|C|P|S|R|EB/OL)\]|20\d{2}\s*[,，]\s*\d+\s*[(（]\d+[)）]",
    re.IGNORECASE,
)
_NOISE_FRONT_MATTER_RE = re.compile(
    r"^(?:DOI|文章编号|中图分类号|文献标[识志]码|收稿日期|修回日期|基金项目|"
    r"作者简介|通讯作者|通信作者|网络首发|引用格式|关键词|Key\s*words?)\s*[:：]",
    re.IGNORECASE,
)
_NOISE_SHORT_LABELS = frozenset(
    {"综述", "研究论文", "研究报告", "专论与综述", "abstract", "摘要"}
)
_NOISE_AFFIL_START_RE = re.compile(
    r"^(?:\(?\s*1\s*[.、]\s*|通讯作者|Author|Corresponding|\*?E-?mail)",
    re.IGNORECASE,
)
_NOISE_AFFIL_INST_RE = re.compile(
    r"大学|学院|研究所|实验室|有限公司|University|Department|Institute|College|Laboratory",
    re.IGNORECASE,
)
_NOISE_MECH_KEEP_RE = re.compile(
    r"机理|机制|阻燃|增强|增韧|残炭|mechanism|synergistic|composite|modulus|strength",
    re.IGNORECASE,
)
_NOISE_AUTHOR_MARK_RE = re.compile(r"\$\^\{[0-9]+\*?\}?\$")
_NOISE_BOILER_PREFIX_RE = re.compile(
    r"^\s*(?:[■●▪◆►▸•\-*#]+\s*|\d+(?:\.\d+)*[.)、]?\s*)+",
)
_NOISE_EN_BOILER_WORDS = (
    r"Author\s+Contributions?|Funding|Conflicts?\s+of\s+Interest|"
    r"Competing\s+Interests?|Data\s+Availability(?:\s+Statement)?|"
    r"Institutional\s+Review\s+Board(?:\s+Statement)?|"
    r"Informed\s+Consent(?:\s+Statement)?|Acknowledgm?ents?|Acknowledgements?|"
    r"Supplementary\s+Materials?|Supporting\s+Information|Publisher'?s\s+Note|"
    r"Disclaimer|Abbreviations|Nomenclature|Graphical\s+Abstract|"
    r"Table\s+of\s+Contents|Copyright\s*©|Check\s+for\s+updates\s+Received:"
)
_NOISE_EN_BOILER_HEADER_LINE_RE = re.compile(
    rf"^(?:{_NOISE_EN_BOILER_WORDS})\s*(?:$|[:：])",
    re.IGNORECASE,
)
_NOISE_EN_BOILER_RE = re.compile(rf"^(?:{_NOISE_EN_BOILER_WORDS})", re.IGNORECASE)
_NOISE_MID_BLOCK_EN_BOILER_RE = re.compile(
    r"(?:Check\s+for\s+updates\b.{0,120}\bReceived:\s*\d|"
    r"\bReceived:\s*\d{1,2}\s+[A-Za-z]+\s+\d{4}.{0,120}\bAccepted:\s*\d|"
    r"\b(?:Author\s+Contributions?|Data\s+Availability\s+Statement|"
    r"Conflicts?\s+of\s+Interest|Competing\s+Interests?|"
    r"Institutional\s+Review\s+Board\s+Statement|"
    r"Informed\s+Consent\s+Statement)\s*[:：])",
    re.IGNORECASE | re.DOTALL,
)
_NOISE_RECEIVED_ACCEPTED_RE = re.compile(
    r"^\s*Received:\s*\d+.*Accepted:",
    re.IGNORECASE | re.DOTALL,
)
_NOISE_ORCID_META_RE = re.compile(
    r"ORCID|https://orcid\.org/|©\s*\d{4}\s+by\s+the\s+authors|"
    r"Creative\s+Commons\s+Attribution",
    re.IGNORECASE,
)
_NOISE_EN_SUBSTANTIVE_VERB_RE = re.compile(
    r"\b(?:shows?|showed|shown|improves?|improved|enhances?|enhanced|reduces?|reduced|"
    r"increases?|increased|decreases?|decreased|demonstrates?|demonstrated|"
    r"reveals?|revealed|exhibits?|exhibited|contains?|contained|enabled?|enables?|"
    r"listed|formed|yielding|yields?|equation|reaction|synthesis|characterized|"
    r"prepared\s+by|tested\s+(?:by|under|according)|measured\s+by|"
    r"mechanism\s+(?:of|was|is))\b",
    re.IGNORECASE,
)
_NOISE_METRIC_UNIT_GUARD_RE = re.compile(
    r"(?:\b(?:MPa|GPa|kPa|wt%|vol%|LOI|UL-?94|kJ/m|J/m|g/cm|kg/m)\b|[°℃]C|\d+(?:\.\d+)?\s*%)",
    re.IGNORECASE,
)
_NOISE_EN_PROSE_KEEP_RE = re.compile(
    r"\b(?:shows?|showed|improves?|improved|enhances?|enhanced|reduces?|reduced|"
    r"mechanism|prepared|tested|added|formed|results?|increases?|increased|"
    r"decreases?|decreased|composite|flame|strength|modulus|toughness|char|"
    r"thermal|property|properties|matrix|fiber|fibers|nanotubes?|polymer|resin|"
    r"epoxy|polyamide|study|investigated|demonstrated|revealed|observed|"
    r"measured|reported|indicates?|suggests?)\b",
    re.IGNORECASE,
)
_NOISE_EN_UNCONDITIONAL_META_RE = re.compile(
    r"^\s*(?:(?:Academic\s+Editor|Editor|Citation|Correspondence|Published|"
    r"Revised|Accepted|Received|Keywords?|Key\s*words?|doi)\s*[:：]|"
    r"Article\s+info\b|Article\s+history\b|Available\s+online\b|"
    r"Copyright\s*©|https?://doi\.org/)",
    re.IGNORECASE,
)
_NOISE_EN_OPEN_ACCESS_BOILER_RE = re.compile(
    r"^\s*Open\s+Access\s*(?:This\s+article|is\s+distributed|article\s+distributed|license|[:.])",
    re.IGNORECASE,
)
_NOISE_EN_CONTACT_HINT_RE = re.compile(
    r"\b(?:Correspondence|E-?mail|Tel\.?|Fax)\b",
    re.IGNORECASE,
)
_NOISE_EN_JOURNAL_STUB_RE = re.compile(
    r"^(?:Polymers|Materials|Composites(?:\s+Part\s+[A-Z])?|Polymer|"
    r"Macromolecules|ACS\s+Applied(?:\s+[A-Za-z&]{1,20}){0,3}|"
    r"Journal\s+of\s+[^,]{1,40})\s+\d{4}\s*,\s*\d+",
    re.IGNORECASE,
)
_NOISE_STANDALONE_CAPTION_RE = re.compile(
    r"^\s*(?:Figure|Fig\.?|Scheme)\s+\d+(?:\s*[:.\-—]|$)",
    re.IGNORECASE,
)
_NOISE_CAPTION_PROSE_GUARD_RE = re.compile(
    r"as\s+(?:shown|seen|illustrated|depicted)\s+in|"
    r"\b(?:shows?|showed|showing|indicates?|indicated|demonstrates?|demonstrated|"
    r"reveals?|revealed|suggests?|suggested|confirms?|confirmed|"
    r"increases?|increased|decreases?|decreased|improves?|improved|"
    r"enhances?|enhanced|reduces?|reduced|lowers?|lowered|raises?|raised|"
    r"higher|lower|because|therefore|thus|whereas|however|although|"
    r"measured|obtained|observed|consists?|was|were|results?\s+in|refer\s+to|comparing)\b|"
    r"表明|可知|说明|如图|显示|提高|降低|增强|改善|增加|减少|促进|抑制|"
    r"根据|在.{0,20}中|观察到|出现|测得|可见",
    re.IGNORECASE,
)


def _latin_case_sets() -> tuple[str, str]:
    uppers: list[str] = ["A-Z"]
    lowers: list[str] = ["a-z"]
    for block in (range(0x00C0, 0x0250), range(0x1E00, 0x1F00)):
        for cp in block:
            ch = chr(cp)
            cat = unicodedata.category(ch)
            if cat == "Lu":
                uppers.append(ch)
            elif cat == "Ll":
                lowers.append(ch)
    return "".join(uppers), "".join(lowers)


_NOISE_LATIN_UP, _NOISE_LATIN_LO = _latin_case_sets()
_NOISE_LATIN_ALL = _NOISE_LATIN_UP + _NOISE_LATIN_LO
_NOISE_SUP_DIGITS = frozenset("⁰¹²³⁴⁵⁶⁷⁸⁹")
_NOISE_HTML_SUP_RE = re.compile(r"(?i)<sup>([^<>\n]{1,32})</sup>")
_NOISE_UNICODE_SUP_RE = re.compile(
    r"[⁰¹²³⁴⁵⁶⁷⁸⁹]+(?:\s*,\s*[⁰¹²³⁴⁵⁶⁷⁸⁹]+)*(?:\s*[*†‡§¶])?"
)
_NOISE_FOOTNOTE_MARK_RE = re.compile(
    r"\\\*|[*†‡§¶]|\$\^\{[^}]*\}\$|\^\s*[0-9a-zA-Z,]+(?=\s|$|,)"
)
_NOISE_SUP_DIGIT_RE = re.compile(
    rf"(?<=[{_NOISE_LATIN_ALL}])\d+(?:,\d+)*|\s+\d+(?:,\d+)*(?=\s*(?:,|;|\band\b|&|$))"
)
_NOISE_CONNECTOR_RE = re.compile(r"\band\b|&")
_NOISE_INITIAL_RE = re.compile(
    rf"(?:^|[,;\s])[{_NOISE_LATIN_UP}]\.(?=\s+[{_NOISE_LATIN_UP}])"
)
_NOISE_PART_SPLIT_RE = re.compile(r"\s*(?:,|;|\band\b|&)\s*")
_NOISE_TOKEN_RE = re.compile(
    rf"^(?:[{_NOISE_LATIN_UP}]\.?|"
    rf"[{_NOISE_LATIN_UP}][{_NOISE_LATIN_LO}]{{0,24}}"
    rf"(?:['’-][{_NOISE_LATIN_UP}]?[{_NOISE_LATIN_LO}]{{1,24}}){{0,2}}|"
    r"de|van|von|la|di|Jr\.?|III?|IV)$"
)
_NOISE_SINGLE_SURNAME_RE = re.compile(
    rf"^[{_NOISE_LATIN_UP}][{_NOISE_LATIN_LO}]{{1,24}}"
    rf"(?:['’-][{_NOISE_LATIN_UP}]?[{_NOISE_LATIN_LO}]{{1,24}}){{0,2}}$"
)
_NOISE_NON_NAME_WORD_RE = re.compile(
    r"\b(?:University|Institute|Department|College|Laboratory|School|Center|Centre|Academy|"
    r"Figure|Fig|Table|Scheme|Section|Equation|Fiber|Fibers|Fibre|Resin|"
    r"Polymer|Polyamide|Polycarbonate|Epoxy|Composite|Acid|Ester|Amide|Imide|"
    r"Ether|Ketone|Sulfone|Siloxane|Chloride|Carbonate|Hydroxide|Oxide|"
    r"Sulfate|Phosphate|Phosphinate|Phosphorus|Melamine|Cyanurate|Polyphosphate|"
    r"Testing|Mechanical|Dynamic|Static|Thermal|Optical|Electrical|Analysis|"
    r"Characterization|Spectroscopy|Microscopy|Diffraction|Calorimetry|"
    r"Strength|Modulus|Impact|Flexural|Tensile|Nanotube|Graphene|Clay|Talc|"
    r"Silica|Retardant|Retardancy|Additive|Filler|Matrix|Blends?|Salt|Layer|Phase|"
    r"Sample|Samples|Control|Controls|Specimen|Specimens|Group|Groups)\b",
    re.IGNORECASE,
)
_NOISE_EN_SENTENCE_BREAK_RE = re.compile(
    rf"[{_NOISE_LATIN_LO}]{{3,}}\.\s+[{_NOISE_LATIN_UP}][{_NOISE_LATIN_LO}]"
)
_NOISE_PDF_SUFFIX_RE = re.compile(r"\.pdf$", re.IGNORECASE)


def detect_chunk_lang(text: str) -> str:
    """Classify chunk text language as ``'zh'``, ``'en'``, or ``'mixed'``."""

    if not text:
        return "mixed"
    cjk_count = len(_CJK_CHAR_RE.findall(text))
    ascii_count = len(_ASCII_LETTER_RE.findall(text))
    total = cjk_count + ascii_count
    if total == 0:
        return "mixed"
    ratio = cjk_count / total
    if ratio >= 0.55:
        return "zh"
    if ratio <= 0.10:
        return "en"
    return "mixed"


def _is_en_author_byline_noise(body: str) -> bool:
    if not body or len(body) >= 350:
        return False
    if "。" in body or _NOISE_EN_SENTENCE_BREAK_RE.search(body):
        return False
    if _NOISE_EN_PROSE_KEEP_RE.search(body):
        return False
    has_footnote_mark = False
    has_affil_digits = False
    work = body.replace("\x00", "")
    if "\uf02a" in work:
        has_footnote_mark = True
        work = work.replace("\uf02a", "*")

    def _strip_sup(match: re.Match[str]) -> str:
        nonlocal has_affil_digits, has_footnote_mark
        inner = match.group(1)
        marked = False
        if any(ch.isdigit() or ch in _NOISE_SUP_DIGITS for ch in inner):
            has_affil_digits = True
            marked = True
        if any(ch in "*†‡§¶" for ch in inner):
            has_footnote_mark = True
            marked = True
        return " \x00 " if marked else " "

    def _strip_unicode_sup(match: re.Match[str]) -> str:
        nonlocal has_affil_digits, has_footnote_mark
        has_affil_digits = True
        if any(ch in "*†‡§¶" for ch in match.group(0)):
            has_footnote_mark = True
        return " \x00 "

    def _strip_footnote(match: re.Match[str]) -> str:
        nonlocal has_footnote_mark
        has_footnote_mark = True
        return " \x00 "

    def _strip_ascii_digits(match: re.Match[str]) -> str:
        nonlocal has_affil_digits
        has_affil_digits = True
        return " \x00 "

    work = _NOISE_HTML_SUP_RE.sub(_strip_sup, work)
    work = _NOISE_UNICODE_SUP_RE.sub(_strip_unicode_sup, work)
    has_initial = _NOISE_INITIAL_RE.search(work) is not None
    work = _NOISE_FOOTNOTE_MARK_RE.sub(_strip_footnote, work)
    work = _NOISE_SUP_DIGIT_RE.sub(_strip_ascii_digits, work)
    work = work.replace("\\", " ")
    has_connector = _NOISE_CONNECTOR_RE.search(work) is not None
    parts: list[str] = []
    marked_single_surnames = 0
    for raw in _NOISE_PART_SPLIT_RE.split(work):
        part_marked = "\x00" in raw
        part = " ".join(raw.replace("\x00", " ").split()).strip(" .")
        if not part or part.isdigit() or re.fullmatch(r"[\d,\s\-]+", part):
            continue
        if _NOISE_NON_NAME_WORD_RE.search(part):
            return False
        tokens = part.split()
        if (
            len(tokens) == 1
            and part_marked
            and _NOISE_SINGLE_SURNAME_RE.fullmatch(tokens[0])
        ):
            marked_single_surnames += 1
            continue
        if not (2 <= len(tokens) <= 4):
            return False
        if not all(_NOISE_TOKEN_RE.fullmatch(tok) for tok in tokens):
            return False
        parts.append(part)
    if marked_single_surnames >= 1 and len(parts) >= 1 and has_connector:
        return True
    if len(parts) < 2:
        return False
    return has_footnote_mark or has_affil_digits or has_connector or has_initial


_FIGURE_SUMMARY_PREFIX = "[Figure Summary]"
_FIGURE_CONTEXT_TAG = "[Context Only — Not Hard-Gated Structured Fact]"

_PUA_SUP_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"<sup>\s*\ue103\s*</sup>", re.IGNORECASE), "fi"),
    (re.compile(r"<sup>\s*\ue104\s*</sup>", re.IGNORECASE), "fl"),
    (re.compile(r"<sup>\s*\ue09d\s*</sup>", re.IGNORECASE), "ft"),
)
_PUA_LIGATURE_TRANS = str.maketrans(
    {
        "\ue103": "fi",
        "\ue104": "fl",
        "\ue09d": "ft",
        "\uf02a": "*",
        "\ufb00": "ff",
        "\ufb01": "fi",
        "\ufb02": "fl",
        "\ufb03": "ffi",
        "\ufb04": "ffl",
        "\ufb05": "st",
        "\ufb06": "st",
    }
)
_FIGURE_FIELD_PRIORITY: tuple[str, ...] = (
    "Summary:",
    "Key Trends:",
    "Peaks/Notable Values:",
    "Type:",
    "X-axis:",
    "Y-axis:",
    "Curves/Series:",
    "Caption:",
)


def _clean_v2_storage_text(text: str, *, is_formula: bool = False) -> str:
    """Clean MinerU PUA ligatures/tags for stored V2 text without breaking math.

    For non-formula blocks, delegates to ``clean_mineru_text(..., mode='storage')``
    which preserves ``$...$`` / ``$$...$$`` LaTeX spans while normalizing PUA
    ligatures like ``<sup>\\ue104</sup>ammable`` -> ``flammable``. For raw
    formula blocks, normalizes PUA ligatures only so un-delimited LaTeX escapes
    like ``\\*`` are left untouched.
    """

    if not text:
        return text
    if is_formula:
        cleaned = text
        if "\ue103" in cleaned or "\ue104" in cleaned or "\ue09d" in cleaned:
            for pattern, replacement in _PUA_SUP_PATTERNS:
                cleaned = pattern.sub(replacement, cleaned)
        return cleaned.translate(_PUA_LIGATURE_TRANS)
    return clean_mineru_text(text, mode="storage")


def _prioritize_figure_summary_body(body_text: str, *, extra_caption: str = "") -> str:
    """Ensure VLM Summary/Key Trends/Peaks always appear FIRST before Caption."""

    cleaned = _clean_v2_storage_text(body_text, is_formula=False)
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    header_lines: list[str] = []
    buckets: dict[str, list[str]] = {prefix: [] for prefix in _FIGURE_FIELD_PRIORITY}
    other_lines: list[str] = []
    for ln in lines:
        if ln.startswith((_FIGURE_SUMMARY_PREFIX, _FIGURE_CONTEXT_TAG)):
            if ln not in header_lines:
                header_lines.append(ln)
            continue
        matched_prefix: str | None = None
        for prefix in _FIGURE_FIELD_PRIORITY:
            if ln.startswith(prefix):
                matched_prefix = prefix
                break
        if matched_prefix is not None:
            buckets[matched_prefix].append(ln)
        else:
            other_lines.append(ln)
    cleaned_cap = " ".join(_clean_v2_storage_text(extra_caption, is_formula=False).split())
    if cleaned_cap and not buckets["Caption:"] and cleaned_cap not in cleaned:
        buckets["Caption:"].append(f"Caption: {cleaned_cap}")
    ordered: list[str] = list(header_lines)
    for prefix in _FIGURE_FIELD_PRIORITY:
        ordered.extend(buckets[prefix])
    ordered.extend(other_lines)
    result = "\n".join(ordered).strip()
    if result and not result.startswith("[Figure"):
        result = f"[Figure] {result}".strip()
    return result


def is_figure_summary_block(block_row: Any) -> bool:
    """Return True only when structured ``merge_audit_json`` marks a figure summary.

    Untrusted free-text prefixes (such as ``"[Figure Summary]"`` in raw PDF text)
    are intentionally ignored so noisy/malicious content cannot bypass noise
    filtering.
    """

    audit = _get(block_row, "merge_audit_json")
    if isinstance(audit, str) and audit.strip():
        try:
            audit = json.loads(audit)
        except json.JSONDecodeError:
            return False
    return isinstance(audit, Mapping) and str(audit.get("kind") or "").strip() == "figure_summary"


def _format_summary_field(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        parts: list[str] = []
        for item in value:
            if isinstance(item, Mapping):
                kv = ", ".join(
                    f"{k}: {' '.join(str(v).split())}"
                    for k, v in item.items()
                    if v is not None and str(v).strip()
                )
                if kv:
                    parts.append(kv)
            else:
                text = " ".join(str(item).split()) if item is not None else ""
                if text:
                    parts.append(text)
        return "; ".join(parts)
    if isinstance(value, Mapping):
        return ", ".join(
            f"{k}: {' '.join(str(v).split())}"
            for k, v in value.items()
            if v is not None and str(v).strip()
        )
    return " ".join(str(value).split())


def format_figure_summary_text(
    summary: Mapping[str, Any],
    *,
    caption: str = "",
) -> str:
    """Format a structured VLM figure summary into searchable prose.

    Always prefixes with ``[Figure Summary]`` and explicitly labels the block
    ``[Context Only — Not Hard-Gated Structured Fact]`` so it is never confused
    with Mode A hard-gated ``material_properties`` rows.
    """

    if not isinstance(summary, Mapping):
        raise TypeError("summary must be a mapping")
    parts: list[str] = [_FIGURE_SUMMARY_PREFIX, _FIGURE_CONTEXT_TAG]
    # VLM Summary, Key Trends, and Peaks MUST appear FIRST so #c0 always carries
    # core quantitative findings even when a multi-panel caption is long.
    for key, label in (
        ("summary", "Summary"),
        ("key_trends", "Key Trends"),
        ("peak_values", "Peaks/Notable Values"),
        ("figure_type", "Type"),
        ("x_axis", "X-axis"),
        ("y_axis", "Y-axis"),
        ("curves", "Curves/Series"),
    ):
        formatted = _format_summary_field(summary.get(key))
        if formatted:
            parts.append(f"{label}: {_clean_v2_storage_text(formatted, is_formula=False)}")
    cleaned_caption = " ".join(_clean_v2_storage_text(caption or "", is_formula=False).split())
    if cleaned_caption:
        parts.append(f"Caption: {cleaned_caption}")
    return "\n".join(parts)


def is_ingest_noise_block(
    body_text: str,
    header_context: str,
    *,
    block_type: str,
    doc_type: str,
    block_id: str = "",
    is_figure_summary: bool = False,
) -> bool:
    """Deterministic ingest-time noise classifier aligned with retriever rules.

    Never flags TDS documents, tables, formulas, property cards, or figure
    summary context blocks.
    """

    if is_figure_summary:
        return False
    if doc_type == "TDS" or block_type in {"table", "formula", "card"}:
        return False
    header = header_context or ""
    body = body_text or ""
    stripped = body.strip()
    if not stripped:
        return True
    is_lab_or_report = doc_type in {"LAB_EXPERIMENT", "PROJECT_REPORT"}
    has_numeric_finding = bool(_NOISE_METRIC_UNIT_GUARD_RE.search(stripped))
    if block_type == "heading" or "_heading_" in (block_id or ""):
        return not (is_lab_or_report and has_numeric_finding)
    header_leaf = header.split(">")[-1].strip() if header else ""
    if header_leaf and _NOISE_REF_HEADER_RE.search(header_leaf):
        # Only match genuine trailing reference section leaves (not e.g.
        # "2.2 Standard References and Methods").
        leaf_clean = _NOISE_BOILER_PREFIX_RE.sub("", header_leaf).strip().rstrip(":：. ")
        if _NOISE_REF_HEADING_BODY_RE.fullmatch(leaf_clean) or leaf_clean.casefold() in {
            "references",
            "参考文献",
            "bibliography",
        }:
            return True
    if _NOISE_REF_HEADING_BODY_RE.fullmatch(stripped):
        return True
    if _NOISE_BIB_ENTRY_RE.match(body) and _NOISE_BIB_HINT_RE.search(body):
        return True
    if _NOISE_CJK_BIB_ENTRY_RE.match(body) and _NOISE_CJK_BIB_HINT_RE.search(body):
        return True
    if _NOISE_FRONT_MATTER_RE.match(stripped):
        return True
    if len(stripped) <= 12 and stripped.casefold() in _NOISE_SHORT_LABELS:
        return True
    if (
        len(stripped) < 220
        and _NOISE_AFFIL_START_RE.match(stripped)
        and _NOISE_AFFIL_INST_RE.search(stripped)
        and not _NOISE_MECH_KEEP_RE.search(stripped)
    ):
        return True
    if (
        len(stripped) < 120
        and _NOISE_AUTHOR_MARK_RE.search(stripped)
        and ("," in stripped or "，" in stripped)
        and "。" not in stripped
        and ". " not in stripped
    ):
        return True
    if doc_type in {"PAPER", "PATENT"}:
        header_final = _NOISE_BOILER_PREFIX_RE.sub("", header_leaf).strip()
        if (
            header_final
            and _NOISE_EN_BOILER_HEADER_LINE_RE.match(header_final)
            and len(stripped) < 600
            and not _NOISE_EN_SUBSTANTIVE_VERB_RE.search(stripped)
        ):
            return True
        if _NOISE_EN_UNCONDITIONAL_META_RE.match(stripped) and len(stripped) < 600:
            return True
        if _NOISE_EN_OPEN_ACCESS_BOILER_RE.match(stripped) and len(stripped) < 600:
            return True
        if (
            len(stripped) < 600
            and _NOISE_EN_BOILER_RE.match(_NOISE_BOILER_PREFIX_RE.sub("", stripped))
            and not _NOISE_EN_SUBSTANTIVE_VERB_RE.search(stripped)
        ):
            return True
        if len(stripped) < 420 and _NOISE_MID_BLOCK_EN_BOILER_RE.search(stripped):
            return True
        if len(stripped) < 420 and _NOISE_RECEIVED_ACCEPTED_RE.match(stripped):
            return True
        if (
            len(stripped) < 420
            and _NOISE_ORCID_META_RE.search(stripped)
            and not _NOISE_EN_SUBSTANTIVE_VERB_RE.search(stripped)
        ):
            return True
        if (
            len(stripped) < 360
            and _NOISE_EN_CONTACT_HINT_RE.search(stripped)
            and "@" in stripped
            and not _NOISE_EN_SUBSTANTIVE_VERB_RE.search(stripped)
        ):
            return True
        if len(stripped) < 260 and _NOISE_EN_JOURNAL_STUB_RE.match(stripped):
            return True
        if (
            len(stripped) < 320
            and _NOISE_STANDALONE_CAPTION_RE.match(stripped)
            and not _NOISE_CAPTION_PROSE_GUARD_RE.search(stripped)
            and not has_numeric_finding
        ):
            return True
        if _is_en_author_byline_noise(stripped):
            return True
    header_stripped = header.strip()
    final = header_stripped.split(">")[-1].strip() if header_stripped else ""
    if is_lab_or_report and has_numeric_finding:
        return False
    return bool(final) and stripped == final and len(stripped) < 160


def _compact_section_path(section_path: str, doc_title: str, max_chars: int = 160) -> str:
    """Keep trailing leaf segments of ``section_path``, dropping duplicate titles."""

    raw = section_path.strip()
    if not raw:
        return ""
    segs = [seg.strip() for seg in raw.split(">") if seg.strip()]
    if not segs:
        return ""
    title_norm = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", doc_title.casefold())
    if len(segs) > 1 and title_norm:
        first_norm = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", segs[0].casefold())
        # Drop leading segment when it substantially duplicates the document title.
        if first_norm and (first_norm in title_norm or title_norm in first_norm):
            segs = segs[1:]
    joined = " > ".join(segs)
    if len(joined) <= max_chars:
        return joined
    kept: list[str] = []
    used = 0
    prefix_ellipsis = "... > "
    budget = max(20, max_chars - len(prefix_ellipsis))
    for seg in reversed(segs):
        extra = len(seg) + (3 if kept else 0)
        if kept and used + extra > budget:
            break
        if not kept and len(seg) > budget:
            return prefix_ellipsis + seg[-budget:].lstrip()
        kept.append(seg)
        used += extra
    kept.reverse()
    return prefix_ellipsis + " > ".join(kept)


def build_contextual_header(
    doc_row: Any,
    section_path: str = "",
) -> str:
    """Build deterministic zero-cost contextual prefix for V2 chunks.

    Format: ``[Doc: {title} | Family: {family} | Type: {doc_type} | Sec: {section}]``
    Omits empty fields and omits ``Family: MULTI``. Truncates long ``section_path``
    from the head so trailing leaf segments are always preserved.
    """

    raw_title = _text(doc_row, "title") or _text(doc_row, "file_name") or _text(doc_row, "doc_id")
    doc_title = _NOISE_PDF_SUFFIX_RE.sub("", raw_title).strip().rstrip("_- ")
    if len(doc_title) > 120:
        doc_title = doc_title[:120].rstrip()
    family = _text(doc_row, "polymer_family")
    doc_type = _text(doc_row, "doc_type")
    sec = _compact_section_path(section_path, doc_title, max_chars=160)
    parts: list[str] = []
    if doc_title:
        parts.append(f"Doc: {doc_title}")
    if family and family.upper() != "MULTI":
        parts.append(f"Family: {family}")
    if doc_type:
        parts.append(f"Type: {doc_type}")
    if sec:
        parts.append(f"Sec: {sec}")
    if not parts:
        return ""
    return "[" + " | ".join(parts) + "]"


def _extract_english_bm25_text(text: str) -> str:
    """Extract ASCII/English words, numbers, and chemical/grade tokens for English BM25."""

    if not text:
        return ""
    if not _ASCII_LETTER_RE.search(text):
        return ""
    tokens = _EN_TOKEN_EXTRACT_RE.findall(text)
    if not tokens:
        return ""
    return " ".join(tokens)


def _child_chunk_id(base_id: str, suffix_tag: str, index: int | str) -> str:
    """Build a child chunk ID guaranteed to fit within ``FIELD_BYTE_LIMITS['chunk_id']``."""

    suffix = f"#{suffix_tag}{index}"
    max_prefix_bytes = FIELD_BYTE_LIMITS["chunk_id"] - len(suffix.encode("utf-8"))
    if max_prefix_bytes <= 0:
        raise ValueError(f"suffix {suffix!r} exceeds chunk_id limit")
    prefix = base_id[:96]
    prefix = truncate_utf8_bytes(prefix, max_prefix_bytes)
    return f"{prefix}{suffix}"


def _split_text_with_overlap(
    text: str,
    *,
    max_chars: int = 1600,
    overlap_chars: int = 240,
    max_bytes: int = 4800,
) -> list[str]:
    """Split long text on paragraph/sentence boundaries with ~overlap_chars overlap."""

    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars and len(cleaned.encode("utf-8")) <= max_bytes:
        return [cleaned]
    chunks: list[str] = []
    start = 0
    total = len(cleaned)
    eff_overlap = min(max(overlap_chars, 0), max_chars // 3)
    while start < total:
        # Start with character window then shrink if UTF-8 bytes exceed max_bytes.
        end = min(total, start + max_chars)
        window = cleaned[start:end]
        if len(window.encode("utf-8")) > max_bytes:
            window = truncate_utf8_bytes(window, max_bytes)
            end = start + len(window)
            if end == start:
                # Guarantee forward progress for pathological input.
                end = min(total, start + 1)
                chunks.append(cleaned[start:end])
                start = end
                continue
        if end < total:
            min_cut = start + max(1, int((end - start) * 0.55))
            cut = -1
            # 1. Paragraph break
            p_idx = cleaned.rfind("\n\n", min_cut, end)
            if p_idx >= min_cut:
                cut = p_idx + 2
            # 2. Single newline
            if cut < 0:
                n_idx = cleaned.rfind("\n", min_cut, end)
                if n_idx >= min_cut:
                    cut = n_idx + 1
            # 3. Sentence boundaries
            if cut < 0:
                for ch in ("。", "！", "？", "；"):
                    s_idx = cleaned.rfind(ch, min_cut, end)
                    if s_idx >= min_cut:
                        cut = max(cut, s_idx + 1)
                for m in re.finditer(r"[.!?;](?=\s)", cleaned[min_cut:end]):
                    cut = max(cut, min_cut + m.end())
            # 4. Whitespace
            if cut < 0:
                for idx in range(end - 1, min_cut - 1, -1):
                    if cleaned[idx] in (" ", "\t"):
                        cut = idx + 1
                        break
            if cut > start:
                end = cut
        piece = cleaned[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= total:
            break
        next_start = max(start + 1, end - eff_overlap)
        # Snap overlap start forward to a clean boundary when possible.
        if next_start > start + 1 and next_start < end:
            ws = cleaned.find(" ", next_start, min(end, next_start + 40))
            nl = cleaned.find("\n", next_start, min(end, next_start + 40))
            if nl >= next_start:
                next_start = nl + 1
            elif ws >= next_start and not _CJK_CHAR_RE.search(cleaned[next_start : next_start + 6]):
                next_start = ws + 1
        start = next_start
    return chunks


def _format_grid_row(row: Any) -> tuple[str, set[str]]:
    """Format one ``table_grid_json.cells`` row as ``col1 | col2`` and collect markers."""

    markers: set[str] = set()
    if not isinstance(row, list):
        text = _string(row).strip()
        return text, markers
    parts: list[str] = []
    for cell in row:
        if isinstance(cell, Mapping):
            text = _string(cell.get("text")).strip()
            raw_markers = cell.get("footnote_markers")
            if isinstance(raw_markers, list):
                for mk in raw_markers:
                    mk_str = _string(mk).strip()
                    if mk_str:
                        markers.add(mk_str)
        else:
            text = _string(cell).strip()
        if text:
            parts.append(text.replace("\n", " "))
    return " | ".join(parts), markers


def _filter_footnotes_for_markers(footnote_text: str, markers: set[str]) -> str:
    """Keep matching footnote lines when markers anchor at line start; else keep all."""

    full = footnote_text.strip()
    if not full or not markers:
        return full
    lines = [ln.strip() for ln in full.splitlines() if ln.strip()]
    if len(lines) <= 1:
        return full
    patterns = [
        re.compile(rf"^(?:{re.escape(mk)}(?:[.)、:\s]|$)|[\[(（]{re.escape(mk)}[\])）])")
        for mk in markers
        if mk
    ]
    matched = [ln for ln in lines if any(pat.match(ln) for pat in patterns)]
    return "\n".join(matched) if matched else full


def _expand_wide_row(row_text: str, row_budget: int) -> list[str]:
    """Split an oversized pipe-delimited row horizontally, replaying key cell ``col[0]``."""

    if len(row_text.encode("utf-8")) + 1 <= row_budget:
        return [row_text]
    cols = [col.strip() for col in row_text.split(" | ") if col.strip()]
    if len(cols) <= 1:
        # Single huge cell with no column delimiters: slice losslessly into chunks.
        out: list[str] = []
        step = max(200, row_budget - 16)
        raw = row_text
        while raw:
            piece = truncate_utf8_bytes(raw, step)
            if not piece:
                break
            out.append(piece)
            raw = raw[len(piece):]
        return out or [truncate_utf8_bytes(row_text, max(16, row_budget - 1))]
    key_col = truncate_utf8_bytes(cols[0], max(64, row_budget // 4))
    key_prefix = f"{key_col} | "
    key_bytes = len(key_prefix.encode("utf-8"))
    parts: list[str] = []
    cur: list[str] = []
    cur_bytes = key_bytes
    for col in cols[1:]:
        col_bytes = len(col.encode("utf-8")) + 3
        if cur and cur_bytes + col_bytes > row_budget - 1:
            parts.append(key_prefix + " | ".join(cur))
            cur = []
            cur_bytes = key_bytes
        if key_bytes + col_bytes > row_budget - 1:
            avail = max(32, row_budget - key_bytes - 4)
            sub_raw = col
            while sub_raw:
                piece = truncate_utf8_bytes(sub_raw, avail)
                if not piece:
                    break
                parts.append(key_prefix + piece)
                sub_raw = sub_raw[len(piece):]
        else:
            cur.append(col)
            cur_bytes += col_bytes
    if cur:
        parts.append(key_prefix + " | ".join(cur))
    return parts or [key_col]


def _split_formula_with_overlap(
    text: str,
    *,
    max_chars: int = 1600,
    overlap_chars: int = 240,
    max_bytes: int = 4800,
) -> list[str]:
    """Split large formula blocks on LaTeX ``\\\\`` / newline boundaries first."""

    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars and len(cleaned.encode("utf-8")) <= max_bytes:
        return [cleaned]
    segments = [seg.strip() for seg in re.split(r"(\\\\|\n)", cleaned) if seg]
    rebuilt: list[str] = []
    buf = ""
    for seg in segments:
        if seg in ("\\\\", "\n"):
            buf += seg
            continue
        if buf:
            rebuilt.append(buf)
        buf = seg
    if buf:
        rebuilt.append(buf)
    if len(rebuilt) <= 1:
        return _split_text_with_overlap(
            cleaned, max_chars=max_chars, overlap_chars=overlap_chars, max_bytes=max_bytes
        )
    pieces: list[str] = []
    cur: list[str] = []
    cur_bytes = 0
    cur_chars = 0
    for seg in rebuilt:
        sb = len(seg.encode("utf-8"))
        sc = len(seg)
        if cur and (cur_bytes + sb > max_bytes or cur_chars + sc > max_chars):
            pieces.append("".join(cur).strip())
            cur, cur_bytes, cur_chars = [], 0, 0
        if sb > max_bytes or sc > max_chars:
            pieces.extend(
                _split_text_with_overlap(
                    seg, max_chars=max_chars, overlap_chars=overlap_chars, max_bytes=max_bytes
                )
            )
            continue
        cur.append(seg)
        cur_bytes += sb
        cur_chars += sc
    if cur:
        pieces.append("".join(cur).strip())
    return [p for p in pieces if p]


def _build_v2_chunk_doc(
    *,
    chunk_id: str,
    block_type: str,
    doc_id: str,
    block_id: str,
    parent_block_id: str,
    doc_type: str,
    polymer_family: str,
    page_no: int,
    bbox_json: str,
    scope_tag: str,
    header_context: str,
    body_text: str,
    footnote_text: str,
    search_header: str,
    search_body: str,
    is_noise: bool,
    alias_registry: Mapping[str, Any] | None,
    trust_level: str = "raw_fact",
) -> ChunkDocument:
    bounded_header = truncate_utf8_bytes(header_context, FIELD_BYTE_LIMITS["header_context"])
    bounded_body = truncate_utf8_bytes(body_text, FIELD_BYTE_LIMITS["body_text"])
    bounded_footnote = truncate_utf8_bytes(footnote_text, FIELD_BYTE_LIMITS["footnote_text"])
    bounded_search_header = truncate_utf8_bytes(
        search_header, FIELD_BYTE_LIMITS["header_context"]
    )
    bounded_search_body = truncate_utf8_bytes(
        search_body, FIELD_BYTE_LIMITS["body_text"]
    )
    combined_search = "\n".join(
        part for part in (bounded_search_header, bounded_search_body, bounded_footnote) if part
    )
    searchable_text = truncate_utf8_bytes(combined_search, FIELD_BYTE_LIMITS["searchable_text"])
    searchable_text_zh = truncate_utf8_bytes(
        combined_search, FIELD_BYTE_LIMITS["searchable_text_zh"]
    )
    searchable_text_en = truncate_utf8_bytes(
        _extract_english_bm25_text(combined_search),
        FIELD_BYTE_LIMITS["searchable_text_en"],
    )
    exact_tokens = truncate_exact_tokens(
        " ".join(extract_exact_tokens(searchable_text, alias_registry))
    )
    lang_sample = f"{bounded_search_body}\n{bounded_footnote}".strip() or searchable_text
    chunk_lang = detect_chunk_lang(lang_sample)
    return prepare_chunk_document(
        ChunkDocument(
            chunk_id=chunk_id,
            chunk_kind="parsed_chunk",
            block_type=block_type,
            doc_id=doc_id,
            block_id=block_id,
            doc_type=doc_type,
            polymer_family=polymer_family,
            canonical_grade="",
            page_no=page_no,
            bbox_json=bbox_json,
            trust_level=trust_level,
            is_searchable=True,
            scope_tag=scope_tag,
            header_context=bounded_header,
            body_text=bounded_body,
            footnote_text=bounded_footnote,
            searchable_text=searchable_text,
            exact_tokens=exact_tokens,
            searchable_text_zh=searchable_text_zh,
            searchable_text_en=searchable_text_en,
            chunk_lang=chunk_lang,
            is_noise=is_noise,
            parent_block_id=parent_block_id,
        )
    )


def build_v2_parsed_chunks(
    block_row: Any,
    doc_row: Any,
    *,
    alias_registry: Mapping[str, Any] | None = None,
    max_text_chars: int = 1600,
    overlap_chars: int = 240,
    max_table_rows: int = 10,
) -> list[ChunkDocument]:
    """Build Parent-Child V2 parsed chunks with contextual header, dual BM25 & noise tag.

    - Short text/formula blocks emit 1 chunk (`chunk_id == block_id`).
    - Long text/formula blocks split cleanly on paragraph/sentence boundaries
      with ~``overlap_chars`` overlap (`{block_id[:96]}#c{i}`).
    - Tall/wide table blocks slice data rows into chunks of ``max_table_rows``
      (shrinking further if bytes exceed 4800 B), replaying caption + full
      multi-level headers + matching footnotes on every child slice
      (`{block_id[:96]}#t{i}`).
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
    bbox_json = _bbox_json(_get(block_row, "bbox"))
    section_path = _text(block_row, "section_path")
    ctx_header = build_contextual_header(doc_row, section_path)
    raw_body = _body_text(block_row, raw_type)

    if block_type == "table":
        footnote_full = _string(_get(block_row, "linked_footnote_text")).strip()
        caption_parts: list[str] = []
        block_caption = _text(block_row, "caption") or _text(block_row, "table_caption")
        if block_caption:
            caption_parts.append(block_caption)
        grid = _grid(block_row)
        header_lines: list[str] = []
        header_markers: set[str] = set()
        data_rows: list[tuple[str, set[str]]] = []
        if grid is not None:
            grid_caption = _string(grid.get("caption") or grid.get("table_caption")).strip()
            if grid_caption and grid_caption not in caption_parts:
                caption_parts.append(grid_caption)
            header_lines = _header_lines(grid)
            cells = grid.get("cells")
            if isinstance(cells, list):
                header_count = grid.get("header_row_count")
                if isinstance(header_count, bool) or not isinstance(header_count, int):
                    header_count = 1 if grid.get("has_valid_header") is True else 0
                header_count = max(header_count, 0)
                for row in cells[:header_count]:
                    row_text, row_markers = _format_grid_row(row)
                    header_markers.update(row_markers)
                    if row_text:
                        header_markers.update(extract_footnote_markers(row_text))
                for row in cells[header_count:]:
                    row_text, markers = _format_grid_row(row)
                    if row_text:
                        data_rows.append((row_text, markers))
        for cap in caption_parts:
            header_markers.update(extract_footnote_markers(cap))
            for sup_match in _CAPTION_SUP_RE.finditer(cap):
                sup_text = sup_match.group(1).strip()
                if not sup_text:
                    continue
                before = cap[: sup_match.start()]
                after = cap[sup_match.end() :].lstrip()
                if sup_text == "°":
                    continue
                if sup_text in {"o", "º"} and _SUP_DEG_FOLLOW_RE.match(after):
                    continue
                if _classify_inline_superscript(before, sup_text) is not None:
                    continue
                for piece in re.split(r"[,;/+\s]+", sup_text):
                    tok = piece.strip().strip("[]()（）")
                    if tok and (
                        tok in {"*", "**", "***", "†", "‡", "§", "#", "##"}
                        or re.fullmatch(r"\d{1,3}", tok)
                        or re.fullmatch(r"[A-Za-z]", tok)
                    ):
                        header_markers.add(tok)

        header_bits = [ctx_header] if ctx_header else []
        header_bits.extend(caption_parts)
        header_bits.extend(ln for ln in header_lines if ln not in caption_parts)
        full_header = "\n".join(part for part in header_bits if part)
        preamble_lines = list(caption_parts) + [ln for ln in header_lines if ln not in caption_parts]
        preamble_text = "\n".join(preamble_lines)

        # Single-chunk fast path when grid is absent or compact.
        clean_full_header = _clean_v2_storage_text(full_header, is_formula=False)
        search_full_header = clean_mineru_text(full_header, mode="search")
        clean_fn_full = clean_mineru_text(footnote_full, mode="footnote")
        if not data_rows:
            fallback_body = _clean_v2_storage_text(raw_body or preamble_text, is_formula=False)
            clean_preamble = _clean_v2_storage_text(preamble_text, is_formula=False)
            pieces = _split_text_with_overlap(
                fallback_body,
                max_chars=max_text_chars,
                overlap_chars=overlap_chars,
                max_bytes=4800,
            )
            if not pieces:
                pieces = [fallback_body]
            if len(pieces) == 1:
                s_body = clean_mineru_text(pieces[0], mode="search")
                return [
                    _build_v2_chunk_doc(
                        chunk_id=block_id,
                        block_type="table",
                        doc_id=doc_id,
                        block_id=block_id,
                        parent_block_id=block_id,
                        doc_type=doc_type,
                        polymer_family=polymer_family,
                        page_no=page_no,
                        bbox_json=bbox_json,
                        scope_tag=scope_tag,
                        header_context=clean_full_header,
                        body_text=pieces[0],
                        footnote_text=clean_fn_full,
                        search_header=search_full_header,
                        search_body=s_body,
                        is_noise=False,
                        alias_registry=alias_registry,
                    )
                ]
            return [
                _build_v2_chunk_doc(
                    chunk_id=_child_chunk_id(block_id, "t", idx),
                    block_type="table",
                    doc_id=doc_id,
                    block_id=block_id,
                    parent_block_id=block_id,
                    doc_type=doc_type,
                    polymer_family=polymer_family,
                    page_no=page_no,
                    bbox_json=bbox_json,
                    scope_tag=scope_tag,
                    header_context=clean_full_header,
                    body_text=(
                        f"{clean_preamble}\n{piece}"
                        if clean_preamble and clean_preamble not in piece
                        else piece
                    ),
                    footnote_text=clean_fn_full,
                    search_header=search_full_header,
                    search_body=clean_mineru_text(
                        f"{clean_preamble}\n{piece}"
                        if clean_preamble and clean_preamble not in piece
                        else piece,
                        mode="search",
                    ),
                    is_noise=False,
                    alias_registry=alias_registry,
                )
                for idx, piece in enumerate(pieces)
            ]

        all_rows_text = "\n".join(rt for rt, _ in data_rows)
        single_body = _clean_v2_storage_text(
            f"{preamble_text}\n{all_rows_text}" if preamble_text else all_rows_text,
            is_formula=False,
        )
        if len(data_rows) <= max_table_rows and len(single_body.encode("utf-8")) <= 5000:
            return [
                _build_v2_chunk_doc(
                    chunk_id=block_id,
                    block_type="table",
                    doc_id=doc_id,
                    block_id=block_id,
                    parent_block_id=block_id,
                    doc_type=doc_type,
                    polymer_family=polymer_family,
                    page_no=page_no,
                    bbox_json=bbox_json,
                    scope_tag=scope_tag,
                    header_context=clean_full_header,
                    body_text=single_body,
                    footnote_text=clean_fn_full,
                    search_header=search_full_header,
                    search_body=clean_mineru_text(single_body, mode="search"),
                    is_noise=False,
                    alias_registry=alias_registry,
                )
            ]

        # Tall or wide table: cap body preamble so caption + headers + rows never overflow 6144 B.
        body_preamble = (
            truncate_utf8_bytes(_clean_v2_storage_text(preamble_text, is_formula=False), 1200)
            if preamble_text
            else ""
        )
        preamble_bytes = len(body_preamble.encode("utf-8")) + (1 if body_preamble else 0)
        row_budget = max(800, 4800 - preamble_bytes)
        expanded_rows: list[tuple[str, set[str]]] = []
        for row_text, markers in data_rows:
            cleaned_row = _clean_v2_storage_text(row_text, is_formula=False)
            for sub_row in _expand_wide_row(cleaned_row, row_budget):
                expanded_rows.append((sub_row, markers))
        slices: list[tuple[list[str], set[str]]] = []
        cur_rows: list[str] = []
        cur_markers: set[str] = set()
        cur_bytes = 0
        for row_text, markers in expanded_rows:
            r_bytes = len(row_text.encode("utf-8")) + 1
            if cur_rows and (len(cur_rows) >= max_table_rows or cur_bytes + r_bytes > row_budget):
                slices.append((cur_rows, cur_markers))
                cur_rows = []
                cur_markers = set()
                cur_bytes = 0
            cur_rows.append(row_text)
            cur_markers.update(markers)
            cur_bytes += r_bytes
        if cur_rows:
            slices.append((cur_rows, cur_markers))

        docs: list[ChunkDocument] = []
        for idx, (s_rows, s_markers) in enumerate(slices):
            rows_block = "\n".join(s_rows)
            slice_body = f"{body_preamble}\n{rows_block}" if body_preamble else rows_block
            slice_fn = clean_mineru_text(
                _filter_footnotes_for_markers(footnote_full, header_markers | s_markers),
                mode="footnote",
            )
            cid = block_id if len(slices) == 1 else _child_chunk_id(block_id, "t", idx)
            docs.append(
                _build_v2_chunk_doc(
                    chunk_id=cid,
                    block_type="table",
                    doc_id=doc_id,
                    block_id=block_id,
                    parent_block_id=block_id,
                    doc_type=doc_type,
                    polymer_family=polymer_family,
                    page_no=page_no,
                    bbox_json=bbox_json,
                    scope_tag=scope_tag,
                    header_context=clean_full_header,
                    body_text=slice_body,
                    footnote_text=slice_fn,
                    search_header=search_full_header,
                    search_body=clean_mineru_text(slice_body, mode="search"),
                    is_noise=False,
                    alias_registry=alias_registry,
                )
            )
        return docs

    # Text / Formula / Heading / Footnote blocks
    fig_summary = is_figure_summary_block(block_row)
    if fig_summary:
        is_noise = False
        cleaned_ctx_header = _clean_v2_storage_text(ctx_header, is_formula=False)
        effective_ctx = f"[Figure] {cleaned_ctx_header}".strip() if cleaned_ctx_header else "[Figure]"
        clean_ctx = clean_mineru_text(effective_ctx, mode="search")
        fig_caption = _text(block_row, "caption")
        body_for_fig = _prioritize_figure_summary_body(raw_body, extra_caption=fig_caption)
        pieces = _split_text_with_overlap(
            body_for_fig,
            max_chars=max_text_chars,
            overlap_chars=overlap_chars,
            max_bytes=4800,
        ) or [body_for_fig]
        docs = []
        for idx, piece in enumerate(pieces):
            clean_piece = _clean_v2_storage_text(piece, is_formula=False)
            search_piece = clean_mineru_text(clean_piece, mode="search")
            cid = block_id if len(pieces) == 1 else _child_chunk_id(block_id, "c", idx)
            docs.append(
                _build_v2_chunk_doc(
                    chunk_id=cid,
                    block_type=block_type,
                    doc_id=doc_id,
                    block_id=block_id,
                    parent_block_id=block_id,
                    doc_type=doc_type,
                    polymer_family=polymer_family,
                    page_no=page_no,
                    bbox_json=bbox_json,
                    scope_tag=scope_tag,
                    header_context=effective_ctx,
                    body_text=clean_piece,
                    footnote_text="",
                    search_header=clean_ctx,
                    search_body=search_piece,
                    is_noise=False,
                    alias_registry=alias_registry,
                    trust_level="model_extracted",
                )
            )
        return docs

    is_formula = block_type == "formula"
    is_noise = is_ingest_noise_block(
        raw_body,
        section_path,
        block_type=raw_type,
        doc_type=doc_type,
        block_id=block_id,
    )
    stored_ctx = _clean_v2_storage_text(ctx_header, is_formula=is_formula)
    clean_ctx = clean_mineru_text(ctx_header, mode="search") if not is_formula else stored_ctx
    stored_body = _clean_v2_storage_text(raw_body, is_formula=is_formula)
    splitter = _split_formula_with_overlap if is_formula else _split_text_with_overlap
    pieces = splitter(
        stored_body,
        max_chars=max_text_chars,
        overlap_chars=overlap_chars,
        max_bytes=4800,
    )
    if not pieces:
        pieces = [stored_body]
    if len(pieces) == 1:
        piece = _clean_v2_storage_text(pieces[0], is_formula=is_formula)
        s_body = clean_mineru_text(piece, mode="search") if not is_formula else piece
        return [
            _build_v2_chunk_doc(
                chunk_id=block_id,
                block_type=block_type,
                doc_id=doc_id,
                block_id=block_id,
                parent_block_id=block_id,
                doc_type=doc_type,
                polymer_family=polymer_family,
                page_no=page_no,
                bbox_json=bbox_json,
                scope_tag=scope_tag,
                header_context=stored_ctx,
                body_text=piece,
                footnote_text="",
                search_header=clean_ctx,
                search_body=s_body,
                is_noise=is_noise,
                alias_registry=alias_registry,
            )
        ]

    docs = []
    for idx, piece in enumerate(pieces):
        clean_piece = _clean_v2_storage_text(piece, is_formula=is_formula)
        s_body = clean_mineru_text(clean_piece, mode="search") if not is_formula else clean_piece
        docs.append(
            _build_v2_chunk_doc(
                chunk_id=_child_chunk_id(block_id, "c", idx),
                block_type=block_type,
                doc_id=doc_id,
                block_id=block_id,
                parent_block_id=block_id,
                doc_type=doc_type,
                polymer_family=polymer_family,
                page_no=page_no,
                bbox_json=bbox_json,
                scope_tag=scope_tag,
                header_context=stored_ctx,
                body_text=clean_piece,
                footnote_text="",
                search_header=clean_ctx,
                search_body=s_body,
                is_noise=is_noise,
                alias_registry=alias_registry,
            )
        )
    return docs


def _clean_no_na(value: str) -> str:
    stripped = value.strip()
    return "" if stripped.upper() == "N/A" else stripped


def render_v2_property_card_line(row: Any) -> str:
    """Render one V2 bilingual property line with zero ``N/A`` placeholders."""

    prop_std = _clean_no_na(_text(row, "property_name_std"))
    zh_label = PROPERTY_ZH_LABELS.get(prop_std, "")
    label = f"{zh_label} ({prop_std})" if zh_label else (prop_std or "property")

    raw_val = _clean_no_na(_text(row, "raw_value_str"))
    raw_unit = _clean_no_na(_text(row, "raw_unit"))
    si_bounds = format_si_bounds(row)
    si_unit = _clean_no_na(_text(row, "si_unit"))
    val_parts: list[str] = []
    if raw_val:
        val_parts.append(f"{raw_val} {raw_unit}".strip())
    if si_bounds and si_bounds != "N/A":
        si_str = f"{si_bounds} {si_unit}".strip() if si_unit and si_unit != "enum" else si_bounds
        if not val_parts or si_str != val_parts[0]:
            val_parts.append(f"SI: {si_str}")
    value_text = " (".join([val_parts[0], val_parts[1]]) + ")" if len(val_parts) == 2 else (val_parts[0] if val_parts else "")

    qualifiers: list[str] = []
    role = _clean_no_na(_text(row, "value_role"))
    if role:
        qualifiers.append(f"role={role}")
    std_raw = _clean_no_na(_text(row, "test_standard_raw"))
    std_fam = _clean_no_na(_text(row, "test_standard_family"))
    specimen = _clean_no_na(_text(row, "specimen_code"))
    if std_raw:
        sub: list[str] = []
        if std_fam and std_fam != std_raw:
            sub.append(f"family={std_fam}")
        if specimen:
            sub.append(f"specimen={specimen}")
        qualifiers.append(f"std={std_raw} ({', '.join(sub)})" if sub else f"std={std_raw}")
    elif std_fam or specimen:
        sub = []
        if std_fam:
            sub.append(f"family={std_fam}")
        if specimen:
            sub.append(f"specimen={specimen}")
        qualifiers.append(", ".join(sub))

    conds: list[str] = []
    cond_state = _clean_no_na(_text(row, "condition_state"))
    if cond_state:
        conds.append(f"state={cond_state}")
    for key, tag, unit in (
        ("condition_temp_c", "temp", "C"),
        ("condition_humidity_pct", "rh", "%"),
        ("condition_load_mpa", "load", "MPa"),
        ("condition_thickness_mm", "thick", "mm"),
        ("condition_frequency_hz", "freq", "Hz"),
    ):
        num = _as_float(_get(row, key))
        if num is not None:
            conds.append(f"{tag}={_fmt_num(num)}{unit}")
    extra_raw = _get(row, "condition_extra_json")
    extra_map: Mapping[str, Any] = {}
    if isinstance(extra_raw, Mapping):
        extra_map = extra_raw
    elif isinstance(extra_raw, str) and extra_raw.strip().startswith("{"):
        try:
            parsed_extra = json.loads(extra_raw)
        except json.JSONDecodeError:
            parsed_extra = None
        if isinstance(parsed_extra, Mapping):
            extra_map = parsed_extra
    load_kg = _as_float(_get(row, "condition_load_kg"))
    if load_kg is None:
        load_kg = _as_float(extra_map.get("load_kg"))
    if load_kg is not None and load_kg > 0:
        conds.append(f"load={_fmt_num(load_kg)} kg")
    direction = _clean_no_na(_text(row, "condition_direction"))
    if not direction and extra_map.get("direction") is not None:
        direction = _clean_no_na(str(extra_map.get("direction")))
    if direction:
        conds.append(f"dir={direction.upper()}")
    if conds:
        qualifiers.append(", ".join(conds))

    meta: list[str] = []
    page = _page_int(_get(row, "evidence_page"))
    if page is not None:
        meta.append(f"p.{page}")
    trust = _clean_no_na(_text(row, "trust_level"))
    if trust:
        meta.append(trust)
    meta_str = f"[{', '.join(meta)}]" if meta else ""

    segments = [f"{label}: {value_text}" if value_text else label]
    segments.extend(qualifiers)
    if meta_str:
        segments.append(meta_str)
    return re.sub(r"\bN/A\b", "", " | ".join(segments)).strip()


def _row_category(row: Any) -> str:
    raw = _text(row, "property_category")
    if raw in _CATEGORY_ORDER:
        return raw
    for cat in _CATEGORY_ORDER:
        if raw.casefold() == cat.casefold():
            return cat
    prop_std = _text(row, "property_name_std")
    spec = PROPERTY_VOCABULARY.get(prop_std)
    if spec is not None and spec.category in _CATEGORY_ORDER:
        return spec.category
    return "Other"


def build_v2_property_card_chunks(
    rows: Sequence[Any],
    *,
    grade_id: str,
    canonical_grade: str,
    doc_id: str,
    polymer_family: str,
    doc_type: str = "TDS",
    manufacturer: str | None = None,
    scope_tag: str = "public",
    alias_registry: Mapping[str, Any] | None = None,
) -> list[ChunkDocument]:
    """Build bilingual, zero-``N/A``, category-split V2 property cards.

    When a grade spans more than one property category (or combined text
    exceeds 2800 UTF-8 bytes), emits one dedicated card per category so tail
    metrics (``ul94_rating``, ``volume_resistivity``, ``water_absorption_24h``)
    are never truncated.
    """

    _require_text("canonical_grade", canonical_grade)
    _require_text("doc_id", doc_id)
    admissible = [row for row in rows if _card_row_admissible(row)]
    if not admissible:
        return []
    ordered = sorted(admissible, key=_card_sort_key)
    by_cat: dict[str, list[Any]] = {}
    for row in ordered:
        cat = _row_category(row)
        by_cat.setdefault(cat, []).append(row)
    non_empty_cats = [cat for cat in _CATEGORY_ORDER if cat in by_cat]
    all_lines = [render_v2_property_card_line(row) for row in ordered]
    combined_bytes = len("\n".join(all_lines).encode("utf-8"))
    base_card_id = property_card_chunk_id(grade_id, doc_id)

    def _emit_card(
        chunk_id: str,
        cat_label: str | None,
        cat_rows: Sequence[Any],
        lines: Sequence[str],
    ) -> ChunkDocument:
        if cat_rows and all(_text(r, "trust_level") == "expert_verified" for r in cat_rows):
            trust_level = "expert_verified"
        else:
            trust_level = "model_extracted"
        pages = [
            page for r in cat_rows if (page := _page_int(_get(r, "evidence_page"))) is not None
        ]
        page_no = min(pages) if pages else 0
        header_bits = [canonical_grade, polymer_family]
        if manufacturer and manufacturer.strip():
            header_bits.append(manufacturer.strip())
        if cat_label:
            zh_cat = _CATEGORY_ZH_LABELS.get(cat_label, "")
            header_bits.append(f"{cat_label} ({zh_cat})" if zh_cat else cat_label)
        header_bits.append(doc_id)
        header_context = truncate_utf8_bytes(
            " | ".join(header_bits),
            FIELD_BYTE_LIMITS["header_context"],
        )
        body_text = truncate_utf8_bytes("\n".join(lines), FIELD_BYTE_LIMITS["body_text"])
        searchable_text = truncate_utf8_bytes(
            f"{header_context}\n{body_text}",
            FIELD_BYTE_LIMITS["searchable_text"],
        )
        searchable_text_zh = truncate_utf8_bytes(
            searchable_text,
            FIELD_BYTE_LIMITS["searchable_text_zh"],
        )
        searchable_text_en = truncate_utf8_bytes(
            _extract_english_bm25_text(searchable_text),
            FIELD_BYTE_LIMITS["searchable_text_en"],
        )
        exact_tokens = truncate_exact_tokens(
            " ".join(extract_exact_tokens(searchable_text, alias_registry))
        )
        return prepare_chunk_document(
            ChunkDocument(
                chunk_id=chunk_id,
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
                searchable_text_zh=searchable_text_zh,
                searchable_text_en=searchable_text_en,
                chunk_lang="mixed",
                is_noise=False,
                parent_block_id="",
            )
        )

    if len(non_empty_cats) <= 1 and combined_bytes <= 2800:
        cat_only = non_empty_cats[0] if non_empty_cats else None
        return [_emit_card(base_card_id, cat_only, ordered, all_lines)]

    cards: list[ChunkDocument] = []
    for cat in non_empty_cats:
        cat_rows = by_cat[cat]
        cat_lines = [render_v2_property_card_line(r) for r in cat_rows]
        cat_id = _child_chunk_id(base_card_id, "cat_", cat.lower())
        if len("\n".join(cat_lines).encode("utf-8")) <= FIELD_BYTE_LIMITS["body_text"]:
            cards.append(_emit_card(cat_id, cat, cat_rows, cat_lines))
        else:
            # Sub-split oversized single category so no property line is ever dropped.
            sub_rows: list[Any] = []
            sub_lines: list[str] = []
            sub_bytes = 0
            part_idx = 0
            for r, ln in zip(cat_rows, cat_lines, strict=True):
                ln_bytes = len(ln.encode("utf-8")) + 1
                if sub_lines and sub_bytes + ln_bytes > FIELD_BYTE_LIMITS["body_text"] - 128:
                    sub_id = _child_chunk_id(base_card_id, f"cat_{cat.lower()}_", part_idx)
                    cards.append(_emit_card(sub_id, cat, sub_rows, sub_lines))
                    sub_rows, sub_lines, sub_bytes = [], [], 0
                    part_idx += 1
                sub_rows.append(r)
                sub_lines.append(ln)
                sub_bytes += ln_bytes
            if sub_lines:
                sub_id = _child_chunk_id(base_card_id, f"cat_{cat.lower()}_", part_idx)
                cards.append(_emit_card(sub_id, cat, sub_rows, sub_lines))
    return cards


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
    """Serialize strict RFC 8259 bbox JSON within 2048 B without ever crashing."""

    limit = FIELD_BYTE_LIMITS["bbox_json"]
    if value is None or value == "":
        return "[]"
    parsed: Any
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return "[]"
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return "[]"
    else:
        parsed = value
    if isinstance(parsed, list):
        items = list(parsed)
        while items:
            try:
                text = json.dumps(
                    items,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            except (TypeError, ValueError):
                return "[]"
            if len(text.encode("utf-8")) <= limit:
                return text
            items.pop()
        return "[]"
    try:
        text = json.dumps(
            parsed,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        return "[]"
    if len(text.encode("utf-8")) <= limit:
        return text
    return "[]"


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
