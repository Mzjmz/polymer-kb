"""Offline unit tests for Wave 6D Track 2 (`clone_and_draft.py`)."""

from __future__ import annotations

import io
import json
import math
import zipfile
from dataclasses import dataclass
from typing import Any, Self

import pytest

from polymer_kb.experiments.clone_and_draft import (
    MAX_DOCX_MEMBERS,
    MAX_DOCX_UNCOMPRESSED_BYTES,
    MAX_REPORT_BYTES,
    REPORT_DRAFT_REASON_CODE,
    CloneRunRequest,
    ConfirmDraftRequest,
    clone_and_commit_run,
    compute_run_changed_variables,
    confirm_staged_report_draft,
    dashscope_report_draft_extractor,
    extract_report_text,
    extract_run_draft_from_text,
    stage_report_draft_for_review,
)
from polymer_kb.experiments.models import (
    ExperimentRunInput,
    FormulationComponentInput,
    OutcomeNoteInput,
    ProcessParamInput,
    RunSummary,
    TargetSpecItem,
    TestResultInput,
    deterministic_project_id,
    deterministic_run_id,
    project_scope_tag,
)

# ---------------------------------------------------------------------------
# Minimal In-Memory Fake PostgreSQL Connection
# ---------------------------------------------------------------------------


@dataclass
class _RecordedStmt:
    sql: str
    params: dict[str, Any]


class _FakeCursor:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self._rows = list(rows or [])

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[Any]:
        return list(self._rows)


