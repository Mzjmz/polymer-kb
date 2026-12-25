"""Wave 12.2 Slice 2 tests: wet-lab in-place PATCH run results."""

from __future__ import annotations

import json
import math
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Self
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import polymer_kb.api.wave6d as wave6d_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import (
    AuthPolicy,
    AuthPrincipal,
    GatewayAuthError,
    LazyAuthPolicy,
    enforce_current_scope,
    get_current_principal,
    get_current_request_id,
)
from polymer_kb.api.middleware import error_envelope, install_gateway_middleware
from polymer_kb.api.wave6d import create_wave6d_router
from polymer_kb.experiments.analytics import load_project_snapshot
from polymer_kb.experiments.clone_and_draft import (
    PatchRunResultsRequest,
    patch_run_results,
)
from polymer_kb.experiments.models import (
    OutcomeNoteInput,
    TargetSpecItem,
    TestResultInput,
    deterministic_exp_block_id,
    deterministic_exp_doc_id,
    deterministic_exp_grade_id,
    deterministic_exp_prop_id,
    deterministic_project_id,
    deterministic_run_id,
    project_scope_tag,
)
from polymer_kb.ingestion.conflicts import property_card_chunk_id


@dataclass
class _RecordedStmt:
    sql: str
    params: dict[str, Any]


class _FakeTx:
    def __init__(self, conn: _FakePatchConn) -> None:
        self._conn = conn

    def __enter__(self) -> Self:
        self._conn.tx_entered += 1
        return self

    def __exit__(self, exc_type: type[BaseException] | None, *_args: object) -> None:
        if exc_type is not None:
            self._conn.tx_rollbacks += 1
        else:
            self._conn.tx_commits += 1


class _FakeCursor:
    def __init__(self, conn: _FakePatchConn, *, row_factory: Any = None) -> None:
        self._conn = conn
        self._row_factory = row_factory
        self._rows: list[Any] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> Self:
        res = self._conn.execute(sql, params)
        self._rows = res._rows
        return self

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[Any]:
        return list(self._rows)


