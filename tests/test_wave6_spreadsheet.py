"""Offline unit tests for the pure-stdlib experiment spreadsheet engine."""

from __future__ import annotations

import csv
import json
import math
import zipfile
from pathlib import Path

import pytest

from polymer_kb.experiments.spreadsheet import (
    SHEET_FORMULATION,
    SHEET_HEADERS,
    SHEET_OUTCOMES,
    SHEET_PROCESS,
    SHEET_PROJECT,
    SHEET_RESULTS,
    SHEET_RUNS,
    SHEET_TARGETS,
    STANDARD_SHEETS,
    read_experiment_tables,
    read_xlsx_sheets,
    write_experiment_template_xlsx,
    write_xlsx_sheets,
)


def test_template_roundtrip_all_7_sheets_and_formulation_sum(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "pa66_fr_demo.xlsx"
    out = write_experiment_template_xlsx(xlsx_path, include_sample=True)
    assert out == xlsx_path
    assert xlsx_path.is_file()

    tables = read_xlsx_sheets(xlsx_path)
    assert tuple(tables.keys()) == STANDARD_SHEETS
    assert len(STANDARD_SHEETS) == 7

    for sheet_name in STANDARD_SHEETS:
        rows = tables[sheet_name]
        assert rows, f"expected sample rows in {sheet_name}"
        assert tuple(rows[0].keys()) == SHEET_HEADERS[sheet_name]

    # Project metadata includes Chinese / Unicode text
    proj_map = {row["field"]: row["value"] for row in tables[SHEET_PROJECT]}
    assert proj_map["project_code"] == "pa66_fr_demo"
    assert "无卤阻燃改性验证" in proj_map["title"]

    # Lineage: Run-01 baseline, Run-02 failed/blocker brittle_fracture, Run-03 partial
    runs_by_code = {row["run_code"]: row for row in tables[SHEET_RUNS]}
    assert set(runs_by_code) == {"Run-01", "Run-02", "Run-03"}
    assert runs_by_code["Run-01"]["parent_run_code"] == ""
    assert runs_by_code["Run-02"]["parent_run_code"] == "Run-01"
    assert runs_by_code["Run-02"]["overall_status"] == "failed"
    assert runs_by_code["Run-03"]["parent_run_code"] == "Run-01"
    assert runs_by_code["Run-03"]["overall_status"] == "partial"

    # Every run's formulation sums to 100.0 wt%
    wt_sums: dict[str, float] = {}
    for row in tables[SHEET_FORMULATION]:
        assert row["amount_unit"] == "wt%"
        wt_sums[row["run_code"]] = wt_sums.get(row["run_code"], 0.0) + float(row["amount_value"])
    for run_code in ("Run-01", "Run-02", "Run-03"):
        assert math.isclose(wt_sums[run_code], 100.0, abs_tol=1e-9), f"{run_code}: {wt_sums[run_code]}"

    # Failure outcome recorded for Run-02 with Chinese note
    outcomes_by_run = {row["run_code"]: row for row in tables[SHEET_OUTCOMES]}
    assert outcomes_by_run["Run-02"]["outcome_type"] == "failure_mode"
    assert outcomes_by_run["Run-02"]["severity"] == "blocker"
    assert outcomes_by_run["Run-02"]["failure_category"] == "brittle_fracture"
    assert "脆性断裂" in outcomes_by_run["Run-02"]["summary_text"]


def test_empty_template_has_all_7_sheets_with_zero_data_rows(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "empty_template.xlsx"
    write_experiment_template_xlsx(xlsx_path, include_sample=False)
    tables = read_xlsx_sheets(xlsx_path)
    assert tuple(tables.keys()) == STANDARD_SHEETS
    assert all(rows == [] for rows in tables.values())


def test_xml_special_chars_unicode_numbers_and_nan_inf(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "special.xlsx"
    write_xlsx_sheets(
        xlsx_path,
        {
            "Special": [
                ["label", "note", "num_int", "num_float", "bad_nan", "bad_inf", "flag_t", "flag_f"],
                [
                    'A < B & C > "D"',
                    "耐高温聚酰胺 PA66 <280°C> & 'GF30'",
                    42,
                    3.14159,
                    float("nan"),
                    float("inf"),
                    True,
                    False,
                ],
                ["col_z", "after_blank_row", 0, -12.5, None, float("-inf"), False, True],
            ],
            # Extra wide sheet to exercise column letters beyond Z (AA, AB)
            "Wide": [
                [f"c{i}" for i in range(29)],
                [f"v{i}" for i in range(29)],
            ],
        },
    )

    tables = read_xlsx_sheets(xlsx_path)
    row0 = tables["Special"][0]
    assert row0["label"] == 'A < B & C > "D"'
    assert row0["note"] == "耐高温聚酰胺 PA66 <280°C> & 'GF30'"
    assert row0["num_int"] == "42"
    assert row0["num_float"] == "3.14159"
    assert row0["bad_nan"] == ""
    assert row0["bad_inf"] == ""
    assert row0["flag_t"] == "true"
    assert row0["flag_f"] == "false"

    row1 = tables["Special"][1]
    assert row1["num_int"] == "0"
    assert row1["num_float"] == "-12.5"
    assert row1["bad_nan"] == ""
    assert row1["bad_inf"] == ""

    assert tables["Wide"][0]["c26"] == "v26"
    assert tables["Wide"][0]["c27"] == "v27"
    assert tables["Wide"][0]["c28"] == "v28"


def test_excel_shared_strings_rich_text_phonetic_and_sparse_cells(tmp_path: Path) -> None:
    """Simulated Excel .xlsx with sharedStrings.xml, rich text <r><t>, <rPh>, and sparse refs."""
    xlsx_path = tmp_path / "excel_simulated.xlsx"
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
</Types>"""
    root_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""
    workbook = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
          xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="Runs" sheetId="1" r:id="rId1"/>
  </sheets>
</workbook>"""
    # Use leading slash absolute target path like some Excel/WPS exporters do.
    wb_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="/xl/worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="/xl/sharedStrings.xml"/>
</Relationships>"""
    shared_strings = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="7" uniqueCount="7">
  <si><t>run_code</t></si>
  <si><t>parent_run_code</t></si>
  <si><t>operator</t></si>
  <si><t>overall_status</t></si>
  <si><t>Run-01</t></si>
  <si><r><t>PA66</t></r><r><t> 高韧</t></r><rPh sb="2" eb="4"><t>ignored</t></rPh></si>
  <si><t>partial</t></si>
</sst>"""
    # Row 2 skips B2 and C2 (only A2 and D2 present) -> D2 MUST stay under overall_status!
    # Row 3 is completely blank and must be skipped.
    # Row 4 tests formula cached string (t="str"), boolean (t="b"), inlineStr, and numeric.
    sheet1 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <sheetData>
    <row r="1">
      <c r="A1" t="s"><v>0</v></c>
      <c r="B1" t="s"><v>1</v></c>
      <c r="C1" t="s"><v>2</v></c>
      <c r="D1" t="s"><v>3</v></c>
    </row>
    <row r="2">
      <c r="A2" t="s"><v>4</v></c>
      <c r="D2" t="s"><v>6</v></c>
    </row>
    <row r="3">
      <c r="A3" t="inlineStr"><is><t>   </t></is></c>
    </row>
    <row r="4">
      <c r="A4" t="str"><f>"Run-"&amp;"02"</f><v>Run-02</v></c>
      <c r="B4" t="s"><v>5</v></c>
      <c r="C4" t="b"><v>1</v></c>
      <c r="D4"><v>98.5</v></c>
    </row>
  </sheetData>
</worksheet>"""

    with zipfile.ZipFile(xlsx_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/sharedStrings.xml", shared_strings)
        zf.writestr("xl/worksheets/sheet1.xml", sheet1)

    tables = read_xlsx_sheets(xlsx_path)
    assert list(tables.keys()) == ["Runs"]
    rows = tables["Runs"]
    assert len(rows) == 2

    # Sparse row 2 alignment check: B/C empty, D preserved!
    assert rows[0] == {
        "run_code": "Run-01",
        "parent_run_code": "",
        "operator": "",
        "overall_status": "partial",
    }
    # Rich text concatenated without phonetic <rPh> leak, formula str, bool, numeric.
    assert rows[1] == {
        "run_code": "Run-02",
        "parent_run_code": "PA66 高韧",
        "operator": "true",
        "overall_status": "98.5",
    }


def test_read_experiment_tables_parity_across_xlsx_json_and_csv_dir(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "demo.xlsx"
    write_experiment_template_xlsx(xlsx_path, include_sample=True)
    expected = read_experiment_tables(xlsx_path)

    # 1. JSON format (including lowercase sheet keys & scalar normalization)
    json_path = tmp_path / "demo.json"
    json_payload = {
        name.lower() if name == SHEET_PROJECT else name: rows for name, rows in expected.items()
    }
    json_path.write_text(json.dumps(json_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    from_json = read_experiment_tables(json_path)
    assert from_json == expected

    # 2. CSV directory format with UTF-8 BOM (utf-8-sig) and mixed-case filenames
    csv_dir = tmp_path / "demo_csv"
    csv_dir.mkdir()
    for sheet_name, rows in expected.items():
        filename = f"{sheet_name.lower()}.csv" if sheet_name == SHEET_TARGETS else f"{sheet_name}.csv"
        csv_path = csv_dir / filename
        headers = list(SHEET_HEADERS[sheet_name])
        with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(headers)
            for row in rows:
                writer.writerow([row[h] for h in headers])
    from_csv = read_experiment_tables(csv_dir)
    assert from_csv == expected

    # Quick sanity check that all 7 canonical names survived
    assert tuple(from_csv.keys()) == (
        SHEET_PROJECT,
        SHEET_TARGETS,
        SHEET_RUNS,
        SHEET_FORMULATION,
        SHEET_PROCESS,
        SHEET_RESULTS,
        SHEET_OUTCOMES,
    )


def test_error_handling_for_unsupported_corrupt_and_missing_inputs(tmp_path: Path) -> None:
    # Unsupported file extension
    txt_file = tmp_path / "notes.txt"
    txt_file.write_text("hello", encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported experiment input"):
        read_experiment_tables(txt_file)

    # Non-existent path
    with pytest.raises(ValueError, match="unsupported experiment input"):
        read_experiment_tables(tmp_path / "does_not_exist.xlsx")

    # Corrupted zip masquerading as .xlsx
    bad_xlsx = tmp_path / "corrupt.xlsx"
    bad_xlsx.write_bytes(b"not a valid zip archive")
    with pytest.raises(ValueError, match="invalid xlsx"):
        read_xlsx_sheets(bad_xlsx)
    with pytest.raises(ValueError, match="invalid xlsx"):
        read_experiment_tables(bad_xlsx)

    # Zip missing xl/workbook.xml
    incomplete_xlsx = tmp_path / "incomplete.xlsx"
    with zipfile.ZipFile(incomplete_xlsx, "w") as zf:
        zf.writestr("hello.txt", "world")
    with pytest.raises(ValueError, match="missing required xlsx member"):
        read_xlsx_sheets(incomplete_xlsx)

    # Empty CSV directory
    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    with pytest.raises(ValueError, match="no CSV files"):
        read_experiment_tables(empty_dir)

    # Invalid JSON root
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(ValueError, match="must be an object"):
        read_experiment_tables(bad_json)