class _FakeConn:
    """In-memory fake psycopg3 connection supporting both execute() and cursor(dict_row)."""

    def __init__(
        self,
        *,
        project_code: str = "pa66_fr_demo",
        polymer_family: str = "PA66",
        project_notes: str = "Existing project notes",
        runs: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.project_code = project_code
        self.project_id = deterministic_project_id(project_code)
        self.scope_tag = project_scope_tag(project_code)
        self.polymer_family = polymer_family
        self.project_notes = project_notes
        self.statements: list[_RecordedStmt] = []
        self.next_review_id = 1

        self.raw_documents: dict[str, dict[str, Any]] = {}
        self.parsed_blocks: dict[str, dict[str, Any]] = {}
        self.review_queue: dict[int, dict[str, Any]] = {}
        self.experiment_runs: dict[str, dict[str, Any]] = {}
        self.formulation_components: dict[str, list[dict[str, Any]]] = {}
        self.process_parameters: dict[str, list[dict[str, Any]]] = {}
        self.experiment_outcomes: dict[str, list[dict[str, Any]]] = {}
        self.material_properties: dict[str, list[dict[str, Any]]] = {}
        self.outbox: list[dict[str, Any]] = []

        if runs:
            for rcode, data in runs.items():
                rid = deterministic_run_id(project_code, rcode)
                doc_id = f"doc_exp_{rid[-12:]}"
                parent_code = data.get("parent_run_code")
                parent_id = (
                    deterministic_run_id(project_code, parent_code) if parent_code else None
                )
                self.experiment_runs[rid] = {
                    "run_id": rid,
                    "project_id": self.project_id,
                    "run_code": rcode,
                    "parent_run_id": parent_id,
                    "doc_id": doc_id,
                    "run_date": data.get("run_date"),
                    "operator": data.get("operator"),
                    "hypothesis_text": data.get("hypothesis_text"),
                    "overall_status": data.get("overall_status", "completed"),
                    "changed_variables_json": list(data.get("changed_variables", [])),
                }
                self.formulation_components[rid] = [
                    dict(item, run_id=rid, component_id=idx)
                    for idx, item in enumerate(data.get("formulation", []), start=1)
                ]
                self.process_parameters[rid] = [
                    dict(item, run_id=rid, param_id=idx)
                    for idx, item in enumerate(data.get("process_params", []), start=1)
                ]
                self.experiment_outcomes[rid] = [
                    dict(item, run_id=rid, outcome_id=idx)
                    for idx, item in enumerate(data.get("outcomes", []), start=1)
                ]
                self.material_properties[doc_id] = list(data.get("properties", []))

    def cursor(self, **_kwargs: Any) -> _FakeCursor:
        conn = self

        class _BoundCursor(_FakeCursor):
            def execute(self, sql: str, params: dict[str, Any] | None = None) -> _FakeCursor:
                res = conn.execute(sql, params)
                self._rows = res._rows
                return res

        return _BoundCursor()

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> _FakeCursor:
        norm = " ".join(sql.split())
        low = norm.lower()
        bound = dict(params or {})
        self.statements.append(_RecordedStmt(sql=norm, params=bound))

        # --- SELECTs ---
        if "from research_projects" in low and "where project_code =" in low:
            if bound.get("code") == self.project_code and bound.get("scope") == self.scope_tag:
                return _FakeCursor(
                    [
                        {
                            "project_id": self.project_id,
                            "project_code": self.project_code,
                            "scope_tag": self.scope_tag,
                            "title": "PA66 FR Demo",
                            "polymer_family": self.polymer_family,
                            "status": "active",
                            "target_spec_json": [
                                TargetSpecItem(
                                    property_name_std="tensile_strength",
                                    op=">=",
                                    target_value=140.0,
                                    unit="MPa",
                                ).model_dump(mode="json")
                            ],
                            "constraints_json": {"max_melt_temp_c": 300},
                            "notes": self.project_notes,
                        }
                    ]
                )
            return _FakeCursor([])

        if low.startswith("select notes from research_projects"):
            if bound.get("project_id") == self.project_id:
                return _FakeCursor([(self.project_notes,)])
            return _FakeCursor([])

        if "from experiment_runs" in low and "where project_id =" in low:
            rows = [
                r
                for r in self.experiment_runs.values()
                if r["project_id"] == bound.get("project_id")
            ]
            rows.sort(key=lambda r: r["run_code"])
            return _FakeCursor(rows)

        if low.startswith("select run_id from experiment_runs"):
            pid = bound.get("parent_run_id")
            if pid in self.experiment_runs:
                return _FakeCursor([(pid,)])
            return _FakeCursor([])

        if "from formulation_components" in low:
            out: list[dict[str, Any]] = []
            for rid in bound.get("run_ids", []):
                out.extend(self.formulation_components.get(rid, []))
            return _FakeCursor(out)

        if "from process_parameters" in low:
            out = []
            for rid in bound.get("run_ids", []):
                out.extend(self.process_parameters.get(rid, []))
            return _FakeCursor(out)

        if "from material_properties" in low:
            out = []
            for doc_id in bound.get("doc_ids", []):
                out.extend(self.material_properties.get(doc_id, []))
            return _FakeCursor(out)

        if "from experiment_outcomes" in low:
            out = []
            for rid in bound.get("run_ids", []):
                out.extend(self.experiment_outcomes.get(rid, []))
            return _FakeCursor(out)

        if "from review_queue q join raw_documents rd" in low:
            rev_id = bound.get("review_id")
            scope = bound.get("scope")
            entry = self.review_queue.get(rev_id)  # type: ignore[arg-type]
            if entry is None:
                return _FakeCursor([])
            doc = self.raw_documents.get(entry["doc_id"])
            if doc is None or doc.get("scope_tag") != scope:
                return _FakeCursor([])
            return _FakeCursor([dict(entry, scope_tag=doc["scope_tag"])])

        if low.startswith("select block_id from parsed_blocks"):
            return _FakeCursor([])

        if low.startswith("select grade_id from material_grades"):
            return _FakeCursor([])

        # --- WRITES ---
        if low.startswith("insert into research_projects"):
            self.project_notes = bound.get("notes")
            return _FakeCursor([])

        if low.startswith("insert into raw_documents"):
            doc_id = bound["doc_id"]
            doc_type = "PROJECT_REPORT" if "'PROJECT_REPORT'" in norm else "LAB_EXPERIMENT"
            self.raw_documents[doc_id] = {
                "doc_id": doc_id,
                "scope_tag": bound["scope_tag"],
                "doc_type": doc_type,
                "polymer_family": bound["polymer_family"],
                "file_name": bound["file_name"],
            }
            return _FakeCursor([])

        if low.startswith("insert into parsed_blocks"):
            self.parsed_blocks[bound["block_id"]] = dict(bound)
            return _FakeCursor([])

        if low.startswith("insert into review_queue"):
            rid = self.next_review_id
            self.next_review_id += 1
            payload = bound.get("payload_json")
            if isinstance(payload, str):
                payload = json.loads(payload)
            self.review_queue[rid] = {
                "review_id": rid,
                "prop_id": None,
                "block_id": bound.get("block_id"),
                "doc_id": bound["doc_id"],
                "reason_code": bound["reason_code"],
                "status": "open",
                "reviewer_note": None,
                "payload_json": payload,
            }
            return _FakeCursor([(rid,)])

        if low.startswith("update review_queue"):
            rev_id = bound["review_id"]
            if rev_id in self.review_queue:
                self.review_queue[rev_id]["status"] = "resolved"
                self.review_queue[rev_id]["reviewer_note"] = bound.get("note")
            return _FakeCursor([])

        if low.startswith("insert into experiment_runs"):
            rid = bound["run_id"]
            changed = bound.get("changed_variables_json")
            if isinstance(changed, str):
                changed = json.loads(changed)
            self.experiment_runs[rid] = {
                "run_id": rid,
                "project_id": bound["project_id"],
                "run_code": bound["run_code"],
                "parent_run_id": bound["parent_run_id"],
                "doc_id": bound["doc_id"],
                "run_date": bound["run_date"],
                "operator": bound["operator"],
                "hypothesis_text": bound["hypothesis_text"],
                "overall_status": bound["overall_status"],
                "changed_variables_json": changed,
            }
            return _FakeCursor([])

        if low.startswith("update experiment_runs"):
            rid = bound["run_id"]
            if rid in self.experiment_runs:
                self.experiment_runs[rid]["parent_run_id"] = bound["parent_run_id"]
            return _FakeCursor([])

        if low.startswith("delete from formulation_components"):
            self.formulation_components[bound["run_id"]] = []
            return _FakeCursor([])

        if low.startswith("insert into formulation_components"):
            self.formulation_components.setdefault(bound["run_id"], []).append(dict(bound))
            return _FakeCursor([])

        if low.startswith("delete from process_parameters"):
            self.process_parameters[bound["run_id"]] = []
            return _FakeCursor([])

        if low.startswith("insert into process_parameters"):
            self.process_parameters.setdefault(bound["run_id"], []).append(dict(bound))
            return _FakeCursor([])

        if low.startswith("delete from experiment_outcomes"):
            self.experiment_outcomes[bound["run_id"]] = []
            return _FakeCursor([])

        if low.startswith("insert into experiment_outcomes"):
            self.experiment_outcomes.setdefault(bound["run_id"], []).append(dict(bound))
            return _FakeCursor([])

        if low.startswith("delete from material_properties"):
            self.material_properties[bound["doc_id"]] = []
            return _FakeCursor([])

        if low.startswith("insert into material_properties"):
            self.material_properties.setdefault(bound["doc_id"], []).append(dict(bound))
            return _FakeCursor([])

        if low.startswith("insert into milvus_sync_outbox"):
            self.outbox.append(dict(bound))
            return _FakeCursor([])

        return _FakeCursor([])

    def write_statements(self) -> list[_RecordedStmt]:
        return [
            s
            for s in self.statements
            if s.sql.upper().startswith(("INSERT ", "UPDATE ", "DELETE "))
        ]


def _seed_conn() -> _FakeConn:
    return _FakeConn(
        runs={
            "Run-01": {
                "overall_status": "completed",
                "run_date": "2026-11-01",
                "operator": "Alice",
                "formulation": [
                    {
                        "component_role": "matrix",
                        "material_name": "PA66",
                        "amount_value": 65.0,
                        "amount_unit": "wt%",
                    },
                    {
                        "component_role": "filler",
                        "material_name": "GF30",
                        "amount_value": 30.0,
                        "amount_unit": "wt%",
                    },
                    {
                        "component_role": "toughener",
                        "material_name": "POE-g-MAH",
                        "amount_value": 5.0,
                        "amount_unit": "wt%",
                    },
                ],
                "process_params": [
                    {
                        "stage": "compounding",
                        "param_name_std": "melt_temp_c",
                        "raw_value_str": "275 °C",
                        "si_value": 275.0,
                        "si_unit": "°C",
                    },
                    {
                        "stage": "compounding",
                        "param_name_std": "screw_speed_rpm",
                        "raw_value_str": "300 rpm",
                        "si_value": 300.0,
                        "si_unit": "rpm",
                    },
                ],
            },
            "Run-02": {
                "parent_run_code": "Run-01",
                "overall_status": "partial",
                "run_date": "2026-11-05",
                "formulation": [
                    {
                        "component_role": "matrix",
                        "material_name": "PA66",
                        "amount_value": 55.0,
                        "amount_unit": "wt%",
                    },
                    {
                        "component_role": "filler",
                        "material_name": "GF30",
                        "amount_value": 30.0,
                        "amount_unit": "wt%",
                    },
                    {
                        "component_role": "flame_retardant",
                        "material_name": "OP1230",
                        "amount_value": 15.0,
                        "amount_unit": "wt%",
                    },
                ],
                "process_params": [],
            },
        }
    )


def _build_docx_bytes(document_xml: str, extra_files: dict[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/></Types>',
        )
        zf.writestr("word/document.xml", document_xml)
        for name, data in (extra_files or {}).items():
            zf.writestr(name, data)
    return buf.getvalue()


def _build_minimal_pdf_bytes(text: str) -> bytes:
    """Build a valid single-page PDF containing extractable ASCII text."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        b"4 0 obj\n<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(out.tell())
        out.write(obj)
    xref_pos = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    out.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.write(f"{off:010d} 00000 n \n".encode("ascii"))
    out.write(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return out.getvalue()


# ---------------------------------------------------------------------------
# Engine A: Clone-and-Tweak Tests
# ---------------------------------------------------------------------------


def test_compute_run_changed_variables_diffs_all_cases() -> None:
    parent = RunSummary(
        run_id="run_p",
        run_code="Run-01",
        overall_status="completed",
        formulation=[
            FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=65, amount_unit="wt%"),
            FormulationComponentInput(component_role="toughener", material_name="POE-g-MAH", amount_value=5, amount_unit="wt%"),
            FormulationComponentInput(component_role="toughener", material_name="EPDM", amount_value=3, amount_unit="wt%"),
        ],
        process_params=[
            ProcessParamInput(stage="compounding", param_name_std="melt_temp_c", raw_value_str="275 °C", si_value=275, si_unit="°C"),
            ProcessParamInput(stage="drying", param_name_std="drying_temp_c", raw_value_str="80 °C", si_value=80, si_unit="°C"),
        ],
    )
    candidate = ExperimentRunInput(
        run_code="Run-03",
        parent_run_code="Run-01",
        formulation=[
            FormulationComponentInput(component_role="matrix", material_name="pa66", amount_value=65, amount_unit="wt%"),
            FormulationComponentInput(component_role="toughener", material_name="POE-g-MAH", amount_value=4, amount_unit="wt%"),
            FormulationComponentInput(component_role="compatibilizer", material_name="MAH-g-PP", amount_value=2, amount_unit="wt%"),
        ],
        process_params=[
            ProcessParamInput(stage="compounding", param_name_std="melt_temp_c", raw_value_str="270 °C", si_value=270, si_unit="°C"),
            ProcessParamInput(stage="injection", param_name_std="mold_temp_c", raw_value_str="90 °C", si_value=90, si_unit="°C"),
        ],
    )

    diffs = compute_run_changed_variables(parent, candidate)
    assert "POE-g-MAH: 5 -> 4 wt%" in diffs
    assert "+compatibilizer: MAH-g-PP 2 wt%" in diffs
    assert "-toughener: EPDM 3 wt%" in diffs
    assert "compounding.melt_temp_c: 275 -> 270 °C" in diffs
    assert "+injection.mold_temp_c: 90 °C" in diffs
    assert "-drying.drying_temp_c: 80 °C" in diffs
    # Case-insensitive unchanged matrix should NOT appear
    assert not any("PA66" in d or "pa66" in d for d in diffs)


def test_clone_dry_run_valid_and_validation_errors() -> None:
    conn = _seed_conn()
    scope = "project:pa66_fr_demo"

    # Cross-scope returns None with zero DB statements
    cross = clone_and_commit_run(
        conn,
        "pa66_fr_demo",
        CloneRunRequest(parent_run_code="Run-01", new_run_code="Run-03", dry_run=True),
        caller_scope_filter="project:other",
    )
    assert cross is None
    assert conn.statements == []

    # Valid dry-run: zero writes
    valid_req = CloneRunRequest(
        parent_run_code="Run-01",
        new_run_code="Run-03",
        run_date="2026-11-10",
        formulation=[
            FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=64, amount_unit="wt%"),
            FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30, amount_unit="wt%"),
            FormulationComponentInput(component_role="toughener", material_name="POE-g-MAH", amount_value=4, amount_unit="wt%"),
            FormulationComponentInput(component_role="compatibilizer", material_name="MAH-g-PP", amount_value=2, amount_unit="wt%"),
        ],
        process_params=[
            ProcessParamInput(stage="compounding", param_name_std="melt_temp_c", raw_value_str="270 °C", si_value=270, si_unit="°C"),
            ProcessParamInput(stage="compounding", param_name_std="screw_speed_rpm", raw_value_str="300 rpm", si_value=300, si_unit="rpm"),
        ],
        test_results=[
            TestResultInput(property_name_std="tensile_strength", raw_value_str="145", raw_unit="MPa", condition_state="dry"),
        ],
        dry_run=True,
    )
    resp = clone_and_commit_run(conn, "pa66_fr_demo", valid_req, caller_scope_filter=scope)
    assert resp is not None
    assert resp.valid is True
    assert resp.dry_run is True
    assert math.isclose(resp.wt_sum or 0.0, 100.0, abs_tol=1e-6)
    assert "POE-g-MAH: 5 -> 4 wt%" in resp.changed_variables
    assert "+compatibilizer: MAH-g-PP 2 wt%" in resp.changed_variables
    assert "compounding.melt_temp_c: 275 -> 270 °C" in resp.changed_variables
    assert conn.write_statements() == []

    # wt% != 100 conservation error
    bad_wt = valid_req.model_copy(
        update={
            "formulation": [
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=60, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30, amount_unit="wt%"),
            ],
            "dry_run": False,
        }
    )
    resp_bad_wt = clone_and_commit_run(conn, "pa66_fr_demo", bad_wt, caller_scope_filter=scope)
    assert resp_bad_wt is not None and resp_bad_wt.valid is False
    assert math.isclose(resp_bad_wt.wt_sum or 0.0, 90.0, abs_tol=1e-6)
    assert any("100.0" in i.message for i in resp_bad_wt.issues)
    assert conn.write_statements() == []

    # Missing parent_run_code
    bad_parent = valid_req.model_copy(update={"parent_run_code": "Run-99"})
    resp_bad_parent = clone_and_commit_run(conn, "pa66_fr_demo", bad_parent, caller_scope_filter=scope)
    assert resp_bad_parent is not None and resp_bad_parent.valid is False
    assert any(i.field == "parent_run_code" for i in resp_bad_parent.issues)

    # Duplicate new_run_code without allow_overwrite
    dup_req = valid_req.model_copy(update={"new_run_code": "Run-02", "allow_overwrite": False})
    resp_dup = clone_and_commit_run(conn, "pa66_fr_demo", dup_req, caller_scope_filter=scope)
    assert resp_dup is not None and resp_dup.valid is False
    assert any("already exists" in i.message for i in resp_dup.issues)

    # NUL byte rejected
    nul_req = valid_req.model_copy(update={"hypothesis_text": "bad\x00text"})
    resp_nul = clone_and_commit_run(conn, "pa66_fr_demo", nul_req, caller_scope_filter=scope)
    assert resp_nul is not None and resp_nul.valid is False
    assert any("NUL" in i.message for i in resp_nul.issues)


def test_clone_commit_preserves_siblings_notes_and_sets_parent_run_id() -> None:
    conn = _seed_conn()
    scope = "project:pa66_fr_demo"
    run01_id = deterministic_run_id("pa66_fr_demo", "Run-01")
    run02_id = deterministic_run_id("pa66_fr_demo", "Run-02")
    run03_id = deterministic_run_id("pa66_fr_demo", "Run-03")

    req = CloneRunRequest(
        parent_run_code="Run-01",
        new_run_code="Run-03",
        run_date="2026-11-12",
        operator="Bob",
        formulation=[
            FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=66, amount_unit="wt%"),
            FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30, amount_unit="wt%"),
            FormulationComponentInput(component_role="toughener", material_name="POE-g-MAH", amount_value=4, amount_unit="wt%"),
        ],
        test_results=[
            TestResultInput(property_name_std="tensile_strength", raw_value_str="148", raw_unit="MPa", condition_state="dry"),
        ],
        outcomes=[
            OutcomeNoteInput(outcome_type="observation", severity="info", summary_text="Smooth extrusion"),
        ],
        dry_run=False,
        enqueue_outbox=True,
    )
    resp = clone_and_commit_run(conn, "pa66_fr_demo", req, caller_scope_filter=scope)
    assert resp is not None
    assert resp.valid is True
    assert resp.dry_run is False
    assert resp.runs_imported == 1
    assert resp.properties_imported == 1
    assert resp.outcomes_imported == 1
    assert resp.outbox_enqueued == 2

    # Sibling runs untouched
    assert run01_id in conn.experiment_runs
    assert run02_id in conn.experiment_runs
    assert run03_id in conn.experiment_runs
    # parent_run_id wired to existing DB parent Run-01
    assert conn.experiment_runs[run03_id]["parent_run_id"] == run01_id
    # research_projects.notes preserved!
    assert conn.project_notes == "Existing project notes"

    # allow_overwrite=True succeeds on Run-02
    overwrite_req = req.model_copy(update={"new_run_code": "Run-02", "allow_overwrite": True})
    resp_ow = clone_and_commit_run(conn, "pa66_fr_demo", overwrite_req, caller_scope_filter=scope)
    assert resp_ow is not None and resp_ow.valid is True
    assert conn.experiment_runs[run02_id]["parent_run_id"] == run01_id


# ---------------------------------------------------------------------------
# Engine B: File Extraction & Security Tests
# ---------------------------------------------------------------------------


def test_extract_report_text_docx_pdf_txt_md() -> None:
    doc_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:body>
        <w:p><w:r><w:t>实验编号: Run-04</w:t></w:r></w:p>
        <w:p><w:r><w:t>基于 Run-01</w:t></w:r></w:p>
        <w:tbl>
          <w:tr>
            <w:tc><w:p><w:r><w:t>基体</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>PA66</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>65 wt%</w:t></w:r></w:p></w:tc>
          </w:tr>
        </w:tbl>
      </w:body>
    </w:document>"""
    docx_bytes = _build_docx_bytes(doc_xml)
    text_docx = extract_report_text(docx_bytes, filename="lab_report.docx")
    assert "实验编号: Run-04" in text_docx
    assert "基于 Run-01" in text_docx
    assert "基体 | PA66 | 65 wt%" in text_docx

    pdf_bytes = _build_minimal_pdf_bytes("Run-05 Tensile strength: 142 MPa")
    text_pdf = extract_report_text(pdf_bytes, filename="report.pdf")
    assert "[Page 1]" in text_pdf
    assert "Tensile strength: 142 MPa" in text_pdf

    text_txt = extract_report_text("拉伸强度: 140 MPa\x00".encode(), filename="note.txt")
    assert "\x00" not in text_txt
    assert "拉伸强度: 140 MPa" in text_txt

    text_gbk = extract_report_text("拉伸强度: 138 MPa".encode("gb18030"), filename="legacy.md")
    assert "拉伸强度: 138 MPa" in text_gbk

    with pytest.raises(ValueError, match="unsupported report extension"):
        extract_report_text(b"MZ...", filename="malware.exe")
    with pytest.raises(ValueError, match="empty"):
        extract_report_text(b"", filename="empty.txt")
    with pytest.raises(ValueError, match="maximum size"):
        extract_report_text(b"a" * (MAX_REPORT_BYTES + 1), filename="huge.txt")


def test_extract_report_text_docx_security_guards_and_deep_xml() -> None:
    minimal_xml = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>ok</w:t></w:r></w:p></w:body></w:document>"
    )

    # 1. Path traversal
    bad_path = _build_docx_bytes(minimal_xml, {"../evil.xml": b"<x/>"})
    with pytest.raises(ValueError, match="unsafe path"):
        extract_report_text(bad_path, filename="bad.docx")

    # 2. Too many members
    many = {f"word/extra_{i}.xml": b"<x/>" for i in range(MAX_DOCX_MEMBERS + 2)}
    too_many = _build_docx_bytes(minimal_xml, many)
    with pytest.raises(ValueError, match="too many members"):
        extract_report_text(too_many, filename="many.docx")

    # 3. Zip bomb (exceeds MAX_DOCX_UNCOMPRESSED_BYTES)
    bomb_bytes = _build_docx_bytes(minimal_xml, {"word/big.xml": b"A" * (MAX_DOCX_UNCOMPRESSED_BYTES + 1024)})
    with pytest.raises(ValueError, match="maximum uncompressed size"):
        extract_report_text(bomb_bytes, filename="bomb.docx")

    # 4. UTF-8 DOCTYPE / ENTITY
    dtd_utf8 = _build_docx_bytes('<!DOCTYPE foo [<!ENTITY xxe "bad">]>' + minimal_xml)
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        extract_report_text(dtd_utf8, filename="xxe_utf8.docx")

    # 5. UTF-16LE DOCTYPE / ENTITY
    dtd_utf16le = _build_docx_bytes(minimal_xml, {"word/xxe.xml": "<!ENTITY a 'b'>".encode("utf-16le")})
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        extract_report_text(dtd_utf16le, filename="xxe_utf16le.docx")

    # 6. Cross-chunk boundary DTD marker
    pad = b" " * (64 * 1024 - 4)
    dtd_split = _build_docx_bytes(minimal_xml, {"word/split.xml": pad + b"<!DOCTYPE x>"})
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        extract_report_text(dtd_split, filename="xxe_split.docx")

    # 7. 1,500-deep nested XML parses iteratively without RecursionError
    depth = 1500
    opening = "".join(f"<w:wrap{i}>" for i in range(depth))
    closing = "".join(f"</w:wrap{i}>" for i in reversed(range(depth)))
    deep_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p>{opening}<w:r><w:t>deep-ok</w:t></w:r>{closing}</w:p></w:body>"
        "</w:document>"
    )
    deep_docx = _build_docx_bytes(deep_xml)
    assert extract_report_text(deep_docx, filename="deep.docx") == "deep-ok"