class _FakePatchConn:
    """In-memory PostgreSQL fake enforcing chk_mp_state_trust_matrix and L5 schema."""

    def __init__(
        self,
        *,
        project_code: str = "pa66_fr_demo",
        run_code: str = "Run-01",
        current_db: str = "polymer_kb_v2",
        seed_existing_props: bool = True,
        seed_existing_outcome: bool = True,
    ) -> None:
        self.project_code = project_code
        self.project_id = deterministic_project_id(project_code)
        self.scope_tag = project_scope_tag(project_code)
        self.run_code = run_code
        self.run_id = deterministic_run_id(project_code, run_code)
        self.doc_id = deterministic_exp_doc_id(project_code, run_code)
        self.grade_id = deterministic_exp_grade_id(project_code, run_code)
        self.current_db = current_db
        self.tx_entered = 0
        self.tx_commits = 0
        self.tx_rollbacks = 0
        self.next_outcome_id = 1
        self.statements: list[_RecordedStmt] = []
        self.writes: list[_RecordedStmt] = []

        self.experiment_runs: dict[str, dict[str, Any]] = {
            self.run_id: {
                "run_id": self.run_id,
                "project_id": self.project_id,
                "run_code": run_code,
                "parent_run_id": None,
                "doc_id": self.doc_id,
                "grade_id": self.grade_id,
                "run_date": "2026-12-01",
                "operator": "Alice",
                "hypothesis_text": "Increase FR to achieve UL94 V-0",
                "overall_status": "pending_test",
                "changed_variables_json": ["+flame_retardant: ADP 12 wt%"],
            }
        }
        self.summary_block_id = deterministic_exp_block_id(self.doc_id, "summary")
        self.parsed_blocks: dict[str, dict[str, Any]] = {
            self.summary_block_id: {
                "block_id": self.summary_block_id,
                "doc_id": self.doc_id,
                "parser_run_id": "exp_import_v1",
                "section_path": f"{project_code}/{run_code}/summary",
                "content_text": (
                    f"[Project {project_code} | {run_code} | status=pending_test | date=2026-12-01]\n"
                    "Hypothesis: Increase FR to achieve UL94 V-0\n"
                    "Formulation: PA66 (matrix) 58 wt%; GF (filler) 30 wt%; ADP (flame_retardant) 12 wt%\n"
                    "Process: injection.melt_temp_c=280 C\n"
                    "Results: tensile_strength=132 MPa (dry, ISO 527-2)\n"
                    "Outcomes: [info/observation] Baseline molded cleanly\n"
                    "Notes: initial batch note"
                ),
            }
        }
        self.material_properties: dict[str, dict[str, Any]] = {}
        if seed_existing_props:
            pid = deterministic_exp_prop_id(self.run_id, "1:tensile_strength:dry:132")
            self.material_properties[pid] = {
                "prop_id": pid,
                "doc_id": self.doc_id,
                "block_id": self.summary_block_id,
                "grade_id": self.grade_id,
                "property_category": "Mechanical",
                "property_name_std": "tensile_strength",
                "property_name_raw": None,
                "value_role": "typical",
                "raw_value_str": "132",
                "raw_unit": "MPa",
                "value_relation": "exact",
                "si_lower": 132.0,
                "si_lower_inclusive": True,
                "si_upper": 132.0,
                "si_upper_inclusive": True,
                "is_approximate": False,
                "si_unit": "MPa",
                "enum_value_std": None,
                "test_standard_raw": "ISO 527-2",
                "test_standard_family": "ISO 527",
                "specimen_code": None,
                "condition_state": "dry",
                "condition_temp_c": None,
                "condition_humidity_pct": None,
                "condition_frequency_hz": None,
                "condition_thickness_mm": None,
                "condition_load_mpa": None,
                "trust_level": "raw_fact",
                "review_status": "auto_approved",
                "conflict_group_id": None,
                "is_latest_revision": True,
            }
        self.experiment_outcomes: list[dict[str, Any]] = []
        if seed_existing_outcome:
            out_bid = deterministic_exp_block_id(self.doc_id, "outcome_1")
            self.parsed_blocks[out_bid] = {
                "block_id": out_bid,
                "doc_id": self.doc_id,
                "content_text": f"[{project_code}|{run_code}|info|observation] Baseline molded cleanly",
            }
            self.experiment_outcomes.append(
                {
                    "outcome_id": self.next_outcome_id,
                    "run_id": self.run_id,
                    "block_id": out_bid,
                    "outcome_type": "observation",
                    "severity": "info",
                    "failure_category": None,
                    "summary_text": "Baseline molded cleanly",
                }
            )
            self.next_outcome_id += 1
        self.outbox: list[dict[str, Any]] = []

    def transaction(self) -> _FakeTx:
        return _FakeTx(self)

    def cursor(self, row_factory: Any = None) -> _FakeCursor:
        return _FakeCursor(self, row_factory=row_factory)

    def _assert_trust_matrix(self, row: dict[str, Any]) -> None:
        rs = row["review_status"]
        tl = row["trust_level"]
        cg = row["conflict_group_id"]
        vr = row["value_role"]
        rel = row["value_relation"]
        if rs == "auto_approved":
            assert tl in ("model_extracted", "raw_fact")
            assert cg is None
            assert vr != "unspecified"
            assert rel not in ("plus_minus_unsupported", "bounded_open_unsupported")
        elif rs == "approved":
            assert tl == "expert_verified"
            assert cg is None
            assert vr != "unspecified"
        elif rs == "superseded":
            assert cg is None
        else:
            raise AssertionError(f"Unexpected review_status={rs!r}")

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> _FakeCursor:
        norm = " ".join(sql.split())
        low = norm.lower()
        bound = dict(params or {})
        stmt = _RecordedStmt(sql=norm, params=bound)
        self.statements.append(stmt)
        cur = _FakeCursor(self)

        if "select current_database()" in low:
            cur._rows = [(self.current_db,)]
            return cur

        # SELECTs
        if "from research_projects" in low and "where project_code =" in low:
            if bound.get("code") == self.project_code and bound.get("scope") == self.scope_tag:
                cur._rows = [
                    {
                        "project_id": self.project_id,
                        "project_code": self.project_code,
                        "scope_tag": self.scope_tag,
                        "title": "PA66 FR Demo",
                        "polymer_family": "PA66",
                        "status": "active",
                        "target_spec_json": [
                            TargetSpecItem(
                                property_name_std="tensile_strength",
                                op=">=",
                                target_value=140.0,
                                unit="MPa",
                                condition_state="dry",
                            ).model_dump(mode="json")
                        ],
                        "constraints_json": {},
                        "notes": None,
                    }
                ]
            return cur

        if "from experiment_runs" in low and "where project_id =" in low and "and run_code =" in low:
            for r in self.experiment_runs.values():
                if r["project_id"] == bound.get("project_id") and r["run_code"] == bound.get("run_code"):
                    cur._rows = [dict(r)]
                    break
            return cur

        if "from experiment_runs" in low and "where project_id =" in low:
            cur._rows = [
                dict(r)
                for r in self.experiment_runs.values()
                if r["project_id"] == bound.get("project_id")
            ]
            return cur

        if low.startswith("select run_code from experiment_runs where run_id ="):
            r = self.experiment_runs.get(str(bound.get("run_id")))
            if r:
                cur._rows = [{"run_code": r["run_code"]}]
            return cur

        if "from formulation_components" in low:
            cur._rows = []
            return cur

        if "from process_parameters" in low:
            cur._rows = []
            return cur

        if "from material_properties" in low and "where doc_id =" in low:
            rows = [
                dict(r)
                for r in self.material_properties.values()
                if r["doc_id"] == bound.get("doc_id")
                and ("is_latest_revision = true" not in low or r["is_latest_revision"])
            ]
            cur._rows = rows
            return cur

        if "from material_properties" in low and "any(" in low:
            doc_ids = set(bound.get("doc_ids") or [])
            cur._rows = [
                dict(r)
                for r in self.material_properties.values()
                if r["doc_id"] in doc_ids
                and r["is_latest_revision"]
                and r["review_status"] in ("auto_approved", "approved")
                and r["conflict_group_id"] is None
            ]
            return cur

        if "from parsed_blocks where block_id =" in low:
            blk = self.parsed_blocks.get(str(bound.get("block_id")))
            cur._rows = [dict(blk)] if blk else []
            return cur

        if "from parsed_blocks where doc_id =" in low and "block_id like" in low:
            raw_pat = str(bound.get("pattern") or "")
            assert "escape '\\'" in low, "outcome block LIKE query must escape wildcards"
            prefix = raw_pat.removesuffix("%").replace("\\_", "_").replace("\\%", "%").replace("\\\\", "\\")
            cur._rows = [
                {"block_id": bid}
                for bid, blk in self.parsed_blocks.items()
                if blk.get("doc_id") == bound.get("doc_id") and bid.startswith(prefix)
            ]
            return cur

        if "from experiment_outcomes" in low:
            run_ids = set(bound.get("run_ids") or ([bound.get("run_id")] if bound.get("run_id") else []))
            cur._rows = [dict(o) for o in self.experiment_outcomes if o["run_id"] in run_ids]
            return cur

        # WRITEs
        self.writes.append(stmt)

        if low.startswith("update experiment_runs"):
            rid = str(bound["run_id"])
            assert "summary_notes" not in low, "experiment_runs has no summary_notes column"
            if rid in self.experiment_runs:
                self.experiment_runs[rid]["overall_status"] = bound["overall_status"]
            return cur

        if low.startswith("update material_properties") and "set is_latest_revision = false" in low:
            for r in self.material_properties.values():
                if r["doc_id"] == bound["doc_id"] and r["is_latest_revision"]:
                    r["is_latest_revision"] = False
                    r["review_status"] = "superseded"
                    r["conflict_group_id"] = None
                    self._assert_trust_matrix(r)
            return cur

        if low.startswith("update material_properties"):
            pid = str(bound["prop_id"])
            row = dict(self.material_properties[pid])
            row.update(
                {
                    **{k: v for k, v in bound.items() if k != "extraction_meta_json"},
                    "trust_level": "raw_fact",
                    "review_status": "auto_approved",
                    "conflict_group_id": None,
                    "is_latest_revision": True,
                }
            )
            self._assert_trust_matrix(row)
            self.material_properties[pid] = row
            return cur

        if low.startswith("insert into material_properties"):
            pid = str(bound["prop_id"])
            row = {
                **{k: v for k, v in bound.items() if k != "extraction_meta_json"},
                "trust_level": "raw_fact",
                "review_status": "auto_approved",
                "conflict_group_id": None,
                "is_latest_revision": True,
            }
            self._assert_trust_matrix(row)
            self.material_properties[pid] = row
            return cur

        if low.startswith("insert into parsed_blocks"):
            self.parsed_blocks[str(bound["block_id"])] = dict(bound)
            return cur

        if low.startswith("insert into experiment_outcomes"):
            self.experiment_outcomes.append(
                {
                    "outcome_id": self.next_outcome_id,
                    "run_id": bound["run_id"],
                    "block_id": bound["block_id"],
                    "outcome_type": bound["outcome_type"],
                    "severity": bound["severity"],
                    "failure_category": bound["failure_category"],
                    "summary_text": bound["summary_text"],
                }
            )
            self.next_outcome_id += 1
            return cur

        if low.startswith("insert into milvus_sync_outbox"):
            op_type = bound.get("op_type", "UPSERT")
            chunk_kind = "property_card" if "'property_card'" in low else "parsed_chunk"
            if "'delete'" in low:
                op_type = "DELETE"
            elif "'upsert'" in low:
                op_type = "UPSERT"
            self.outbox.append(
                {
                    "chunk_id": bound["chunk_id"],
                    "chunk_kind": chunk_kind,
                    "doc_id": bound["doc_id"],
                    "grade_id": bound["grade_id"],
                    "op_type": op_type,
                }
            )
            return cur

        raise AssertionError(f"Unhandled SQL in _FakePatchConn: {norm}")


