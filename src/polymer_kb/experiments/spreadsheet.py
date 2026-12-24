"""Experiment `.xlsx` / CSV / JSON table engine with hardened XML/zip guards.

This module provides a standalone table I/O layer using the Python standard
library (`zipfile`, `csv`, `json`, `pathlib`, `re`) plus `defusedxml` for safe
XML parsing against DTD/entity expansion attacks. It intentionally has no
dependency on `polymer_kb.experiments.models` or any third-party spreadsheet
library.
"""

from __future__ import annotations

import csv
import io
import json
import math
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from defusedxml import ElementTree as DET
from defusedxml.common import DefusedXmlException

# ---------------------------------------------------------------------------
# Standard 7-sheet workbook contract
# ---------------------------------------------------------------------------

SHEET_PROJECT = "Project_Info"
SHEET_TARGETS = "Target_Spec"
SHEET_RUNS = "Runs"
SHEET_FORMULATION = "Formulation"
SHEET_PROCESS = "Process_Params"
SHEET_RESULTS = "Test_Results"
SHEET_OUTCOMES = "Outcomes_Notes"

STANDARD_SHEETS: tuple[str, ...] = (
    SHEET_PROJECT,
    SHEET_TARGETS,
    SHEET_RUNS,
    SHEET_FORMULATION,
    SHEET_PROCESS,
    SHEET_RESULTS,
    SHEET_OUTCOMES,
)

SHEET_HEADERS: dict[str, tuple[str, ...]] = {
    SHEET_PROJECT: ("field", "value", "notes"),
    SHEET_TARGETS: (
        "property_name_std",
        "op",
        "target_value",
        "target_upper",
        "unit",
        "enum_value",
        "condition_state",
        "priority",
        "notes",
    ),
    SHEET_RUNS: (
        "run_code",
        "parent_run_code",
        "run_date",
        "operator",
        "overall_status",
        "hypothesis_text",
        "changed_variables",
    ),
    SHEET_FORMULATION: (
        "run_code",
        "component_role",
        "material_name",
        "amount_value",
        "amount_unit",
        "grade_ref",
        "lot_no",
        "notes",
    ),
    SHEET_PROCESS: (
        "run_code",
        "stage",
        "param_name_std",
        "raw_value_str",
        "si_value",
        "si_unit",
        "param_name_raw",
    ),
    SHEET_RESULTS: (
        "run_code",
        "property_name_std",
        "raw_value_str",
        "raw_unit",
        "condition_state",
        "test_standard_raw",
        "specimen_code",
        "condition_temp_c",
        "condition_humidity_pct",
        "condition_load_mpa",
        "condition_thickness_mm",
        "value_role",
    ),
    SHEET_OUTCOMES: (
        "run_code",
        "outcome_type",
        "severity",
        "failure_category",
        "summary_text",
    ),
}

_STANDARD_SHEET_BY_LOWER: dict[str, str] = {name.lower(): name for name in STANDARD_SHEETS}

# ---------------------------------------------------------------------------
# XML / zip safety constants & shared hardened helpers
# ---------------------------------------------------------------------------

DEFAULT_MAX_ZIP_ENTRIES = 200
DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES = 30 * 1024 * 1024  # 30 MiB total archive
_ZIP_STREAM_CHUNK_BYTES = 64 * 1024
# UTF-32 "<!DOCTYPE" is 36 bytes; keep generous overlap across chunk boundaries.
_XML_DECL_OVERLAP = 64
_MAX_ZIP_ENTRIES = DEFAULT_MAX_ZIP_ENTRIES
_MAX_ENTRY_BYTES = DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES
_MAX_TOTAL_UNCOMPRESSED_BYTES = DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_FORBIDDEN_XML_DECL_MARKERS: tuple[bytes, ...] = (
    b"<!doctype",
    b"<!entity",
    "<!doctype".encode("utf-16le"),
    "<!entity".encode("utf-16le"),
    "<!doctype".encode("utf-16be"),
    "<!entity".encode("utf-16be"),
    "<!doctype".encode("utf-32le"),
    "<!entity".encode("utf-32le"),
    "<!doctype".encode("utf-32be"),
    "<!entity".encode("utf-32be"),
)

_CELL_REF_RE = re.compile(r"^([A-Za-z]+)(\d+)$")
_INVALID_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_INVALID_SHEET_NAME_CHARS_RE = re.compile(r"[:\\/?*\[\]]")

_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_REL_DOC = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_REL_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


def _check_xml_forbidden_declarations(xml_bytes: bytes, *, label: str = "archive") -> None:
    lowered = xml_bytes.lower()
    if any(marker in lowered for marker in _FORBIDDEN_XML_DECL_MARKERS):
        raise ValueError(
            f"XML DTD/ENTITY declarations are not permitted in uploaded {label}."
        )


