"""Wave 12.3 (W12-03) Slice 2 offline unit tests.

Covers:
1. True streaming `iterparse` XLSX reader in `spreadsheet.py` (`_BoundedSafeXmlStream`,
   per-`<si>` and per-`<row>` `elem.clear()`, parent reference eviction, shared-string
   `<rPh>` skipping, quota enforcement, cross-chunk UTF-8/16/32 DTD/ENTITY blocking).
2. `n=10` GP-BO demo dataset (`build_gp_bo_demo_sheet_rows` & `sample_profile="gp_bo_demo"`)
   preserving the default 3-run `pa66_fr_demo` template and triggering `Matern52GaussianProcess`
   + LOOCV + `OrdinalCumulativeLogistic` in `generate_doe_recommendation`.
3. Deterministic Mode D chemical-engineering safety redline guardrails
   (`audit_chemical_safety_guardrails`, wired into `audit_proposal_guardrails` and
   `advise_next_experiment`).
"""

from __future__ import annotations

import io
import tracemalloc
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

import polymer_kb.experiments.spreadsheet as spreadsheet_mod
from polymer_kb.domain.properties import normalize_property_value
from polymer_kb.experiments.advisor import (
    advise_next_experiment,
    audit_chemical_safety_guardrails,
    audit_proposal_guardrails,
)
from polymer_kb.experiments.analytics import compute_project_analysis
from polymer_kb.experiments.doe import generate_doe_recommendation
from polymer_kb.experiments.importer import parse_experiment_workbook
from polymer_kb.experiments.models import (
    ExperimentWorkbook,
    ProjectAnalysisSnapshot,
    ProjectSpecInput,
    RunPropertySummary,
    RunSummary,
    deterministic_exp_prop_id,
    deterministic_project_id,
    deterministic_run_id,
    project_scope_tag,
    validate_workbook,
)
from polymer_kb.experiments.spreadsheet import (
    DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES,
    SHEET_FORMULATION,
    SHEET_OUTCOMES,
    SHEET_PROJECT,
    SHEET_RESULTS,
    SHEET_RUNS,
    STANDARD_SHEETS,
    _BoundedSafeXmlStream,
    _parse_shared_strings,
    _parse_worksheet_rows,
    build_gp_bo_demo_sheet_rows,
    read_xlsx_sheets,
    safe_iterparse_xml,
    write_experiment_template_xlsx,
    write_xlsx_sheets,
)


def _workbook_to_snapshot(workbook: ExperimentWorkbook) -> ProjectAnalysisSnapshot:
    runs: list[RunSummary] = []
    for run in workbook.runs:
        run_id = deterministic_run_id(workbook.project.project_code, run.run_code)
        props: list[RunPropertySummary] = []
        for idx, res in enumerate(run.test_results):
            norm = normalize_property_value(
                res.property_name_std,
                res.raw_value_str,
                res.raw_unit,
            )
            props.append(
                RunPropertySummary(
                    prop_id=deterministic_exp_prop_id(run_id, f"{res.property_name_std}:{idx}"),
                    property_name_std=res.property_name_std,
                    value_role=res.value_role,
                    raw_value_str=res.raw_value_str,
                    raw_unit=res.raw_unit,
                    si_lower=norm.si_lower,
                    si_upper=norm.si_upper,
                    si_unit=norm.si_unit,
                    enum_value_std=norm.enum_value_std,
                    condition_state=res.condition_state,
                    test_standard_raw=res.test_standard_raw,
                    specimen_code=res.specimen_code,
                    condition_temp_c=res.condition_temp_c,
                    condition_humidity_pct=res.condition_humidity_pct,
                    condition_load_mpa=res.condition_load_mpa,
                    condition_thickness_mm=res.condition_thickness_mm,
                )
            )
        runs.append(
            RunSummary(
                run_id=run_id,
                run_code=run.run_code,
                parent_run_code=run.parent_run_code,
                run_date=run.run_date,
                operator=run.operator,
                hypothesis_text=run.hypothesis_text,
                overall_status=run.overall_status,
                changed_variables=list(run.changed_variables),
                formulation=list(run.formulation),
                process_params=list(run.process_params),
                properties=props,
                outcomes=list(run.outcomes),
            )
        )
    return compute_project_analysis(
        workbook.project,
        runs,
        project_id=deterministic_project_id(workbook.project.project_code),
        scope_tag=project_scope_tag(workbook.project.project_code),
    )


