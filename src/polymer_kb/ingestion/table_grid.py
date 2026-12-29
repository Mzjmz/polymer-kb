"""Two-dimensional table grids and page-local footnote binding.

PRD §3.2 / §4.1. ``has_valid_header`` is true only for a non-empty ``<thead>``
whose first row is not a data row, a ``<th>`` header row that is not a data
row, or a first row that contains header words and is not a property / standard
plus a measured value plus a unit. ``Tensile Strength | ISO 527 | 185 | MPa``
is a data row. A column label written as ``Tensile Strength (MPa)`` or
``拉伸强度/MPa`` is a header cell when that row is not a data row. A ``*``
between operands (``E = F * L``, ``2 * 10^5``, ``Ohm*cm``, ``1.2*10^4``) is
multiplication, not a footnote marker.
"""

from __future__ import annotations

import html
import itertools
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

_EN_META_HEADERS = frozenset(
    {
        "property",
        "properties",
        "test method",
        "test methods",
        "standard",
        "standards",
        "method",
        "methods",
        "unit",
        "units",
        "value",
        "values",
        "typical",
        "typ",
        "min",
        "max",
        "nominal",
        "dam",
        "dry",
        "cond",
        "conditioned",
        "test condition",
        "test conditions",
        "parameter",
        "parameters",
        "item",
        "characteristic",
        "name",
        "material",
        "materials",
        "sample",
        "samples",
        "sample id",
        "sample code",
        "specimen",
        "specimens",
        "code",
        "id",
        "polymer",
        "matrix",
        "resin",
        "composite",
        "system",
        "formulation",
        "formulations",
        "grade",
        "grades",
        "composition",
        "component",
        "components",
        "ingredient",
        "additive",
        "filler",
        "content",
        "loading",
        "ratio",
        "wt%",
        "phr",
        "condition",
        "conditions",
        "temperature",
        "time",
        "thickness",
        "test",
        "result",
        "results",
        "rating",
        "remarks",
        "notes",
        "ref",
        "reference",
        "layer/component",
        "fragment type",
        "material composition",
    }
)
# Specific property/metric column titles are valid Row-0 headers, but they are
# NOT excluded from _is_property_like so pure data rows like
# "Tensile Strength | 185 | MPa" or "拉伸强度 | 185 | MPa" remain data rows.
_EN_PROPERTY_HEADERS = frozenset(
    {
        "ul-94",
        "ul94",
        "ul.94",
        "ul-94 rating",
        "ul94 rating",
        "loi",
        "tensile strength",
        "tensile modulus",
        "young's modulus",
        "flexural strength",
        "flexural modulus",
        "elongation at break",
        "impact strength",
        "notched impact",
        "izod",
        "charpy",
        "hdt",
        "tg",
        "tm",
        "tc",
        "td5%",
        "t5%",
        "t10%",
        "tmax",
        "char yield",
        "char residue",
        "phrr",
        "thr",
        "density",
        "viscosity",
        "mfr",
        "mfi",
        "conductivity",
    }
)
_EN_HEADERS = _EN_META_HEADERS | _EN_PROPERTY_HEADERS
_ZH_META_HEADERS = frozenset(
    {
        "属性",
        "性能",
        "力学性能",
        "热性能",
        "阻燃性能",
        "电性能",
        "项目",
        "测试方法",
        "标准",
        "单位",
        "典型值",
        "数值",
        "条件",
        "工艺",
        "工艺参数",
        "参数",
        "干态",
        "湿态",
        "名称",
        "样品",
        "试样",
        "编号",
        "样品编号",
        "试样编号",
        "配方",
        "组分",
        "组成",
        "成分",
        "含量",
        "添加量",
        "配比",
        "比例",
        "质量分数",
        "温度",
        "时间",
        "厚度",
        "牌号",
        "材料",
        "等级",
        "测试项目",
        "指标",
        "体系",
        "备注",
        "说明",
        "来源",
        "文献",
    }
)
_ZH_PROPERTY_HEADERS = frozenset(
    {
        "拉伸强度",
        "弯曲强度",
        "弯曲模量",
        "拉伸模量",
        "断裂伸长率",
        "冲击强度",
        "缺口冲击强度",
        "热变形温度",
        "玻璃化转变温度",
        "熔点",
        "残炭率",
        "极限氧指数",
        "阻燃等级",
        "密度",
        "熔体质量流动速率",
    }
)
_ZH_HEADERS = _ZH_META_HEADERS | _ZH_PROPERTY_HEADERS
_STUB_LABELS = frozenset(
    {
        "property",
        "properties",
        "parameter",
        "parameters",
        "item",
        "characteristic",
        "name",
        "test method",
        "test methods",
        "method",
        "methods",
        "standard",
        "standards",
        "unit",
        "units",
        "属性",
        "性能",
        "项目",
        "测试方法",
        "标准",
        "单位",
        "名称",
        "material",
        "materials",
        "sample",
        "samples",
        "specimen",
        "specimens",
        "formulation",
        "formulations",
        "grade",
        "grades",
        "layer/component",
        "fragment type",
        "样品",
        "试样",
        "配方",
        "牌号",
        "材料",
        "体系",
    }
)
_VALUE_LABELS = frozenset(
    {
        "value",
        "values",
        "typical",
        "typ",
        "min",
        "max",
        "nominal",
        "dam",
        "dry",
        "cond",
        "conditioned",
        "test condition",
        "test conditions",
        "典型值",
        "数值",
        "条件",
        "干态",
        "湿态",
    }
)
_UNIT_KEYS = frozenset(
    {
        "%",
        "wt%",
        "vol%",
        "°c",
        "℃",
        "degc",
        "mpa",
        "gpa",
        "kpa",
        "pa",
        "n",
        "kn",
        "n/mm2",
        "g/cm3",
        "g/cm³",
        "kg/m3",
        "kg/m³",
        "kj/m2",
        "kj/m²",
        "j/m",
        "ohm",
        "ω",
        "ohm*cm",
        "ω*cm",
        "mm",
        "cm",
        "um",
        "μm",
        "nm",
        "hz",
        "khz",
        "mhz",
        "ghz",
        "v",
        "kv",
        "g/10min",
        "h",
        "min",
        "sec",
        "s",
        "phr",
        "k",
        # OEM datasheet units (W20-S1)
        "e-6/k",
        "e-4/°c",
        "e-4/℃",
        "e-4/k",
        "e-5/k",
        "e-4",
        "kjm-2",
        "kj/m-2",
        "kjm^-2",
        "gcm-3",
        "g/cm-3",
        "gcm^-3",
        "wm-1k-1",
        "w/m*k",
        "w/mk",
        "w/(m*k)",
        "kvmm-1",
        "kv/mm",
        "kv/cm",
        "v/mil",
        "mv/m",
        "ohm.m",
        "ohm*m",
        "ω.m",
        "ω*m",
        "ohm/sq",
        "ω/sq",
        "[°c]",
        "[℃]",
        "[mpa]",
        "[gpa]",
        "[%]",
        "[kj/m2]",
        "[kv/mm]",
        "[mpas]",
        "[min]",
        "[h]",
        "[g]",
        "%o2",
        "%$o_{2}$",
        "%o_{2}",
        "psi",
        "ksi",
        "cp",
        "mpas",
        "mpa*s",
        "pa*s",
        "bar",
    }
)
_STANDARD_RE = re.compile(
    r"(?i)^\s*(?:ISO|ASTM|IEC|UL|DIN|EN|JIS|GB/T|GB)\b[\w\s./\-()]*\d[\w\s./\-()]*$"
)
_GRADE_CORE_RE = re.compile(
    r"(?i)^(?:[A-Z]{0,6}\d{2,}[A-Z][A-Z0-9]{0,12}|\d{2,}[A-Z][A-Z0-9]{1,12})$"
)
_GRADE_NUM_UNIT_RE = re.compile(
    r"(?i)^\d+(?:[.,]\d+)?\s*(?:"
    r"mpa|gpa|kpa|pa|psi|"
    r"hz|khz|mhz|ghz|"
    r"kj/m2|kj/m²|j/m|j/m2|j/m²|g/cm3|g/cm³|kg/m3|kg/m³|g/10\s*min|"
    r"kw/m2|kw/m²|mj/m2|mj/m²|s/m|s/cm|ohm\*cm|ohm·cm|ω·cm|"
    r"mm|cm|um|μm|nm|mg|kg|ml|"
    r"sec|min|hr|h|phr|"
    r"wt%|wt\.%|vol%|vol\.%|mol%|%|"
    r"degc|°c|℃|rpm|kv|mv|kn|kj"
    r")$"
)
_NUM_TOKEN = r"[+-]?\d+(?:[.,]\d+)?(?:\s*\*\s*10\s*\^?\s*[+-]?\d+)?"
_NUM_TAIL = (
    rf"(?:\s*(?:±|\\pm|\+/-)\s*\d+(?:[.,]\d+)?(?:\s*\*\s*10\s*\^?\s*[+-]?\d+)?|"
    rf"\s*[-–~]\s*{_NUM_TOKEN})?"
)
_NUMBER_RE = re.compile(
    rf"(?i)^\s*\$?\s*[<>≤≥~≈]?\s*{_NUM_TOKEN}{_NUM_TAIL}\s*\$?\s*$"
)
_NUMBER_UNIT_RE = re.compile(
    rf"(?i)^\s*\$?\s*[<>≤≥~≈]?\s*{_NUM_TOKEN}{_NUM_TAIL}\s*\$?\s*"
    r"([%°℃A-Za-zμΩ][%°℃A-Za-z0-9μΩ*/.\-^]*)\s*$"
)
# A star with an operand on both sides is multiplication or a unit product.
_PRODUCT_STAR_RE = re.compile(r"(?<=[0-9A-Za-z)\]])[ \t]*\*[ \t]*(?=[0-9A-Za-z(^\[\\])")
_CELL_MARKER_RE = re.compile(
    r"\[(\d{1,3}|[A-Za-z])\]|(?<![A-Za-z0-9(/·⋅*×])(\d{1,2}|[A-Za-z])\)|(\*{1,3})|([†‡§])|(#{1,2}(?!\d))"
)
_SUP_EXP_RE = re.compile(r"^[+-−–]?\d{1,3}$")
_SUP_SIGNED_EXP_RE = re.compile(r"^[+-−–]\d{1,3}$")
_SUP_UNIT_SIGNED_EXP_RE = re.compile(r"^[+-−–][1-4]$")
_SUP_UNIT_POS_EXP_RE = re.compile(r"^[2-4]$")
_SUP_SCI_MULT_BASE_RE = re.compile(r"(?:[×xX·*]\s*10|(?<=\d)[eE])\s*$")
_SUP_BARE_TEN_RE = re.compile(r"(?<![A-Za-z0-9])10\s*$")
_SUP_NON_SCI_PREFIX_RE = re.compile(
    r"(?i)\b(?:method|iso|astm|din|iec|jis|ul|gb|table|fig|figure|test|sample|run|grade|note|sec|section|step|group|class|type|part|no|item|col|row|spec|ref|eq|equation|example|condition)\.?\s+10\s*$"
)
_SUP_EULER_BASE_RE = re.compile(r"(?<![A-Za-z0-9])[eE]\s*$")
_SUP_DEG_FOLLOW_RE = re.compile(r"^(?:C|F)(?![A-Za-z])")
_SUP_UNIT_ANY_RE = re.compile(
    r"(?<![A-Za-z])(?:cm|mm|dm|km|μm|um|nm|in|ft|m|s|sec|min|h|hr|K|kg|g|mol|Pa|kPa|MPa|GPa|Hz|kHz|MHz|GHz|V|kV|A|W|J|kJ|N|Ω|ohm)\s*$"
)
_SUP_UNIT_POWER_RE = re.compile(
    r"(?<![A-Za-z])(?:cm|mm|dm|km|μm|um|nm|ft|sec|min|hr|kg|mol|m|s|h|K|g)\s*$"
)
_SUP_INCH_UNIT_RE = re.compile(
    r"(?:\A\s*|[/·⋅*×]|\d\s*|\b(?:[Ss][Qq]|[Cc][Uu]|[Ss]quare|[Cc]ubic)\.?\s+)in\s*$"
)
_SUP_NON_UNIT_PREFIX_RE = re.compile(
    r"(?i)\b(?:method|grade|type|group|class|note|table|condition|sample|spec|test|part|section|fig|figure)\s+[A-Za-z]\s*$"
)
_SUP_COMPOUND_UNIT_PAREN_RE = re.compile(r"\(([^()]{1,32})\)\s*$")
_SUP_UNIT_TOKEN_RE = re.compile(
    r"^(?:cm|mm|dm|km|μm|um|nm|m|in|ft|s|sec|min|h|hr|K|kg|g|mol|Pa|kPa|MPa|GPa|Hz|kHz|MHz|GHz|V|kV|A|W|J|kJ|N|Ω|ohm)$"
)
_NOTE_PREFIX_RE = re.compile(
    r"^\s*(?:(?:notes?|footnotes?)\s*[:：]|注\s*[:：])\s*",
    re.IGNORECASE,
)
_LEADING_MARKER_RE = re.compile(
    r"^\s*(?:<sup>\s*([^<]+?)\s*</sup>|"
    r"\[(\d{1,3}|[A-Za-z])\]|"
    r"[\(（](\d{1,2}|[A-Za-z])[\)）]|"
    r"(\d{1,2}|[A-Za-z])[\)）]|"
    r"(\d{1,2})[.:](?=\s|$)|"
    r"([A-Za-z]):(?=\s|$)|"
    r"([a-z])\.(?=\s|$)|"
    r"(\*{1,3}|#{1,2}(?!\d)|[†‡§]))"
)
_COMMA_LETTER_MARKERS_RE = re.compile(
    r"^([a-z](?:\s*[,，、]\s*[a-z])+)\s+(?=[A-Z0-9\u4e00-\u9fff℃°])"
)
_COMMA_LETTER_MARKERS_ANY_RE = re.compile(
    r"^([a-z](?:\s*[,，、]\s*[a-z])+)\s+(?=\S)"
)
_BARE_LETTER_MARKER_RE = re.compile(r"^([a-z])\s+(?=[A-Z0-9\u4e00-\u9fff℃°])")
_INLINE_SYMBOL_SPLIT_RE = re.compile(
    r"(?<=\s)(?=(?:\*{2,3}(?!\*)|#{1,2}(?![#\d])|[†‡§])(?:\s|\S))"
)
_INLINE_PAREN_SPLIT_RE = {
    "bracket": re.compile(r"(?<=\s)(?=\[(\d{1,3}|[A-Za-z])\])"),
    "wrapped": re.compile(r"(?<=\s)(?=[\(（](\d{1,2}|[A-Za-z])[\)）])"),
    "paren": re.compile(r"(?<=\s)(?=(\d{1,2}|[A-Za-z])[\)）](?=\s|\S))"),
}
_Y_EPS = 1.0
_LABEL_UNIT_PAREN_RE = re.compile(
    r"^(?P<label>.+?)\s*[\(（]\s*(?P<unit>[^()（）]+)\s*[\)）]\s*$"
)
_HEADER_UNIT_BODIES = frozenset(
    {
        "%",
        "s",
        "sec",
        "min",
        "h",
        "hr",
        "k",
        "mpa",
        "gpa",
        "kpa",
        "pa",
        "psi",
        "mm",
        "cm",
        "um",
        "nm",
        "m",
        "hz",
        "khz",
        "mhz",
        "ghz",
        "n",
        "kn",
        "j",
        "kj",
        "g",
        "mg",
        "kg",
        "degc",
        "c",
        "phr",
        "wt%",
        "vol%",
        "mol%",
        "ohm",
        "ω",
        "rpm",
        "kj/m2",
        "j/m",
        "j/m2",
        "g/cm3",
        "kg/m3",
        "g/10min",
        "s/m",
        "s/cm",
        "ohm·cm",
        "ohm*cm",
        "ω·cm",
        "ω*cm",
        "kw/m2",
        "mj/m2",
        "pa·s",
        "mpa·s",
        "pa*s",
        "mpa*s",
        "mm/min",
        "m/s",
        "k/min",
        "degc/min",
        "c/min",
        "w/mk",
        "w/m·k",
        "w/(m·k)",
        "kv/mm",
        "n/mm",
        "n/mm2",
        "kn/m",
        "g/mol",
        "kg/mol",
        "ppm/k",
        "ppm/degc",
        "ppm/c",
        "%rh",
        "v",
        "kv",
        "mv",
        "mg/g",
        "ml/g",
    }
)