def _validate_open_zip_archive(
    zf: zipfile.ZipFile,
    *,
    label: str,
    max_members: int,
    max_uncompressed_bytes: int,
    chunk_bytes: int,
) -> None:
    if max_members < 0:
        raise ValueError("max_members must be non-negative")
    if max_uncompressed_bytes < 0:
        raise ValueError("max_uncompressed_bytes must be non-negative")
    if chunk_bytes <= 0:
        raise ValueError("chunk_bytes must be positive")

    infos = zf.infolist()
    if len(infos) > max_members:
        raise ValueError(
            f"{label} archive contains too many members ({len(infos)} > {max_members})"
        )

    declared_total = 0
    for info in infos:
        for name in (info.filename, getattr(info, "orig_filename", info.filename)):
            if (
                "\x00" in name
                or "\\" in name
                or name.startswith("/")
                or _DRIVE_PREFIX_RE.match(name)
                or any(part == ".." for part in name.split("/"))
            ):
                raise ValueError(f"unsafe path in {label} archive: {name!r}")
        if info.file_size < 0:
            raise ValueError(f"invalid negative size in {label} archive: {info.filename!r}")
        declared_total += info.file_size
        if declared_total > max_uncompressed_bytes:
            raise ValueError(
                f"{label} archive exceeds maximum uncompressed size "
                f"({max_uncompressed_bytes} bytes)"
            )

    actual_total = 0
    for info in infos:
        if info.is_dir():
            continue
        check_xml = info.filename.lower().endswith((".xml", ".rels"))
        tail = b""
        with zf.open(info, mode="r") as stream:
            while True:
                chunk = stream.read(chunk_bytes)
                if not chunk:
                    break
                actual_total += len(chunk)
                if actual_total > max_uncompressed_bytes:
                    raise ValueError(
                        f"{label} archive exceeds maximum uncompressed size "
                        f"({max_uncompressed_bytes} bytes)"
                    )
                if check_xml:
                    combined = tail + chunk
                    _check_xml_forbidden_declarations(combined, label=label)
                    tail = combined[-_XML_DECL_OVERLAP:]


def validate_safe_zip_archive(
    source: bytes | zipfile.ZipFile | Path,
    *,
    label: str = "zip",
    max_members: int = DEFAULT_MAX_ZIP_ENTRIES,
    max_uncompressed_bytes: int = DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES,
    chunk_bytes: int = _ZIP_STREAM_CHUNK_BYTES,
) -> None:
    """Validate zip member paths, entry count, streamed decompressed size, and XML safety."""
    try:
        if isinstance(source, zipfile.ZipFile):
            _validate_open_zip_archive(
                source,
                label=label,
                max_members=max_members,
                max_uncompressed_bytes=max_uncompressed_bytes,
                chunk_bytes=chunk_bytes,
            )
            return
        zip_target: io.BytesIO | Path = io.BytesIO(source) if isinstance(source, bytes) else Path(source)
        with zipfile.ZipFile(zip_target, mode="r") as zf:
            _validate_open_zip_archive(
                zf,
                label=label,
                max_members=max_members,
                max_uncompressed_bytes=max_uncompressed_bytes,
                chunk_bytes=chunk_bytes,
            )
    except ValueError:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        RuntimeError,
        EOFError,
        OSError,
    ) as exc:
        raise ValueError(f"invalid {label} zip archive: {exc}") from exc


def safe_parse_xml_bytes(xml_bytes: bytes, *, label: str = "XML") -> ET.Element:
    """Parse XML bytes using defusedxml with DTD/entities/externals forbidden."""
    _check_xml_forbidden_declarations(xml_bytes, label=label)
    try:
        return DET.fromstring(
            xml_bytes,
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        )
    except DefusedXmlException as exc:
        raise ValueError(
            f"XML DTD/ENTITY declarations are not permitted in {label}: {exc}"
        ) from exc
    except ET.ParseError as exc:
        raise ValueError(f"malformed XML in {label}: {exc}") from exc


def safe_iterparse_xml(
    xml_bytes: bytes,
    *,
    events: tuple[str, ...] = ("start", "end"),
    label: str = "XML",
) -> Iterator[tuple[str, ET.Element]]:
    """Iteratively parse XML bytes via defusedxml with DTD/entities/externals forbidden."""
    _check_xml_forbidden_declarations(xml_bytes, label=label)
    try:
        yield from DET.iterparse(
            io.BytesIO(xml_bytes),
            events=events,
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        )
    except DefusedXmlException as exc:
        raise ValueError(
            f"XML DTD/ENTITY declarations are not permitted in {label}: {exc}"
        ) from exc
    except ET.ParseError as exc:
        raise ValueError(f"malformed XML in {label}: {exc}") from exc


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _col_index_to_letter(index: int) -> str:
    """Convert 0-based column index to Excel column letters (0 -> 'A', 26 -> 'AA')."""
    if index < 0:
        raise ValueError(f"column index must be non-negative, got {index}")
    n = index + 1
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _col_letter_to_index(letters: str) -> int:
    """Convert Excel column letters to 0-based index ('A' -> 0, 'AA' -> 26)."""
    if not letters or not letters.isascii() or not letters.isalpha():
        raise ValueError(f"invalid Excel column reference: {letters!r}")
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _parse_cell_col_index(cell_ref: str | None, fallback: int) -> int:
    if not cell_ref:
        return fallback
    match = _CELL_REF_RE.match(cell_ref.strip())
    if not match:
        return fallback
    return _col_letter_to_index(match.group(1))