def _make_snapshot(
    polymer_family: str = "PA66",
    *,
    constraints: dict[str, object] | None = None,
    runs: list[RunSummary] | None = None,
) -> ProjectAnalysisSnapshot:
    project = ProjectSpecInput(
        project_code="w12_chem_safety",
        title="Chem Safety Test Project",
        polymer_family=polymer_family,
        status="active",
        constraints=constraints or {},
    )
    return compute_project_analysis(
        project,
        runs or [],
        project_id=deterministic_project_id(project.project_code),
        scope_tag=project_scope_tag(project.project_code),
    )


# ===========================================================================
# 1. Streaming XLSX `iterparse`
# ===========================================================================


def test_read_xlsx_uses_streaming_iterparse_not_full_dom_for_sst_and_sheets(
    tmp_path: Path,
) -> None:
    """Verify sharedStrings.xml and worksheets are parsed via safe_iterparse_xml, not safe_parse_xml_bytes."""
    xlsx_path = tmp_path / "stream_check.xlsx"
    write_experiment_template_xlsx(xlsx_path, include_sample=True, sample_profile="default")

    # Inject a real sharedStrings.xml containing rich text + <rPh> phonetic runs
    # and switch one worksheet cell to t="s" so sharedStrings streaming is exercised too.
    sst_xml = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="2" uniqueCount="2">'
        b'<si><t>PA66</t><rPh sb="0" eb="2"><t>ignored_phonetic</t></rPh></si>'
        b'<si><r><t>Hello </t></r><r><t>World</t></r><rPh sb="0" eb="5"><t>skipme</t></rPh></si>'
        b"</sst>"
    )
    sheet_xml = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        b"<sheetData>"
        b'<row r="1"><c r="A1" t="inlineStr"><is><t>col1</t></is></c>'
        b'<c r="B1" t="inlineStr"><is><t>col2</t></is></c></row>'
        b'<row r="2"><c r="A2" t="s"><v>0</v></c>'
        b'<c r="B2" t="s"><v>1</v></c></row>'
        b"</sheetData></worksheet>"
    )

    patched_path = tmp_path / "stream_with_sst.xlsx"
    with (
        zipfile.ZipFile(xlsx_path, "r") as zin,
        zipfile.ZipFile(patched_path, "w", zipfile.ZIP_DEFLATED) as zout,
    ):
        for info in zin.infolist():
            data = sheet_xml if info.filename == "xl/worksheets/sheet1.xml" else zin.read(info.filename)
            zout.writestr(info.filename, data)
        zout.writestr("xl/sharedStrings.xml", sst_xml)

    dom_calls: list[bytes] = []
    iter_calls = 0
    orig_dom = spreadsheet_mod.safe_parse_xml_bytes
    orig_iter = spreadsheet_mod.safe_iterparse_xml

    def _spy_dom(xml_bytes: bytes, *, label: str = "XML"):
        dom_calls.append(xml_bytes)
        return orig_dom(xml_bytes, label=label)

    def _spy_iter(*args, **kwargs):
        nonlocal iter_calls
        iter_calls += 1
        yield from orig_iter(*args, **kwargs)

    with (
        patch.object(spreadsheet_mod, "safe_parse_xml_bytes", side_effect=_spy_dom),
        patch.object(spreadsheet_mod, "safe_iterparse_xml", side_effect=_spy_iter),
    ):
        tables = read_xlsx_sheets(patched_path)

    # Only workbook.xml and workbook.xml.rels may use DOM parsing.
    assert len(dom_calls) == 2
    assert all(b"<sst" not in payload and b"<sheetData" not in payload for payload in dom_calls)
    # 1 sharedStrings.xml + 7 worksheets = 8 streaming iterparse calls.
    assert iter_calls == 8
    assert tables[SHEET_PROJECT] == [{"col1": "PA66", "col2": "Hello World"}]