@dataclass
class _RawCell:
    is_header: bool
    from_thead: bool
    rowspan: int
    colspan: int
    text: str = ""
    markers: list[str] = field(default_factory=list)


@dataclass
class _RawRow:
    from_thead: bool
    cells: list[_RawCell] = field(default_factory=list)


@dataclass
class _Placed:
    text: str
    markers: list[str]
    is_header: bool


@dataclass
class _PlacedRow:
    from_thead: bool
    cells: list[_Placed]


def empty_table_grid() -> dict[str, Any]:
    """A headerless grid with no cells."""

    return {
        "has_valid_header": False,
        "header_row_count": 0,
        "num_rows": 0,
        "num_cols": 0,
        "cells": [],
        "footnote_map": {},
    }


def extract_footnote_markers(text: str) -> list[str]:
    """Markers in ``text``, excluding multiplication and unit-product stars."""

    masked = _PRODUCT_STAR_RE.sub("×", text.replace("∗", "*"))
    found: list[str] = []
    for match in _CELL_MARKER_RE.finditer(masked):
        marker = next(group for group in match.groups() if group is not None)
        found.append(marker)
    return _dedupe(found)


def parse_table_html(html_text: str) -> dict[str, Any]:
    """Parse one HTML table into the PRD §3.2 ``table_grid_json`` object.

    ``rowspan`` and ``colspan`` are expanded. ``<sup>`` markers stay out of the
    cell text so ``185<sup>1</sup>`` remains ``185`` plus marker ``1``.
    ``footnote_map`` starts empty; :func:`bind_page_footnotes` fills it.
    """

    parser = _TableHTMLParser()
    parser.feed(html_text or "")
    parser.close()
    return _grid_from_raw_rows(parser.rows)