def _sanitize_xml_text(text: str) -> str:
    return _INVALID_XML_CTRL_RE.sub("", text)


def _sanitize_sheet_name(name: str, used: set[str]) -> str:
    cleaned = _INVALID_SHEET_NAME_CHARS_RE.sub("_", str(name).strip()) or "Sheet"
    cleaned = cleaned[:31]
    candidate = cleaned
    suffix = 1
    while candidate.lower() in used:
        tag = f"_{suffix}"
        candidate = f"{cleaned[: 31 - len(tag)]}{tag}"
        suffix += 1
    used.add(candidate.lower())
    return candidate


def _normalize_scalar(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if not math.isfinite(value):
            return ""
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value).strip()


def _canonical_sheet_name(name: str) -> str:
    return _STANDARD_SHEET_BY_LOWER.get(name.strip().lower(), name.strip())


def _rows_to_dicts(rows: Sequence[Sequence[str]]) -> list[dict[str, str]]:
    """Convert raw sheet rows into `list[dict[str, str]]` using first non-empty row as header."""
    header_idx: int | None = None
    header_row: Sequence[str] = ()
    for idx, row in enumerate(rows):
        if any(cell.strip() for cell in row):
            header_idx = idx
            header_row = row
            break
    if header_idx is None:
        return []

    columns: list[tuple[int, str]] = []
    seen_headers: set[str] = set()
    for col_idx, raw_header in enumerate(header_row):
        header = raw_header.strip()
        if not header or header in seen_headers:
            continue
        seen_headers.add(header)
        columns.append((col_idx, header))

    if not columns:
        return []

    records: list[dict[str, str]] = []
    for row in rows[header_idx + 1 :]:
        if not any(cell.strip() for cell in row):
            continue
        record: dict[str, str] = {}
        for col_idx, header in columns:
            val = row[col_idx].strip() if col_idx < len(row) else ""
            record[header] = val
        records.append(record)
    return records


# ---------------------------------------------------------------------------
# Pure-stdlib OOXML .xlsx writer
# ---------------------------------------------------------------------------


def _build_content_types_xml(sheet_count: int) -> str:
    overrides = [
        (
            '  <Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        ),
        (
            '  <Override PartName="/xl/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        ),
    ]
    for i in range(1, sheet_count + 1):
        overrides.append(
            f'  <Override PartName="/xl/worksheets/sheet{i}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        '  <Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
        '  <Default Extension="xml" ContentType="application/xml"/>\n'
        + "\n".join(overrides)
        + "\n</Types>\n"
    )


def _build_root_rels_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<Relationships xmlns="{_NS_REL_PKG}">\n'
        '  <Relationship Id="rId1" '
        f'Type="{_NS_REL_DOC}/officeDocument" Target="xl/workbook.xml"/>\n'
        "</Relationships>\n"
    )


def _build_workbook_xml(sheet_names: Sequence[str]) -> str:
    sheet_elems = []
    for idx, name in enumerate(sheet_names, start=1):
        safe_name = quoteattr(_sanitize_xml_text(name))
        sheet_elems.append(f'    <sheet name={safe_name} sheetId="{idx}" r:id="rId{idx}"/>')
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<workbook xmlns="{_NS_MAIN}" xmlns:r="{_NS_REL_DOC}">\n'
        "  <sheets>\n"
        + "\n".join(sheet_elems)
        + "\n  </sheets>\n"
        "</workbook>\n"
    )


def _build_workbook_rels_xml(sheet_count: int) -> str:
    rels = []
    for idx in range(1, sheet_count + 1):
        rels.append(
            f'  <Relationship Id="rId{idx}" '
            f'Type="{_NS_REL_DOC}/worksheet" Target="worksheets/sheet{idx}.xml"/>'
        )
    styles_id = sheet_count + 1
    rels.append(
        f'  <Relationship Id="rId{styles_id}" '
        f'Type="{_NS_REL_DOC}/styles" Target="styles.xml"/>'
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<Relationships xmlns="{_NS_REL_PKG}">\n'
        + "\n".join(rels)
        + "\n</Relationships>\n"
    )


def _build_styles_xml() -> str:
    # Minimal valid stylesheet:
    # xf 0: default body text
    # xf 1: bold header with subtle light-slate fill
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<styleSheet xmlns="{_NS_MAIN}">\n'
        '  <fonts count="2">\n'
        '    <font><sz val="11"/><name val="Calibri"/></font>\n'
        '    <font><b/><sz val="11"/><name val="Calibri"/></font>\n'
        "  </fonts>\n"
        '  <fills count="3">\n'
        '    <fill><patternFill patternType="none"/></fill>\n'
        '    <fill><patternFill patternType="gray125"/></fill>\n'
        '    <fill><patternFill patternType="solid">'
        '<fgColor rgb="FFEEF2F7"/><bgColor indexed="64"/>'
        "</patternFill></fill>\n"
        "  </fills>\n"
        '  <borders count="1">\n'
        "    <border><left/><right/><top/><bottom/><diagonal/></border>\n"
        "  </borders>\n"
        '  <cellStyleXfs count="1">\n'
        '    <xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>\n'
        "  </cellStyleXfs>\n"
        '  <cellXfs count="2">\n'
        '    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>\n'
        '    <xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" '
        'applyFont="1" applyFill="1"/>\n'
        "  </cellXfs>\n"
        '  <cellStyles count="1">\n'
        '    <cellStyle name="Normal" xfId="0" builtinId="0"/>\n'
        "  </cellStyles>\n"
        "</styleSheet>\n"
    )