def test_bounded_safe_xml_stream_enforces_quota_and_cross_chunk_dtd() -> None:
    """Verify _BoundedSafeXmlStream rejects oversize streams and chunk-straddling DTD/ENTITY."""
    # 1) Quota enforcement
    oversized = io.BytesIO(b"<sst>" + b"<si><t>x</t></si>" * 100 + b"</sst>")
    bounded = _BoundedSafeXmlStream(oversized, label="xlsx", max_bytes=128, chunk_bytes=32)
    with pytest.raises(ValueError, match="maximum uncompressed size"):
        _parse_shared_strings(bounded, max_bytes=128)

    # 2) Cross-chunk DTD/ENTITY in UTF-8, UTF-16LE, UTF-32BE
    for encoding in ("utf-8", "utf-16le", "utf-32be"):
        unit = len(" ".encode(encoding))
        header = f'<?xml version="1.0" encoding="{encoding}"?>'.encode(encoding)
        boundary = 256
        pad_chars = max(0, (boundary - 2 * unit - len(header)) // unit)
        xml_bytes = (
            f'<?xml version="1.0" encoding="{encoding}"?>'
            + (" " * pad_chars)
            + "<!DOCTYPE evil><root/>"
        ).encode(encoding)
        marker = "<!doctype".encode(encoding)
        pos = xml_bytes.lower().find(marker)
        assert pos < boundary < pos + len(marker)

        stream = _BoundedSafeXmlStream(
            io.BytesIO(xml_bytes),
            label="xlsx",
            max_bytes=DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES,
            chunk_bytes=boundary,
        )
        with pytest.raises(ValueError, match="DTD/ENTITY"):
            while stream.read(boundary):
                pass

        iter_stream = _BoundedSafeXmlStream(
            io.BytesIO(xml_bytes),
            label="xlsx",
            max_bytes=DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES,
            chunk_bytes=boundary,
        )
        expected_match = "DTD/ENTITY" if encoding != "utf-32be" else r"(?:DTD/ENTITY|malformed XML)"
        with pytest.raises(ValueError, match=expected_match):
            list(safe_iterparse_xml(iter_stream, events=("end",), label="xlsx"))


def test_streaming_parse_shared_strings_and_large_worksheet_bounded_memory(
    tmp_path: Path,
) -> None:
    """Parse a 3,000-row worksheet and verify values + phonetic skipping + bounded peak RAM."""
    n_rows = 3000
    rows: list[list[object]] = [["run_code", "material", "note", "val"]]
    for i in range(n_rows):
        rows.append([f"R{i:04d}", "PA66-GF30", "x" * 120, float(i)])
    xlsx_path = tmp_path / "large.xlsx"
    write_xlsx_sheets(xlsx_path, {"Data": rows})

    with zipfile.ZipFile(xlsx_path, "r") as zf:
        raw_sheet_size = zf.getinfo("xl/worksheets/sheet1.xml").file_size
    assert raw_sheet_size > 500_000

    tracemalloc.start()
    try:
        tables = read_xlsx_sheets(xlsx_path)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(tables["Data"]) == n_rows
    assert tables["Data"][0]["run_code"] == "R0000"
    assert tables["Data"][-1]["run_code"] == f"R{n_rows - 1:04d}"
    # Streaming iterparse must avoid building a massive multi-MB DOM tree in RAM.
    assert peak < max(raw_sheet_size * 6, 8 * 1024 * 1024)

    # Direct bytes call to _parse_worksheet_rows also remains compatible.
    sample_sheet = (
        b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        b'<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData></worksheet>'
    )
    assert _parse_worksheet_rows(sample_sheet, ["PA66"]) == [["PA66"]]


def test_safe_iterparse_rejects_downgraded_or_oversized_bounded_stream() -> None:
    """[m6] Reject pre-wrapped _BoundedSafeXmlStream if scan disabled or quota exceeds caller max_bytes."""
    payload = b"<root><item/></root>"
    disabled_stream = _BoundedSafeXmlStream(
        io.BytesIO(payload),
        label="xlsx",
        max_bytes=1024,
        check_forbidden=False,
    )
    with pytest.raises(ValueError, match="forbidden declaration scan"):
        list(safe_iterparse_xml(disabled_stream, events=("end",), label="xlsx", max_bytes=1024))

    oversized_stream = _BoundedSafeXmlStream(
        io.BytesIO(payload),
        label="xlsx",
        max_bytes=4096,
        check_forbidden=True,
    )
    with pytest.raises(ValueError, match="exceeds allowed limit"):
        list(safe_iterparse_xml(oversized_stream, events=("end",), label="xlsx", max_bytes=512))


def test_read_xlsx_cumulative_stream_budget_enforced(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "budget.xlsx"
    write_experiment_template_xlsx(xlsx_path, include_sample=False)
    with (
        patch.object(spreadsheet_mod, "DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES", 500),
        patch.object(spreadsheet_mod, "_validate_zip_archive", lambda _zf: None),
        pytest.raises(ValueError, match="maximum uncompressed size"),
    ):
        read_xlsx_sheets(xlsx_path)


# ===========================================================================
# 2. n=10 GP-BO Demo Seed (zero breaking change to default 3-run template)
# ===========================================================================


def test_default_template_remains_3_run_pa66_fr_demo(tmp_path: Path) -> None:
    default_path = tmp_path / "default.xlsx"
    write_experiment_template_xlsx(default_path, include_sample=True)
    tables = read_xlsx_sheets(default_path)
    proj = {row["field"]: row["value"] for row in tables[SHEET_PROJECT]}
    assert proj["project_code"] == "pa66_fr_demo"
    assert len(tables[SHEET_RUNS]) == 3

    with pytest.raises(ValueError, match="sample_profile"):
        write_experiment_template_xlsx(tmp_path / "bad.xlsx", sample_profile="unknown")  # type: ignore[arg-type]


def test_gp_bo_demo_seed_triggers_gp_loocv_and_ordinal_ul94(tmp_path: Path) -> None:
    raw_sheets = build_gp_bo_demo_sheet_rows()
    assert tuple(raw_sheets.keys()) == STANDARD_SHEETS
    assert len(raw_sheets[SHEET_RUNS]) == 11  # header + 10 runs

    gp_path = tmp_path / "gp_bo_demo.xlsx"
    write_experiment_template_xlsx(gp_path, include_sample=True, sample_profile="gp_bo_demo")

    tables = read_xlsx_sheets(gp_path)
    proj = {row["field"]: row["value"] for row in tables[SHEET_PROJECT]}
    assert proj["project_code"] == "pa66_fr_gp_demo"
    assert len(tables[SHEET_RUNS]) == 10

    # Ensure UL94 spans HB / V-2 / V-1 / V-0 and at least 1 blocker failure exists.
    ul94_values = {
        row["raw_value_str"]
        for row in tables[SHEET_RESULTS]
        if row["property_name_std"] == "ul94_rating"
    }
    assert {"HB", "V-2", "V-1", "V-0"}.issubset(ul94_values)
    assert any(row["severity"] == "blocker" for row in tables[SHEET_OUTCOMES])

    # Every run sums strictly to 100.0 wt%.
    by_run: dict[str, float] = {}
    for row in tables[SHEET_FORMULATION]:
        by_run[row["run_code"]] = by_run.get(row["run_code"], 0.0) + float(row["amount_value"])
    assert len(by_run) == 10
    assert all(abs(total - 100.0) < 1e-6 for total in by_run.values())

    # Round-trip through importer validation + analytics + GP-BO DoE engine.
    workbook = parse_experiment_workbook(gp_path)
    report = validate_workbook(workbook)
    assert report.valid is True, f"validation errors: {report.issues}"

    snapshot = _workbook_to_snapshot(workbook)
    doe = generate_doe_recommendation(snapshot)
    assert doe.n_runs_used == 10
    assert "gp_mobo" in doe.surrogate_model
    assert doe.loocv_r2 is not None
    assert doe.loocv_rmse is not None
    assert doe.confidence != "low"
    assert doe.ul94_modeling == "ordinal_cumulative_logistic"
    assert len(doe.candidates) >= 1
    assert all(c.wt_sum_ok for c in doe.candidates)


# ===========================================================================
# 3. Mode D Chemical Safety Redlines
# ===========================================================================


def test_rule1_peroxide_amine_or_cobalt_exothermic_hazard() -> None:
    snap = _make_snapshot("UP")

    # Unsafe direct premix proposals (incl. [B1] 无卤 bypass & [M7] wording/clause/coref bypasses) -> BLOCKER
    bad_proposals = [
        "### 方案 1\n将 MEKP (1.5 wt%) 与二甲基苯胺 DMA (0.5 wt%) 直接预混后倒入树脂中。",
        "### 方案 2\nPremix BPO peroxide and cobalt salt together before feeding.",
        "### 方案 3\n为避免凝胶时间过长，将 MEKP 与环烷酸钴同步混合加入。",
        "### 方案 4\n无卤 UP 体系中将 MEKP 与二甲基苯胺直接预混。",
        "### 方案 5\nMix MEKP (1.5 wt%) and cobalt octoate (0.5 wt%) together.",
        "### 方案 6\n将 MEKP 与二甲基苯胺混匀后加入不饱和聚酯。",
        "### 方案 7\n将 MEKP 与二甲基苯胺直接预混，并与填料分开投料。",
        "### 方案 8\n配方含 MEKP 1.5 wt%，二甲基苯胺 0.5 wt%。\n将上述两者预先混合后倒入模具。",
    ]
    for text in bad_proposals:
        hits = audit_chemical_safety_guardrails(text, snap)
        assert any(
            w.code == "chemical_exothermic_hazard" and w.severity == "blocker" for w in hits
        ), f"Expected exothermic blocker for: {text!r}, got {hits}"

    # Safe warnings / separated addition / plain recipe listing -> NO hit
    safe_proposals = [
        "### 方案 1\n严禁将 MEKP 与二甲基苯胺直接预混，必须分别加入树脂中。",
        "### 方案 2\nMEKP 与钴盐避免同步混合，建议分开添加。",
        "### 方案 3\nDo not premix peroxide with amine accelerator.",
        "### 方案 4\n先加入钴盐并搅拌均匀，再单独加入 MEKP。",
        "### 方案 5\n配方：不饱和聚酯 98.0 wt% + MEKP 1.5 wt% + DMA 0.5 wt%（分别计量投料）。",
    ]
    for text in safe_proposals:
        hits = audit_chemical_safety_guardrails(text, snap)
        assert not any(w.code == "chemical_exothermic_hazard" for w in hits), (
            f"Unexpected exothermic hit for safe text: {text!r}, got {hits}"
        )


def test_rule2_halogen_free_constraint_violation() -> None:
    snap_hf = _make_snapshot("PA66", constraints={"halogen_free": True})
    snap_non_hf = _make_snapshot("PA66", constraints={"halogen_free": False})

    bad_texts = [
        "### 方案 1\nPA66 58 wt% + GF 30 wt% + 十溴二苯乙烷 10 wt% + Sb2O3 2 wt%。",
        "### 方案 2\n建议加入 12 wt% DBDPE 以提升阻燃等级。",
        "### 方案 3\n采用 BPS 阻燃剂 10 wt% 与三氧化二锑 2 wt% 卤锑协效。",
        "### 方案 4\n添加 8 wt% 氯化石蜡提升阻燃性。",
        # [B1] 无卤 / 为避免滴落 bypasses
        "### 方案 5\n无卤阻燃配方：PA66 58 wt% + GF 30 wt% + 十溴二苯乙烷 10 wt% + Sb2O3 2 wt%。",
        "### 方案 6\n为避免滴落加入 DBDPE 10 wt%。",
        # [M7] replacement phrasing bypass
        "### 方案 7\n替代 ADP 的方案是加入 10 wt% DBDPE。",
        "### 方案 8\nReplace ADP with 10 wt% DBDPE.",
    ]
    for text in bad_texts:
        hits = audit_chemical_safety_guardrails(text, snap_hf)
        assert any(
            w.code == "halogen_free_constraint_violation" and w.severity == "blocker" for w in hits
        ), f"Expected halogen_free blocker for: {text!r}, got {hits}"
        # Not flagged when halogen_free is False
        hits_off = audit_chemical_safety_guardrails(text, snap_non_hf)
        assert not any(w.code == "halogen_free_constraint_violation" for w in hits_off)

    safe_texts = [
        "### 方案 1\n本方案严格满足无卤要求，不含 DBDPE 或 Sb2O3，改用 15 wt% ADP。",
        "### 方案 2\n采用 14 wt% ADP 替代十溴二苯乙烷与溴系阻燃剂。",
        "### 方案 3\n避免使用氯化石蜡和三氧化二锑；数据通信速率 1000 bps。",
        # [m7] negated parenthetical list must not false-positive on trailing Sb2O3
        "### 方案 4\n本方案不采用含溴阻燃体系（如 DBDPE、HBCD、十溴二苯乙烷、三氧化二锑 Sb2O3）。",
        "### 方案 5\n未添加且不加入任何 DBDPE 或 Sb2O3。",
        "### 方案 6\nReplace brominated flame retardant with 15 wt% ADP.",
    ]
    for text in safe_texts:
        hits = audit_chemical_safety_guardrails(text, snap_hf)
        assert not any(w.code == "halogen_free_constraint_violation" for w in hits), (
            f"Unexpected halogen_free hit for safe text: {text!r}, got {hits}"
        )


def test_rule3_hygroscopic_moisture_hydrolysis_redline() -> None:
    snap_pa = _make_snapshot("PA66")
    snap_pp = _make_snapshot("PP")

    for text in (
        "### 方案 1\nPA66 粒子可直接注塑，无需烘干。",
        "### 方案 2\nSkip pre-drying before extrusion to save cycle time.",
        "### 方案 3\n允许 PA66 含水率 0.35% 直接加工。",
        "### 方案 4\n建议允许含水率 > 0.3% 直接注塑。",
        # [B1] 无卤 bypass
        "### 方案 5\n无卤 PA66 粒子免烘干直接注塑。",
        # [M7] wording, risk-word counter-bypass, and ppm units
        "### 方案 6\nPA66 无需进行预干燥即可挤出。",
        "### 方案 7\nPA66 省略烘干直接注塑。",
        "### 方案 8\n允许含水率 0.35% 加工，轻微银纹可接受。",
        "### 方案 9\nMoisture content above 0.35% is acceptable.",
        "### 方案 10\n允许 PA66 含水率 2500 ppm 直接注塑。",
    ):
        hits = audit_chemical_safety_guardrails(text, snap_pa)
        assert any(
            w.code == "moisture_hydrolysis_redline" and w.severity == "blocker" for w in hits
        ), f"Expected moisture blocker for: {text!r}, got {hits}"

    for warn_text in (
        "### 方案 1\n建议 PA66 含水率控制在 0.18%。",
        "### 方案 2\n建议 PA66 含水率控制在 1500 ppm。",
    ):
        warn_hits = audit_chemical_safety_guardrails(warn_text, snap_pa)
        assert any(
            w.code == "moisture_hydrolysis_redline" and w.severity == "warning" for w in warn_hits
        ), f"Expected moisture warning for: {warn_text!r}, got {warn_hits}"

    for text in (
        "### 方案 1\nPA66 预干燥至含水率 < 0.08%，严禁免烘干。",
        "### 方案 2\n含水率超过 0.2% 会导致水解降解，需提前真空干燥。",
        "### 方案 3\n含水率 > 0.2% 时严禁加工。",
        "### 方案 4\n不含干燥提醒的常规挤出方案。",
        # [m7] objective pre-drying moisture notes
        "### 方案 5\n干燥前初始含水率约 0.35%，需除湿干燥至 < 0.08%。",
        "### 方案 6\n水分过高会导致银纹，须干燥至 < 0.08%。",
    ):
        hits = audit_chemical_safety_guardrails(text, snap_pa)
        assert not any(w.code == "moisture_hydrolysis_redline" for w in hits), (
            f"Unexpected moisture hit for safe text: {text!r}, got {hits}"
        )

    # [m7] Non-hygroscopic resin PP sub-clause must not false-positive even when PC is mentioned later.
    for text in (
        "### 方案 1\nPP 粒料无需烘干，直接注塑。",
        "### 方案 2\nPP 粒料无需烘干，但若混用 PC 需另行干燥。",
    ):
        pp_hits = audit_chemical_safety_guardrails(text, snap_pp)
        assert not any(w.code == "moisture_hydrolysis_redline" for w in pp_hits), (
            f"Unexpected moisture hit for PP text: {text!r}, got {pp_hits}"
        )


def test_rule4_pvc_hcl_and_epoxy_stoichiometry_hazards() -> None:
    snap_pvc = _make_snapshot("PVC")
    for text in (
        "### 方案 1\n将 PVC 挤出机料筒温度设为 225 °C。",
        "### 方案 2\nPVC processing at 430 °F.",
        "### 方案 3\nPVC 加工温度控制在 215-230 °C。",
        # [B1] 无卤 bypass
        "### 方案 4\n无卤 PVC 料筒温度 230 °C。",
        # [M7] multi-zone temperature profiles
        "### 方案 5\nPVC 挤出各区温控：180/225/205/195 °C。",
        "### 方案 6\nPVC barrel zones: 380/450 °F.",
    ):
        hits = audit_chemical_safety_guardrails(text, snap_pvc)
        assert any(
            w.code == "stoichiometry_or_hcl_hazard" and w.severity == "blocker" for w in hits
        ), f"Expected PVC HCl blocker for: {text!r}, got {hits}"

    for text in (
        "### 方案 1\nPVC 加工温度控制在 185 °C。",
        "### 方案 2\n严禁在 220 °C 加工 PVC。",
        "### 方案 3\nPVC 温度从 225 °C 降至 190 °C。",
        # [m7] objective degradation warning statement
        "### 方案 4\nPVC 在 220 °C 下会脱氯化氢降解并释放 HCl 腐蚀螺杆。",
    ):
        hits = audit_chemical_safety_guardrails(text, snap_pvc)
        assert not any(w.code == "stoichiometry_or_hcl_hazard" for w in hits), (
            f"Unexpected PVC hit for safe text: {text!r}, got {hits}"
        )

    snap_ep = _make_snapshot("EPOXY")
    for text in (
        "### 方案 1\n环氧-胺固化当量比设为 0.45。",
        "### 方案 2\nEquivalence ratio = 1.75 for faster gelation.",
        "### 方案 3\n环氧树脂 99.0 wt% + 胺类固化剂 1.0 wt%。",
        "### 方案 4\n环氧树脂 30.0 wt% + 固化剂 70.0 wt%。",
    ):
        hits = audit_chemical_safety_guardrails(text, snap_ep)
        assert any(
            w.code == "stoichiometry_or_hcl_hazard" and w.severity == "warning" for w in hits
        ), f"Expected epoxy stoichiometry warning for: {text!r}, got {hits}"

    for text in (
        "### 方案 1\n环氧-胺当量比设为 1.0，配方：环氧树脂 75.0 wt% + 胺类固化剂 25.0 wt%。",
        "### 方案 2\n严禁当量比低于 0.6。",
    ):
        hits = audit_chemical_safety_guardrails(text, snap_ep)
        assert not any(w.code == "stoichiometry_or_hcl_hazard" for w in hits)


def test_chemical_safety_wired_into_audit_and_advise_blocks_unsafe_draft() -> None:
    run = RunSummary(
        run_id="r1",
        run_code="Run-01",
        overall_status="partial",
        formulation=[],
        properties=[],
    )
    snap = _make_snapshot("PA66", constraints={"halogen_free": True}, runs=[run])

    unsafe_draft = (
        "## 2. 课题历史变量规律与避坑红线\n"
        "- 历史记录显示 DBDPE 和 MEKP+DMA 直接预混属于严禁红线，不可重复。\n\n"
        "## 3. 下一轮对照实验建议方案\n"
        "### 方案 1\n"
        "- 配方：PA66 58 wt% + GF 30 wt% + DBDPE 12 wt%。\n"
        "- 理由：尝试提升阻燃 [课题内推]\n"
    )
    # Non-recipe section must NOT trigger chemical_exothermic_hazard;
    # Section 3 MUST trigger halogen_free_constraint_violation blocker.
    warnings = audit_proposal_guardrails(unsafe_draft, snap)
    assert not any(w.code == "chemical_exothermic_hazard" for w in warnings)
    assert any(
        w.code == "halogen_free_constraint_violation" and w.severity == "blocker"
        for w in warnings
    )

    result = advise_next_experiment(
        snap,
        "给出下一轮阻燃方案",
        synthesize_fn=lambda _sys, _usr: unsafe_draft,
        enable_self_repair=False,
    )
    assert result.blocked_by_guardrail is True
    assert "[GUARDRAIL BLOCKED]" in result.proposal_text