class _FakeService:
    def __init__(
        self,
        *,
        conn: _FakePatchConn | None = None,
        database_url: str | None = None,
        retriever: Any = None,
    ) -> None:
        self._conn = conn
        self._database_url = database_url
        self._retriever = retriever

    @contextmanager
    def _connection(self) -> Iterator[Any]:
        yield self._conn if self._conn is not None else _FakePatchConn()


def _make_auth_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-pub-reader": AuthPrincipal(
                caller_id="pub_reader",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
            "key-prj-reader": AuthPrincipal(
                caller_id="prj_reader",
                role="reader",
                allowed_scopes=frozenset({"public", "project:pa66_fr_demo"}),
                authenticated=True,
            ),
            "key-prj-reviewer": AuthPrincipal(
                caller_id="prj_reviewer",
                role="reviewer",
                allowed_scopes=frozenset({"public", "project:pa66_fr_demo"}),
                authenticated=True,
            ),
            "key-other-reviewer": AuthPrincipal(
                caller_id="other_reviewer",
                role="reviewer",
                allowed_scopes=frozenset({"public", "project:other_proj"}),
                authenticated=True,
            ),
            "key-admin": AuthPrincipal(
                caller_id="admin_user",
                role="admin",
                allowed_scopes=frozenset({"*"}),
                authenticated=True,
            ),
        },
    )