# ---------------------------------------------------------------------------
# Engine B: LLM / Heuristic Extraction Tests
# ---------------------------------------------------------------------------


def test_extract_run_draft_llm_and_fallback_and_heuristics() -> None:
    # 1. LLM JSON wrapped in markdown fences
    def _fake_llm(_sys: str, _usr: str) -> str:
        return (
            "```json\n"
            '{"run_code": "Run-04", "parent_run_code": "Run-01", "overall_status": "pending_test", '
            '"formulation": [{"component_role": "matrix", "material_name": "PA66", "amount_value": 100, "amount_unit": "wt%"}], '
            '"process_params": [], "test_results": [], "outcomes": []}\n'
            "```"
        )

    draft, mode, warnings = extract_run_draft_from_text(
        "dummy report text",
        project_code="pa66_fr_demo",
        source_name="r4.docx",
        llm_extract_fn=_fake_llm,
    )
    assert mode == "llm"
    assert warnings == []
    assert draft.run_code == "Run-04"
    assert draft.parent_run_code == "Run-01"

    # 2. LLM failure falls back gracefully to heuristic
    def _boom_llm(_sys: str, _usr: str) -> str:
        raise RuntimeError("API timeout")

    zh_report = """\
    实验编号: Run-05
    基于 Run-01
    日期: 2026-11-15
    实验员: 张工
    实验目的: 降低熔体温度改善发黄问题
    基体 | PA66 | 55 wt%
    填料 | GF30 | 30 wt%
    阻燃剂 | OP1230 | 15 wt%
    熔体温度: 270 °C
    螺杆转速: 320 rpm
    拉伸强度: 142 MPa (ISO 527, 干态)
    弯曲模量: 8.5 GPa
    缺口冲击强度: 11.2 kJ/m²
    热变形温度: 245 °C
    阻燃等级: V0
    观察: 样条出现轻微脆性断裂和发黄现象
    """
    draft_fb, mode_fb, warn_fb = extract_run_draft_from_text(
        zh_report,
        project_code="pa66_fr_demo",
        source_name="r5.txt",
        llm_extract_fn=_boom_llm,
    )
    assert mode_fb == "heuristic"
    assert "llm_extraction_fallback_to_heuristic" in warn_fb
    assert draft_fb.run_code == "Run-05"
    assert draft_fb.parent_run_code == "Run-01"
    assert draft_fb.run_date == "2026-11-15"
    assert draft_fb.operator == "张工"
    assert len(draft_fb.formulation) == 3
    assert math.isclose(sum(c.amount_value for c in draft_fb.formulation), 100.0, abs_tol=1e-6)
    proc_map = {p.param_name_std: p.si_value for p in draft_fb.process_params}
    assert proc_map["melt_temp_c"] == 270.0
    assert proc_map["screw_speed_rpm"] == 320.0
    prop_map = {t.property_name_std: (t.raw_value_str, t.raw_unit) for t in draft_fb.test_results}
    assert prop_map["tensile_strength"] == ("142", "MPa")
    assert prop_map["flexural_modulus"] == ("8.5", "GPa")
    assert prop_map["notched_impact_kj_m2"] == ("11.2", "kJ/m2")
    assert prop_map["hdt"] == ("245", "°C")
    assert prop_map["ul94_rating"][0] == "V-0"
    assert any(o.severity == "warning" and o.failure_category in ("brittle_fracture", "thermal_degradation") for o in draft_fb.outcomes)

    # 3. English report without explicit run_code auto-suggests next Run-03 after seeded snapshot
    en_report = """\
    Operator: Bob
    Parent: Run-02
    - PA66 matrix 70 wt%
    - GF30 filler 30 wt%
    Barrel temp: 280 °C
    Tensile strength: 155 MPa (dry)
    UL-94: V-1
    Failure: specimen failed UL-94 vertical burn test.
    """
    draft_en, mode_en, _ = extract_run_draft_from_text(
        en_report,
        project_code="pa66_fr_demo",
        source_name="en.md",
        snapshot=None,
    )
    assert mode_en == "heuristic"
    assert draft_en.run_code == "Run-01"
    assert draft_en.parent_run_code == "Run-02"
    assert len(draft_en.formulation) == 2
    assert math.isclose(sum(c.amount_value for c in draft_en.formulation), 100.0, abs_tol=1e-6)
    assert draft_en.overall_status == "failed"
    assert any(o.severity == "blocker" for o in draft_en.outcomes)

    # 4. dashscope_report_draft_extractor wrapper check
    captured: dict[str, Any] = {}

    class _FakeResp:
        content = '{"run_code":"Run-09"}'

    class _FakeDSClient:
        def extract_structured(self, *args: Any, **kwargs: Any) -> _FakeResp:
            captured["args"] = args
            captured["kwargs"] = kwargs
            return _FakeResp()

    fn = dashscope_report_draft_extractor(_FakeDSClient(), model_id="qwen-max")  # type: ignore[arg-type]
    assert fn("sys", "usr") == '{"run_code":"Run-09"}'
    assert captured["kwargs"]["temperature"] == 0.0
    assert captured["args"][2] == "qwen-max"


