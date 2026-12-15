"""Deterministic open-benchmark TDS PDFs for the frozen eval corpus.

The four files are synthetic engineering datasheets. They are written only
under gitignored ``data/raw_pdfs/tds/`` and are never copied from a journal.
ReportLab is pinned to an invariant canvas so a second run of the same
generator produces the same bytes.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import (
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Table,
    TableStyle,
)

_FONT = "TdsArial"
_FONT_BOLD = "TdsArial-Bold"

TDS_DOCUMENTS: tuple[dict[str, str], ...] = (
    {
        "file_name": "tds_pa66_zytel_70g33l.pdf",
        "doc_type": "TDS",
        "polymer_family": "PA66",
        "manufacturer": "Celanese-Bench",
        "primary_canonical_grade": "Zytel 70G33L",
        "language": "en",
    },
    {
        "file_name": "tds_pa66_ultramid_a3wg6.pdf",
        "doc_type": "TDS",
        "polymer_family": "PA66",
        "manufacturer": "BASF-Bench",
        "primary_canonical_grade": "Ultramid A3WG6",
        "language": "en",
    },
    {
        "file_name": "tds_pc_makrolon_2405.pdf",
        "doc_type": "TDS",
        "polymer_family": "PC",
        "manufacturer": "Covestro-Bench",
        "primary_canonical_grade": "Makrolon 2405",
        "language": "en",
    },
    {
        "file_name": "tds_epoxy_araldite_ly556.pdf",
        "doc_type": "TDS",
        "polymer_family": "EPOXY",
        "manufacturer": "Huntsman-Bench",
        "primary_canonical_grade": "Araldite LY 556",
        "language": "en",
    },
)

_WIDTHS_6 = (158, 78, 92, 78, 78, 42)


def _register_fonts() -> None:
    if _FONT in pdfmetrics.getRegisteredFontNames():
        return
    windows = Path(r"C:\Windows\Fonts")
    pdfmetrics.registerFont(TTFont(_FONT, str(windows / "arial.ttf")))
    pdfmetrics.registerFont(TTFont(_FONT_BOLD, str(windows / "arialbd.ttf")))


def _styles() -> dict[str, ParagraphStyle]:
    return {
        "title": ParagraphStyle(
            "TdsTitle",
            fontName=_FONT_BOLD,
            fontSize=13,
            leading=16,
            textColor=colors.HexColor("#1B3A4B"),
            spaceAfter=6,
        ),
        "body": ParagraphStyle(
            "TdsBody",
            fontName=_FONT,
            fontSize=9,
            leading=12,
            textColor=colors.HexColor("#1A1A1A"),
            spaceAfter=6,
        ),
        "caption": ParagraphStyle(
            "TdsCaption",
            fontName=_FONT_BOLD,
            fontSize=9.5,
            leading=12,
            textColor=colors.HexColor("#1B3A4B"),
            spaceBefore=4,
            spaceAfter=3,
        ),
        "note": ParagraphStyle(
            "TdsNote",
            fontName=_FONT,
            fontSize=8,
            leading=10,
            textColor=colors.HexColor("#333333"),
            spaceBefore=2,
            spaceAfter=2,
        ),
        "header": ParagraphStyle(
            "TdsHeader",
            fontName=_FONT_BOLD,
            fontSize=7.5,
            leading=9,
            textColor=colors.HexColor("#102027"),
            alignment=1,
        ),
        "cell": ParagraphStyle(
            "TdsCell",
            fontName=_FONT,
            fontSize=7.5,
            leading=9,
            textColor=colors.black,
        ),
        "center": ParagraphStyle(
            "TdsCenter",
            fontName=_FONT,
            fontSize=8,
            leading=10,
            textColor=colors.black,
            alignment=1,
        ),
    }


def _p(text: str, style: ParagraphStyle) -> Paragraph:
    safe = (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    return Paragraph(safe, style)


def _header_row(labels: list[str], style: ParagraphStyle) -> list[Any]:
    return [_p(label, style) for label in labels]


def _data_row(values: list[str], styles: dict[str, ParagraphStyle]) -> list[Any]:
    rendered: list[Any] = []
    for index, value in enumerate(values):
        style = styles["center"] if index >= 3 else styles["cell"]
        rendered.append(_p(value, style))
    return rendered


def _grid_style(*, header: bool) -> TableStyle:
    commands: list[tuple[Any, ...]] = [
        ("FONTNAME", (0, 0), (-1, -1), _FONT),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("BACKGROUND", (0, 0), (-1, -1), colors.white),
        ("TEXTCOLOR", (0, 0), (-1, -1), colors.black),
        ("GRID", (0, 0), (-1, -1), 0.6, colors.HexColor("#1F4E79")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("ALIGN", (3, 0), (-1, -1), "CENTER"),
    ]
    if header:
        commands.extend(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#D6E3F0")),
                ("FONTNAME", (0, 0), (-1, 0), _FONT_BOLD),
                ("ALIGN", (0, 0), (-1, 0), "CENTER"),
                ("TOPPADDING", (0, 0), (-1, 0), 5),
                ("BOTTOMPADDING", (0, 0), (-1, 0), 5),
            ]
        )
    return TableStyle(commands)


def _make_table(
    header: list[str] | None,
    rows: list[list[str]],
    widths: tuple[int, ...],
    styles: dict[str, ParagraphStyle],
) -> Table:
    body: list[list[Any]] = []
    if header is not None:
        body.append(_header_row(header, styles["header"]))
    for row in rows:
        body.append(_data_row(row, styles))
    table = Table(body, colWidths=list(widths), hAlign="LEFT", repeatRows=0)
    table.setStyle(_grid_style(header=header is not None))
    return table


def _grade_header(left: str, right: str) -> list[str]:
    return ["Property", "Test Standard", "Condition", left, right, "Unit"]


class _InvariantCanvas(Canvas):
    """Pin PDF dates so the same story always hashes the same."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs["invariant"] = 1
        kwargs["pageCompression"] = 0
        super().__init__(*args, **kwargs)


