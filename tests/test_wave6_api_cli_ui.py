"""Wave 6 Track 4 offline tests for Project Experiments API, CLI, and Mode D UI."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from polymer_kb.api.app import create_app
from polymer_kb.api.schemas import (
    DocTypeName,
    ExperimentAdviseRequest,
    ProjectListResponse,
)
from polymer_kb.api.service import PolymerKBService
from polymer_kb.api.ui import render_web_ui_html
from polymer_kb.cli import main
from polymer_kb.config import get_settings
from polymer_kb.experiments.models import (
    ExperimentAdviseResult,
    ExternalLiteratureRef,
    ProjectAnalysisSnapshot,
    ProposalGuardrailWarning,
    RedlineItem,
    RunDelta,
    TargetGapItem,
)
from polymer_kb.experiments.spreadsheet import STANDARD_SHEETS, read_xlsx_sheets
from polymer_kb.query.retriever import EvidenceItem, LiteratureSearchResult


def _sample_snapshot(project_code: str = "pa66_fr_demo") -> ProjectAnalysisSnapshot:
    return ProjectAnalysisSnapshot(
        project_id="prj_0123456789ab",
        project_code=project_code,
        scope_tag=f"project:{project_code}",
        title="PA66-GF30 无卤阻燃改性验证",
        polymer_family="PA66",
        status="active",
        run_count=3,
        target_gaps=[
            TargetGapItem(
                property_name_std="tensile_strength",
                op=">=",
                target_display="135 MPa",
                best_run_code="Run-03",
                best_value_display="133 MPa",
                met=False,
                gap_value=-2.0,
                gap_unit="MPa",
                status_note="差 2 MPa",
            ),
            TargetGapItem(
                property_name_std="ul94_rating",
                op="==",
                target_display="V-0",
                best_run_code="Run-03",
                best_value_display="V-0",
                met=True,
                status_note="已达标",
            ),
        ],
        lineage_deltas=[
            RunDelta(
                parent_run_code="Run-01",
                child_run_code="Run-03",
                formulation_changes=["ADP 12->15 wt%", "POE-g-MAH 0->5 wt%"],
                process_changes=["mold_temp 90->95 C"],
                property_changes=["ul94_rating V-1->V-0", "tensile 152->133 MPa"],
                child_status="partial",
            )
        ],
        redlines=[
            RedlineItem(
                run_code="Run-02",
                severity="blocker",
                failure_category="brittle_fracture",
                summary_text="16 wt% ADP 导致脆性断裂",
                formulation_hint="ADP 16 wt%",
                process_hint="melt_temp 282 C",
            )
        ],
    )


def _sample_advise_result(
    project_code: str = "pa66_fr_demo",
    query: str = "如何提升拉伸强度到 135 MPa 并保持 V-0？",
    *,
    refs: list[ExternalLiteratureRef] | None = None,
) -> ExperimentAdviseResult:
    return ExperimentAdviseResult(
        project_code=project_code,
        query=query,
        proposal_text=(
            "建议在 **Run-03** 基础上将增韧剂由 5 wt% 调整至 4 wt%，"
            "以兼顾拉伸强度与韧性 [doc-lit|blk-lit-1|p.5]。"
        ),
        snapshot=_sample_snapshot(project_code),
        literature_refs=refs if refs is not None else [],
        guardrail_warnings=[
            ProposalGuardrailWarning(
                code="near_redline",
                severity="warning",
                message="避免将 ADP 再次提高到 16 wt% 以上。",
            )
        ],
    )


class _StubConn:
    def __init__(self) -> None:
        self.cursor_calls = 0

    def cursor(self, *_args: Any, **_kwargs: Any) -> Any:
        self.cursor_calls += 1
        raise AssertionError("stub analytics must not run raw SQL")


class _FakeLiteratureRetriever:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def search_literature(
        self,
        query: str,
        *,
        caller_scope_filter: str = "public",
        config: Any = None,
        polymer_family: str | None = None,
        doc_type: str | None = None,
        canonical_grade: str | None = None,
    ) -> LiteratureSearchResult:
        self.calls.append(
            {
                "query": query,
                "caller_scope_filter": caller_scope_filter,
                "top_k": getattr(config, "top_k", None),
                "experiment_id": getattr(config, "experiment_id", None),
            }
        )
        return LiteratureSearchResult(
            abstained=False,
            abstention_reason=None,
            items=[
                EvidenceItem(
                    chunk_id="blk-lit-1",
                    chunk_kind="parsed_chunk",
                    block_type="text",
                    evidence_role="literature_text",
                    can_promote_numbers_as_verified_fact=False,
                    doc_id="doc-lit",
                    block_id="blk-lit-1",
                    doc_type="PAPER",
                    polymer_family="PA66",
                    canonical_grade="",
                    page_no=5,
                    bbox_json="[]",
                    trust_level="model_extracted",
                    scope_tag="public",
                    header_context="增韧与阻燃协同",
                    body_text="降低弹性体含量可恢复拉伸强度。",
                    footnote_text="",
                    searchable_text="降低弹性体含量可恢复拉伸强度。",
                    retrieval_score=0.92,
                    rerank_score=0.95,
                    channels=("bm25",),
                )
            ],
        )


def _install_fake_analytics_and_advisor(
    monkeypatch: pytest.MonkeyPatch,
    *,
    calls: dict[str, Any],
) -> None:
    analytics_mod = types.ModuleType("polymer_kb.experiments.analytics")

    def fake_list_projects(conn: Any, *, caller_scope_filter: str) -> list[dict[str, Any]]:
        calls["list_scope"] = caller_scope_filter
        if caller_scope_filter == "project:pa66_fr_demo":
            return [
                {
                    "project_id": "prj_0123456789ab",
                    "project_code": "pa66_fr_demo",
                    "scope_tag": "project:pa66_fr_demo",
                    "title": "PA66-GF30 无卤阻燃改性验证",
                    "polymer_family": "PA66",
                    "status": "active",
                    "run_count": 3,
                }
            ]
        return []

    def fake_load_snapshot(
        conn: Any,
        project_code: str,
        *,
        caller_scope_filter: str,
    ) -> ProjectAnalysisSnapshot | None:
        calls["snapshot_args"] = (project_code, caller_scope_filter)
        if project_code == "pa66_fr_demo" and caller_scope_filter == "project:pa66_fr_demo":
            return _sample_snapshot(project_code)
        return None

    analytics_mod.list_projects_in_scope = fake_list_projects  # type: ignore[attr-defined]
    analytics_mod.load_project_snapshot = fake_load_snapshot  # type: ignore[attr-defined]

    advisor_mod = types.ModuleType("polymer_kb.experiments.advisor")

    def fake_dashscope_advisor(_client: Any, **_kwargs: Any) -> Any:
        raise AssertionError("offline test must not call dashscope_experiment_advisor")

    def fake_advise(
        snapshot: ProjectAnalysisSnapshot,
        query: str,
        *,
        literature_search_fn: Any = None,
        synthesize_fn: Any = None,
    ) -> ExperimentAdviseResult:
        calls["advise_query"] = query
        calls["synthesize_fn"] = synthesize_fn
        refs = literature_search_fn(query) if literature_search_fn is not None else []
        calls["lit_refs"] = refs
        return _sample_advise_result(snapshot.project_code, query, refs=refs)

    advisor_mod.dashscope_experiment_advisor = fake_dashscope_advisor  # type: ignore[attr-defined]
    advisor_mod.advise_next_experiment = fake_advise  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "polymer_kb.experiments.analytics", analytics_mod)
    monkeypatch.setitem(sys.modules, "polymer_kb.experiments.advisor", advisor_mod)


def test_doc_type_schema_includes_experiment_types() -> None:
    assert "LAB_EXPERIMENT" in DocTypeName.__args__
    assert "PROJECT_REPORT" in DocTypeName.__args__


def test_projects_api_scope_isolation_and_mode_d_advise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict[str, Any] = {}
    _install_fake_analytics_and_advisor(monkeypatch, calls=calls)

    def forbid_connect(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("out-of-scope project request must not open DB")

    monkeypatch.setattr("polymer_kb.api.service.connect", forbid_connect)

    # Without a conn, out-of-scope calls must still short-circuit without calling connect().
    no_db_service = PolymerKBService()
    with TestClient(create_app(no_db_service)) as client:
        public_list = client.get("/api/v1/projects")
        assert public_list.status_code == 200
        assert ProjectListResponse.model_validate(public_list.json()).projects == []
        assert "list_scope" not in calls

        public_snap = client.get("/api/v1/projects/pa66_fr_demo/snapshot")
        assert public_snap.status_code == 404
        assert public_snap.json() == {"detail": "not_found_or_out_of_scope"}
        assert "snapshot_args" not in calls

        foreign_snap = client.get(
            "/api/v1/projects/pa66_fr_demo/snapshot",
            params={"caller_scope_filter": "project:other_proj"},
        )
        assert foreign_snap.status_code == 404
        assert "snapshot_args" not in calls

        bad_code_snap = client.get(
            "/api/v1/projects/INVALID CODE!/snapshot",
            params={"caller_scope_filter": "project:INVALID CODE!"},
        )
        assert bad_code_snap.status_code == 404
        assert "snapshot_args" not in calls

        foreign_advise = client.post(
            "/api/v1/projects/pa66_fr_demo/advise",
            json={"query": "q", "caller_scope_filter": "project:other_proj"},
        )
        assert foreign_advise.status_code == 404
        assert "advise_query" not in calls

    retriever = _FakeLiteratureRetriever()

    def advisor_stub(system_prompt: str, user_prompt: str) -> str:
        return f"{system_prompt}:{user_prompt}"

    service = PolymerKBService(
        conn=_StubConn(),
        retriever=retriever,  # type: ignore[arg-type]
        experiment_advisor_fn=advisor_stub,
    )
    monkeypatch.setattr(
        service,
        "_lookup_doc_file_names",
        lambda doc_ids, *, caller_scope_filter="public": (
            {"doc-lit": "PA66_FR_Review.pdf"}
            if caller_scope_filter == "public" and "doc-lit" in doc_ids
            else {}
        ),
    )

    with TestClient(create_app(service)) as client:
        listed = client.get(
            "/api/v1/projects",
            params={"caller_scope_filter": "project:pa66_fr_demo"},
        )
        assert listed.status_code == 200
        body = ProjectListResponse.model_validate(listed.json())
        assert [p.project_code for p in body.projects] == ["pa66_fr_demo"]
        assert body.projects[0].run_count == 3

        snap = client.get(
            "/api/v1/projects/pa66_fr_demo/snapshot",
            params={"caller_scope_filter": "project:pa66_fr_demo"},
        )
        assert snap.status_code == 200
        parsed_snap = ProjectAnalysisSnapshot.model_validate(snap.json())
        assert parsed_snap.scope_tag == "project:pa66_fr_demo"
        assert len(parsed_snap.target_gaps) == 2

        advise = client.post(
            "/api/v1/projects/pa66_fr_demo/advise",
            json={
                "query": "如何把拉伸提到 135 MPa？",
                "caller_scope_filter": "project:pa66_fr_demo",
                "include_literature": True,
                "top_k": 3,
            },
        )
        assert advise.status_code == 200
        parsed_adv = ExperimentAdviseResult.model_validate(advise.json())
        assert parsed_adv.mode == "D"
        assert calls["synthesize_fn"] is advisor_stub
        assert len(retriever.calls) == 1
        assert retriever.calls[0]["caller_scope_filter"] == "public"
        assert retriever.calls[0]["top_k"] == 3
        assert retriever.calls[0]["experiment_id"] == "E4b"
        assert parsed_adv.literature_refs[0].file_name == "PA66_FR_Review.pdf"


def test_service_advise_offline_synthesize_stub_avoids_dashscope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict[str, Any] = {}
    _install_fake_analytics_and_advisor(monkeypatch, calls=calls)

    service = PolymerKBService(
        conn=_StubConn(),
        synthesize_fn=lambda _q, _p: "offline",
    )
    result = service.advise_next_experiment(
        "pa66_fr_demo",
        ExperimentAdviseRequest(
            query="next run?",
            caller_scope_filter="project:pa66_fr_demo",
            include_literature=False,
        ),
    )
    assert result is not None
    assert calls["synthesize_fn"] is None
    assert calls["lit_refs"] == []


def test_cli_exp_template_creates_valid_xlsx(tmp_path: Path, capsys: Any) -> None:
    sample_path = tmp_path / "exp_sample.xlsx"
    blank_path = tmp_path / "exp_blank.xlsx"

    assert main(["exp-template", str(sample_path)]) == 0
    out_sample = capsys.readouterr().out
    assert sample_path.is_file()
    assert str(sample_path) in out_sample
    sample_sheets = read_xlsx_sheets(sample_path)
    assert tuple(sample_sheets.keys()) == STANDARD_SHEETS
    assert len(sample_sheets["Runs"]) >= 1

    assert main(["exp-template", "--blank", str(blank_path)]) == 0
    capsys.readouterr()
    blank_sheets = read_xlsx_sheets(blank_path)
    assert tuple(blank_sheets.keys()) == STANDARD_SHEETS
    assert blank_sheets["Runs"] == []


class _FakeIssue(BaseModel):
    severity: str = "warning"
    run_code: str | None = "Run-01"
    field: str = "formulation"
    message: str = "check tolerance"


class _FakeImportResult(BaseModel):
    project_code: str = "pa66_fr_demo"
    scope_tag: str = "project:pa66_fr_demo"
    valid: bool = True
    runs_imported: int = 3
    properties_imported: int = 12
    outcomes_imported: int = 3
    outbox_enqueued: int = 3
    issues: list[_FakeIssue] = Field(default_factory=list)


def test_cli_exp_import_guards_frozen_v1_and_runs_isolated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    xlsx_path = tmp_path / "input.xlsx"
    xlsx_path.write_bytes(b"placeholder")
    recorded: list[dict[str, Any]] = []

    importer_mod = types.ModuleType("polymer_kb.experiments.importer")

    def fake_import(
        path: Path,
        *,
        conn: Any = None,
        database_url: str | None = None,
        dry_run: bool = False,
        enqueue_outbox: bool = True,
    ) -> _FakeImportResult:
        recorded.append(
            {
                "path": path,
                "database_url": database_url,
                "dry_run": dry_run,
                "enqueue_outbox": enqueue_outbox,
            }
        )
        return _FakeImportResult(issues=[_FakeIssue()])

    importer_mod.import_experiment_file = fake_import  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "polymer_kb.experiments.importer", importer_mod)

    frozen_db = get_settings().pg_database
    code_refused = main(["exp-import", str(xlsx_path)])
    err_refused = capsys.readouterr().err
    assert code_refused == 2
    assert frozen_db in err_refused
    assert recorded == []

    code_dry = main(["exp-import", "--dry-run", str(xlsx_path)])
    out_dry = capsys.readouterr().out
    assert code_dry == 0
    assert "project_code: pa66_fr_demo" in out_dry
    assert "outbox_enqueued: 3" in out_dry
    assert "check tolerance" in out_dry
    assert recorded[-1]["dry_run"] is True

    code_stress = main(
        ["exp-import", "--profile", "stress100", "--no-outbox", "--json", str(xlsx_path)]
    )
    out_stress = capsys.readouterr().out
    assert code_stress == 0
    payload = json.loads(out_stress)
    assert payload["scope_tag"] == "project:pa66_fr_demo"
    assert recorded[-1]["dry_run"] is False
    assert recorded[-1]["enqueue_outbox"] is False
    assert recorded[-1]["database_url"].endswith("/polymer_kb_stress100")

    code_override = main(["exp-import", "--allow-v1-write", str(xlsx_path)])
    capsys.readouterr()
    assert code_override == 0
    assert recorded[-1]["database_url"].endswith(f"/{frozen_db}")


def test_cli_exp_advise_formats_report_json_and_closes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    seen: dict[str, Any] = {"closed": 0, "calls": []}

    class _FakeAdviseService:
        def advise_next_experiment(
            self,
            project_code: str,
            request: ExperimentAdviseRequest,
        ) -> ExperimentAdviseResult | None:
            seen["calls"].append((project_code, request))
            if project_code == "missing_proj":
                return None
            return _sample_advise_result(
                project_code,
                request.query,
                refs=[
                    ExternalLiteratureRef(
                        doc_id="doc-lit",
                        block_id="blk-lit-1",
                        page_no=5,
                        file_name="PA66_FR_Review.pdf",
                        excerpt="excerpt",
                    )
                ],
            )

    def fake_build(target: Any, *, direct: bool = False, enable_verification: bool = True) -> Any:
        seen["target"] = target
        seen["direct"] = direct

        def close_all() -> None:
            seen["closed"] += 1

        return _FakeAdviseService(), close_all

    monkeypatch.setattr("polymer_kb.cli.build_cli_service", fake_build)

    code_text = main(
        ["exp-advise", "pa66_fr_demo", "如何提升", "拉伸强度", "--profile", "stress100", "--direct"]
    )
    out_text = capsys.readouterr().out
    assert code_text == 0
    assert seen["direct"] is True
    assert seen["closed"] == 1
    assert seen["calls"][0][1].caller_scope_filter == "project:pa66_fr_demo"
    assert "[Mode D]" in out_text
    assert "Target Gaps:" in out_text
    assert "Redlines:" in out_text
    assert "Guardrail Warnings:" in out_text
    assert "Proposal:" in out_text
    assert "External Literature Refs:" in out_text
    assert "[doc-lit|blk-lit-1|p.5]" in out_text

    code_json = main(["exp-advise", "pa66_fr_demo", "next step", "--no-literature", "--json"])
    out_json = capsys.readouterr().out
    assert code_json == 0
    assert seen["closed"] == 2
    assert seen["calls"][1][1].include_literature is False
    parsed = ExperimentAdviseResult.model_validate(json.loads(out_json))
    assert parsed.project_code == "pa66_fr_demo"

    code_missing = main(["exp-advise", "missing_proj", "next step"])
    err_missing = capsys.readouterr().err
    assert code_missing == 1
    assert seen["closed"] == 3
    assert "missing_proj" in err_missing


def test_web_ui_mode_d_tab_invariants_and_js_syntax(tmp_path: Path) -> None:
    page = render_web_ui_html()
    for marker in (
        'id="tab-qa"',
        'id="tab-exp"',
        'id="panel-qa"',
        'id="panel-exp"',
        'id="expProjectCode"',
        'id="expLoadBtn"',
        'id="expSummaryCard"',
        'id="expGapsBody"',
        'id="expDeltasBody"',
        'id="expRedlinesList"',
        'id="expAdviseForm"',
        'id="expQueryInput"',
        'id="expIncludeLit"',
        'id="expProposalBody"',
        "/api/v1/projects/",
        "/snapshot?caller_scope_filter=",
        "/advise",
    ):
        assert marker in page

    assert "http://" not in page
    assert "https://" not in page
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert sink not in page
    assert '<link rel="icon" href="data:image/svg+xml,' in page

    match = re.search(r"<script>\s*(.*?)\s*</script>", page, re.DOTALL)
    assert match is not None
    node = shutil.which("node")
    if node is not None:
        js_path = tmp_path / "ui_wave6.js"
        js_path.write_text(match.group(1), encoding="utf-8")
        proc = subprocess.run(
            [node, "--check", str(js_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