# ---------------------------------------------------------------------------
# Engine B: Staging & Confirmation Tests
# ---------------------------------------------------------------------------


def test_stage_report_draft_never_writes_l5_tables() -> None:
    conn = _seed_conn()
    scope = "project:pa66_fr_demo"

    # Cross-scope returns None with zero DB queries
    assert (
        stage_report_draft_for_review(
            conn,
            project_code="pa66_fr_demo",
            caller_scope_filter="project:other",
            raw_bytes=b"Run-03\nPA66 100 wt%",
            filename="r3.txt",
        )
        is None
    )
    assert conn.statements == []

    report = (
        "实验编号: Run-03\n"
        "基于 Run-01\n"
        "PA66 65 wt%\n"
        "GF30 30 wt%\n"
        "OP1230 5 wt%\n"
        "拉伸强度: 146 MPa\n"
    ).encode()
    staged = stage_report_draft_for_review(
        conn,
        project_code="pa66_fr_demo",
        caller_scope_filter=scope,
        raw_bytes=report,
        filename="run03_draft.txt",
    )
    assert staged is not None
    assert staged.review_status == "open"
    assert staged.reason_code == REPORT_DRAFT_REASON_CODE
    assert staged.valid is True
    assert staged.review_id >= 1
    assert len(staged.draft.formulation) == 3
    assert math.isclose(sum(c.amount_value for c in staged.draft.formulation), 100.0, abs_tol=1e-6)
    assert len(staged.draft.test_results) == 1

    # HARD INVARIANT: ZERO writes to experiment_runs / formulation / process / outcomes / material_properties
    forbidden = (
        "experiment_runs",
        "formulation_components",
        "process_parameters",
        "experiment_outcomes",
        "material_properties",
    )
    for stmt in conn.write_statements():
        low = stmt.sql.lower()
        assert not any(tbl in low for tbl in forbidden), f"unexpected L5 write: {stmt.sql}"

    # Verify PROJECT_REPORT + review_queue row with prop_id=NULL & non-NULL block_id
    doc = conn.raw_documents[staged.doc_id]
    assert doc["doc_type"] == "PROJECT_REPORT"
    assert doc["scope_tag"] == scope
    q_row = conn.review_queue[staged.review_id]
    assert q_row["prop_id"] is None
    assert q_row["block_id"] is not None
    assert q_row["status"] == "open"
    assert q_row["reason_code"] == REPORT_DRAFT_REASON_CODE