def bind_page_footnotes(tables: list[Any], footnotes: list[Any]) -> None:
    """Attach each footnote to the nearest table above it on the same page.

    A note that sits between table 1 and table 2 belongs to table 1. The
    table then keeps only markers that actually occur in its cells, so a
    neighboring table cannot inherit the note. Footnotes with
    ``forced_table_key`` stay on that table and are not reassigned.
    """

    spatial: list[Any] = []
    for note in footnotes:
        owner = _forced_owner(tables, note)
        if owner is not None:
            _try_link(owner, note)
        else:
            spatial.append(note)
    by_page: dict[int, list[Any]] = {}
    for table in tables:
        by_page.setdefault(_page_no(table), []).append(table)
    notes_by_page: dict[int, list[Any]] = {}
    for note in spatial:
        notes_by_page.setdefault(_page_no(note), []).append(note)
    for page, page_notes in notes_by_page.items():
        page_tables = by_page.get(page, [])
        ordered = sorted(page_notes, key=_note_sort_key)
        for note in ordered:
            owner = _spatial_table(page_tables, note)
            if owner is not None:
                _try_link(owner, note)


def render_table_html(grid: dict[str, Any]) -> str:
    """Rebuild a single ``<table>`` from a grid, header rows first."""

    header_count = int(grid.get("header_row_count") or 0)
    row_html: list[str] = []
    for index, row in enumerate(grid.get("cells") or []):
        tag = "th" if index < header_count else "td"
        body = "".join(f"<{tag}>{html.escape(cell.get('text') or '')}</{tag}>" for cell in row)
        row_html.append(f"<tr>{body}</tr>")
    if header_count:
        thead = "".join(row_html[:header_count])
        tbody = "".join(row_html[header_count:])
        return f"<table><thead>{thead}</thead><tbody>{tbody}</tbody></table>"
    return f"<table><tbody>{''.join(row_html)}</tbody></table>"


def render_table_text(grid: dict[str, Any]) -> str:
    """Plain-text rows used as ``content_text`` for a table block."""

    lines = []
    for row in grid.get("cells") or []:
        lines.append(" | ".join(cell.get("text") or "" for cell in row))
    return "\n".join(lines)


