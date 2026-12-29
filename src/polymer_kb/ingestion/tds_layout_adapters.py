"""Pluggable layout adapters for multi-vendor OEM polymer TDS tables.

Strictly gated on ``doc_type == "TDS"`` so academic papers (``doc_type="PAPER"``)
keep zero behavior change. Existing blocks' ``content_html`` is NEVER modified
(preserving ``block_id`` identity hashes computed by
``block_builder._identity_content``); adapters only enrich ``table_grid_json``,
``merge_audit_json``, and (for controlled Stage B merges) merge child rows into
the parent grid while keeping parent ``content_html`` intact.

Stages:
- Stage A (after ``parse_table_html``, before ``bind_page_footnotes``):
  1. Empty ``0x0`` MinerU pseudo-table tagging & non-property blacklist.
  2. Colspan banner stripping & in-table section sub-banner tracking.
  3. Compound English TDS header lexicon (without promoting bare banners).
  4. CAMPUS headerless 3/4/5-col schema inference, ``dry/cond.`` slash dual-value
     annotation, and qualitative ``NB`` / ``No Break`` / ``n/b`` tagging.
  5. MinerU concatenated parallel/normal or SI-US dual-value guard.
- Stage B (after ``bind_page_footnotes``, before ``merge_continuation_tables``):
  6. Controlled same-page equal-column continuation merge & cross-page
     running-header ``HEAD`` bypass (strictly refusing 2-col or blacklisted
     tables such as ``Storage`` / processing tables).
  7. Two-component adhesive cross-table ``MixRatio`` + row-level ``Cure:``
     scope binding.
- Standalone helper:
  - ``extract_tds_plaintext_kv_tables(blocks, ...)`` produces virtual KV grids
    for un-tabled property paragraphs without altering original text blocks.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from polymer_kb.ingestion.table_grid import (
    _is_pure_data_row,
    _is_standard_cell,
    _is_unit_cell,
)

# ---------------------------------------------------------------------------
# Protocol & context
# ---------------------------------------------------------------------------


@dataclass
class TDSAdapterContext:
    """Shared mutable context passed through Stage A / Stage B TDS adapters."""

    blocks: list[Any]
    doc_id: str = ""
    doc_type: str = "TDS"
    enable_headerless_table_merge: bool = False
    audit_notes: list[dict[str, Any]] = field(default_factory=list)


@runtime_checkable
class TDSLayoutAdapter(Protocol):
    """Contract for one pluggable TDS layout adapter."""

    name: str
    stage: Literal["A", "B"]

    def can_apply(self, ctx: TDSAdapterContext) -> bool: ...

    def adapt(self, ctx: TDSAdapterContext) -> None: ...


# ---------------------------------------------------------------------------
# Shared regexes & lexicons
# ---------------------------------------------------------------------------

_COLLAPSE_WS_RE = re.compile(r"\s+")
_STANDARD_RE = re.compile(
    r"(?i)(?:^|\b)(?:sim\.\s*to\s+)?(?:ISO|IEC|ASTM|UL|DIN|EN|JIS|GB/T|GB|DIS/ISO)\b[\w\s./\-()]*\d"
)
_TABLE_NUMBER_RE = re.compile(r"(?i)(?:\b(?:table|tab)\.?\s*|表\s*)(\d+)")
_CONTINUATION_RE = re.compile(
    r"(?i)(?:\bcontinued\b|\bcont'd\b|\bcont’d\b|\bcont\.|续表|[（(]\s*续\s*[）)])"
)

# Non-property table blacklist patterns (processing, storage, safety, hygiene)
_BLACKLIST_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("personal_hygiene", re.compile(r"(?i)\bpersonal\s+hygiene\b|\bsafety\s+precautions\b")),
    ("first_aid", re.compile(r"(?i)\bfirst\s+aid\b|\bmedical\s+advice\b")),
    ("storage", re.compile(r"(?i)^\s*storage\b|\bstorage\s+conditions?\b")),
    ("handling", re.compile(r"(?i)\bhandling\s+(?:and\s+safety|precautions)\b")),
    (
        "drying",
        re.compile(
            r"(?i)\b(?:desiccant\s+dryer|vacuum\s+oven|drying\s+(?:recommended|temperature|time)|dehumidified\s+dryer)\b"
        ),
    ),
    ("screw", re.compile(r"(?i)^\s*screw\b|\bcompression\s+rati(?:o|on)\b")),
    (
        "injection_molding",
        re.compile(
            r"(?i)\b(?:injection\s+mould?ing|typical\s+processing|processing\s+information|basic\s+machine\s+settings|test\s+specimen\s+production|pressures?\s*/\s*speeds?|hopper\s+temperature|temperature\s+settings)\b"
        ),
    ),
    (
        "chemical_resistance",
        re.compile(r"(?i)\bchemical\s+(?:media\s+)?resistance\b"),
    ),
    ("packaging", re.compile(r"(?i)\bpackaging\b|\bshelf\s+life\b")),
    ("tooling_demould", re.compile(r"(?i)\bvdi\s*3400\b|\bdemould?ing\s+angle\b")),
)

# Never blacklist tables containing these core property/adhesive anchors
_BLACKLIST_PROTECT_RE = re.compile(
    r"(?i)\b(?:mix\s*ratio|mixing\s*ratio|parts\s+by\s+weight|cured,\s*neat|cured,\s*reinforced|glass\s+transition|tensile\s+(?:strength|modulus|stress)|flexural\s+(?:strength|modulus)|dielectric\s+strength|volume\s+resistivity|surface\s+resistivity|charpy|izod|glow\s+wire|limiting\s+oxygen|flammability|barrier\s+properties|spiral\s+flow|mould?\s+shrinkage)\b"
)

# Compound English TDS header phrases (explicitly excludes bare "properties")
_COMPOUND_EN_HEADERS: frozenset[str] = frozenset(
    {
        "value unit",
        "value units",
        "test standard",
        "test standards",
        "typical value",
        "typical values",
        "test method",
        "test methods",
        "test condition",
        "test conditions",
        "units",
        "unit",
        "conditions",
        "dry/cond",
        "dry/cond.",
        "dry / cond",
        "dry / cond.",
        "parts by weight",
        "parts by volume",
        "typical value (si)",
        "typical value (us)",
        "value (si)",
        "value (us)",
        "mean value",
        "nominal value",
        "property/condition",
        "resin/condition",
        "test specimen",
        "mechanical property",
        "physical property",
        "thermal property",
        "electrical property",
    }
)
_BRACKETED_UNIT_HEADER_RE = re.compile(r"\[[^\]]{1,16}\]\s*$")

# Dual-state slash values (e.g. 10000/8000, >1E13/2.7E10, $24^{[4]}/22$, 0.6[5]/*, */1)
_FOOTNOTE_INLINE_RE = re.compile(r"\^?\{\[[^}]+\]\}|\[[0-9A-Za-z]{1,3}\]")
_SLASH_PART_RE = re.compile(
    r"^\s*(?:\*|[-–—]|n/?a|n/?b|nd|[<>≤≥~≈]?\s*[+-]?(?:\d+(?:[.,]\d+)?|\.\d+)(?:[eE][+-]?\d+)?(?:\s*\^?\{?\d{1,3}\}?)?)\s*$",
    re.IGNORECASE,
)
_NUM_CHECK_RE = re.compile(r"\d")
_OCR_MISSING_ZERO_RE = re.compile(r"(?<!\d)\.\d+[eE][+-]?\d+")
_TWO_NUMS_SPACE_RE = re.compile(
    r"^\s*(?:\$?([<>≤≥~≈]?\s*[+-]?\d+(?:[.,]\d+)?(?:[eE][+-]?\d+)?|10\^\{?[+-]?\d+\}?)\$?)\s+"
    r"(?:\$?([<>≤≥~≈]?\s*[+-]?\d+(?:[.,]\d+)?(?:[eE][+-]?\d+)?|10\^\{?[+-]?\d+\}?)\$?)\s*$"
)
_DRY_COND_BANNER_RE = re.compile(r"(?i)^dry\s*/?\s*cond\.?$")

# Qualitative No-Break values
_NO_BREAK_RE = re.compile(
    r"(?i)^\s*(?:n/?b|n\.b\.|no[\s\-]+break|n\s+\$?kj\s*/\s*m\^?\{?2\}?\$?|n\s+kj/m²)\s*$"
)

# Concatenated value patterns
_SI_US_PAREN_CONCAT_RE = re.compile(
    r"\d+(?:\.\d+)?\s*\(\d+(?:\.\d+)?\)\s*\d+(?:\.\d+)?\s*\(\d+(?:\.\d+)?\)"
)
_TEMP_SI_US_CONCAT_RE = re.compile(
    r"\d+\s*°?\s*[CF]\s*\(\d+\s*°?\s*[CF]\)\s*\d+\s*°?\s*[CF]\s*\(\d+\s*°?\s*[CF]\)"
)
_DOUBLE_DECIMAL_CONCAT_RE = re.compile(r"(?<![\w.])\d+\.\d+\d*\.\d+(?![\w.])")
_PAIR_LABEL_RE = re.compile(
    r"(?i)\b(?:parallel\s+normal|md\s+td|along\s+across|length\s+width)\b"
)
_PURE_DIGITS_RE = re.compile(r"^\d{2,8}$")

# Section-title captions allowed for same-page equal-column continuation merge
_SECTION_CAPTION_RE = re.compile(
    r"(?i)^(?:general|physical|mechanical|thermal|electrical|optical|barrier|flammability|processing|rheological|other|typical|fire\s+smoke\s+toxicity)"
    r"(?:\s+(?:properties|data|characteristics|behaviour|behavior))?"
    r"(?:\s*\([^)]{1,32}\))?\s*$"
)
_RUNNING_HEADER_HINT_RE = re.compile(
    r"(?i)(?:®|™|\bresin\b|\bthermoplastic\b|\bacetal\b|\bnylon\b|\bpolyester\b|\bpolyamide\b|\bpolyimide\b|\btechnical\s+data\s+sheet\b)"
)

# Adhesive mix ratio & cure schedules
_MIX_RATIO_RE = re.compile(r"(?i)\bmix(?:ing)?\s*ratio\b")
_PARTS_WEIGHT_RE = re.compile(r"(?i)parts?\s+by\s+weight|by\s+weight|wt\s*ratio")
_PARTS_VOLUME_RE = re.compile(r"(?i)parts?\s+by\s+vol(?:ume)?|by\s+vol")
_CURE_LABEL_RE = re.compile(r"(?i)^\s*cure[sd]?\s*[:：]?\s*$")
_CURE_SCHEDULE_RE = re.compile(
    r"(?i)(?:\d+(?:[.,]\d+)?\s*(?:min(?:s|utes?)?|h(?:ours?|rs?)?)\s*(?:/|at|\s)\s*\d+\s*(?:[°ºo]\s*[CF]|[CF])?(?:\s*\(\s*\d+\s*[°ºo]?\s*[CF]\s*\))?)"
    r"(?:\s*\+\s*\d+(?:[.,]\d+)?\s*(?:min(?:s|utes?)?|h(?:ours?|rs?)?|d(?:ays?)?)\s*(?:/|at|\s)\s*\d+\s*(?:[°ºo]\s*[CF]|[CF])?(?:\s*\(\s*\d+\s*[°ºo]?\s*[CF]\s*\))?)*"
)
_CURE_PREFIX_RE = re.compile(r"(?i)\bcure[sd]?\s*[:：]?\s*")

# Plaintext KV extraction (e.g. Araldite 2014/1)
_KV_PROPERTY_LABEL_RE = re.compile(
    r"(?i)^\s*(?P<prop>"
    r"glass\s+transition\s+temperature|tg|"
    r"shear\s+modulus|e\s*[-–]\s*modulus|"
    r"tensile\s+modulus|tensile\s+strength|"
    r"flexural\s+modulus|flexural\s+strength|"
    r"elongation\s+at\s+break|strain\s+at\s+break|"
    r"shore\s+[ad](?:\s+hardness)?|hardness|"
    r"density|specific\s+gravity|"
    r"melting\s+point|heat\s+deflection\s+temperature|hdt|"
    r"viscosity|lap\s+shear\s+strength|peel\s+strength|"
    r"impact\s+strength|thermal\s+conductivity|"
    r"dielectric\s+strength|volume\s+resistivity|surface\s+resistivity"
    r")\b"
)
_KV_VALUE_UNIT_RE = re.compile(
    r"(?i)(?:(?P<temp>\d+\s*[°ºo]?\s*[FC]\s*\(\s*\d+\s*[°ºo]?\s*[FC]\s*\))\s*[-–:]\s*)?"
    r"(?P<val1>[<>≤≥~≈]?\s*\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?(?:\s*[-–]\s*\d+(?:\.\d+)?)?)"
    r"\s*(?P<unit1>psi|ksi|mpa|gpa|kpa|pa|%|°c|℃|°f|kj/m2|kj/m²|j/m|g/cm3|cp|mpa\s*s|n/mm)"
    r"(?:\s*\(\s*(?P<val2>\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?(?:\s*[-–]\s*\d+(?:\.\d+)?)?)"
    r"\s*(?P<unit2>psi|ksi|mpa|gpa|kpa|pa|%|°c|℃|°f|kj/m2|kj/m²|j/m|g/cm3|cp|mpa\s*s|n/mm)\s*\))?"
)
_KV_STD_INLINE_RE = re.compile(
    r"(?i)\(\s*((?:ISO|IEC|ASTM|DIN|UL|DSC|DMA)[^)]{1,24})\s*\)"
)
_KV_NON_CURE_SECTION_RE = re.compile(
    r"(?i)^\s*(?:storage|packaging|handling|safety|precautions?|shelf\s+life|warranty|legal|disclaimer)\b"
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _collapse(text: Any) -> str:
    return _COLLAPSE_WS_RE.sub(" ", str(text or "").replace("\xa0", " ")).strip()


def _ensure_audit(block: Any) -> dict[str, Any]:
    audit = getattr(block, "merge_audit_json", None)
    if not isinstance(audit, dict):
        audit = {}
        block.merge_audit_json = audit
    return audit


def _record_adapter(block: Any, adapter_name: str, extra: dict[str, Any] | None = None) -> None:
    audit = _ensure_audit(block)
    history = audit.setdefault("adapter_history", [])
    if adapter_name not in history:
        history.append(adapter_name)
    if extra:
        for key, value in extra.items():
            audit[key] = value


def _table_rows(grid: dict[str, Any]) -> list[list[dict[str, Any]]]:
    cells = grid.get("cells")
    return cells if isinstance(cells, list) else []


def _row_texts(row: Sequence[dict[str, Any]]) -> list[str]:
    return [_collapse(cell.get("text")) for cell in row]


def _is_empty_grid(grid: dict[str, Any] | None) -> bool:
    if not isinstance(grid, dict):
        return True
    rows = _table_rows(grid)
    if not rows:
        return True
    num_rows = int(grid.get("num_rows") or len(rows))
    num_cols = int(grid.get("num_cols") or 0)
    if num_rows == 0 or num_cols == 0:
        return True
    return not any(_collapse(c.get("text")) for row in rows for c in row)


def _is_full_width_banner(row: Sequence[dict[str, Any]]) -> str | None:
    """Return the banner text if all non-empty cells share identical text."""

    if len(row) < 2:
        return None
    nonempty = [_collapse(c.get("text")) for c in row if _collapse(c.get("text"))]
    if not nonempty:
        return None
    if len(nonempty) == 1:
        # Only a banner if the single cell spans at least 2 cols or table is narrow
        return None
    first = nonempty[0]
    if all(text.casefold() == first.casefold() for text in nonempty):
        # Guard against rows where repeated values happen to match (e.g. "dry | dry")
        if len(first) <= 2 or _is_unit_cell(first) or _is_standard_cell(first):
            return None
        return first
    return None


def _is_dry_cond_sub_banner(row: Sequence[dict[str, Any]]) -> bool:
    """Detect CAMPUS sub-banners like ``['Electrical properties', 'dry/cond.', 'dry/cond.', 'dry/cond.']``."""

    texts = _row_texts(row)
    if len(texts) < 3:
        return False
    tail = [t for t in texts[1:] if t]
    return len(tail) >= 2 and all(_DRY_COND_BANNER_RE.fullmatch(t) for t in tail)


def _is_compound_header_row(texts: Sequence[str]) -> bool:
    """Match compound English TDS headers without promoting bare property banners."""

    nonempty = [t for t in (_collapse(x) for x in texts) if t]
    if len(nonempty) < 2:
        return False
    # Reject single repeated text banner (e.g. "Physical properties" across all cols)
    if len({t.casefold() for t in nonempty}) == 1:
        return False
    # Reject CAMPUS dry/cond. sub-banners (e.g. "Electrical properties | dry/cond. | dry/cond. | dry/cond.")
    tail = nonempty[1:]
    if len(tail) >= 2 and all(_DRY_COND_BANNER_RE.fullmatch(t) for t in tail):
        return False
    if _is_pure_data_row(list(texts)):
        return False
    has_compound = False
    has_bracket_unit = False
    has_cure_tg = False
    for cell in nonempty:
        norm = cell.casefold().rstrip(".:")
        if norm in _COMPOUND_EN_HEADERS:
            has_compound = True
            break
        # Check multi-word compound phrases inside a cell (e.g. "Value Unit")
        if any(
            phrase in norm
            for phrase in (
                "value unit",
                "test standard",
                "typical value",
                "test method",
                "test condition",
                "parts by weight",
                "parts by volume",
            )
        ):
            has_compound = True
            break
        if _BRACKETED_UNIT_HEADER_RE.search(cell):
            has_bracket_unit = True
        if norm == "cure" or "$t_g$" in norm:
            has_cure_tg = True
    if has_compound:
        return True
    if has_cure_tg and any(c.casefold().rstrip(".:") == "cure" for c in nonempty):
        return True
    # Bracketed unit header like ['POT LIFE', '[°C]', '[h]'] or ['GLASS TRANSITION', 'Cure:', '', '$T_G$ [°C]']
    return has_bracket_unit and len(nonempty) >= 2


def _restamp_col_headers(
    grid: dict[str, Any],
    header_labels: Sequence[str],
    header_row_count: int,
    *,
    skip_rows: set[int] | None = None,
) -> None:
    """Restamp ``col_headers`` on data cells using ``header_labels``."""

    rows = _table_rows(grid)
    width = int(grid.get("num_cols") or (len(rows[0]) if rows else 0))
    labels = [str(header_labels[i] if i < len(header_labels) else "") for i in range(width)]
    skipped = skip_rows or set()
    for r_idx, row in enumerate(rows):
        if r_idx < header_row_count or r_idx in skipped:
            continue
        for c_idx, cell in enumerate(row):
            if c_idx < len(labels) and labels[c_idx]:
                cell["col_headers"] = [labels[c_idx]]


def _is_standard_like(text: str) -> bool:
    collapsed = _collapse(text)
    if not collapsed:
        return False
    return _is_standard_cell(collapsed) or _STANDARD_RE.search(collapsed) is not None


def _is_value_like(text: str) -> bool:
    collapsed = _collapse(text)
    if not collapsed:
        return False
    if _NO_BREAK_RE.fullmatch(collapsed):
        return True
    if "/" in collapsed:
        parts = [p.strip() for p in collapsed.split("/")]
        if len(parts) == 2:
            cleaned = [_strip_inline_markers(p) for p in parts]
            if all(_SLASH_PART_RE.fullmatch(p) for p in cleaned) and any(
                _NUM_CHECK_RE.search(p) for p in cleaned
            ):
                return True
    # Numeric with optional unit/prefix/range
    return bool(
        re.match(
            r"(?i)^\$?[<>≤≥~≈]?\s*[+-]?(?:\d+(?:[.,]\d+)?|\.\d+)(?:[eE][+-]?\d+)?",
            collapsed,
        )
    )


def _strip_inline_markers(text: str) -> str:
    cleaned = _FOOTNOTE_INLINE_RE.sub("", text).replace("$", "").strip()
    cleaned = re.sub(r"\^\{[^}]*\}", "", cleaned).strip()
    return cleaned


def _parse_dual_slash(raw: str) -> dict[str, Any] | None:
    """Parse ``dry/cond.`` slash dual value such as ``10000/8000`` or ``$24^{[4]}/22$``."""

    text = _collapse(raw)
    if "/" not in text or _is_standard_like(text):
        return None
    # Reject unit tokens like kJ/m2, g/cm3, E-6/K, kV/mm, Ohm/sq, W/mK, n/b
    if re.search(
        r"(?i)(?:kj/m|g/cm|kg/m|j/m|e-\d+/[ck]|kv/mm|kv/cm|v/mil|mv/m|ohm/sq|w/m|n/b|m/min|mm/min|n/mm|g/10)",
        text,
    ):
        return None
    parts = [p.strip() for p in text.split("/")]
    if len(parts) != 2:
        return None
    dry_raw, cond_raw = parts
    dry = _strip_inline_markers(dry_raw)
    cond = _strip_inline_markers(cond_raw)
    if not (_SLASH_PART_RE.fullmatch(dry) and _SLASH_PART_RE.fullmatch(cond)):
        return None
    if not (_NUM_CHECK_RE.search(dry) or _NUM_CHECK_RE.search(cond)):
        return None
    is_ocr_suspect = bool(_OCR_MISSING_ZERO_RE.search(dry) or _OCR_MISSING_ZERO_RE.search(cond))
    return {
        "raw": text,
        "dry": dry,
        "cond": cond,
        "is_ocr_suspect": is_ocr_suspect,
    }


def _preceding_heading_text(blocks: Sequence[Any], idx: int) -> str:
    page = getattr(blocks[idx], "page_no", None)
    for cursor in range(idx - 1, -1, -1):
        blk = blocks[cursor]
        btype = getattr(blk, "block_type", None)
        if btype == "table":
            break
        if getattr(blk, "page_no", None) != page:
            break
        if btype == "heading":
            return _collapse(getattr(blk, "content_text", ""))
    return ""


def _blacklisted_reason(block: Any, preceding_heading: str) -> str | None:
    """Return blacklist reason if ``block`` is clearly a non-property table."""

    grid = getattr(block, "table_grid_json", None) or {}
    rows = _table_rows(grid)
    if not rows:
        return None
    num_cols = int(grid.get("num_cols") or (len(rows[0]) if rows else 0))
    caption = _collapse(getattr(block, "caption", ""))
    sample_rows = [" ".join(_row_texts(r)) for r in rows[:3]]
    combined = " | ".join(filter(None, [caption, *sample_rows]))
    # Protect legitimate property & adhesive mix/cure tables unless narrow safety/storage table
    if _BLACKLIST_PROTECT_RE.search(combined) and num_cols >= 3:
        return None
    # Check table caption + first rows first
    for reason, pat in _BLACKLIST_PATTERNS:
        if pat.search(combined):
            # Allow "Test specimen production" to be blacklisted even with 3 cols
            if reason == "injection_molding" and _BLACKLIST_PROTECT_RE.search(
                " ".join(sample_rows[1:])
            ):
                continue
            return reason
    # For narrow 2-column tables, also check the immediate preceding heading
    if num_cols <= 2 and preceding_heading:
        if _BLACKLIST_PROTECT_RE.search(combined):
            return None
        for reason, pat in _BLACKLIST_PATTERNS:
            if pat.search(preceding_heading):
                return reason
    return None


def _is_non_property(block: Any) -> bool:
    grid = getattr(block, "table_grid_json", None) or {}
    return bool(grid.get("mineru_empty_table") or grid.get("non_property_table"))


def _first_page(block: Any) -> int:
    span = getattr(block, "page_span", None) or [getattr(block, "page_no", 1)]
    return min(int(p) for p in span)


def _last_page(block: Any) -> int:
    span = getattr(block, "page_span", None) or [getattr(block, "page_no", 1)]
    return max(int(p) for p in span)


def _union_ints(left: Sequence[Any], right: Sequence[Any]) -> list[int]:
    out: list[int] = []
    for p in [*left, *right]:
        n = int(p)
        if n not in out:
            out.append(n)
    return out


def _union_str(left: Sequence[str] | None, right: Sequence[str] | None) -> list[str]:
    out: list[str] = []
    for item in [*(left or []), *(right or [])]:
        if item not in out:
            out.append(item)
    return out


def _union_text(left: str | None, right: str | None) -> str | None:
    parts: list[str] = []
    for piece in (left, right):
        if not piece:
            continue
        for line in str(piece).split("\n"):
            text = line.strip()
            if text and text not in parts:
                parts.append(text)
    return "\n".join(parts) if parts else None


def _copy_cell_dict(cell: dict[str, Any]) -> dict[str, Any]:
    copied = dict(cell)
    copied["row_headers"] = list(cell.get("row_headers") or [])
    copied["col_headers"] = list(cell.get("col_headers") or [])
    copied["footnote_markers"] = list(cell.get("footnote_markers") or [])
    return copied


def _remap_indexed_annotations(
    parent_grid: dict[str, Any],
    child_grid: dict[str, Any],
    row_map: dict[int, int],
    key: str,
) -> None:
    child_items = child_grid.get(key)
    if not isinstance(child_items, list) or not child_items:
        return
    bucket = parent_grid.setdefault(key, [])
    for item in child_items:
        orig_idx = item.get("row_idx")
        if isinstance(orig_idx, int):
            mapped = row_map.get(orig_idx)
            if mapped is None:
                continue
            copied = dict(item)
            copied["row_idx"] = mapped
            bucket.append(copied)
        else:
            bucket.append(dict(item))


def _merge_tds_pair_preserve_html(
    prev: Any,
    nxt: Any,
    *,
    reason: str,
    cross_page: bool,
    bypassed_headers: list[str] | None = None,
    section_label: str | None = None,
) -> None:
    """Merge ``nxt`` rows into ``prev.table_grid_json`` WITHOUT modifying ``prev.content_html``."""

    parent_grid = prev.table_grid_json or {}
    child_grid = nxt.table_grid_json or {}
    parent_rows = _table_rows(parent_grid)
    child_rows = _table_rows(child_grid)
    width = int(parent_grid.get("num_cols") or 0)
    header_count = int(parent_grid.get("header_row_count") or 0)
    is_campus_child = child_grid.get("header_inferred_by") == "campus_schema"
    child_skip = 0 if is_campus_child else int(child_grid.get("header_row_count") or 0)
    child_banner_indices = (
        set(child_grid.get("banner_row_indices") or []) if is_campus_child else set()
    )
    child_banner_texts: dict[int, str] = {
        int(entry["row_idx"]): _collapse(entry.get("text"))
        for entry in (child_grid.get("stripped_banner_rows") or [])
        if isinstance(entry, dict) and isinstance(entry.get("row_idx"), int)
    }

    col_labels = list(parent_grid.get("synthetic_col_headers") or [])
    if not col_labels and header_count > 0 and parent_rows:
        hdr_row = parent_rows[header_count - 1]
        col_labels = [_collapse(c.get("text")) for c in hdr_row]
    if not col_labels and parent_rows:
        col_labels = [
            c["col_headers"][0] if c.get("col_headers") else ""
            for c in parent_rows[-1]
        ]

    row_offset = len(parent_rows)
    appended: list[list[dict[str, Any]]] = []
    row_map: dict[int, int] = {}
    active_section = section_label
    promoted_banners: list[dict[str, Any]] = []
    for child_r_idx in range(child_skip, len(child_rows)):
        raw_row = child_rows[child_r_idx]
        if child_r_idx in child_banner_indices:
            banner_txt = (
                child_banner_texts.get(child_r_idx)
                or _is_full_width_banner(raw_row)
                or ""
            )
            if banner_txt:
                active_section = banner_txt
                promoted_banners.append(
                    {"row_idx": row_offset + len(appended), "section": banner_txt}
                )
            continue
        new_row: list[dict[str, Any]] = []
        for c_idx in range(width):
            cell = _copy_cell_dict(raw_row[c_idx]) if c_idx < len(raw_row) else {
                "text": "",
                "row_headers": [],
                "col_headers": [],
                "footnote_markers": [],
            }
            if c_idx < len(col_labels) and col_labels[c_idx]:
                cell["col_headers"] = [col_labels[c_idx]]
            if active_section and not cell.get("row_section_context"):
                cell["row_section_context"] = active_section
            new_row.append(cell)
        row_map[child_r_idx] = row_offset + len(appended)
        appended.append(new_row)

    parent_grid["cells"] = [*parent_rows, *appended]
    parent_grid["num_rows"] = len(parent_grid["cells"])
    if promoted_banners:
        parent_grid.setdefault("section_banners", []).extend(promoted_banners)
    fmap = dict(parent_grid.get("footnote_map") or {})
    for k, v in (child_grid.get("footnote_map") or {}).items():
        fmap.setdefault(k, v)
    parent_grid["footnote_map"] = fmap

    for key in (
        "dual_state_slash_values",
        "qualitative_no_break",
        "suspected_concatenated_values",
        "section_banners",
    ):
        _remap_indexed_annotations(parent_grid, child_grid, row_map, key)

    prev.table_grid_json = parent_grid
    # Intentionally preserve prev.content_html and prev.bbox to keep block_id stable!
    prev.page_span = _union_ints(
        getattr(prev, "page_span", None) or [prev.page_no],
        getattr(nxt, "page_span", None) or [nxt.page_no],
    )
    prev.linked_footnote_ids = _union_str(prev.linked_footnote_ids, nxt.linked_footnote_ids)
    prev.linked_footnote_text = _union_text(prev.linked_footnote_text, nxt.linked_footnote_text)
    if cross_page:
        prev.is_cross_page_merged = True

    audit = _ensure_audit(prev)
    audit["decision"] = "merged"
    audit["reason"] = reason
    audit["column_count"] = width
    audit["pages"] = list(prev.page_span)
    audit["content_html_preserved"] = True
    child_bboxes = audit.setdefault("merged_child_bboxes", [])
    child_bboxes.extend(list(nxt.bbox or []))
    children = audit.setdefault("merged_child_source_keys", [])
    child_key = getattr(nxt, "source_key", "") or ""
    if child_key:
        children.append(child_key)
    if not cross_page:
        audit["same_page_merged"] = True
    if section_label:
        sec_list = audit.setdefault("merged_section_captions", [])
        if section_label not in sec_list:
            sec_list.append(section_label)
    if bypassed_headers:
        bp = audit.setdefault("bypassed_running_headers", [])
        for h in bypassed_headers:
            if h not in bp:
                bp.append(h)
    if child_grid.get("suspected_concatenated_values"):
        audit["suspected_concatenated_values"] = list(
            parent_grid.get("suspected_concatenated_values") or []
        )
    _record_adapter(prev, "controlled_continuation_merge")


# ---------------------------------------------------------------------------
# Stage A Adapters
# ---------------------------------------------------------------------------


class EmptyAndBlacklistTableAdapter:
    """① Mark MinerU 0x0 empty pseudo-tables and blacklist non-property tables."""

    name = "empty_and_blacklist_guard"
    stage: Literal["A", "B"] = "A"

    def can_apply(self, ctx: TDSAdapterContext) -> bool:
        return any(getattr(b, "block_type", None) == "table" for b in ctx.blocks)

    def adapt(self, ctx: TDSAdapterContext) -> None:
        for idx, blk in enumerate(ctx.blocks):
            if getattr(blk, "block_type", None) != "table":
                continue
            grid = getattr(blk, "table_grid_json", None)
            if not isinstance(grid, dict):
                continue
            if _is_empty_grid(grid):
                grid["mineru_empty_table"] = True
                _record_adapter(
                    blk,
                    self.name,
                    {
                        "mineru_empty_table": True,
                        "fallback_hint": "ocr_or_camelot_required",
                    },
                )
                ctx.audit_notes.append(
                    {"adapter": self.name, "source_key": blk.source_key, "flag": "mineru_empty_table"}
                )
                continue
            heading = _preceding_heading_text(ctx.blocks, idx)
            reason = _blacklisted_reason(blk, heading)
            if reason is not None:
                grid["non_property_table"] = True
                grid["blacklist_reason"] = reason
                _record_adapter(
                    blk,
                    self.name,
                    {"non_property_table": True, "blacklist_reason": reason},
                )
                ctx.audit_notes.append(
                    {
                        "adapter": self.name,
                        "source_key": blk.source_key,
                        "flag": "non_property_table",
                        "reason": reason,
                    }
                )


class ColspanBannerAdapter:
    """② Strip leading colspan banners and tag in-table section sub-banners."""

    name = "colspan_banner_strip"
    stage: Literal["A", "B"] = "A"

    def can_apply(self, ctx: TDSAdapterContext) -> bool:
        return any(
            getattr(b, "block_type", None) == "table" and not _is_non_property(b)
            for b in ctx.blocks
        )

    def adapt(self, ctx: TDSAdapterContext) -> None:
        for blk in ctx.blocks:
            if getattr(blk, "block_type", None) != "table" or _is_non_property(blk):
                continue
            grid = getattr(blk, "table_grid_json", None) or {}
            rows = _table_rows(grid)
            if len(rows) < 2 or int(grid.get("num_cols") or 0) < 2:
                continue

            banner_indices: list[int] = []
            banner_texts: list[dict[str, Any]] = []
            cursor = 0
            while cursor < len(rows) and cursor < 3:
                btext = _is_full_width_banner(rows[cursor])
                if btext is None:
                    break
                banner_indices.append(cursor)
                banner_texts.append({"row_idx": cursor, "text": btext})
                cursor += 1

            changed = False
            if banner_indices and not grid.get("has_valid_header"):
                grid["stripped_banner_rows"] = banner_texts
                grid["banner_row_indices"] = list(banner_indices)
                changed = True
                # Probe downward from cursor for a genuine column header row
                if cursor < len(rows):
                    cand_texts = _row_texts(rows[cursor])
                    if not _is_pure_data_row(cand_texts) and _is_compound_header_row(cand_texts):
                        grid["has_valid_header"] = True
                        grid["header_row_count"] = cursor + 1
                        grid["header_inferred_by"] = self.name
                        _restamp_col_headers(grid, cand_texts, cursor + 1)
                        _record_adapter(
                            blk,
                            self.name,
                            {
                                "header_inferred_by": self.name,
                                "banner_rows": banner_texts,
                                "header_row_idx": cursor,
                            },
                        )
                    else:
                        _record_adapter(blk, self.name, {"banner_rows": banner_texts})

            # In-table section sub-banner tracking for multi-section tables (e.g. Victrex 450G T0)
            start_data = int(grid.get("header_row_count") or 0)
            current_section: str | None = None
            section_banners: list[dict[str, Any]] = []
            for r_idx in range(start_data, len(rows)):
                if r_idx in banner_indices:
                    continue
                btext = _is_full_width_banner(rows[r_idx])
                if btext is not None and not _is_dry_cond_sub_banner(rows[r_idx]):
                    current_section = btext
                    section_banners.append({"row_idx": r_idx, "section": btext})
                    changed = True
                    continue
                if current_section is not None:
                    for cell in rows[r_idx]:
                        cell["row_section_context"] = current_section
            if section_banners:
                grid["section_banners"] = section_banners
                _record_adapter(blk, self.name, {"section_banners": section_banners})
            if changed:
                ctx.audit_notes.append(
                    {
                        "adapter": self.name,
                        "source_key": blk.source_key,
                        "banners": len(banner_texts),
                        "sections": len(section_banners),
                    }
                )


class CompoundEnglishHeaderAdapter:
    """③ Promote tables whose header uses compound English TDS phrases."""

    name = "compound_en_tds_header"
    stage: Literal["A", "B"] = "A"

    def can_apply(self, ctx: TDSAdapterContext) -> bool:
        return any(getattr(b, "block_type", None) == "table" for b in ctx.blocks)

    def adapt(self, ctx: TDSAdapterContext) -> None:
        for blk in ctx.blocks:
            if getattr(blk, "block_type", None) != "table":
                continue
            grid = getattr(blk, "table_grid_json", None) or {}
            if grid.get("mineru_empty_table") or grid.get("has_valid_header"):
                continue
            rows = _table_rows(grid)
            if len(rows) < 2:
                continue
            banner_skip = set(grid.get("banner_row_indices") or [])
            hdr_idx = 0
            while hdr_idx < len(rows) and hdr_idx in banner_skip:
                hdr_idx += 1
            if hdr_idx >= len(rows):
                continue
            texts = _row_texts(rows[hdr_idx])
            if not _is_compound_header_row(texts):
                continue
            # If blacklisted (e.g. Fortron T4 'Test specimen production'), only record detection
            if grid.get("non_property_table"):
                _record_adapter(blk, self.name, {"compound_header_detected": True})
                continue
            grid["has_valid_header"] = True
            grid["header_row_count"] = hdr_idx + 1
            grid["header_inferred_by"] = self.name
            _restamp_col_headers(grid, texts, hdr_idx + 1)
            _record_adapter(
                blk,
                self.name,
                {"header_inferred_by": self.name, "header_row_idx": hdr_idx},
            )
            ctx.audit_notes.append(
                {"adapter": self.name, "source_key": blk.source_key, "header_row_idx": hdr_idx}
            )


class CampusSchemaInferenceAdapter:
    """④ Infer CAMPUS 3/4/5-col schemas & annotate dry/cond slash and No-Break values."""

    name = "campus_schema_inference"
    stage: Literal["A", "B"] = "A"

    def can_apply(self, ctx: TDSAdapterContext) -> bool:
        return any(
            getattr(b, "block_type", None) == "table" and not _is_non_property(b)
            for b in ctx.blocks
        )

    def adapt(self, ctx: TDSAdapterContext) -> None:
        for blk in ctx.blocks:
            if getattr(blk, "block_type", None) != "table" or _is_non_property(blk):
                continue
            grid = getattr(blk, "table_grid_json", None) or {}
            rows = _table_rows(grid)
            if not rows:
                continue
            num_cols = int(grid.get("num_cols") or len(rows[0]))

            # 1) Annotate dry/cond slash dual-values & qualitative No-Break across all property tables
            dual_hits: list[dict[str, Any]] = []
            nb_hits: list[dict[str, Any]] = []
            dry_cond_banners: list[int] = []
            for r_idx, row in enumerate(rows):
                if _is_dry_cond_sub_banner(row):
                    dry_cond_banners.append(r_idx)
                    continue
                row_prop = _collapse(row[0].get("text")) if row else ""
                row_has_dry_cond_state = any(
                    re.fullmatch(r"(?i)dry\s+cond\.?", _collapse(c.get("text"))) for c in row
                )
                for c_idx, cell in enumerate(row):
                    text = _collapse(cell.get("text"))
                    if not text:
                        continue
                    dual = _parse_dual_slash(text)
                    if dual is not None:
                        cell["dual_state"] = dual
                        dual_hits.append(
                            {"row_idx": r_idx, "col_idx": c_idx, "property": row_prop, **dual}
                        )
                    elif row_has_dry_cond_state:
                        m_pair = _TWO_NUMS_SPACE_RE.fullmatch(text)
                        if m_pair is not None:
                            d_val, c_val = m_pair.group(1).strip(), m_pair.group(2).strip()
                            pair_info = {
                                "raw": text,
                                "dry": d_val,
                                "cond": c_val,
                                "is_ocr_suspect": False,
                            }
                            cell["dual_state"] = pair_info
                            dual_hits.append(
                                {
                                    "row_idx": r_idx,
                                    "col_idx": c_idx,
                                    "property": row_prop,
                                    **pair_info,
                                }
                            )
                    if _NO_BREAK_RE.fullmatch(text):
                        cell["qualitative_value"] = "NO_BREAK"
                        nb_hits.append(
                            {
                                "row_idx": r_idx,
                                "col_idx": c_idx,
                                "property": row_prop,
                                "raw": text,
                                "canonical": "NO_BREAK",
                            }
                        )
            if dual_hits:
                grid["dual_state_slash_values"] = dual_hits
                _record_adapter(
                    blk, self.name, {"dual_state_slash_count": len(dual_hits)}
                )
            if nb_hits:
                grid["qualitative_no_break"] = nb_hits
                _record_adapter(
                    blk, self.name, {"qualitative_no_break_count": len(nb_hits)}
                )
            if dry_cond_banners:
                grid["dry_cond_banner_rows"] = dry_cond_banners

            # 2) Schema inference only for headerless 3/4/5-col tables
            if grid.get("has_valid_header") or num_cols not in (3, 4, 5):
                continue

            banner_skip = set(grid.get("banner_row_indices") or []) | set(dry_cond_banners)
            data_rows = [
                row
                for r_idx, row in enumerate(rows)
                if r_idx not in banner_skip and _is_full_width_banner(row) is None
            ]
            if not data_rows:
                continue

            roles = self._infer_campus_roles(data_rows, num_cols, has_dual=bool(dual_hits))
            if roles is None:
                continue

            first_data_idx = 0
            while first_data_idx < len(rows) and first_data_idx in banner_skip:
                first_data_idx += 1
            grid["has_valid_header"] = True
            grid["header_row_count"] = first_data_idx
            grid["header_inferred_by"] = "campus_schema"
            grid["synthetic_col_headers"] = roles
            _restamp_col_headers(grid, roles, first_data_idx, skip_rows=banner_skip)
            _record_adapter(
                blk,
                self.name,
                {
                    "header_inferred_by": "campus_schema",
                    "synthetic_col_headers": roles,
                },
            )
            ctx.audit_notes.append(
                {
                    "adapter": self.name,
                    "source_key": blk.source_key,
                    "roles": roles,
                }
            )

    @staticmethod
    def _infer_campus_roles(
        rows: list[list[dict[str, Any]]],
        num_cols: int,
        *,
        has_dual: bool,
    ) -> list[str] | None:
        total = len(rows)
        if total == 0:
            return None
        min_std = max(1, int(total * 0.30))

        def _col_std_count(col: int) -> int:
            return sum(
                1 for r in rows if col < len(r) and _is_standard_like(r[col].get("text", ""))
            )

        def _col_unit_count(col: int) -> int:
            return sum(
                1
                for r in rows
                if col < len(r)
                and (_is_unit_cell(_collapse(r[col].get("text"))) or _collapse(r[col].get("text")).lower() == "class")
            )

        def _col_prop_count(col: int) -> int:
            return sum(
                1
                for r in rows
                if col < len(r)
                and len(_collapse(r[col].get("text"))) >= 2
                and sum(ch.isalpha() for ch in _collapse(r[col].get("text"))) >= 2
            )

        if _col_prop_count(0) < max(1, int(total * 0.40)):
            return None

        if num_cols == 3:
            if _col_std_count(2) >= min_std:
                val_role = "Value (dry/cond.)" if has_dual else "Value [Unit]"
                return ["Property", val_role, "Test Standard"]
            return None

        if num_cols == 4:
            if _col_std_count(3) < min_std:
                return None
            # Check split Value | Unit vs merged duplicated col1==col2
            unit_c2 = _col_unit_count(2)
            dup_c1_c2 = sum(
                1
                for r in rows
                if len(r) >= 3
                and _collapse(r[1].get("text"))
                and _collapse(r[1].get("text")) == _collapse(r[2].get("text"))
            )
            if dup_c1_c2 > unit_c2 and dup_c1_c2 >= max(1, int(total * 0.30)):
                val_role = "Value (dry/cond.)" if has_dual else "Value [Unit]"
                return ["Property", val_role, val_role, "Test Standard"]
            val_role = "Value (dry/cond.)" if has_dual else "Value"
            return ["Property", val_role, "Unit", "Test Standard"]

        if num_cols == 5:
            # Victrex/ISO continuation: Property | Conditions | Test Method | Units | Value
            if _col_std_count(2) >= min_std and _col_unit_count(3) >= 1:
                return ["Property", "Conditions", "Test Method", "Units", "Typical Value"]
            return None

        return None


class ConcatenatedValueGuardAdapter:
    """⑤ Flag suspected MinerU concatenated parallel/normal or SI-US values."""

    name = "concatenated_value_guard"
    stage: Literal["A", "B"] = "A"

    def can_apply(self, ctx: TDSAdapterContext) -> bool:
        return any(
            getattr(b, "block_type", None) == "table" and not _is_non_property(b)
            for b in ctx.blocks
        )

    def adapt(self, ctx: TDSAdapterContext) -> None:
        for blk in ctx.blocks:
            if getattr(blk, "block_type", None) != "table" or _is_non_property(blk):
                continue
            grid = getattr(blk, "table_grid_json", None) or {}
            rows = _table_rows(grid)
            hits: list[dict[str, Any]] = []
            for r_idx, row in enumerate(rows):
                texts = _row_texts(row)
                prop = texts[0] if texts else ""
                has_pair_label = any(_PAIR_LABEL_RE.search(t) for t in texts)
                for c_idx, cell in enumerate(row):
                    val = _collapse(cell.get("text"))
                    if not val or _is_standard_like(val):
                        continue
                    pattern: str | None = None
                    if _SI_US_PAREN_CONCAT_RE.search(val):
                        pattern = "si_us_paren_concat"
                    elif _TEMP_SI_US_CONCAT_RE.search(val):
                        pattern = "temp_si_us_concat"
                    elif _DOUBLE_DECIMAL_CONCAT_RE.search(val):
                        pattern = "double_decimal_concat"
                    elif has_pair_label and c_idx == len(row) - 1 and _PURE_DIGITS_RE.fullmatch(val):
                        # e.g. Grilamid L25 T3: '3535', '66', '8070', '850900', '2025', '1010'
                        half = len(val) // 2
                        is_doubled = len(val) % 2 == 0 and val[:half] == val[half:]
                        if is_doubled or len(val) >= 4:
                            pattern = "parallel_normal_digit_concat"
                    if pattern is not None:
                        cell["suspected_concatenated"] = True
                        hits.append(
                            {
                                "row_idx": r_idx,
                                "col_idx": c_idx,
                                "raw": val,
                                "pattern": pattern,
                                "property": prop,
                                "hint": "manual_split_required_before_approve",
                            }
                        )
            if hits:
                grid["suspected_concatenated_values"] = hits
                _record_adapter(
                    blk,
                    self.name,
                    {"suspected_concatenated_values": hits},
                )
                ctx.audit_notes.append(
                    {"adapter": self.name, "source_key": blk.source_key, "hits": len(hits)}
                )


# ---------------------------------------------------------------------------
# Stage B Adapters
# ---------------------------------------------------------------------------


def _campus_role_skeleton(roles: Sequence[str] | None) -> tuple[str, ...]:
    if not roles:
        return ()
    out: list[str] = []
    for role in roles:
        norm = _collapse(role).casefold()
        if norm.startswith("value"):
            out.append("value")
        else:
            out.append(norm)
    return tuple(out)


class ControlledContinuationMergeAdapter:
    """⑥ Same-page equal-column continuation merge & cross-page running-header bypass."""

    name = "controlled_continuation_merge"
    stage: Literal["B"] = "B"

    def can_apply(self, ctx: TDSAdapterContext) -> bool:
        return sum(1 for b in ctx.blocks if getattr(b, "block_type", None) == "table") >= 2

    def adapt(self, ctx: TDSAdapterContext) -> None:
        blocks = ctx.blocks
        # Collect headings that repeat across pages (running headers)
        heading_pages: dict[str, set[int]] = {}
        for blk in blocks:
            if getattr(blk, "block_type", None) == "heading":
                htext = _collapse(getattr(blk, "content_text", "")).casefold()
                if htext:
                    heading_pages.setdefault(htext, set()).add(int(getattr(blk, "page_no", 1)))

        result: list[Any] = []
        idx = 0
        total = len(blocks)
        while idx < total:
            current = blocks[idx]
            idx += 1
            if getattr(current, "block_type", None) != "table" or _is_non_property(current):
                result.append(current)
                continue
            carried: list[Any] = []
            while idx < total:
                scan = idx
                between: list[Any] = []
                while scan < total and getattr(blocks[scan], "block_type", None) != "table":
                    between.append(blocks[scan])
                    scan += 1
                if scan >= total:
                    break
                nxt = blocks[scan]
                decision = self._decide(current, nxt, between, heading_pages)
                if decision is None:
                    break
                reason, cross_page, bypassed, section_label = decision
                _merge_tds_pair_preserve_html(
                    current,
                    nxt,
                    reason=reason,
                    cross_page=cross_page,
                    bypassed_headers=bypassed,
                    section_label=section_label,
                )
                ctx.audit_notes.append(
                    {
                        "adapter": self.name,
                        "parent": current.source_key,
                        "child": nxt.source_key,
                        "reason": reason,
                    }
                )
                carried.extend(between)
                idx = scan + 1
            result.append(current)
            result.extend(carried)
        ctx.blocks[:] = result

    @staticmethod
    def _decide(
        prev: Any,
        nxt: Any,
        between: list[Any],
        heading_pages: dict[str, set[int]],
    ) -> tuple[str, bool, list[str], str | None] | None:
        if _is_non_property(prev) or _is_non_property(nxt):
            return None
        p_grid = getattr(prev, "table_grid_json", None) or {}
        n_grid = getattr(nxt, "table_grid_json", None) or {}
        p_cols = int(p_grid.get("num_cols") or 0)
        n_cols = int(n_grid.get("num_cols") or 0)
        if p_cols < 3 or p_cols != n_cols:
            return None
        if not p_grid.get("has_valid_header"):
            return None

        p_last = _last_page(prev)
        n_first = _first_page(nxt)
        n_cap = _collapse(getattr(nxt, "caption", ""))

        # Rule (a): Same-page equal-column continuation
        if p_last == n_first:
            n_inferred = n_grid.get("header_inferred_by")
            if n_grid.get("has_valid_header") and not (
                n_inferred == "campus_schema"
                and p_grid.get("header_inferred_by") != "campus_schema"
            ):
                return None
            if n_cap and not _SECTION_CAPTION_RE.fullmatch(n_cap):
                return None
            # Do not merge a child table that opens its own distinct top-level banner (e.g. cured neat vs reinforced)
            if n_grid.get("stripped_banner_rows") and not _SECTION_CAPTION_RE.fullmatch(
                _collapse(n_grid["stripped_banner_rows"][0].get("text"))
            ):
                return None
            for blk in between:
                btype = getattr(blk, "block_type", None)
                if btype == "footnote":
                    continue
                btext = _collapse(getattr(blk, "content_text", ""))
                if not btext:
                    continue
                if btype == "heading" and _SECTION_CAPTION_RE.fullmatch(btext):
                    continue
                return None
            return ("same_page_equal_col_continuation", False, [], n_cap or None)

        # Rule (b): Cross-page running-header HEAD bypass
        if n_first == p_last + 1:
            n_inferred = n_grid.get("header_inferred_by")
            if n_grid.get("has_valid_header") and n_inferred != "campus_schema":
                return None
            if (
                n_inferred == "campus_schema"
                and p_grid.get("header_inferred_by") == "campus_schema"
                and _campus_role_skeleton(p_grid.get("synthetic_col_headers"))
                != _campus_role_skeleton(n_grid.get("synthetic_col_headers"))
            ):
                return None
            if n_cap and _TABLE_NUMBER_RE.search(n_cap) and not _CONTINUATION_RE.search(n_cap):
                return None
            if n_cap and not (
                _SECTION_CAPTION_RE.fullmatch(n_cap)
                or _RUNNING_HEADER_HINT_RE.search(n_cap)
                or _CONTINUATION_RE.search(n_cap)
            ):
                return None
            bypassed: list[str] = []
            for blk in between:
                btype = getattr(blk, "block_type", None)
                if btype == "footnote":
                    continue
                btext = _collapse(getattr(blk, "content_text", ""))
                if not btext:
                    continue
                if btype == "heading":
                    repeats = len(heading_pages.get(btext.casefold(), set())) >= 2
                    is_running_hint = (
                        len(btext) <= 80 and _RUNNING_HEADER_HINT_RE.search(btext) is not None
                    )
                    if repeats or is_running_hint:
                        bypassed.append(btext)
                        continue
                return None
            if not bypassed:
                # Plain cross-page continuation without running headers is handled by table_merge.py
                return None
            return (
                "tds_cross_page_running_header_bypass",
                True,
                bypassed,
                n_cap if (n_cap and _SECTION_CAPTION_RE.fullmatch(n_cap)) else None,
            )

        return None


def _is_pure_cure_schedule_row(texts: Sequence[str], parent_first_cell: str) -> str | None:
    """Return cure schedule text ONLY if ``texts`` holds no separate property measurement."""

    parent_cf = _collapse(parent_first_cell).casefold()
    remaining: list[str] = []
    for idx, t in enumerate(texts):
        cleaned = _collapse(t)
        if not cleaned:
            continue
        if idx == 0 and parent_cf and cleaned.casefold() == parent_cf:
            continue
        remaining.append(cleaned)
    if len(remaining) != 1:
        return None
    candidate = remaining[0]
    if _CURE_SCHEDULE_RE.fullmatch(candidate):
        return candidate
    stripped = _collapse(_CURE_PREFIX_RE.sub("", candidate))
    if _CURE_SCHEDULE_RE.fullmatch(stripped):
        return stripped
    return None


class AdhesiveMixCureScopeAdapter:
    """⑦ Bind two-component adhesive MixRatio and row-level ``Cure:`` context."""

    name = "adhesive_mix_cure_scope"
    stage: Literal["A", "B"] = "B"

    def can_apply(self, ctx: TDSAdapterContext) -> bool:
        return any(
            getattr(b, "block_type", None) == "table" and not _is_non_property(b)
            for b in ctx.blocks
        )

    def adapt(self, ctx: TDSAdapterContext) -> None:
        mix_info = self._extract_doc_mix_ratio(ctx.blocks)
        explicit_cure_table_re = re.compile(
            r"(?i)(?:\bcure\s*:|\bcured\s*:|\btypical\s+cure\b|\bcure\s+cycles?\b|\bproperties\s+of\s+the\s+cured\b)"
        )
        for blk in ctx.blocks:
            if getattr(blk, "block_type", None) != "table" or _is_non_property(blk):
                continue
            grid = getattr(blk, "table_grid_json", None) or {}
            rows = _table_rows(grid)
            if not rows:
                continue
            caption_txt = _collapse(getattr(blk, "caption", ""))
            table_probe = " | ".join(
                filter(None, [caption_txt, *(" ".join(_row_texts(r)) for r in rows)])
            )
            has_explicit_cure = explicit_cure_table_re.search(table_probe) is not None
            if not has_explicit_cure:
                continue

            header_count = int(grid.get("header_row_count") or 0)
            banner_skip = set(grid.get("banner_row_indices") or [])
            is_cured_table = bool(
                re.search(r"(?i)\bproperties\s+of\s+the\s+cured\b", table_probe)
            )
            current_cure: str | None = None
            row_contexts: list[dict[str, Any]] = []
            for r_idx, row in enumerate(rows):
                if r_idx < header_count or r_idx in banner_skip:
                    continue
                if _is_full_width_banner(row) is not None:
                    continue
                texts = _row_texts(row)
                if not any(texts):
                    continue
                # Case 1: explicit "Cure:" marker row
                cure_col = next(
                    (i for i, t in enumerate(texts) if _CURE_LABEL_RE.fullmatch(t)),
                    None,
                )
                if cure_col is not None:
                    inline_sched = next(
                        (
                            t
                            for i, t in enumerate(texts)
                            if i != cure_col and _CURE_SCHEDULE_RE.search(t)
                        ),
                        None,
                    )
                    if inline_sched:
                        current_cure = _collapse(_CURE_PREFIX_RE.sub("", inline_sched))
                        continue
                    # Look ahead one row ONLY if it is a pure cure-schedule row (e.g. LY556/XB3473 T5 R8->R9)
                    if r_idx + 1 < len(rows):
                        nxt_texts = _row_texts(rows[r_idx + 1])
                        pure_sched = _is_pure_cure_schedule_row(
                            nxt_texts, texts[0] if texts else ""
                        )
                        if pure_sched is not None:
                            current_cure = pure_sched
                    continue

                # Case 2: row itself specifies a cure schedule in a condition cell
                row_sched = next(
                    (t for t in texts if _CURE_SCHEDULE_RE.fullmatch(_collapse(t))),
                    None,
                )
                row_cure = _collapse(row_sched) if row_sched is not None else current_cure

                if row_cure or (is_cured_table and mix_info):
                    ctx_obj: dict[str, Any] = {"adapter": self.name}
                    if mix_info:
                        ctx_obj.update(mix_info)
                    if row_cure:
                        ctx_obj["cure_schedule"] = row_cure
                    for cell in row:
                        cell["row_condition_context"] = dict(ctx_obj)
                    row_contexts.append({"row_idx": r_idx, **ctx_obj})

            if row_contexts:
                grid["row_condition_contexts"] = row_contexts
                _record_adapter(
                    blk,
                    self.name,
                    {
                        "adhesive_context": {
                            "mix_ratio": mix_info,
                            "bound_rows": len(row_contexts),
                        }
                    },
                )
                ctx.audit_notes.append(
                    {
                        "adapter": self.name,
                        "source_key": blk.source_key,
                        "bound_rows": len(row_contexts),
                    }
                )

    @staticmethod
    def _extract_doc_mix_ratio(blocks: Sequence[Any]) -> dict[str, Any] | None:
        for blk in blocks:
            if getattr(blk, "block_type", None) != "table":
                continue
            grid = getattr(blk, "table_grid_json", None) or {}
            rows = _table_rows(grid)
            if not rows:
                continue
            all_text = " ".join(" ".join(_row_texts(r)) for r in rows[:4])
            if not (_MIX_RATIO_RE.search(all_text) or _PARTS_WEIGHT_RE.search(all_text)):
                continue
            wt_col: int | None = None
            vol_col: int | None = None
            comp_col: int | None = None
            hdr_row_idx: int | None = None
            for r_idx, row in enumerate(rows):
                texts = _row_texts(row)
                for c_idx, t in enumerate(texts):
                    if _PARTS_WEIGHT_RE.search(t):
                        wt_col = c_idx
                        hdr_row_idx = r_idx
                    elif _PARTS_VOLUME_RE.search(t):
                        vol_col = c_idx
                        hdr_row_idx = r_idx
                    elif t.casefold() in {"components", "component"}:
                        comp_col = c_idx
                if hdr_row_idx is not None:
                    break
            if hdr_row_idx is None:
                continue
            if comp_col is None:
                comp_col = 0 if wt_col != 0 else 1
            components: list[dict[str, Any]] = []
            wt_vals: list[str] = []
            vol_vals: list[str] = []
            for row in rows[hdr_row_idx + 1 :]:
                texts = _row_texts(row)
                comp_name = texts[comp_col] if comp_col < len(texts) else ""
                wt = texts[wt_col] if (wt_col is not None and wt_col < len(texts)) else ""
                vol = texts[vol_col] if (vol_col is not None and vol_col < len(texts)) else ""
                if not comp_name or not (wt or vol):
                    continue
                if not (
                    re.fullmatch(r"\d+(?:[.,]\d+)?", wt)
                    or re.fullmatch(r"\d+(?:[.,]\d+)?", vol)
                ):
                    continue
                entry: dict[str, Any] = {"component": comp_name}
                if wt:
                    entry["parts_by_weight"] = wt
                    wt_vals.append(wt)
                if vol:
                    entry["parts_by_volume"] = vol
                    vol_vals.append(vol)
                components.append(entry)
            if components:
                info: dict[str, Any] = {"mix_components": components}
                if len(wt_vals) >= 2:
                    info["mix_ratio_by_weight"] = ":".join(wt_vals)
                if len(vol_vals) >= 2:
                    info["mix_ratio_by_volume"] = ":".join(vol_vals)
                return info
        return None


# ---------------------------------------------------------------------------
# Default adapter registries & runners
# ---------------------------------------------------------------------------


def default_stage_a_adapters() -> tuple[TDSLayoutAdapter, ...]:
    """Ordered Stage A adapters."""

    return (
        EmptyAndBlacklistTableAdapter(),
        ColspanBannerAdapter(),
        CompoundEnglishHeaderAdapter(),
        CampusSchemaInferenceAdapter(),
        ConcatenatedValueGuardAdapter(),
    )


def default_stage_b_adapters() -> tuple[TDSLayoutAdapter, ...]:
    """Ordered Stage B adapters."""

    return (
        ControlledContinuationMergeAdapter(),
        AdhesiveMixCureScopeAdapter(),
    )


def apply_tds_stage_a(
    blocks: list[Any],
    *,
    doc_id: str = "",
    doc_type: str = "TDS",
    adapters: Sequence[TDSLayoutAdapter] | None = None,
) -> list[dict[str, Any]]:
    """Run Stage A TDS adapters in place. No-op unless ``doc_type == 'TDS'``."""

    if doc_type != "TDS":
        return []
    ctx = TDSAdapterContext(blocks=blocks, doc_id=doc_id, doc_type=doc_type)
    for adapter in adapters if adapters is not None else default_stage_a_adapters():
        if adapter.stage == "A" and adapter.can_apply(ctx):
            adapter.adapt(ctx)
    return ctx.audit_notes


def apply_tds_stage_b(
    blocks: list[Any],
    *,
    doc_id: str = "",
    doc_type: str = "TDS",
    enable_headerless_table_merge: bool = False,
    adapters: Sequence[TDSLayoutAdapter] | None = None,
) -> list[Any]:
    """Run Stage B TDS adapters and return the updated block list.

    No-op unless ``doc_type == 'TDS'``.
    """

    if doc_type != "TDS":
        return blocks
    ctx = TDSAdapterContext(
        blocks=blocks,
        doc_id=doc_id,
        doc_type=doc_type,
        enable_headerless_table_merge=enable_headerless_table_merge,
    )
    for adapter in adapters if adapters is not None else default_stage_b_adapters():
        if adapter.stage == "B" and adapter.can_apply(ctx):
            adapter.adapt(ctx)
    return ctx.blocks


# ---------------------------------------------------------------------------
# Plaintext KV helper (e.g. Araldite 2014/1)
# ---------------------------------------------------------------------------


def extract_tds_plaintext_kv_tables(
    blocks: Sequence[Any],
    *,
    doc_id: str = "",
    doc_type: str = "TDS",
) -> list[dict[str, Any]]:
    """Extract structured virtual KV table grids from un-tabled TDS text blocks.

    Strictly gated on ``doc_type == 'TDS'``. Does NOT mutate any input block or
    its ``block_id``.
    """

    if doc_type != "TDS":
        return []

    kv_rows: list[dict[str, Any]] = []
    source_ids: list[str] = []
    active_cure: str | None = None
    first_page: int | None = None

    idx = 0
    total = len(blocks)
    while idx < total:
        blk = blocks[idx]
        if getattr(blk, "block_type", None) not in {"text", "heading"}:
            idx += 1
            continue
        text = _collapse(getattr(blk, "content_text", ""))
        if not text:
            idx += 1
            continue

        # Update active cure schedule when a Cure/Cured context line appears;
        # reset on section boundaries (headings without cure, Storage/Packaging/Handling/Safety).
        cure_match = _CURE_SCHEDULE_RE.search(text)
        if cure_match and re.search(r"(?i)\bcure[sd]?\b", text):
            active_cure = _collapse(cure_match.group(0))
        elif getattr(blk, "block_type", None) == "heading" or _KV_NON_CURE_SECTION_RE.search(text):
            active_cure = None

        # Pattern B: inline "Label: Value Unit" in the same block
        if ":" in text and not text.rstrip().endswith(":"):
            m_prop = _KV_PROPERTY_LABEL_RE.match(text)
            if m_prop is not None:
                after = text[text.find(":") + 1 :]
                matches = list(_KV_VALUE_UNIT_RE.finditer(after))
                if matches:
                    std_m = _KV_STD_INLINE_RE.search(text)
                    blk_id = str(
                        getattr(blk, "block_id", "") or getattr(blk, "source_key", "")
                    )
                    label_txt = _collapse(m_prop.group("prop"))
                    for m_val in matches:
                        row = _build_kv_row(
                            prop=m_prop.group("prop"),
                            m_val=m_val,
                            standard=std_m.group(1).strip() if std_m else "",
                            cure_schedule=active_cure,
                            page_no=int(getattr(blk, "page_no", 1)),
                            source_key=blk_id,
                            value_block_id=blk_id,
                            label_block_id=blk_id,
                            label_text=label_txt,
                        )
                        kv_rows.append(row)
                    _add_unique(source_ids, blk_id)
                    if first_page is None:
                        first_page = int(getattr(blk, "page_no", 1))
                    idx += 1
                    continue

        # Pattern A: short property label block followed immediately by value block
        m_prop = _KV_PROPERTY_LABEL_RE.match(text)
        if m_prop is not None and len(text) <= 96 and idx + 1 < total:
            look = idx + 1
            if look < total and getattr(blocks[look], "block_type", None) == "text":
                val_blk = blocks[look]
                val_text = _collapse(getattr(val_blk, "content_text", ""))
                # Do not treat a Cure/note/condition sentence as a property measurement
                if re.search(
                    r"(?i)(?:^\s*(?:cure[sd]?\b|unless\s+otherwise|\(\d+/\d+,\s*din)|^\s*test\s*:)",
                    val_text,
                ):
                    idx += 1
                    continue
                matches = list(_KV_VALUE_UNIT_RE.finditer(val_text))
                if matches and len(val_text) <= 180:
                    std_m = _KV_STD_INLINE_RE.search(text)
                    src_key = str(
                        getattr(blk, "block_id", "") or getattr(blk, "source_key", "")
                    )
                    val_key = str(
                        getattr(val_blk, "block_id", "") or getattr(val_blk, "source_key", "")
                    )
                    for m_val in matches:
                        kv_rows.append(
                            _build_kv_row(
                                prop=m_prop.group("prop"),
                                m_val=m_val,
                                standard=std_m.group(1).strip() if std_m else "",
                                cure_schedule=active_cure,
                                page_no=int(getattr(val_blk, "page_no", 1)),
                                source_key=f"{src_key}+{val_key}",
                                value_block_id=val_key,
                                label_block_id=src_key,
                                label_text=text,
                            )
                        )
                    _add_unique(source_ids, src_key)
                    _add_unique(source_ids, val_key)
                    if first_page is None:
                        first_page = int(getattr(blk, "page_no", 1))
                    idx = look + 1
                    continue

        idx += 1

    if not kv_rows:
        return []

    headers = ["Property", "Condition", "Standard", "Value", "Unit"]
    cells: list[list[dict[str, Any]]] = [
        [
            {"text": h, "row_headers": [], "col_headers": [h], "footnote_markers": []}
            for h in headers
        ]
    ]
    for row in kv_rows:
        cond = row["condition"] or (f"Cure: {row['cure_schedule']}" if row["cure_schedule"] else "")
        vals = [row["property"], cond, row["standard"], row["value"], row["unit"]]
        cells.append(
            [
                {
                    "text": v,
                    "row_headers": [row["property"]] if ci > 0 else [],
                    "col_headers": [headers[ci]],
                    "footnote_markers": [],
                }
                for ci, v in enumerate(vals)
            ]
        )

    return [
        {
            "doc_id": doc_id,
            "page_no": first_page or 1,
            "virtual": True,
            "adapter": "plaintext_kv",
            "source_block_ids": source_ids,
            "rows": kv_rows,
            "table_grid_json": {
                "has_valid_header": True,
                "header_row_count": 1,
                "header_inferred_by": "plaintext_kv",
                "num_rows": len(cells),
                "num_cols": len(headers),
                "cells": cells,
                "footnote_map": {},
            },
        }
    ]


def _build_kv_row(
    *,
    prop: str,
    m_val: re.Match[str],
    standard: str,
    cure_schedule: str | None,
    page_no: int,
    source_key: str,
    value_block_id: str = "",
    label_block_id: str = "",
    label_text: str = "",
) -> dict[str, Any]:
    val_primary = (m_val.group("val2") or m_val.group("val1") or "").strip()
    unit_primary = (m_val.group("unit2") or m_val.group("unit1") or "").strip()
    return {
        "property": _collapse(prop),
        "condition": _collapse(m_val.group("temp") or ""),
        "standard": standard,
        "value": val_primary,
        "unit": unit_primary,
        "raw_value": _collapse(m_val.group(0)),
        "cure_schedule": cure_schedule,
        "page_no": page_no,
        "source_key": source_key,
        "value_block_id": value_block_id,
        "label_block_id": label_block_id,
        "label_text": label_text or _collapse(prop),
    }


def _add_unique(bucket: list[str], item: str) -> None:
    if item and item not in bucket:
        bucket.append(item)