def test_confirm_staged_report_draft_all_outcomes() -> None:
    conn = _seed_conn()
    scope = "project:pa66_fr_demo"

    # Seed an intentionally invalid draft (wt% = 90)
    bad_report = "实验编号: Run-04\n基于 Run-01\nPA66 60 wt%\nGF30 30 wt%\n".encode()
    staged = stage_report_draft_for_review(
        conn,
        project_code="pa66_fr_demo",
        caller_scope_filter=scope,
        raw_bytes=bad_report,
        filename="run04.txt",
    )
    assert staged is not None
    assert staged.valid is False
    assert len(staged.draft.formulation) == 2
    assert math.isclose(sum(c.amount_value for c in staged.draft.formulation), 90.0, abs_tol=1e-6)

    # 1. not_found (wrong review_id or wrong scope)
    st, res = confirm_staged_report_draft(
        conn,
        project_code="pa66_fr_demo",
        review_id=999,
        caller_scope_filter=scope,
        request=ConfirmDraftRequest(),
    )
    assert st == "not_found" and res is None

    st, res = confirm_staged_report_draft(
        conn,
        project_code="pa66_fr_demo",
        review_id=staged.review_id,
        caller_scope_filter="project:other",
        request=ConfirmDraftRequest(),
    )
    assert st == "not_found" and res is None

    # 2. invalid wt% stays open and writes zero L5 rows
    st, res = confirm_staged_report_draft(
        conn,
        project_code="pa66_fr_demo",
        review_id=staged.review_id,
        caller_scope_filter=scope,
        request=ConfirmDraftRequest(reviewer_note="trying unfixed"),
    )
    assert st == "invalid"
    assert res is not None and res.valid is False
    assert conn.review_queue[staged.review_id]["status"] == "open"
    assert deterministic_run_id("pa66_fr_demo", "Run-04") not in conn.experiment_runs

    # 3. wrong_kind (wrong reason_code)
    conn.review_queue[77] = {
        "review_id": 77,
        "prop_id": "prp_1",
        "block_id": "blk_1",
        "doc_id": staged.doc_id,
        "reason_code": "unit_conflict",
        "status": "open",
        "payload_json": {"project_code": "pa66_fr_demo"},
    }
    st, res = confirm_staged_report_draft(
        conn,
        project_code="pa66_fr_demo",
        review_id=77,
        caller_scope_filter=scope,
        request=ConfirmDraftRequest(),
    )
    assert st == "wrong_kind" and res is None

    # 4. ok with human-corrected draft (wt% sums to 100)
    fixed_draft = ExperimentRunInput(
        run_code="Run-04",
        parent_run_code="Run-01",
        overall_status="pending_test",
        formulation=[
            FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=65, amount_unit="wt%"),
            FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30, amount_unit="wt%"),
            FormulationComponentInput(component_role="toughener", material_name="POE-g-MAH", amount_value=5, amount_unit="wt%"),
        ],
        test_results=[
            TestResultInput(property_name_std="tensile_strength", raw_value_str="144", raw_unit="MPa", condition_state="dry"),
        ],
    )
    st, res = confirm_staged_report_draft(
        conn,
        project_code="pa66_fr_demo",
        review_id=staged.review_id,
        caller_scope_filter=scope,
        request=ConfirmDraftRequest(draft=fixed_draft, reviewer_note="Verified balance"),
    )
    assert st == "ok"
    assert res is not None and res.valid is True
    assert res.runs_imported == 1
    run04_id = deterministic_run_id("pa66_fr_demo", "Run-04")
    run01_id = deterministic_run_id("pa66_fr_demo", "Run-01")
    assert run04_id in conn.experiment_runs
    assert conn.experiment_runs[run04_id]["parent_run_id"] == run01_id
    assert conn.review_queue[staged.review_id]["status"] == "resolved"
    assert conn.review_queue[staged.review_id]["reviewer_note"] == "Verified balance"

    # 5. already_closed on re-confirmation
    st, res = confirm_staged_report_draft(
        conn,
        project_code="pa66_fr_demo",
        review_id=staged.review_id,
        caller_scope_filter=scope,
        request=ConfirmDraftRequest(),
    )
    assert st == "already_closed" and res is None