def merge_table_grids(parent: dict[str, Any], child: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Append ``child`` data rows onto ``parent`` and drop a repeated header.

    Column header stacks on the appended rows are restamped from ``parent``.
    The parent's ``has_valid_header`` is preserved. Returns the new grid and
    the number of child rows removed as a repeated header.
    """

    parent_cells = [_copy_row(row) for row in parent.get("cells") or []]
    child_cells = [_copy_row(row) for row in child.get("cells") or []]
    width = int(parent.get("num_cols") or 0)
    header_count = int(parent.get("header_row_count") or 0)
    header_rows = parent_cells[:header_count]
    dropped = _matching_prefix(header_rows, child_cells) if header_count else 0
    stacks = _column_stacks(header_rows, width)
    stub_cols = _stub_columns(stacks)
    appended = [
        _restamp_row(_pad_row(row, width), stacks, stub_cols) for row in child_cells[dropped:]
    ]
    cells = parent_cells + appended
    footnote_map = dict(parent.get("footnote_map") or {})
    for key, value in (child.get("footnote_map") or {}).items():
        footnote_map.setdefault(key, value)
    merged = {
        "has_valid_header": bool(parent.get("has_valid_header")),
        "header_row_count": header_count,
        "num_rows": len(cells),
        "num_cols": width,
        "cells": cells,
        "footnote_map": footnote_map,
    }
    return merged, dropped


def grid_markers(grid: dict[str, Any] | None) -> list[str]:
    """Footnote markers present on any cell, in first-seen order."""

    found: list[str] = []
    for row in () if not grid else grid.get("cells") or []:
        for cell in row:
            found.extend(cell.get("footnote_markers") or [])
    return _dedupe([str(item) for item in found if str(item)])


class _TableHTMLParser(HTMLParser):
    """Collect rows from the first ``<table>`` in a fragment."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[_RawRow] = []
        self._table_depth = 0
        self._in_thead = False
        self._row: _RawRow | None = None
        self._cell: _RawCell | None = None
        self._text: list[str] = []
        self._sup: list[str] = []
        self._markers: list[str] = []
        self._in_sup = False
        self._pending_deg: str | None = None
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._table_depth += 1
            return
        if self._table_depth != 1 or self._skip_depth:
            if tag in {"script", "style"}:
                self._skip_depth += 1
            return
        if tag in {"script", "style"}:
            self._skip_depth += 1
            return
        if tag == "thead":
            self._in_thead = True
            return
        if tag == "tr":
            self._finish_cell()
            self._finish_row()
            self._row = _RawRow(from_thead=self._in_thead)
            return
        if tag in {"td", "th"}:
            self._finish_cell()
            if self._row is None:
                self._row = _RawRow(from_thead=self._in_thead)
            self._cell = _RawCell(
                is_header=tag == "th",
                from_thead=self._in_thead,
                rowspan=_span(attrs, "rowspan"),
                colspan=_span(attrs, "colspan"),
            )
            return
        if tag == "sup" and self._cell is not None:
            self._flush_pending_deg()
            self._in_sup = True
            self._sup = []
            return
        if tag == "br" and self._cell is not None and not self._in_sup:
            self._flush_pending_deg()
            self._text.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self._skip_depth:
            self._skip_depth -= 1
            return
        if tag == "table":
            if self._table_depth == 1:
                self._finish_cell()
                self._finish_row()
            if self._table_depth:
                self._table_depth -= 1
            return
        if self._table_depth != 1 or self._skip_depth:
            return
        if tag == "sup":
            self._finish_sup()
            return
        if tag in {"td", "th"}:
            self._finish_cell()
            return
        if tag == "tr":
            self._finish_cell()
            self._finish_row()
            return
        if tag == "thead":
            self._in_thead = False

    def handle_data(self, data: str) -> None:
        if self._table_depth != 1 or self._skip_depth or self._cell is None:
            return
        if self._in_sup:
            self._sup.append(data)
            return
        if self._pending_deg is not None:
            if not data:
                return
            if not data.strip():
                self._text.append(data)
                return
            stripped = data.lstrip()
            if _SUP_DEG_FOLLOW_RE.match(stripped):
                _trim_trailing_ws(self._text)
                self._text.append("°")
                self._pending_deg = None
            else:
                self._flush_pending_deg()
        self._text.append(data)

    def close(self) -> None:
        super().close()
        self._finish_cell()
        self._finish_row()

    def _flush_pending_deg(self) -> None:
        if self._pending_deg is None:
            return
        self._markers.extend(_markers_from_superscript(self._pending_deg))
        self._pending_deg = None

    def _finish_sup(self) -> None:
        if not self._in_sup:
            return
        self._in_sup = False
        sup_text = "".join(self._sup).strip()
        self._sup = []
        if not sup_text:
            return
        if sup_text == "°":
            _trim_trailing_ws(self._text)
            self._text.append("°")
            return
        if sup_text in {"o", "º"}:
            self._pending_deg = sup_text
            return
        before = "".join(self._text)
        normalized_exp = _classify_inline_superscript(before, sup_text)
        if normalized_exp is not None:
            _trim_trailing_ws(self._text)
            self._text.append(f"^{normalized_exp}")
            return
        self._markers.extend(_markers_from_superscript(sup_text))

    def _finish_cell(self) -> None:
        self._finish_sup()
        self._flush_pending_deg()
        if self._cell is None or self._row is None:
            self._text = []
            self._markers = []
            return
        visible = _collapse("".join(self._text))
        self._cell.text = visible
        self._cell.markers = _dedupe([*extract_footnote_markers(visible), *self._markers])
        self._row.cells.append(self._cell)
        self._cell = None
        self._text = []
        self._markers = []

    def _finish_row(self) -> None:
        if self._row is None:
            return
        if self._row.cells:
            self.rows.append(self._row)
        self._row = None


def _grid_from_raw_rows(raw_rows: list[_RawRow]) -> dict[str, Any]:
    placed = _expand(raw_rows)
    if not placed:
        return empty_table_grid()
    has_header, header_count = _classify(placed)
    width = max(len(row.cells) for row in placed)
    header_view = placed[:header_count]
    stacks = _column_stacks(
        [[_bare_cell(cell.text, cell.markers) for cell in row.cells] for row in header_view],
        width,
    )
    stub_cols = _stub_columns(stacks) if has_header else []
    cells: list[list[dict[str, Any]]] = []
    for row_index, row in enumerate(placed):
        emitted: list[dict[str, Any]] = []
        for col_index in range(width):
            placed_cell = row.cells[col_index] if col_index < len(row.cells) else None
            text = "" if placed_cell is None else placed_cell.text
            markers = [] if placed_cell is None else list(placed_cell.markers)
            if row_index < header_count:
                row_headers: list[str] = []
                col_headers = list(stacks[col_index]) if col_index < len(stacks) else []
            elif col_index in stub_cols:
                row_headers = _stub_texts(placed, row_index, stub_cols, col_index, left_only=True)
                col_headers = list(stacks[col_index]) if col_index < len(stacks) else []
            else:
                row_headers = _stub_texts(placed, row_index, stub_cols, col_index, left_only=False)
                col_headers = list(stacks[col_index]) if col_index < len(stacks) else []
            emitted.append(
                {
                    "text": text,
                    "row_headers": row_headers,
                    "col_headers": col_headers,
                    "footnote_markers": markers,
                }
            )
        cells.append(emitted)
    return {
        "has_valid_header": has_header,
        "header_row_count": header_count,
        "num_rows": len(cells),
        "num_cols": width,
        "cells": cells,
        "footnote_map": {},
    }


def _expand(raw_rows: list[_RawRow]) -> list[_PlacedRow]:
    occupied: dict[tuple[int, int], _Placed] = {}
    flags: list[bool] = []
    max_col = 0
    for row_index, raw in enumerate(raw_rows):
        while len(flags) <= row_index:
            flags.append(False)
        flags[row_index] = raw.from_thead
        col_index = 0
        for cell in raw.cells:
            while (row_index, col_index) in occupied:
                col_index += 1
            for row_offset in range(cell.rowspan):
                for col_offset in range(cell.colspan):
                    target = (row_index + row_offset, col_index + col_offset)
                    if target in occupied:
                        continue
                    origin = row_offset == 0 and col_offset == 0
                    occupied[target] = _Placed(
                        text=cell.text,
                        markers=list(cell.markers) if origin else [],
                        is_header=cell.is_header,
                    )
            col_index += cell.colspan
        max_col = max(max_col, col_index)
    if not occupied:
        return []
    max_row = max(row for row, _col in occupied) + 1
    max_col = max(max_col, max(col for _row, col in occupied) + 1)
    rows: list[_PlacedRow] = []
    for row_index in range(max_row):
        cells = [
            occupied.get((row_index, col_index), _Placed("", [], False)) for col_index in range(max_col)
        ]
        from_thead = flags[row_index] if row_index < len(flags) else False
        rows.append(_PlacedRow(from_thead=from_thead, cells=cells))
    return rows


def _classify(rows: list[_PlacedRow]) -> tuple[bool, int]:
    first = [cell.text for cell in rows[0].cells]
    first_is_data = _is_pure_data_row(first)
    thead_nonempty = any(row.from_thead and _placed_nonempty(row) for row in rows)
    thead_ok = thead_nonempty and not first_is_data
    th_ok = _is_th_row(rows[0]) and not first_is_data
    semantic_ok = _row_has_header_semantics(first) and not first_is_data
    if not (thead_ok or th_ok or semantic_ok):
        return False, 0
    return True, _header_row_count(rows, thead_mode=thead_ok)


def _header_row_count(rows: list[_PlacedRow], *, thead_mode: bool) -> int:
    count = 0
    for row in rows:
        texts = [cell.text for cell in row.cells]
        if _is_pure_data_row(texts):
            break
        if (
            count >= 1
            and not thead_mode
            and not _is_th_row(row)
            and any(
                cell.strip()
                and _cell_has_measurement(cell)
                and not _is_unit_cell(cell)
                and not _is_label_unit_header(cell)
                for cell in texts
            )
        ):
            break
        if thead_mode:
            if not row.from_thead:
                break
            count += 1
            continue
        if _is_th_row(row) or _row_has_header_semantics(texts):
            count += 1
            continue
        break
    return count


def _is_th_row(row: _PlacedRow) -> bool:
    nonempty = [cell for cell in row.cells if cell.text.strip()]
    return bool(nonempty) and all(cell.is_header for cell in nonempty)


def _placed_nonempty(row: _PlacedRow) -> bool:
    return any(cell.text.strip() for cell in row.cells)


def _is_pure_data_row(texts: list[str]) -> bool:
    """Property or standard citation plus a measured number plus a unit.

    Header words and grade tokens do not count as the property name, so
    ``Property | Standard | Value | Unit`` stays a header while
    ``Tensile Strength | ISO 527 | 185 | MPa`` and ``tensile modulus | 9.5 GPa``
    do not.
    """

    cells = [cell for cell in (_collapse(text) for text in texts) if cell]
    if len(cells) < 2:
        return False
    if len(cells) == 2:
        for index, anchor in enumerate(cells):
            if not (_is_standard_cell(anchor) or _is_property_like(anchor)):
                continue
            other = cells[1 - index]
            if _cell_has_measurement(other) and _cell_has_unit(other):
                return True
        return False
    has_anchor = False
    has_measure = False
    has_unit = False
    for cell in cells:
        if _is_standard_cell(cell) or _is_property_like(cell):
            has_anchor = True
        if _cell_has_measurement(cell):
            has_measure = True
        if _cell_has_unit(cell):
            has_unit = True
    return has_anchor and has_measure and has_unit


def _row_has_header_semantics(texts: list[str]) -> bool:
    cells = [cell for cell in (_collapse(text) for text in texts) if cell]
    return any(_is_header_semantic_cell(cell) for cell in cells)


def _is_header_semantic_cell(text: str) -> bool:
    collapsed = _collapse(text)
    if not collapsed:
        return False
    if collapsed in _ZH_HEADERS:
        return True
    if collapsed.casefold().rstrip(".") in _EN_HEADERS:
        return True
    if _is_label_unit_header(collapsed):
        return True
    return _is_grade_header(collapsed)


def _is_label_unit_header(text: str) -> bool:
    """True for ``label (unit)`` or ``label/unit`` column titles.

    ``Tensile Strength (MPa)``, ``LOI/%``, and
    ``缺口冲击强度/ $\\text{kJ} \\cdot \\text{m}^{-2}$`` are titles.
    ``ADP/EP`` is not, because ``EP`` is not a unit. Callers still reject the
    row when :func:`_is_pure_data_row` is true.
    """

    collapsed = _collapse(text)
    paren = _LABEL_UNIT_PAREN_RE.fullmatch(collapsed)
    if paren is not None and _has_letter(paren.group("label")) and _looks_like_unit_segment(
        paren.group("unit")
    ):
        return True
    if "/" not in collapsed:
        return False
    left, right = collapsed.rsplit("/", 1)
    return _has_letter(left) and _looks_like_unit_segment(right)


def _looks_like_unit_segment(segment: str) -> bool:
    raw = _collapse(segment).strip().strip("$").strip()
    if not raw:
        return False
    folded = raw.casefold()
    body = (
        folded.replace(" ", "")
        .replace("℃", "degc")
        .replace("°c", "degc")
        .replace("ºc", "degc")
        .replace("μ", "u")
        .replace("µ", "u")
        .replace("²", "2")
        .replace("³", "3")
        .replace("⋅", "·")
        .replace("wt.%", "wt%")
        .replace("vol.%", "vol%")
        .replace("％", "%")
    )
    if body in _HEADER_UNIT_BODIES:
        return True
    if "\\" in raw or "·" in raw or "⋅" in raw or "⁻" in raw or "²" in raw or "³" in raw:
        if any(token in folded for token in ("kj", "mpa", "gpa", "ohm", "ω", "deg", "°", "%")):
            return True
        if "\\cdot" in folded or "·" in raw or "⋅" in raw:
            return any(token in folded for token in ("kj", "j", "m", "g", "pa", "w"))
        return False
    return False


def _has_letter(text: str) -> bool:
    return any(char.isalpha() for char in text)


def _is_property_like(text: str) -> bool:
    collapsed = _collapse(text)
    if len(collapsed) < 2 or len(collapsed) > 80:
        return False
    if collapsed in _ZH_META_HEADERS or collapsed.casefold().rstrip(".") in _EN_META_HEADERS:
        return False
    if _is_label_unit_header(collapsed):
        return False
    if _is_standard_cell(collapsed) or _is_unit_cell(collapsed) or _is_grade_header(collapsed):
        return False
    if _cell_has_measurement(collapsed):
        return False
    return sum(1 for char in collapsed if char.isalpha()) >= 2


def _is_standard_cell(text: str) -> bool:
    return _STANDARD_RE.fullmatch(_collapse(text)) is not None


def _is_grade_header(text: str) -> bool:
    cleaned = _collapse(text.replace("®", "").replace("™", "").replace("©", ""))
    if not cleaned or len(cleaned) > 48 or _is_standard_cell(cleaned):
        return False
    if _GRADE_NUM_UNIT_RE.fullmatch(cleaned.replace(" ", "")):
        return False
    tokens = [token for token in re.split(r"[\s/]+", cleaned) if token]
    return any(
        not _GRADE_NUM_UNIT_RE.fullmatch(token) and _GRADE_CORE_RE.fullmatch(token) is not None
        for token in tokens
    )


def _is_unit_cell(text: str) -> bool:
    key = _unit_key(text)
    if not key or key in _EN_HEADERS or key in _ZH_HEADERS:
        return False
    return key in _UNIT_KEYS


def _is_unit_token(token: str) -> bool:
    return _is_unit_cell(token)


_DUAL_SLASH_PART_RE = re.compile(
    r"(?i)^\s*(?:\*|[-–—]|n/?a|n/?b|[<>≤≥~≈]?\s*[+-]?(?:\d+(?:[.,]\d+)?|\.\d+)(?:[eE][+-]?\d+)?(?:\s*\^?\{?\d{1,3}\}?)?)\s*$"
)
_DUAL_FOOTNOTE_RE = re.compile(r"\^?\{\[[^}]+\]\}|\[[0-9A-Za-z]{1,3}\]")
_DUAL_SPACE_MEASURE_RE = re.compile(
    r"(?i)^\s*\$?[<>≤≥~≈]?\s*[+-]?\d+(?:[.,]\d+)?(?:[eE][+-]?\d+)?\$?\s+"
    r"\$?[<>≤≥~≈]?\s*[+-]?\d+(?:[.,]\d+)?(?:[eE][+-]?\d+)?\$?\s*$"
)


def _is_dual_measurement(text: str) -> bool:
    collapsed = _collapse(text)
    if _DUAL_SPACE_MEASURE_RE.fullmatch(collapsed):
        return True
    if "/" not in collapsed or _is_standard_cell(collapsed):
        return False
    parts = [p.strip() for p in collapsed.split("/")]
    if len(parts) != 2:
        return False
    cleaned = [_DUAL_FOOTNOTE_RE.sub("", p).replace("$", "").strip() for p in parts]
    if not all(_DUAL_SLASH_PART_RE.fullmatch(p) for p in cleaned):
        return False
    return any(any(ch.isdigit() for ch in p) for p in cleaned)


def _cell_has_measurement(text: str) -> bool:
    if _is_standard_cell(text) or _is_grade_header(text):
        return False
    view = _numeric_view(text)
    if _NUMBER_RE.fullmatch(view):
        return True
    match = _NUMBER_UNIT_RE.fullmatch(view)
    if match is not None and _is_unit_token(match.group(1)):
        return True
    return _is_dual_measurement(text)


def _cell_has_unit(text: str) -> bool:
    if _is_unit_cell(text):
        return True
    if _is_standard_cell(text):
        return False
    match = _NUMBER_UNIT_RE.fullmatch(_numeric_view(text))
    return match is not None and _is_unit_token(match.group(1))


def _numeric_view(text: str) -> str:
    view = _collapse(text).replace("∗", "*").replace("×", "*")
    return _PRODUCT_STAR_RE.sub(" * ", view)


def _unit_key(text: str) -> str:
    return (
        _collapse(text)
        .casefold()
        .replace(" ", "")
        .replace("·", "*")
        .replace("∗", "*")
        .replace("²", "2")
        .replace("³", "3")
    )


def _column_stacks(header_rows: list[list[dict[str, Any]]], width: int) -> list[list[str]]:
    stacks: list[list[str]] = [[] for _ in range(width)]
    for row in header_rows:
        for index, cell in enumerate(row[:width]):
            text = _collapse(str(cell.get("text") or ""))
            if not text:
                continue
            if stacks[index] and stacks[index][-1] == text:
                continue
            stacks[index].append(text)
    return stacks


def _stub_columns(stacks: list[list[str]]) -> list[int]:
    stubs = [index for index, stack in enumerate(stacks) if stack and _is_stub_label(stack[-1])]
    if stubs or not stacks:
        return stubs
    label = stacks[0][-1] if stacks[0] else ""
    if label and not _is_value_label(label) and not _is_grade_header(label):
        return [0]
    return []


def _is_stub_label(text: str) -> bool:
    collapsed = _collapse(text)
    if collapsed in _STUB_LABELS:
        return True
    return collapsed.casefold().rstrip(".") in _STUB_LABELS


def _is_value_label(text: str) -> bool:
    collapsed = _collapse(text)
    if collapsed in _VALUE_LABELS:
        return True
    return collapsed.casefold().rstrip(".") in _VALUE_LABELS


def _stub_texts(
    rows: list[_PlacedRow],
    row_index: int,
    stub_cols: list[int],
    col_index: int,
    *,
    left_only: bool,
) -> list[str]:
    texts: list[str] = []
    for stub in stub_cols:
        if left_only and stub >= col_index:
            continue
        if not left_only and stub == col_index:
            continue
        text = rows[row_index].cells[stub].text.strip() if stub < len(rows[row_index].cells) else ""
        if text:
            texts.append(text)
    return texts


def _bare_cell(text: str, markers: list[str]) -> dict[str, Any]:
    return {
        "text": text,
        "row_headers": [],
        "col_headers": [],
        "footnote_markers": list(markers),
    }


def _copy_row(row: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [_copy_cell(cell) for cell in row]


def _copy_cell(cell: dict[str, Any]) -> dict[str, Any]:
    return {
        "text": str(cell.get("text") or ""),
        "row_headers": [str(item) for item in cell.get("row_headers") or []],
        "col_headers": [str(item) for item in cell.get("col_headers") or []],
        "footnote_markers": [str(item) for item in cell.get("footnote_markers") or []],
    }


def _pad_row(row: list[dict[str, Any]], width: int) -> list[dict[str, Any]]:
    padded = list(row[:width])
    while len(padded) < width:
        padded.append(_bare_cell("", []))
    return padded


def _restamp_row(
    row: list[dict[str, Any]],
    stacks: list[list[str]],
    stub_cols: list[int],
) -> list[dict[str, Any]]:
    stub_text = {
        index: row[index]["text"].strip()
        for index in stub_cols
        if index < len(row) and row[index]["text"].strip()
    }
    restamped: list[dict[str, Any]] = []
    for index, cell in enumerate(row):
        if index in stub_cols:
            row_headers = [stub_text[stub] for stub in stub_cols if stub < index and stub in stub_text]
        else:
            row_headers = [stub_text[stub] for stub in stub_cols if stub in stub_text]
        copied = _copy_cell(cell)
        copied["row_headers"] = row_headers
        copied["col_headers"] = list(stacks[index]) if index < len(stacks) else []
        restamped.append(copied)
    return restamped


def _matching_prefix(header_rows: list[list[dict[str, Any]]], rows: list[list[dict[str, Any]]]) -> int:
    matched = 0
    for header, row in zip(header_rows, rows, strict=False):
        if _row_key(header) != _row_key(row):
            break
        matched += 1
    return matched


def _row_key(row: list[dict[str, Any]]) -> tuple[str, ...]:
    return tuple(_collapse(str(cell.get("text") or "")).casefold() for cell in row)


def _trim_trailing_ws(parts: list[str]) -> None:
    while parts and not parts[-1].strip():
        parts.pop()
    if parts:
        parts[-1] = parts[-1].rstrip()


def _is_compound_unit_paren(before: str) -> bool:
    match = _SUP_COMPOUND_UNIT_PAREN_RE.search(before)
    if match is None:
        return False
    inner = match.group(1).strip()
    if not inner or not any(sep in inner for sep in ("/", "·", "*", "⋅", "×", "-")):
        return False
    tokens = [tok.strip() for tok in re.split(r"[/·*⋅×\-\s]+", inner) if tok.strip()]
    if len(tokens) < 2:
        return False
    if not all(_SUP_UNIT_TOKEN_RE.match(tok) or tok.isdigit() for tok in tokens):
        return False
    return any(_SUP_UNIT_TOKEN_RE.match(tok) for tok in tokens)


def _classify_inline_superscript(before: str, sup_text: str) -> str | None:
    """Return normalized exponent (e.g. ``'15'``, ``'-5'``) if ``<sup>`` is math/unit power."""

    if _SUP_EXP_RE.fullmatch(sup_text):
        normalized = sup_text.replace("−", "-").replace("–", "-")
        if _SUP_SCI_MULT_BASE_RE.search(before):
            return normalized
        if _SUP_BARE_TEN_RE.search(before) and not _SUP_NON_SCI_PREFIX_RE.search(before):
            if _SUP_SIGNED_EXP_RE.fullmatch(sup_text):
                return normalized
            if sup_text.isdigit() and int(sup_text) >= 3:
                return normalized
        if _SUP_EULER_BASE_RE.search(before) and _SUP_SIGNED_EXP_RE.fullmatch(sup_text):
            return normalized
    if _SUP_UNIT_SIGNED_EXP_RE.fullmatch(sup_text):
        if _SUP_UNIT_ANY_RE.search(before) or _is_compound_unit_paren(before):
            return sup_text.replace("−", "-").replace("–", "-")
        return None
    if _SUP_UNIT_POS_EXP_RE.fullmatch(sup_text):
        if _SUP_NON_UNIT_PREFIX_RE.search(before):
            return None
        if (
            _SUP_UNIT_POWER_RE.search(before)
            or _SUP_INCH_UNIT_RE.search(before)
            or _is_compound_unit_paren(before)
        ):
            return sup_text
    return None


def _markers_from_superscript(raw: str) -> list[str]:
    text = raw.strip()
    if not text:
        return []
    found: list[str] = []
    for piece in re.split(r"[,;/+\s]+", text):
        token = piece.strip().strip("[]()（）")
        if not token:
            continue
        if token in {"*", "**", "***", "†", "‡", "§", "#", "##"}:
            found.append(token)
            continue
        if re.fullmatch(r"\d{1,3}", token) or re.fullmatch(r"[A-Za-z]", token):
            found.append(token)
            continue
        found.extend(extract_footnote_markers(token))
    return _dedupe(found)


def _strip_note_prefix(text: str) -> tuple[str, bool]:
    stripped = text.strip()
    match = _NOTE_PREFIX_RE.match(stripped)
    if match is None:
        return stripped, False
    return stripped[match.end() :].strip(), True


def _markers_and_style(text: str, *, allow_bare_letter: bool) -> tuple[list[str], str] | None:
    stripped = text.strip()
    match = _LEADING_MARKER_RE.match(stripped)
    if match is not None:
        sup, bracket, wrapped, paren, num_punct, alpha_colon, alpha_dot, symbol = match.groups()
        if sup is not None:
            markers = _markers_from_superscript(sup)
            return (markers, "sup") if markers else None
        if bracket is not None:
            return [bracket], "bracket"
        if wrapped is not None:
            return [wrapped], "wrapped"
        if paren is not None:
            return [paren], "paren"
        if num_punct is not None:
            return [num_punct], "num_punct"
        if alpha_colon is not None:
            return [alpha_colon], "alpha_colon"
        if alpha_dot is not None:
            return [alpha_dot], "alpha_dot"
        if symbol is not None:
            return [symbol], "symbol"
    comma_re = _COMMA_LETTER_MARKERS_ANY_RE if allow_bare_letter else _COMMA_LETTER_MARKERS_RE
    comma = comma_re.match(stripped)
    if comma is not None:
        letters = _dedupe([m.strip() for m in re.split(r"[,，、\s]+", comma.group(1)) if m.strip()])
        if len(letters) >= 2:
            return letters, "comma_letters"
    if allow_bare_letter:
        bare = _BARE_LETTER_MARKER_RE.match(stripped)
        if bare is not None:
            return [bare.group(1)], "bare_letter"
    return None


def _leading_marker(text: str) -> str | None:
    body, had_prefix = _strip_note_prefix(text)
    found = _markers_and_style(body, allow_bare_letter=had_prefix)
    if found is not None:
        return found[0][0]
    parts = [part.strip() for part in re.split(r"[\r\n;；]+", body) if part.strip()]
    if len(parts) > 1:
        first = _markers_and_style(parts[0], allow_bare_letter=True)
        second = _markers_and_style(parts[1], allow_bare_letter=True)
        if first is not None and second is not None:
            return first[0][0]
    return None


def _split_inline_markers(segment: str, style: str) -> list[str]:
    pieces = [segment]
    splitter = _INLINE_PAREN_SPLIT_RE.get(style)
    if splitter is not None:
        expanded: list[str] = []
        for piece in pieces:
            starts = [match.start() for match in splitter.finditer(piece)]
            if not starts:
                expanded.append(piece)
                continue
            cuts = [0, *starts, len(piece)]
            for start, end in itertools.pairwise(cuts):
                chunk = piece[start:end].strip()
                if chunk:
                    expanded.append(chunk)
        pieces = expanded
    result: list[str] = []
    for piece in pieces:
        starts = [match.start() for match in _INLINE_SYMBOL_SPLIT_RE.finditer(piece)]
        if not starts:
            result.append(piece)
            continue
        cuts = [0, *starts, len(piece)]
        for start, end in itertools.pairwise(cuts):
            chunk = piece[start:end].strip()
            if chunk:
                result.append(chunk)
    return result


def _extract_footnote_segments(text: str) -> list[tuple[str, str]]:
    """Extract all ``(marker, segment_text)`` pairs from a footnote block."""

    body, had_prefix = _strip_note_prefix(text)
    if not body:
        return []
    raw_parts = [part.strip() for part in re.split(r"[\r\n;；]+", body) if part.strip()]
    if not raw_parts:
        return []
    allow_bare = had_prefix
    if not allow_bare and len(raw_parts) > 1:
        matched_bare = sum(
            1 for part in raw_parts if _markers_and_style(part, allow_bare_letter=True) is not None
        )
        allow_bare = matched_bare >= 2
    grouped: list[tuple[list[str], str, str]] = []
    for part in raw_parts:
        found = _markers_and_style(part, allow_bare_letter=allow_bare)
        if found is None:
            if grouped:
                prev_markers, prev_style, prev_text = grouped[-1]
                grouped[-1] = (prev_markers, prev_style, f"{prev_text}; {part}")
            continue
        markers, style = found
        grouped.append((markers, style, part))
    if not grouped:
        return []
    segments: list[tuple[str, str]] = []
    for markers, style, seg_text in grouped:
        sub_parts = _split_inline_markers(seg_text, style)
        if len(sub_parts) <= 1:
            for marker in markers:
                segments.append((marker, seg_text))
            continue
        for sub in sub_parts:
            sub_found = _markers_and_style(sub, allow_bare_letter=allow_bare)
            if sub_found is not None:
                for marker in sub_found[0]:
                    segments.append((marker, sub))
            elif segments:
                prev_m, prev_t = segments[-1]
                segments[-1] = (prev_m, f"{prev_t} {sub}")
    return segments


def _try_link(table: Any, note: Any) -> None:
    grid = getattr(table, "table_grid_json", None)
    if not isinstance(grid, dict):
        return
    note_text = str(getattr(note, "content_text", None) or "").strip()
    segments = _extract_footnote_segments(note_text)
    if not segments:
        return
    present = grid_markers(grid)
    if not present:
        return
    matched: list[tuple[str, str]] = []
    for marker, seg_text in segments:
        canonical = _canonical_marker(marker, present)
        if canonical is not None:
            matched.append((canonical, seg_text))
    if not matched:
        return
    footnote_map = grid.setdefault("footnote_map", {})
    for canonical, seg_text in matched:
        footnote_map.setdefault(canonical, seg_text)
    link_key = _note_key(note)
    links = table.linked_footnote_ids
    if link_key and link_key not in links:
        links.append(link_key)
    current = table.linked_footnote_text
    if current:
        if note_text not in current.split("\n"):
            table.linked_footnote_text = f"{current}\n{note_text}"
    else:
        table.linked_footnote_text = note_text


def _canonical_marker(marker: str, present: list[str]) -> str | None:
    target = _norm_marker(marker)
    for item in present:
        if _norm_marker(item) == target:
            return item
    return None


def _norm_marker(marker: str) -> str:
    text = marker.strip()
    if len(text) == 1 and text.isalpha():
        return text.casefold()
    return text


def _note_key(note: Any) -> str:
    for attr in ("source_key", "footnote_id", "block_id"):
        value = getattr(note, attr, None)
        if isinstance(value, str) and value:
            return value
    return ""


def _forced_owner(tables: list[Any], note: Any) -> Any | None:
    key = getattr(note, "forced_table_key", None)
    if not isinstance(key, str) or not key:
        return None
    for table in tables:
        if getattr(table, "source_key", None) == key:
            return table
    return None


def _spatial_table(tables: list[Any], note: Any) -> Any | None:
    note_y0, _note_y1 = _y_span(note)
    containing: list[tuple[float, float, Any]] = []
    above: list[tuple[float, float, Any]] = []
    for table in tables:
        table_y0, table_y1 = _y_span(table)
        if table_y0 - _Y_EPS <= note_y0 <= table_y1 + _Y_EPS:
            containing.append((table_y0, table_y1, table))
        elif table_y1 <= note_y0 + _Y_EPS:
            above.append((table_y1, table_y0, table))
    if containing:
        return max(containing, key=lambda item: (item[0], item[1]))[2]
    if not above:
        return None
    return max(above, key=lambda item: (item[0], item[1]))[2]


def _page_no(block: Any) -> int:
    page = getattr(block, "page_no", None)
    if isinstance(page, int):
        return page
    for box in getattr(block, "bbox", None) or []:
        if isinstance(box, dict) and isinstance(box.get("page"), int):
            return int(box["page"])
    return 1


def _y_span(block: Any) -> tuple[float, float]:
    page = _page_no(block)
    ys: list[float] = []
    for box in getattr(block, "bbox", None) or []:
        if not isinstance(box, dict):
            continue
        if int(box.get("page", page)) != page:
            continue
        coords = box.get("coords")
        if isinstance(coords, (list, tuple)) and len(coords) >= 4:
            ys.append(float(coords[1]))
            ys.append(float(coords[3]))
    if not ys:
        return 0.0, 0.0
    return min(ys), max(ys)


def _note_sort_key(note: Any) -> tuple[float, float]:
    y0, y1 = _y_span(note)
    return y0, y1


def _span(attrs: list[tuple[str, str | None]], name: str) -> int:
    raw = "1"
    for key, value in attrs:
        if key.lower() == name and value:
            raw = value
            break
    try:
        number = int(str(raw).strip())
    except ValueError:
        return 1
    if number < 1:
        return 1
    return number


def _collapse(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split())


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        unique.append(item)
    return unique