def _format_cell_xml(ref: str, value: Any, *, style_idx: int | None = None) -> str | None:
    if value is None:
        return None
    style_attr = f' s="{style_idx}"' if style_idx is not None else ""

    if isinstance(value, bool):
        num = "1" if value else "0"
        return f'<c r="{ref}"{style_attr} t="b"><v>{num}</v></c>'

    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return f'<c r="{ref}"{style_attr}><v>{value}</v></c>'

    text = _sanitize_xml_text(str(value))
    escaped = escape(text)
    return f'<c r="{ref}"{style_attr} t="inlineStr"><is><t xml:space="preserve">{escaped}</t></is></c>'


def _build_worksheet_xml(rows: Sequence[Sequence[Any]]) -> str:
    max_col = max((len(row) for row in rows), default=0)
    if rows and max_col > 0:
        last_ref = f"{_col_index_to_letter(max_col - 1)}{len(rows)}"
        dimension = f'  <dimension ref="A1:{last_ref}"/>\n'
    else:
        dimension = '  <dimension ref="A1"/>\n'

    sheet_views = (
        "  <sheetViews>\n"
        '    <sheetView workbookViewId="0">\n'
        '      <pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>\n'
        "    </sheetView>\n"
        "  </sheetViews>\n"
    )

    row_lines: list[str] = []
    for row_idx, row in enumerate(rows, start=1):
        style_idx = 1 if row_idx == 1 else None
        cell_xmls: list[str] = []
        for col_idx, val in enumerate(row):
            ref = f"{_col_index_to_letter(col_idx)}{row_idx}"
            cell = _format_cell_xml(ref, val, style_idx=style_idx)
            if cell is not None:
                cell_xmls.append(cell)
        if cell_xmls:
            row_lines.append(f'    <row r="{row_idx}">' + "".join(cell_xmls) + "</row>")
        else:
            row_lines.append(f'    <row r="{row_idx}"/>')

    sheet_data = (
        "  <sheetData>\n" + "\n".join(row_lines) + "\n  </sheetData>\n"
        if row_lines
        else "  <sheetData/>\n"
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<worksheet xmlns="{_NS_MAIN}">\n'
        + dimension
        + sheet_views
        + sheet_data
        + "</worksheet>\n"
    )