def _build_app(service: Any, auth_policy: AuthPolicy | None = None) -> FastAPI:
    policy = auth_policy or AuthPolicy(mode="none")
    policy_provider = LazyAuthPolicy(policy)
    app = FastAPI()

    @app.exception_handler(GatewayAuthError)
    async def _auth_handler(_req: Request, exc: GatewayAuthError) -> JSONResponse:
        return error_envelope(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            request_id=get_current_request_id(),
        )

    def _require_authenticated() -> None:
        current = policy_provider.get()
        if current.mode == "none":
            return
        principal = get_current_principal()
        if principal is None or not principal.authenticated:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Missing authentication context.")

    def _enforce_scope(scope: str) -> str:
        current = policy_provider.get()
        if current.mode == "none":
            return scope
        return enforce_current_scope(current, scope)

    install_gateway_middleware(app, auth_policy=policy_provider, audit_log_enabled=False)
    app.include_router(
        create_wave6d_router(
            service,
            policy_provider=policy_provider,
            require_authenticated=_require_authenticated,
            enforce_scope=_enforce_scope,
        )
    )
    return app


def test_patch_dry_run_zero_writes() -> None:
    conn = _FakePatchConn()
    req = PatchRunResultsRequest(
        overall_status="passed",
        summary_notes="dry run note",
        test_results=[
            TestResultInput(
                property_name_std="tensile_strength",
                raw_value_str="145",
                raw_unit="MPa",
                condition_state="dry",
                test_standard_raw="ISO 527-2",
            ),
            TestResultInput(
                property_name_std="limiting_oxygen_index",
                raw_value_str="31.5",
                raw_unit="%",
                condition_state="dry",
            ),
        ],
        outcomes=[
            OutcomeNoteInput(
                outcome_type="observation",
                severity="info",
                summary_text="Passed UL94 re-test",
            )
        ],
        dry_run=True,
    )
    res = patch_run_results(
        conn,
        "pa66_fr_demo",
        "Run-01",
        req,
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert res is not None
    assert res.valid is True
    assert res.dry_run is True
    assert res.overall_status == "passed"
    assert res.updated_properties == 1
    assert res.inserted_properties == 1
    assert res.inserted_outcomes == 1
    assert res.outbox_enqueued == 0
    assert set(res.changed_fields) == {"overall_status", "summary_notes", "test_results", "outcomes"}
    assert conn.writes == []


def test_patch_incremental_upsert_and_26_vocab_properties() -> None:
    conn = _FakePatchConn()
    req = PatchRunResultsRequest(
        overall_status="passed",
        summary_notes="Re-tested after annealing",
        test_results=[
            TestResultInput(
                property_name_std="tensile_strength",
                raw_value_str="148",
                raw_unit="MPa",
                condition_state="dry",
                test_standard_raw="ISO 527-2",
            ),
            TestResultInput(
                property_name_std="limiting_oxygen_index",
                raw_value_str="32.0",
                raw_unit="%",
                condition_state="dry",
            ),
            TestResultInput(
                property_name_std="melt_flow_rate",
                raw_value_str="18.5",
                raw_unit="g/10min",
                condition_state="dry",
                condition_temp_c=275.0,
            ),
            TestResultInput(
                property_name_std="ul94_rating",
                raw_value_str="v0",
                condition_state="dry",
                condition_thickness_mm=1.6,
            ),
        ],
        outcomes=[
            OutcomeNoteInput(
                outcome_type="characterization_note",
                severity="warning",
                failure_category="dispersion_poor",
                summary_text="Minor agglomeration observed at edge",
            )
        ],
        dry_run=False,
        enqueue_outbox=True,
    )
    res = patch_run_results(
        conn,
        "pa66_fr_demo",
        "Run-01",
        req,
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert res is not None
    assert res.valid is True
    assert res.updated_properties == 1
    assert res.inserted_properties == 3
    assert res.inserted_outcomes == 1
    assert res.outbox_enqueued == 3  # summary + new outcome_2 + property_card

    active_props = {
        r["property_name_std"]: r
        for r in conn.material_properties.values()
        if r["is_latest_revision"]
    }
    assert active_props["tensile_strength"]["si_lower"] == 148.0
    assert active_props["limiting_oxygen_index"]["si_lower"] == 32.0
    assert active_props["melt_flow_rate"]["si_lower"] == 18.5
    assert active_props["ul94_rating"]["enum_value_std"] == "V-0"
    for row in active_props.values():
        assert row["trust_level"] == "raw_fact"
        assert row["review_status"] == "auto_approved"
        assert row["conflict_group_id"] is None

    # Existing outcome preserved; new outcome got outcome_2 block
    assert len(conn.experiment_outcomes) == 2
    assert conn.experiment_outcomes[1]["block_id"].endswith("_outcome_2")

    # Summary block refreshed preserving context and updating notes/results/status
    summary_text = conn.parsed_blocks[conn.summary_block_id]["content_text"]
    assert "status=passed" in summary_text
    assert "Hypothesis: Increase FR to achieve UL94 V-0" in summary_text
    assert "Formulation: PA66" in summary_text
    assert "Notes: Re-tested after annealing" in summary_text
    assert "limiting_oxygen_index=32.0 %" in summary_text
    assert "Minor agglomeration observed at edge" in summary_text

    # Outbox includes summary block, outcome_2 block, and property_card
    expected_card_id = property_card_chunk_id(conn.grade_id, conn.doc_id)
    outbox_pairs = {(o["chunk_id"], o["chunk_kind"], o["op_type"]) for o in conn.outbox}
    assert (conn.summary_block_id, "parsed_chunk", "UPSERT") in outbox_pairs
    assert (conn.experiment_outcomes[1]["block_id"], "parsed_chunk", "UPSERT") in outbox_pairs
    assert (expected_card_id, "property_card", "UPSERT") in outbox_pairs

    # Mode D snapshot immediately sees patched values
    snap = load_project_snapshot(
        conn,
        "pa66_fr_demo",
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert snap is not None
    assert snap.runs[0].overall_status == "passed"
    assert snap.joint_feasible is True
    assert {p.property_name_std for p in snap.runs[0].properties} == {
        "tensile_strength",
        "limiting_oxygen_index",
        "melt_flow_rate",
        "ul94_rating",
    }


def test_patch_validation_rejects_bad_inputs_without_writes() -> None:
    conn = _FakePatchConn()

    # Empty update
    res_empty = patch_run_results(
        conn,
        "pa66_fr_demo",
        "Run-01",
        PatchRunResultsRequest(),
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert res_empty is not None and not res_empty.valid and res_empty.errors

    # Rejected unit cm3/10min for MFR
    res_mfr = patch_run_results(
        conn,
        "pa66_fr_demo",
        "Run-01",
        PatchRunResultsRequest(
            test_results=[
                TestResultInput(
                    property_name_std="melt_flow_rate",
                    raw_value_str="12.0",
                    raw_unit="cm3/10min",
                )
            ]
        ),
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert res_mfr is not None and not res_mfr.valid
    assert any("cm3/10min" in e for e in res_mfr.errors)

    # NaN / Infinity string values
    for bad_val in ("NaN", "inf", "-Infinity"):
        res_nan = patch_run_results(
            conn,
            "pa66_fr_demo",
            "Run-01",
            PatchRunResultsRequest(
                test_results=[
                    TestResultInput(
                        property_name_std="tensile_strength",
                        raw_value_str=bad_val,
                        raw_unit="MPa",
                    )
                ]
            ),
            caller_scope_filter="project:pa66_fr_demo",
        )
        assert res_nan is not None and not res_nan.valid

    # Non-finite condition float
    res_cond_nan = patch_run_results(
        conn,
        "pa66_fr_demo",
        "Run-01",
        PatchRunResultsRequest(
            test_results=[
                TestResultInput(
                    property_name_std="tensile_strength",
                    raw_value_str="140",
                    raw_unit="MPa",
                    condition_temp_c=math.nan,
                )
            ]
        ),
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert res_cond_nan is not None and not res_cond_nan.valid

    # Unknown property + out-of-bounds + overlong VARCHAR
    res_multi = patch_run_results(
        conn,
        "pa66_fr_demo",
        "Run-01",
        PatchRunResultsRequest(
            test_results=[
                TestResultInput(property_name_std="unknown_prop_xyz", raw_value_str="10", raw_unit="MPa"),
                TestResultInput(property_name_std="limiting_oxygen_index", raw_value_str="150", raw_unit="%"),
                TestResultInput(
                    property_name_std="tensile_strength",
                    raw_value_str="100",
                    raw_unit="MPa",
                    specimen_code="S" * 40,
                ),
            ],
            outcomes=[
                OutcomeNoteInput(outcome_type="observation", severity="info", summary_text="   ")
            ],
        ),
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert res_multi is not None and not res_multi.valid
    assert len(res_multi.errors) == 4
    assert conn.writes == []


def test_patch_replace_mode_and_clear_enqueues_card_delete() -> None:
    conn = _FakePatchConn()
    res = patch_run_results(
        conn,
        "pa66_fr_demo",
        "Run-01",
        PatchRunResultsRequest(
            test_results=[
                TestResultInput(
                    property_name_std="limiting_oxygen_index",
                    raw_value_str="29.5",
                    raw_unit="%",
                    condition_state="dry",
                )
            ],
            replace_test_results=True,
        ),
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert res is not None and res.valid
    assert res.inserted_properties == 1
    assert res.updated_properties == 0
    active = [r for r in conn.material_properties.values() if r["is_latest_revision"]]
    superseded = [r for r in conn.material_properties.values() if not r["is_latest_revision"]]
    assert [r["property_name_std"] for r in active] == ["limiting_oxygen_index"]
    assert len(superseded) == 1
    assert superseded[0]["review_status"] == "superseded"
    assert superseded[0]["conflict_group_id"] is None

    # Clear all active properties via replace_test_results=True with empty list
    res_clear = patch_run_results(
        conn,
        "pa66_fr_demo",
        "Run-01",
        PatchRunResultsRequest(test_results=[], replace_test_results=True),
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert res_clear is not None and res_clear.valid
    assert res_clear.warnings
    assert all(not r["is_latest_revision"] for r in conn.material_properties.values())
    assert any(
        o["chunk_kind"] == "property_card" and o["op_type"] == "DELETE"
        for o in conn.outbox
    )


def test_patch_api_auth_scope_frozen_v1_and_sync() -> None:
    conn = _FakePatchConn()
    retriever = type("FakeRetriever", (), {"index_store": object(), "embed_fn": lambda _t: []})()
    service = _FakeService(
        conn=conn,
        database_url="postgresql://example/polymer_kb_v2",
        retriever=retriever,
    )
    client = TestClient(_build_app(service, _make_auth_policy()))

    # Cross-project forbidden -> 403
    r_cross = client.patch(
        "/api/v1/projects/pa66_fr_demo/runs/Run-01",
        headers={"X-API-Key": "key-other-reviewer"},
        json={"overall_status": "passed"},
    )
    assert r_cross.status_code == 403

    # Public reader forbidden -> 403
    r_pub = client.patch(
        "/api/v1/projects/pa66_fr_demo/runs/Run-01",
        headers={"X-API-Key": "key-pub-reader"},
        json={"overall_status": "passed"},
    )
    assert r_pub.status_code == 403

    # Project reader write forbidden -> 403
    r_reader_write = client.patch(
        "/api/v1/projects/pa66_fr_demo/runs/Run-01",
        headers={"X-API-Key": "key-prj-reader"},
        json={"overall_status": "passed", "dry_run": False},
    )
    assert r_reader_write.status_code == 403

    # Project reader dry_run allowed -> 200 (zero writes)
    r_reader_dry = client.patch(
        "/api/v1/projects/pa66_fr_demo/runs/Run-01",
        headers={"X-API-Key": "key-prj-reader"},
        json={"overall_status": "passed", "dry_run": True},
    )
    assert r_reader_dry.status_code == 200
    assert r_reader_dry.json()["dry_run"] is True
    assert conn.writes == []

    # Non-admin allow_v1_write -> 403
    r_non_admin = client.patch(
        "/api/v1/projects/pa66_fr_demo/runs/Run-01",
        headers={"X-API-Key": "key-prj-reviewer"},
        json={"overall_status": "passed", "allow_v1_write": True},
    )
    assert r_non_admin.status_code == 403

    # Invalid project_code / missing run_code -> 404
    r_bad_proj = client.patch(
        "/api/v1/projects/BAD!PROJ/runs/Run-01",
        headers={"X-API-Key": "key-admin"},
        json={"overall_status": "passed"},
    )
    assert r_bad_proj.status_code == 404
    r_missing_run = client.patch(
        "/api/v1/projects/pa66_fr_demo/runs/Run-99",
        headers={"X-API-Key": "key-admin"},
        json={"overall_status": "passed"},
    )
    assert r_missing_run.status_code == 404

    # NUL byte in body -> 422
    r_nul = client.patch(
        "/api/v1/projects/pa66_fr_demo/runs/Run-01",
        headers={"X-API-Key": "key-prj-reviewer"},
        json={"summary_notes": "bad\x00note"},
    )
    assert r_nul.status_code == 422

    # Reviewer write + scoped sync -> 200
    captured_doc_ids: list[str] = []

    class _FakeDrainResult:
        def as_dict(self) -> dict[str, Any]:
            return {"claimed": 2, "upserted": 2, "deleted": 0, "errors": []}

    class _FakeWorker:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def drain(self, *, doc_ids: list[str]) -> _FakeDrainResult:
            captured_doc_ids.extend(doc_ids)
            return _FakeDrainResult()

    with patch("polymer_kb.sync.worker.MilvusSyncWorker", _FakeWorker):
        r_ok = client.patch(
            "/api/v1/projects/pa66_fr_demo/runs/Run-01",
            headers={"X-API-Key": "key-prj-reviewer"},
            json={
                "overall_status": "passed",
                "summary_notes": "Synced ok",
                "sync": True,
                "enqueue_outbox": True,
            },
        )
    assert r_ok.status_code == 200
    payload = r_ok.json()
    assert payload["valid"] is True
    assert payload["sync_summary"]["upserted"] == 2
    assert captured_doc_ids == [conn.doc_id]


def test_patch_api_blocks_frozen_v1_static_and_live() -> None:
    # Live SELECT current_database() guard
    v1_conn = _FakePatchConn(current_db="polymer_kb")
    v1_service = _FakeService(conn=v1_conn, database_url="postgresql://example/polymer_kb")
    client = TestClient(_build_app(v1_service, _make_auth_policy()))

    with patch.object(
        wave6d_mod,
        "_frozen_db_names",
        return_value=frozenset({"polymer_kb"}),
    ):
        r_live = client.patch(
            "/api/v1/projects/pa66_fr_demo/runs/Run-01",
            headers={"X-API-Key": "key-prj-reviewer"},
            json={"overall_status": "passed"},
        )
        assert r_live.status_code == 409
        assert json.loads(r_live.text)["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"

    # Static guard (no _conn attribute on service)
    static_service = _FakeService(conn=None, database_url="postgresql://example/polymer_kb")
    static_client = TestClient(_build_app(static_service, _make_auth_policy()))
    with (
        patch.object(wave6d_mod, "_frozen_db_names", return_value=frozenset({"polymer_kb"})),
        patch.object(wave6d_mod, "_resolve_target_db_name", return_value="polymer_kb"),
    ):
        r_static = static_client.patch(
            "/api/v1/projects/pa66_fr_demo/runs/Run-01",
            headers={"X-API-Key": "key-prj-reviewer"},
            json={"overall_status": "passed"},
        )
        assert r_static.status_code == 409
        assert json.loads(r_static.text)["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"


def test_patch_route_preserves_15_openapi_paths() -> None:
    app = create_app(service=_FakeService())
    paths = app.openapi()["paths"]
    assert len(paths) == 15
    assert "/api/v1/projects/{project_code}/runs/{run_code}" not in paths


def test_patch_summary_notes_clear_and_duplicate_key_warning() -> None:
    conn = _FakePatchConn()
    res = patch_run_results(
        conn,
        "pa66_fr_demo",
        "Run-01",
        PatchRunResultsRequest(
            summary_notes="",
            test_results=[
                TestResultInput(
                    property_name_std="tensile_strength",
                    raw_value_str="140",
                    raw_unit="MPa",
                    condition_state="dry",
                    test_standard_raw="ISO 527-2",
                ),
                TestResultInput(
                    property_name_std="tensile_strength",
                    raw_value_str="144",
                    raw_unit="MPa",
                    condition_state="dry",
                    test_standard_raw="ISO 527-2",
                ),
            ],
        ),
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert res is not None and res.valid
    assert res.updated_properties == 1
    assert res.inserted_properties == 0
    assert "summary_notes" in res.changed_fields
    assert any("重复物性键" in w for w in res.warnings)
    summary_text = conn.parsed_blocks[conn.summary_block_id]["content_text"]
    assert "Notes:" not in summary_text
    active_ts = [
        r for r in conn.material_properties.values() if r["property_name_std"] == "tensile_strength"
    ]
    assert len(active_ts) == 1
    assert active_ts[0]["si_lower"] == 144.0


@pytest.mark.parametrize("bad_code", ["   ", "x" * 65])
def test_patch_api_rejects_invalid_run_code(bad_code: str) -> None:
    conn = _FakePatchConn()
    client = TestClient(_build_app(_FakeService(conn=conn), _make_auth_policy()))
    resp = client.patch(
        f"/api/v1/projects/pa66_fr_demo/runs/{bad_code}",
        headers={"X-API-Key": "key-prj-reviewer"},
        json={"overall_status": "passed"},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "INVALID_RUN_CODE"


def test_patch_multicondition_keys_never_clobber_and_snapshot_returns_conditions() -> None:
    conn = _FakePatchConn(seed_existing_props=False, seed_existing_outcome=False)

    # Seed UL94 0.8mm & 1.6mm, HDT 0.45MPa & 1.8MPa, tensile typical & min
    r_seed = patch_run_results(
        conn,
        "pa66_fr_demo",
        "Run-01",
        PatchRunResultsRequest(
            test_results=[
                TestResultInput(
                    property_name_std="ul94_rating",
                    raw_value_str="V-2",
                    condition_state="dry",
                    condition_thickness_mm=0.8,
                ),
                TestResultInput(
                    property_name_std="ul94_rating",
                    raw_value_str="V-0",
                    condition_state="dry",
                    condition_thickness_mm=1.6,
                ),
                TestResultInput(
                    property_name_std="hdt",
                    raw_value_str="240",
                    raw_unit="°C",
                    condition_state="dry",
                    condition_load_mpa=0.45,
                ),
                TestResultInput(
                    property_name_std="hdt",
                    raw_value_str="215",
                    raw_unit="°C",
                    condition_state="dry",
                    condition_load_mpa=1.8,
                ),
                TestResultInput(
                    property_name_std="tensile_strength",
                    raw_value_str="145",
                    raw_unit="MPa",
                    value_role="typical",
                    condition_state="dry",
                    test_standard_raw="ISO 527-2",
                    specimen_code="1A",
                    condition_temp_c=23.0,
                    condition_humidity_pct=50.0,
                ),
                TestResultInput(
                    property_name_std="tensile_strength",
                    raw_value_str="138",
                    raw_unit="MPa",
                    value_role="min",
                    condition_state="dry",
                    test_standard_raw="ISO 527-2",
                    specimen_code="1A",
                    condition_temp_c=23.0,
                    condition_humidity_pct=50.0,
                ),
                TestResultInput(
                    property_name_std="dielectric_constant",
                    raw_value_str="3.2",
                    condition_state="dry",
                    condition_frequency_hz=1000.0,
                ),
            ],
        ),
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert r_seed is not None and r_seed.valid
    assert r_seed.inserted_properties == 7
    assert r_seed.updated_properties == 0

    # Patch ONLY UL94 1.6mm -> 5VB, HDT 1.8MPa -> 222 °C, and tensile_strength typical -> 150 MPa
    r_upd = patch_run_results(
        conn,
        "pa66_fr_demo",
        "Run-01",
        PatchRunResultsRequest(
            test_results=[
                TestResultInput(
                    property_name_std="ul94_rating",
                    raw_value_str="5VB",
                    condition_state="dry",
                    condition_thickness_mm=1.6,
                ),
                TestResultInput(
                    property_name_std="hdt",
                    raw_value_str="222",
                    raw_unit="°C",
                    condition_state="dry",
                    condition_load_mpa=1.8,
                ),
                TestResultInput(
                    property_name_std="tensile_strength",
                    raw_value_str="150",
                    raw_unit="MPa",
                    value_role="typical",
                    condition_state="dry",
                    test_standard_raw="ISO 527-2",
                    specimen_code="1A",
                    condition_temp_c=23.0,
                    condition_humidity_pct=50.0,
                ),
            ],
        ),
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert r_upd is not None and r_upd.valid
    assert r_upd.updated_properties == 3
    assert r_upd.inserted_properties == 0

    snap = load_project_snapshot(
        conn,
        "pa66_fr_demo",
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert snap is not None
    props = snap.runs[0].properties
    assert len(props) == 7

    ul94_by_t = {p.condition_thickness_mm: p.enum_value_std for p in props if p.property_name_std == "ul94_rating"}
    assert ul94_by_t == {0.8: "V-2", 1.6: "5VB"}

    hdt_by_l = {p.condition_load_mpa: p.si_lower for p in props if p.property_name_std == "hdt"}
    assert hdt_by_l == {0.45: 240.0, 1.8: 222.0}

    ts_by_role = {p.value_role: p for p in props if p.property_name_std == "tensile_strength"}
    assert ts_by_role["typical"].si_lower == 150.0
    assert ts_by_role["min"].si_lower == 138.0
    assert ts_by_role["min"].specimen_code == "1A"
    assert ts_by_role["min"].condition_temp_c == 23.0
    assert ts_by_role["min"].condition_humidity_pct == 50.0

    dk = next(p for p in props if p.property_name_std == "dielectric_constant")
    assert dk.condition_frequency_hz == 1000.0


def test_patch_multiline_summary_notes_and_escaped_outcome_like() -> None:
    conn = _FakePatchConn(seed_existing_outcome=True)
    # Plant a decoy block where "_" in doc_id would wildcard-match if unescaped
    decoy_id = conn.doc_id.replace("_", "X", 1) + "_outcome_99"
    conn.parsed_blocks[decoy_id] = {"block_id": decoy_id, "doc_id": conn.doc_id, "content_text": "decoy"}

    multiline_note = (
        "Line 1: re-dried at 90 C\n"
        "Results: fake inline note that must stay inside Notes\n"
        "Outcomes: fake outcome line inside Notes\n"
        "Hypothesis: keep me at the bottom"
    )
    r1 = patch_run_results(
        conn,
        "pa66_fr_demo",
        "Run-01",
        PatchRunResultsRequest(
            summary_notes=multiline_note,
            outcomes=[
                OutcomeNoteInput(
                    outcome_type="observation",
                    severity="info",
                    summary_text="Real outcome 2",
                )
            ],
        ),
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert r1 is not None and r1.valid
    # Decoy _outcome_99 must NOT have bumped next_idx past 2
    assert conn.experiment_outcomes[-1]["block_id"].endswith("_outcome_2")

    # Follow-up patch WITHOUT summary_notes must keep multiline note intact at the bottom
    r2 = patch_run_results(
        conn,
        "pa66_fr_demo",
        "Run-01",
        PatchRunResultsRequest(overall_status="passed"),
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert r2 is not None and r2.valid
    assert "summary_notes" not in r2.changed_fields

    summary_text = conn.parsed_blocks[conn.summary_block_id]["content_text"]
    results_pos = summary_text.index("\nResults: tensile_strength=")
    outcomes_pos = summary_text.index("\nOutcomes: ")
    notes_pos = summary_text.index("\nNotes: ")
    assert results_pos < outcomes_pos < notes_pos
    assert summary_text[notes_pos + len("\nNotes: ") :] == multiline_note

    # Sending the exact same multiline_note again is a no-op on summary_notes
    r3 = patch_run_results(
        conn,
        "pa66_fr_demo",
        "Run-01",
        PatchRunResultsRequest(summary_notes=multiline_note, dry_run=True),
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert r3 is not None and r3.valid
    assert "summary_notes" not in r3.changed_fields