# ---------------------------------------------------------------------------
# Wave 6D Remediation Regression Tests (P0-1, P1-9, P2-2, P2-4, P2-5, P2-6)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_llm_output",
    [
        '{"run_code": "Run-04", "overall_status": "pending_test", "formulation": [], "process_params": [{"stage": "compounding", "param_name_std": "melt_temp_c", "raw_value_str": "NaN", "si_value": NaN}], "test_results": [], "outcomes": []}',
        '{"run_code": "Run-04", "overall_status": "pending_test", "formulation": [], "process_params": [{"stage": "compounding", "param_name_std": "melt_temp_c", "raw_value_str": "inf", "si_value": Infinity}], "test_results": [], "outcomes": []}',
        '{"run_code": "Run-04", "overall_status": "pending_test", "formulation": [], "process_params": [{"stage": "compounding", "param_name_std": "melt_temp_c", "raw_value_str": "-inf", "si_value": -Infinity}], "test_results": [], "outcomes": []}',
        '{"run_code": "Run-04\x00bad", "overall_status": "pending_test", "formulation": [], "process_params": [], "test_results": [], "outcomes": []}',
        '{"run_code": "Run-04\\u0000bad", "overall_status": "pending_test", "formulation": [], "process_params": [], "test_results": [], "outcomes": []}',
    ],
)
def test_p0_1_llm_non_finite_or_nul_falls_back_and_stages_strict_json(bad_llm_output: str) -> None:
    report = (
        "实验编号: Run-03\n"
        "基于 Run-01\n"
        "PA66 65 wt%\n"
        "GF30 30 wt%\n"
        "OP1230 5 wt%\n"
    ).encode()

    # Direct extraction check
    draft, mode, warnings = extract_run_draft_from_text(
        report.decode("utf-8"),
        project_code="pa66_fr_demo",
        source_name="p0_1.txt",
        llm_extract_fn=lambda _sys, _usr: bad_llm_output,
    )
    assert mode == "heuristic"
    assert "llm_extraction_fallback_to_heuristic" in warnings
    assert draft.run_code == "Run-03"

    # Full staging check: payload_json must be strictly valid JSON with zero NUL / NaN / Infinity
    conn = _seed_conn()
    staged = stage_report_draft_for_review(
        conn,
        project_code="pa66_fr_demo",
        caller_scope_filter="project:pa66_fr_demo",
        raw_bytes=report,
        filename="p0_1.txt",
        llm_extract_fn=lambda _sys, _usr: bad_llm_output,
    )
    assert staged is not None
    assert staged.extractor_mode == "heuristic"
    assert "llm_extraction_fallback_to_heuristic" in staged.warnings

    rq_inserts = [s for s in conn.statements if s.sql.lower().startswith("insert into review_queue")]
    assert len(rq_inserts) == 1
    raw_payload_json = rq_inserts[0].params["payload_json"]
    assert isinstance(raw_payload_json, str)
    assert "\x00" not in raw_payload_json
    assert "\\u0000" not in raw_payload_json.lower()

    def _reject_const(tok: str) -> Any:
        raise AssertionError(f"Non-finite JSON constant emitted: {tok!r}")

    reparsed = json.loads(raw_payload_json, parse_constant=_reject_const)
    assert reparsed["extractor_mode"] == "heuristic"
    assert json.dumps(reparsed, ensure_ascii=False, allow_nan=False)