def write_xlsx_sheets(path: Path, sheets: Mapping[str, Sequence[Sequence[Any]]]) -> Path:
    """Write a mapping of sheet names to row sequences into a valid `.xlsx` workbook."""
    if not sheets:
        raise ValueError("sheets mapping must contain at least one sheet")

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    used_names: set[str] = set()
    ordered_sheets: list[tuple[str, Sequence[Sequence[Any]]]] = []
    for raw_name, rows in sheets.items():
        safe_name = _sanitize_sheet_name(raw_name, used_names)
        ordered_sheets.append((safe_name, rows))

    sheet_names = [name for name, _ in ordered_sheets]
    sheet_count = len(ordered_sheets)

    with zipfile.ZipFile(target, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _build_content_types_xml(sheet_count).encode("utf-8"))
        zf.writestr("_rels/.rels", _build_root_rels_xml().encode("utf-8"))
        zf.writestr("xl/workbook.xml", _build_workbook_xml(sheet_names).encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", _build_workbook_rels_xml(sheet_count).encode("utf-8"))
        zf.writestr("xl/styles.xml", _build_styles_xml().encode("utf-8"))
        for idx, (_, rows) in enumerate(ordered_sheets, start=1):
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", _build_worksheet_xml(rows).encode("utf-8"))

    return target


# ---------------------------------------------------------------------------
# Pure-stdlib OOXML .xlsx reader
# ---------------------------------------------------------------------------


def _validate_zip_archive(zf: zipfile.ZipFile) -> None:
    validate_safe_zip_archive(
        zf,
        label="xlsx",
        max_members=DEFAULT_MAX_ZIP_ENTRIES,
        max_uncompressed_bytes=DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES,
    )


def _read_zip_member(
    zf: zipfile.ZipFile,
    name: str,
    name_map: dict[str, str],
    *,
    max_bytes: int = DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES,
) -> bytes:
    actual = name if name in name_map.values() else name_map.get(name.lower())
    if actual is None:
        raise ValueError(f"missing required xlsx member: {name}")
    chunks: list[bytes] = []
    total = 0
    with zf.open(actual, mode="r") as stream:
        while True:
            chunk = stream.read(_ZIP_STREAM_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"xlsx archive exceeds maximum uncompressed size ({max_bytes} bytes)"
                )
            chunks.append(chunk)
    return b"".join(chunks)


def _extract_text_skip_phonetic(elem: ET.Element) -> str:
    """Collect all `<t>` text descendants inside `<si>` or `<is>`, ignoring `<rPh>` runs."""
    parts: list[str] = []
    stack: list[ET.Element] = [elem]
    while stack:
        node = stack.pop()
        lname = _local_name(node.tag)
        if lname == "rPh":
            continue
        if lname == "t":
            if node.text:
                parts.append(node.text)
            continue
        if len(node):
            stack.extend(reversed(list(node)))
    return "".join(parts)


def _parse_shared_strings(xml_bytes: bytes) -> list[str]:
    root = safe_parse_xml_bytes(xml_bytes, label="xlsx")
    strings: list[str] = []
    for elem in root:
        if _local_name(elem.tag) == "si":
            strings.append(_extract_text_skip_phonetic(elem))
    return strings


def _normalize_rel_target(target: str) -> str:
    cleaned = target.strip().replace("\\", "/")
    if cleaned.startswith("/"):
        normalized = posixpath.normpath(cleaned.lstrip("/"))
    else:
        normalized = posixpath.normpath(posixpath.join("xl", cleaned))
    if normalized.startswith("../") or normalized == "..":
        raise ValueError(f"invalid xlsx relationship target: {target!r}")
    return normalized


def _parse_workbook_sheets(
    workbook_bytes: bytes, rels_bytes: bytes
) -> list[tuple[str, str]]:
    rels_root = safe_parse_xml_bytes(rels_bytes, label="xlsx")
    rel_targets: dict[str, tuple[str, str]] = {}
    for rel in rels_root:
        if _local_name(rel.tag) != "Relationship":
            continue
        if rel.attrib.get("TargetMode", "").lower() == "external":
            continue
        rel_id = rel.attrib.get("Id", "")
        target = rel.attrib.get("Target", "")
        rel_type = rel.attrib.get("Type", "")
        if rel_id and target:
            rel_targets[rel_id] = (_normalize_rel_target(target), rel_type)

    wb_root = safe_parse_xml_bytes(workbook_bytes, label="xlsx")
    resolved: list[tuple[str, str]] = []
    for elem in wb_root.iter():
        if _local_name(elem.tag) != "sheet":
            continue
        name = elem.attrib.get("name", "")
        rel_id = ""
        for attr_key, attr_val in elem.attrib.items():
            if _local_name(attr_key) == "id":
                rel_id = attr_val
                break
        if not name or rel_id not in rel_targets:
            continue
        target_path, rel_type = rel_targets[rel_id]
        if rel_type and "worksheet" not in rel_type.lower():
            continue
        resolved.append((name, target_path))
    return resolved


def _extract_cell_value(cell: ET.Element, shared_strings: Sequence[str]) -> str:
    cell_type = cell.attrib.get("t", "").strip()
    if cell_type == "inlineStr":
        for child in cell:
            if _local_name(child.tag) == "is":
                return _extract_text_skip_phonetic(child).strip()
        return ""

    v_text = ""
    for child in cell:
        if _local_name(child.tag) == "v":
            v_text = child.text or ""
            break

    if cell_type == "s":
        raw_idx = v_text.strip()
        if not raw_idx:
            return ""
        try:
            idx = int(raw_idx)
        except ValueError as exc:
            raise ValueError(f"invalid shared string index: {raw_idx!r}") from exc
        if idx < 0 or idx >= len(shared_strings):
            raise ValueError(
                f"shared string index out of range: {idx} (table size {len(shared_strings)})"
            )
        return shared_strings[idx].strip()

    if cell_type == "b":
        norm = v_text.strip().lower()
        if norm in ("1", "true"):
            return "true"
        if norm in ("0", "false"):
            return "false"
        return norm

    # Covers "str" (formula result string), "e" (error text), "n" (number), and omitted type.
    return v_text.strip()


def _parse_worksheet_rows(xml_bytes: bytes, shared_strings: Sequence[str]) -> list[list[str]]:
    root = safe_parse_xml_bytes(xml_bytes, label="xlsx")
    rows: list[list[str]] = []
    for elem in root.iter():
        if _local_name(elem.tag) != "row":
            continue
        cells: dict[int, str] = {}
        max_col = -1
        next_col = 0
        for child in elem:
            if _local_name(child.tag) != "c":
                continue
            col_idx = _parse_cell_col_index(child.attrib.get("r"), next_col)
            next_col = col_idx + 1
            val = _extract_cell_value(child, shared_strings)
            cells[col_idx] = val
            max_col = max(max_col, col_idx)
        if max_col < 0:
            continue
        rows.append([cells.get(i, "") for i in range(max_col + 1)])
    return rows


def read_xlsx_sheets(path: Path) -> dict[str, list[dict[str, str]]]:
    """Read all worksheets from an `.xlsx` workbook into `{sheet_name: [row_dict, ...]}`."""
    target = Path(path)
    if not target.is_file():
        raise ValueError(f"xlsx file not found: {target}")

    try:
        with zipfile.ZipFile(target, mode="r") as zf:
            _validate_zip_archive(zf)
            name_map = {n.lower(): n for n in zf.namelist()}

            wb_bytes = _read_zip_member(zf, "xl/workbook.xml", name_map)
            rels_bytes = _read_zip_member(zf, "xl/_rels/workbook.xml.rels", name_map)
            sheet_entries = _parse_workbook_sheets(wb_bytes, rels_bytes)

            shared_strings: list[str] = []
            if "xl/sharedstrings.xml" in name_map:
                ss_bytes = _read_zip_member(zf, "xl/sharedStrings.xml", name_map)
                shared_strings = _parse_shared_strings(ss_bytes)

            result: dict[str, list[dict[str, str]]] = {}
            for sheet_name, sheet_path in sheet_entries:
                sheet_bytes = _read_zip_member(zf, sheet_path, name_map)
                raw_rows = _parse_worksheet_rows(sheet_bytes, shared_strings)
                result[sheet_name] = _rows_to_dicts(raw_rows)
            return result
    except ValueError:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        ET.ParseError,
        DefusedXmlException,
        OSError,
        UnicodeDecodeError,
    ) as exc:
        raise ValueError(f"invalid xlsx workbook '{target}': {exc}") from exc