def _build(path: Path, story: list[Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title="",
        author="polymer-kb-open-benchmark",
        creator="polymer-kb-tds-generator",
    )
    document.build(story, canvasmaker=_InvariantCanvas)


def _zytel_story(styles: dict[str, ParagraphStyle]) -> list[Any]:
    header = _grade_header("Zytel 70G33L", "Zytel 70G30HSL")
    page1 = [
        [
            "Tensile Strength; ISO 527-2/1A; Dry; 23 °C",
            "ISO 527-2/1A",
            "Dry, 23 °C 1)",
            "195",
            "180",
            "MPa",
        ],
        [
            "Tensile Strength; ISO 527-2/1A; Conditioned; 23 °C; 50% RH",
            "ISO 527-2/1A",
            "Conditioned, 23 °C, 50% RH 2)",
            "135",
            "122",
            "MPa",
        ],
        [
            "Tensile Modulus; ISO 527-2/1A; Dry; 23 °C",
            "ISO 527-2/1A",
            "Dry, 23 °C 1)",
            "10500",
            "9600",
            "MPa",
        ],
        [
            "Tensile Modulus; ISO 527-2/1A; Conditioned; 23 °C; 50% RH",
            "ISO 527-2/1A",
            "Conditioned, 23 °C, 50% RH 2)",
            "7200",
            "6500",
            "MPa",
        ],
        [
            "Charpy Notched Impact; ISO 179/1eA; Dry; 23 °C",
            "ISO 179/1eA",
            "Dry, 23 °C 1)",
            "13.5",
            "11.5",
            "kJ/m²",
        ],
    ]
    page2 = [
        [
            "HDT; ISO 75-2/Af; Dry; 1.8 MPa",
            "ISO 75-2/Af",
            "1.8 MPa, Dry",
            "252",
            "248",
            "°C",
        ],
        [
            "HDT; ISO 75-2/Bf; Dry; 0.45 MPa",
            "ISO 75-2/Bf",
            "0.45 MPa, Dry",
            "260",
            "258",
            "°C",
        ],
        [
            "Density; ISO 1183; Dry; 23 °C",
            "ISO 1183",
            "Dry, 23 °C",
            "1.39",
            "1.37",
            "g/cm³",
        ],
        [
            "UL94 Flammability; UL 94; 0.8 mm",
            "UL 94",
            "0.8 mm",
            "HB",
            "HB",
            "-",
        ],
    ]
    deferred = [
        [
            "Flexural Strength; ISO 178; Dry; 23 °C",
            "ISO 178",
            "Dry, 23 °C",
            "275 ± 10",
            "260 ± 8",
            "MPa",
        ]
    ]
    return [
        _p("Open Benchmark TDS — Zytel 70G33L", styles["title"]),
        _p(
            "Glass-fiber PA66 molding compound for the open benchmark. "
            "Zytel 70G33L is a 33% glass-fiber reinforced polyamide 66. "
            "The comparison column Zytel 70G30HSL is a separate heat-stabilized "
            "grade and is not an alias of Zytel 70G33L. Values below are typical "
            "single-point datasheet values.",
            styles["body"],
        ),
        _p("Table 1. Mechanical properties of glass-fiber PA66", styles["caption"]),
        _make_table(header, page1, _WIDTHS_6, styles),
        _p("1) Dry as molded, 23 °C", styles["note"]),
        _p("2) Conditioned, 23 °C, 50% RH", styles["note"]),
        PageBreak(),
        _p("Table 1 (continued). Thermal and physical properties", styles["caption"]),
        _make_table(header, page2, _WIDTHS_6, styles),
        _p(
            "Table 2 is a separate table. It is not a continuation of Table 1.",
            styles["body"],
        ),
        _p("Table 2. Flexural strength with an unsupported tolerance", styles["caption"]),
        _make_table(header, deferred, _WIDTHS_6, styles),
        _p(
            "The ± tolerance is printed as published and is not a closed interval.",
            styles["note"],
        ),
    ]


def _ultramid_story(styles: dict[str, ParagraphStyle]) -> list[Any]:
    header = _grade_header("Ultramid A3WG6", "Ultramid A3EG6")
    rows = [
        [
            "Tensile Strength; ISO 527; Dry; 23 °C",
            "ISO 527",
            "Dry, 23 °C",
            "185",
            "190",
            "MPa",
        ],
        [
            "Tensile Strength; ISO 527; Conditioned; 23 °C; 50% RH",
            "ISO 527",
            "Conditioned, 23 °C, 50% RH",
            "125",
            "130",
            "MPa",
        ],
        [
            "Tensile Modulus; ISO 527; Dry; 23 °C",
            "ISO 527",
            "Dry, 23 °C",
            "10000",
            "10200",
            "MPa",
        ],
        [
            "HDT; ISO 75; Dry; 1.8 MPa",
            "ISO 75",
            "1.8 MPa, Dry",
            "245",
            "250",
            "°C",
        ],
        [
            "HDT; ISO 75; Dry; 0.45 MPa",
            "ISO 75",
            "0.45 MPa, Dry",
            "255",
            "257",
            "°C",
        ],
        [
            "UL94 Flammability; UL 94; 1.6 mm",
            "UL 94",
            "1.6 mm",
            "V-2",
            "HB",
            "-",
        ],
        [
            "Density; ISO 1183; Dry; 23 °C",
            "ISO 1183",
            "Dry, 23 °C",
            "1.36",
            "1.36",
            "g/cm³",
        ],
    ]
    unlabeled = [
        ["Tensile Strength", "ISO 527", "185", "MPa"],
        ["Tensile Modulus", "ISO 527", "10000", "MPa"],
        ["Density", "ISO 1183", "1.36", "g/cm³"],
    ]
    return [
        _p("Open Benchmark TDS — Ultramid A3WG6", styles["title"]),
        _p(
            "Glass-fiber PA66 for the open benchmark. Ultramid A3WG6 is the "
            "primary grade. Ultramid A3EG6 is an independent comparison grade "
            "and must stay on its own grade identity. Typical single-point values.",
            styles["body"],
        ),
        _p("Table 1. Properties of Ultramid A3WG6 and Ultramid A3EG6", styles["caption"]),
        _make_table(header, rows, _WIDTHS_6, styles),
        PageBreak(),
        _p(
            "The following rows are an unlabeled data extract. "
            "This block has no column titles.",
            styles["body"],
        ),
        _make_table(None, unlabeled, (160, 90, 80, 60), styles),
    ]


def _makrolon_story(styles: dict[str, ParagraphStyle]) -> list[Any]:
    header = _grade_header("Makrolon 2405", "Makrolon 2805")
    page1 = [
        [
            "Tensile Strength; ISO 527; Dry; 23 °C",
            "ISO 527",
            "Dry, 23 °C",
            "66",
            "67",
            "MPa",
        ],
        [
            "Tensile Modulus; ISO 527; Dry; 23 °C",
            "ISO 527",
            "Dry, 23 °C",
            "2400",
            "2400",
            "MPa",
        ],
        [
            "HDT; ISO 75; Dry; 1.8 MPa",
            "ISO 75",
            "1.8 MPa, Dry",
            "124",
            "126",
            "°C",
        ],
        [
            "HDT; ISO 75; Dry; 0.45 MPa",
            "ISO 75",
            "0.45 MPa, Dry",
            "137",
            "139",
            "°C",
        ],
        [
            "Glass Transition Temp; ISO 11357; Dry",
            "ISO 11357",
            "Dry",
            "145",
            "148",
            "°C",
        ],
    ]
    page2 = [
        [
            "MFR; ISO 1133; 300 °C",
            "ISO 1133",
            "300 °C",
            "20",
            "10",
            "g/10min",
        ],
        [
            "UL94 Flammability; UL 94; 0.8 mm",
            "UL 94",
            "0.8 mm",
            "V-2",
            "V-2",
            "-",
        ],
        [
            "UL94 Flammability; UL 94; 3.0 mm",
            "UL 94",
            "3.0 mm",
            "V-0",
            "V-0",
            "-",
        ],
        [
            "UL94 Flammability; UL 94; 1.6 mm",
            "UL 94",
            "1.6 mm",
            "V-2",
            "V-0",
            "-",
        ],
        [
            "Density; ISO 1183; Dry; 23 °C",
            "ISO 1183",
            "Dry, 23 °C",
            "1.20",
            "1.20",
            "g/cm³",
        ],
    ]
    color_header = ["Property", "Test Standard", "Makrolon 2405 NC010", "Unit"]
    color_row = [
        [
            "Density; ISO 1183; Dry; 23 °C",
            "ISO 1183",
            "1.20",
            "g/cm³",
        ]
    ]
    return [
        _p("Open Benchmark TDS — Makrolon 2405", styles["title"]),
        _p(
            "Polycarbonate injection-molding grades for the open benchmark. "
            "Makrolon 2405 is the primary grade. Makrolon 2805 is a separate "
            "higher-viscosity grade and is not an alias of Makrolon 2405. "
            "Typical single-point values.",
            styles["body"],
        ),
        _p("Table 1. Properties of Makrolon 2405 and Makrolon 2805", styles["caption"]),
        _make_table(header, page1, _WIDTHS_6, styles),
        PageBreak(),
        _p("Table 1 (continued). Flow, flammability, and density", styles["caption"]),
        _make_table(header, page2, _WIDTHS_6, styles),
        _p(
            "Color variant note: Makrolon 2405 NC010 is a natural-color commercial "
            "code. It is a distinct grade and is not collapsed into Makrolon 2405.",
            styles["body"],
        ),
        _p("Table 2. Color variant Makrolon 2405 NC010", styles["caption"]),
        _make_table(color_header, color_row, (180, 90, 140, 50), styles),
    ]


def _epoxy_story(styles: dict[str, ParagraphStyle]) -> list[Any]:
    header = _grade_header("Araldite LY 556", "Epon 828")
    page1 = [
        [
            "Tensile Strength; ISO 527; Dry; 23 °C",
            "ISO 527",
            "Dry, 23 °C",
            "85",
            "72",
            "MPa",
        ],
        [
            "Tensile Modulus; ISO 527; Dry; 23 °C",
            "ISO 527",
            "Dry, 23 °C",
            "3100",
            "2800",
            "MPa",
        ],
        [
            "Flexural Strength; ISO 178; Dry; 23 °C",
            "ISO 178",
            "Dry, 23 °C",
            "125",
            "110",
            "MPa",
        ],
        [
            "Glass Transition Temp; ISO 11357; Dry",
            "ISO 11357",
            "Dry",
            "142",
            "128",
            "°C",
        ],
        [
            "HDT; ISO 75; Dry; 1.8 MPa",
            "ISO 75",
            "1.8 MPa, Dry",
            "135",
            "118",
            "°C",
        ],
    ]
    page2 = [
        [
            "UL94 Flammability; UL 94; 1.6 mm",
            "UL 94",
            "1.6 mm",
            "V-0",
            "HB",
            "-",
        ],
        [
            "Density; ISO 1183; Dry; 23 °C",
            "ISO 1183",
            "Dry, 23 °C",
            "1.18",
            "1.16",
            "g/cm³",
        ],
    ]
    loi = [
        [
            "LOI; ISO 4589; 23 °C",
            "ISO 4589",
            "23 °C",
            "31.5 ± 0.5",
            "24.0 ± 0.4",
            "%",
        ]
    ]
    return [
        _p("Open Benchmark TDS — Araldite LY 556", styles["title"]),
        _p(
            "Bisphenol-A epoxy resin for the open benchmark. Araldite LY 556 is "
            "the primary grade. Epon 828 is an independent comparison resin and "
            "is not an alias of Araldite LY 556. Typical single-point cast-resin values.",
            styles["body"],
        ),
        _p("Table 1. Properties of Araldite LY 556 and Epon 828", styles["caption"]),
        _make_table(header, page1, _WIDTHS_6, styles),
        PageBreak(),
        _p("Table 1 (continued). Flammability and density", styles["caption"]),
        _make_table(header, page2, _WIDTHS_6, styles),
        _p(
            "Table 2 is a separate table. It is not a continuation of Table 1.",
            styles["body"],
        ),
        _p("Table 2. Limiting oxygen index with an unsupported tolerance", styles["caption"]),
        _make_table(header, loi, _WIDTHS_6, styles),
        _p(
            "The ± tolerance on LOI is printed as published and is not a closed interval.",
            styles["note"],
        ),
    ]


_BUILDERS = {
    "tds_pa66_zytel_70g33l.pdf": _zytel_story,
    "tds_pa66_ultramid_a3wg6.pdf": _ultramid_story,
    "tds_pc_makrolon_2405.pdf": _makrolon_story,
    "tds_epoxy_araldite_ly556.pdf": _epoxy_story,
}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def generate_tds_pdfs(output_dir: Path, *, force: bool = False) -> list[Path]:
    """Write the four TDS PDFs. Existing files are kept unless ``force``."""

    _register_fonts()
    styles = _styles()
    written: list[Path] = []
    output_dir.mkdir(parents=True, exist_ok=True)
    for spec in TDS_DOCUMENTS:
        path = output_dir / spec["file_name"]
        if path.is_file() and not force:
            written.append(path)
            continue
        story = _BUILDERS[spec["file_name"]](styles)
        _build(path, story)
        written.append(path)
    return written


def main() -> int:
    from polymer_kb.config import get_settings

    settings = get_settings()
    target = settings.project_root / "data" / "raw_pdfs" / "tds"
    paths = generate_tds_pdfs(target)
    from pypdf import PdfReader

    for path in paths:
        reader = PdfReader(str(path))
        pages = len(reader.pages)
        print(f"{path.name} pages={pages} sha256={sha256_file(path)}")
        if pages < 2:
            raise SystemExit(f"{path.name} expected at least 2 pages, got {pages}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