def test_p0_1_non_finite_si_value_and_condition_floats_fail_validation() -> None:
    conn = _seed_conn()
    scope = "project:pa66_fr_demo"
    staged = stage_report_draft_for_review(
        conn,
        project_code="pa66_fr_demo",
        caller_scope_filter=scope,
        raw_bytes="实验编号: Run-03\n基于 Run-01\nPA66 100 wt%\n".encode(),
        filename="finite_check.txt",
    )
    assert staged is not None

    # Non-finite si_value
    for bad_val in (float("nan"), float("inf"), float("-inf")):
        bad_draft = ExperimentRunInput(
            run_code="Run-03",
            parent_run_code="Run-01",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=100, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(
                    stage="compounding",
                    param_name_std="melt_temp_c",
                    raw_value_str="275 °C",
                    si_value=bad_val,
                    si_unit="°C",
                ),
            ],
        )
        st, resp = confirm_staged_report_draft(
            conn,
            project_code="pa66_fr_demo",
            review_id=staged.review_id,
            caller_scope_filter=scope,
            request=ConfirmDraftRequest(draft=bad_draft),
        )
        assert st == "invalid"
        assert resp is not None and resp.valid is False
        assert any(i.severity == "error" and "si_value" in i.field for i in resp.issues)

    # Non-finite test_results condition float
    bad_cond_draft = ExperimentRunInput(
        run_code="Run-03",
        parent_run_code="Run-01",
        formulation=[
            FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=100, amount_unit="wt%"),
        ],
        test_results=[
            TestResultInput(
                property_name_std="tensile_strength",
                raw_value_str="145",
                raw_unit="MPa",
                condition_state="dry",
                condition_temp_c=float("inf"),
                condition_humidity_pct=float("nan"),
                condition_load_mpa=float("-inf"),
                condition_thickness_mm=float("nan"),
                condition_frequency_hz=float("inf"),
            ),
        ],
    )
    st, resp = confirm_staged_report_draft(
        conn,
        project_code="pa66_fr_demo",
        review_id=staged.review_id,
        caller_scope_filter=scope,
        request=ConfirmDraftRequest(draft=bad_cond_draft),
    )
    assert st == "invalid"
    assert resp is not None and resp.valid is False
    cond_fields = {i.field for i in resp.issues if i.severity == "error"}
    assert "test_results[0].condition_temp_c" in cond_fields
    assert "test_results[0].condition_humidity_pct" in cond_fields
    assert "test_results[0].condition_load_mpa" in cond_fields
    assert "test_results[0].condition_thickness_mm" in cond_fields
    assert "test_results[0].condition_frequency_hz" in cond_fields