# ---------------------------------------------------------------------------
# Auto-detecting reader for .xlsx / .json / CSV directory
# ---------------------------------------------------------------------------


def _read_json_tables(path: Path) -> dict[str, list[dict[str, str]]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid experiment JSON '{path}': {exc}") from exc

    if not isinstance(payload, dict):
        raise ValueError(f"experiment JSON root must be an object: {path}")  # noqa: TRY004

    result: dict[str, list[dict[str, str]]] = {}
    for raw_key, raw_rows in payload.items():
        sheet_name = _canonical_sheet_name(str(raw_key))
        if not isinstance(raw_rows, list):
            raise ValueError(  # noqa: TRY004
                f"experiment JSON sheet '{raw_key}' must be a list of row objects"
            )
        normalized_rows: list[dict[str, str]] = []
        for idx, row in enumerate(raw_rows):
            if not isinstance(row, dict):
                raise ValueError(  # noqa: TRY004
                    f"experiment JSON sheet '{raw_key}' row {idx} must be an object"
                )
            normalized_rows.append({str(k).strip(): _normalize_scalar(v) for k, v in row.items()})
        result[sheet_name] = normalized_rows
    return result


def _read_csv_directory(path: Path) -> dict[str, list[dict[str, str]]]:
    csv_files = [p for p in path.iterdir() if p.is_file() and p.suffix.lower() == ".csv"]
    if not csv_files:
        raise ValueError(f"no CSV files found in experiment directory: {path}")

    by_canonical: list[tuple[int, str, Path]] = []
    standard_order = {name: idx for idx, name in enumerate(STANDARD_SHEETS)}
    for csv_path in csv_files:
        sheet_name = _canonical_sheet_name(csv_path.stem)
        order = standard_order.get(sheet_name, len(STANDARD_SHEETS))
        by_canonical.append((order, sheet_name, csv_path))
    by_canonical.sort(key=lambda item: (item[0], item[1].lower()))

    result: dict[str, list[dict[str, str]]] = {}
    for _, sheet_name, csv_path in by_canonical:
        try:
            with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
                raw_rows = list(csv.reader(fh))
        except (OSError, UnicodeDecodeError, csv.Error) as exc:
            raise ValueError(f"invalid CSV file '{csv_path}': {exc}") from exc
        result[sheet_name] = _rows_to_dicts(raw_rows)
    return result


def read_experiment_tables(path: Path) -> dict[str, list[dict[str, str]]]:
    """Read experiment tables from an `.xlsx` file, a `.json` file, or a CSV directory."""
    target = Path(path)
    if target.is_file():
        suffix = target.suffix.lower()
        if suffix == ".xlsx":
            return read_xlsx_sheets(target)
        if suffix == ".json":
            return _read_json_tables(target)
        raise ValueError(f"unsupported experiment input: {target}")
    if target.is_dir():
        return _read_csv_directory(target)
    raise ValueError(f"unsupported experiment input: {target}")


# ---------------------------------------------------------------------------
# Sample template generator (PA66-GF30 halogen-free flame-retardant demo)
# ---------------------------------------------------------------------------


def _sample_sheet_rows() -> dict[str, list[list[Any]]]:
    return {
        SHEET_PROJECT: [
            list(SHEET_HEADERS[SHEET_PROJECT]),
            ["project_code", "pa66_fr_demo", "Demo project identifier"],
            [
                "title",
                "PA66-GF30 无卤阻燃改性验证 / Halogen-Free FR Verification",
                "3-run iterative DOE with failure lineage",
            ],
            ["polymer_family", "PA66", "Polyamide 66"],
            ["status", "active", "active | completed | archived"],
            [
                "constraints_json",
                '{"max_melt_temp_c": 300, "halogen_free": true}',
                "Process & regulatory constraints",
            ],
            [
                "notes",
                "Target: UL94 V-0 @ 1.6 mm while keeping tensile >= 135 MPa & impact >= 10 kJ/m^2.",
                "All run formulations sum to 100.0 wt%.",
            ],
        ],
        SHEET_TARGETS: [
            list(SHEET_HEADERS[SHEET_TARGETS]),
            [
                "tensile_strength",
                ">=",
                135,
                "",
                "MPa",
                "",
                "dry",
                "must",
                "ISO 527-2 dry-as-molded",
            ],
            [
                "notched_impact_kj_m2",
                ">=",
                10,
                "",
                "kJ/m^2",
                "",
                "dry",
                "must",
                "ISO 179-1eA at 23 C",
            ],
            [
                "hdt",
                ">=",
                230,
                "",
                "C",
                "",
                "dry",
                "should",
                "ISO 75-2 Method A (1.8 MPa)",
            ],
            [
                "ul94_rating",
                "==",
                "",
                "",
                "",
                "V-0",
                "unspecified",
                "must",
                "UL 94 vertical burn at 1.6 mm",
            ],
        ],
        SHEET_RUNS: [
            list(SHEET_HEADERS[SHEET_RUNS]),
            [
                "Run-01",
                "",
                "2026-03-01",
                "Li Ming",
                "partial",
                "Baseline PA66 + 30 wt% GF with 12 wt% aluminum diethylphosphinate (ADP) FR",
                "baseline",
            ],
            [
                "Run-02",
                "Run-01",
                "2026-03-04",
                "Li Ming",
                "failed",
                "Raise ADP loading from 12 to 16 wt% to eliminate flaming drips and reach UL94 V-0",
                "fr_wt_pct: 12->16; base_resin_wt_pct: 57.5->53.5",
            ],
            [
                "Run-03",
                "Run-01",
                "2026-03-08",
                "Chen Wei",
                "partial",
                "Use 15 wt% ADP with 5 wt% POE-g-MAH toughener and 1 wt% compatibilizer to recover impact",
                "fr_wt_pct: 12->15; toughener_wt_pct: 0->5; compatibilizer_wt_pct: 0->1; base_resin_wt_pct: 57.5->48.5",
            ],
        ],
        SHEET_FORMULATION: [
            list(SHEET_HEADERS[SHEET_FORMULATION]),
            # Run-01: 57.5 + 30.0 + 12.0 + 0.5 = 100.0 wt%
            ["Run-01", "matrix", "PA66 Neat Resin", 57.5, "wt%", "PA66-RV27", "L2601A", "Pre-dried < 0.08% moisture"],
            ["Run-01", "filler", "Chopped E-Glass Fiber (4.5 mm)", 30.0, "wt%", "GF-PA-450", "GF2602", "PA-compatible sizing"],
            ["Run-01", "flame_retardant", "Aluminum Diethylphosphinate (ADP)", 12.0, "wt%", "ADP-1230", "FR2601", "Halogen-free phosphinate"],
            ["Run-01", "antioxidant", "Irganox 1098", 0.5, "wt%", "AO-1098", "AO2511", "Primary phenolic antioxidant"],
            # Run-02: 53.5 + 30.0 + 16.0 + 0.5 = 100.0 wt%
            ["Run-02", "matrix", "PA66 Neat Resin", 53.5, "wt%", "PA66-RV27", "L2601A", "Pre-dried < 0.08% moisture"],
            ["Run-02", "filler", "Chopped E-Glass Fiber (4.5 mm)", 30.0, "wt%", "GF-PA-450", "GF2602", "PA-compatible sizing"],
            ["Run-02", "flame_retardant", "Aluminum Diethylphosphinate (ADP)", 16.0, "wt%", "ADP-1230", "FR2601", "Increased +4 wt% vs Run-01"],
            ["Run-02", "antioxidant", "Irganox 1098", 0.5, "wt%", "AO-1098", "AO2511", "Primary phenolic antioxidant"],
            # Run-03: 48.5 + 30.0 + 15.0 + 5.0 + 1.0 + 0.5 = 100.0 wt%
            ["Run-03", "matrix", "PA66 Neat Resin", 48.5, "wt%", "PA66-RV27", "L2601A", "Pre-dried < 0.08% moisture"],
            ["Run-03", "filler", "Chopped E-Glass Fiber (4.5 mm)", 30.0, "wt%", "GF-PA-450", "GF2602", "PA-compatible sizing"],
            ["Run-03", "flame_retardant", "Aluminum Diethylphosphinate (ADP)", 15.0, "wt%", "ADP-1230", "FR2601", "Slightly below Run-02"],
            ["Run-03", "toughener", "POE-g-MAH", 5.0, "wt%", "POE-MAH-01", "TG2603", "Elastomer impact modifier"],
            ["Run-03", "compatibilizer", "SMA Compatibilizer", 1.0, "wt%", "SMA-200", "CP2601", "Improves ADP/GF dispersion"],
            ["Run-03", "antioxidant", "Irganox 1098", 0.5, "wt%", "AO-1098", "AO2511", "Primary phenolic antioxidant"],
        ],
        SHEET_PROCESS: [
            list(SHEET_HEADERS[SHEET_PROCESS]),
            ["Run-01", "compounding", "melt_temp", "285 C", 285, "C", "Die Melt Temp"],
            ["Run-01", "compounding", "screw_speed", "320 rpm", 320, "rpm", "Twin-Screw Speed"],
            ["Run-01", "injection", "melt_temp", "290 C", 290, "C", "Nozzle Temp"],
            ["Run-01", "injection", "mold_temp", "90 C", 90, "C", "Mold Temperature"],
            ["Run-02", "compounding", "melt_temp", "282 C", 282, "C", "Die Melt Temp"],
            ["Run-02", "compounding", "screw_speed", "300 rpm", 300, "rpm", "Twin-Screw Speed"],
            ["Run-02", "injection", "melt_temp", "288 C", 288, "C", "Nozzle Temp"],
            ["Run-02", "injection", "mold_temp", "90 C", 90, "C", "Mold Temperature"],
            ["Run-03", "compounding", "melt_temp", "285 C", 285, "C", "Die Melt Temp"],
            ["Run-03", "compounding", "screw_speed", "330 rpm", 330, "rpm", "Twin-Screw Speed"],
            ["Run-03", "injection", "melt_temp", "290 C", 290, "C", "Nozzle Temp"],
            ["Run-03", "injection", "mold_temp", "95 C", 95, "C", "Mold Temperature"],
        ],
        SHEET_RESULTS: [
            list(SHEET_HEADERS[SHEET_RESULTS]),
            ["Run-01", "tensile_strength", "152", "MPa", "dry", "ISO 527-2", "S1", 23, 50, "", 4.0, "typical"],
            ["Run-01", "notched_impact_kj_m2", "11.2", "kJ/m^2", "dry", "ISO 179-1eA", "S2", 23, 50, "", 4.0, "typical"],
            ["Run-01", "hdt", "245", "C", "dry", "ISO 75-2", "S3", "", "", 1.8, 4.0, "typical"],
            ["Run-01", "ul94_rating", "V-1", "", "unspecified", "UL 94", "S4", 23, 50, "", 1.6, "nominal"],
            ["Run-02", "tensile_strength", "121", "MPa", "dry", "ISO 527-2", "S1", 23, 50, "", 4.0, "typical"],
            ["Run-02", "notched_impact_kj_m2", "6.4", "kJ/m^2", "dry", "ISO 179-1eA", "S2", 23, 50, "", 4.0, "typical"],
            ["Run-02", "hdt", "238", "C", "dry", "ISO 75-2", "S3", "", "", 1.8, 4.0, "typical"],
            ["Run-02", "ul94_rating", "V-0", "", "unspecified", "UL 94", "S4", 23, 50, "", 1.6, "nominal"],
            ["Run-03", "tensile_strength", "133", "MPa", "dry", "ISO 527-2", "S1", 23, 50, "", 4.0, "typical"],
            ["Run-03", "notched_impact_kj_m2", "11.8", "kJ/m^2", "dry", "ISO 179-1eA", "S2", 23, 50, "", 4.0, "typical"],
            ["Run-03", "hdt", "232", "C", "dry", "ISO 75-2", "S3", "", "", 1.8, 4.0, "typical"],
            ["Run-03", "ul94_rating", "V-0", "", "unspecified", "UL 94", "S4", 23, 50, "", 1.6, "nominal"],
        ],
        SHEET_OUTCOMES: [
            list(SHEET_HEADERS[SHEET_OUTCOMES]),
            [
                "Run-01",
                "observation",
                "info",
                "",
                "Mechanical and HDT targets pass, but brief dripping on 2nd flame application yielded UL94 V-1.",
            ],
            [
                "Run-02",
                "failure_mode",
                "blocker",
                "brittle_fracture",
                "16 wt% ADP achieved UL94 V-0 but caused severe brittle fracture (脆性断裂): impact fell to 6.4 kJ/m^2 and tensile to 121 MPa.",
            ],
            [
                "Run-03",
                "observation",
                "info",
                "",
                "POE-g-MAH + compatibilizer kept UL94 V-0 and lifted impact to 11.8 kJ/m^2; tensile (133 MPa) is 2 MPa below target — next run test 4 wt% toughener.",
            ],
        ],
    }


def write_experiment_template_xlsx(path: Path, *, include_sample: bool = True) -> Path:
    """Create a 7-sheet experiment template `.xlsx` workbook."""
    if include_sample:
        sheets = _sample_sheet_rows()
    else:
        sheets = {name: [list(SHEET_HEADERS[name])] for name in STANDARD_SHEETS}
    return write_xlsx_sheets(Path(path), sheets)


__all__ = [
    "DEFAULT_MAX_ZIP_ENTRIES",
    "DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES",
    "SHEET_FORMULATION",
    "SHEET_HEADERS",
    "SHEET_OUTCOMES",
    "SHEET_PROCESS",
    "SHEET_PROJECT",
    "SHEET_RESULTS",
    "SHEET_RUNS",
    "SHEET_TARGETS",
    "STANDARD_SHEETS",
    "read_experiment_tables",
    "read_xlsx_sheets",
    "safe_iterparse_xml",
    "safe_parse_xml_bytes",
    "validate_safe_zip_archive",
    "write_experiment_template_xlsx",
    "write_xlsx_sheets",
]