def test_p1_9_varchar_limits_fail_validation_and_confirm_recomputes_changed_variables() -> None:
    conn = _seed_conn()
    scope = "project:pa66_fr_demo"
    staged = stage_report_draft_for_review(
        conn,
        project_code="pa66_fr_demo",
        caller_scope_filter=scope,
        raw_bytes="实验编号: Run-03\n基于 Run-01\nPA66 100 wt%\n".encode(),
        filename="varchar_check.txt",
    )
    assert staged is not None

    # run_code="R"*100 and material_name="M"*200 plus other VARCHAR overflows
    overlong_draft = ExperimentRunInput(
        run_code="R" * 100,
        parent_run_code="Run-01",
        operator="O" * 120,
        formulation=[
            FormulationComponentInput(
                component_role="c" * 40,
                material_name="M" * 200,
                amount_value=100,
                amount_unit="u" * 20,
                lot_no="L" * 80,
                grade_ref="G" * 120,
            ),
        ],
        process_params=[
            ProcessParamInput(
                stage="s" * 40,
                param_name_std="p" * 80,
                param_name_raw="r" * 150,
                raw_value_str="v" * 150,
                si_unit="u" * 40,
            ),
        ],
        outcomes=[
            OutcomeNoteInput(
                outcome_type="o" * 40,
                severity="warning",
                failure_category="f" * 70,
                summary_text="too long",
            ),
        ],
    )
    st, resp = confirm_staged_report_draft(
        conn,
        project_code="pa66_fr_demo",
        review_id=staged.review_id,
        caller_scope_filter=scope,
        request=ConfirmDraftRequest(draft=overlong_draft),
    )
    assert st == "invalid"
    assert resp is not None and resp.valid is False
    err_fields = {i.field for i in resp.issues if i.severity == "error"}
    assert "run_code" in err_fields
    assert "operator" in err_fields
    assert "formulation[0].material_name" in err_fields
    assert "formulation[0].component_role" in err_fields
    assert "formulation[0].amount_unit" in err_fields
    assert "formulation[0].lot_no" in err_fields
    assert "formulation[0].grade_ref" in err_fields
    assert "process_params[0].stage" in err_fields
    assert "process_params[0].param_name_std" in err_fields
    assert "process_params[0].param_name_raw" in err_fields
    assert "process_params[0].raw_value_str" in err_fields
    assert "process_params[0].si_unit" in err_fields
    assert "outcomes[0].outcome_type" in err_fields
    assert "outcomes[0].failure_category" in err_fields

    # Human edit in confirm_staged_report_draft MUST recompute changed_variables
    edited_draft = ExperimentRunInput(
        run_code="Run-03",
        parent_run_code="Run-01",
        overall_status="pending_test",
        changed_variables=["STALE_EXTRACTED_DIFF: should be replaced"],
        formulation=[
            FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=66, amount_unit="wt%"),
            FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30, amount_unit="wt%"),
            FormulationComponentInput(component_role="toughener", material_name="POE-g-MAH", amount_value=4, amount_unit="wt%"),
        ],
        process_params=[
            ProcessParamInput(stage="compounding", param_name_std="melt_temp_c", raw_value_str="270 °C", si_value=270, si_unit="°C"),
            ProcessParamInput(stage="compounding", param_name_std="screw_speed_rpm", raw_value_str="300 rpm", si_value=300, si_unit="rpm"),
        ],
    )
    st, resp_ok = confirm_staged_report_draft(
        conn,
        project_code="pa66_fr_demo",
        review_id=staged.review_id,
        caller_scope_filter=scope,
        request=ConfirmDraftRequest(draft=edited_draft, reviewer_note="human tweak"),
    )
    assert st == "ok"
    assert resp_ok is not None and resp_ok.valid is True
    assert "STALE_EXTRACTED_DIFF: should be replaced" not in resp_ok.changed_variables
    assert "PA66: 65 -> 66 wt%" in resp_ok.changed_variables
    assert "POE-g-MAH: 5 -> 4 wt%" in resp_ok.changed_variables
    assert "compounding.melt_temp_c: 275 -> 270 °C" in resp_ok.changed_variables

    run03_id = deterministic_run_id("pa66_fr_demo", "Run-03")
    stored_changes = conn.experiment_runs[run03_id]["changed_variables_json"]
    assert "STALE_EXTRACTED_DIFF: should be replaced" not in stored_changes
    assert stored_changes == resp_ok.changed_variables


def test_p2_5_corrupt_stored_draft_returns_wrong_kind() -> None:
    conn = _seed_conn()
    scope = "project:pa66_fr_demo"
    staged = stage_report_draft_for_review(
        conn,
        project_code="pa66_fr_demo",
        caller_scope_filter=scope,
        raw_bytes="实验编号: Run-03\n基于 Run-01\nPA66 100 wt%\n".encode(),
        filename="corrupt.txt",
    )
    assert staged is not None

    # Corrupt payload_json["draft"] (missing required run_code + bad formulation list item)
    conn.review_queue[staged.review_id]["payload_json"]["draft"] = {
        "overall_status": "pending_test",
        "formulation": [{"bad": "shape"}],
    }
    st, resp = confirm_staged_report_draft(
        conn,
        project_code="pa66_fr_demo",
        review_id=staged.review_id,
        caller_scope_filter=scope,
        request=ConfirmDraftRequest(),
    )
    assert st == "wrong_kind"
    assert resp is None


def test_p2_2_docx_xml_small_chunk_overlap_catches_split_doctype(monkeypatch: pytest.MonkeyPatch) -> None:
    import polymer_kb.experiments.clone_and_draft as cad

    monkeypatch.setattr(cad, "_REPORT_CHUNK_BYTES", 8)
    minimal_xml = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>ok</w:t></w:r></w:p></w:body></w:document>"
    )
    dtd_split = _build_docx_bytes(minimal_xml, {"word/split.xml": b"    <!DOCTYPE x>"})
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        extract_report_text(dtd_split, filename="tiny_chunk.docx")


def test_p2_4_persist_single_run_reuses_snapshot_parent_run_id() -> None:
    import polymer_kb.experiments.clone_and_draft as cad
    from polymer_kb.experiments.analytics import load_project_snapshot
    from polymer_kb.experiments.models import ValidationReport

    conn = _seed_conn()
    snapshot = load_project_snapshot(
        conn,
        "pa66_fr_demo",
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert snapshot is not None
    # Simulate a legacy non-deterministic parent run_id stored in snapshot.runs
    custom_parent_id = "run_legacy_parent_001"
    parent_summary = next(r for r in snapshot.runs if r.run_code == "Run-01")
    parent_summary.run_id = custom_parent_id
    conn.experiment_runs[custom_parent_id] = dict(
        conn.experiment_runs[deterministic_run_id("pa66_fr_demo", "Run-01")],
        run_id=custom_parent_id,
    )

    candidate = ExperimentRunInput(
        run_code="Run-03",
        parent_run_code="Run-01",
        overall_status="pending_test",
        formulation=[
            FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=100, amount_unit="wt%"),
        ],
    )
    cad._persist_single_run(
        conn,
        snapshot,
        candidate,
        source_name="test",
        enqueue_outbox=False,
        validation=ValidationReport(valid=True, issues=[]),
    )
    run03_id = deterministic_run_id("pa66_fr_demo", "Run-03")
    assert conn.experiment_runs[run03_id]["parent_run_id"] == custom_parent_id


def test_p2_6_extract_pdf_text_stops_at_max_report_chars(monkeypatch: pytest.MonkeyPatch) -> None:
    import pypdf

    import polymer_kb.experiments.clone_and_draft as cad

    monkeypatch.setattr(cad, "MAX_REPORT_CHARS", 100)
    calls: list[int] = []

    class _FakePage:
        def __init__(self, idx: int) -> None:
            self._idx = idx

        def extract_text(self) -> str:
            calls.append(self._idx)
            return "A" * 60

    class _FakeReader:
        is_encrypted = False

        def __init__(self, _stream: Any) -> None:
            self.pages = [_FakePage(i) for i in range(1, 11)]

    monkeypatch.setattr(pypdf, "PdfReader", _FakeReader)
    text = cad._extract_pdf_text(b"%PDF-1.4 fake")
    assert len(calls) == 2
    assert "[Page 1]" in text
    assert "[Page 2]" in text
