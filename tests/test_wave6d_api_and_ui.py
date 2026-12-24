"""Wave 6D Track 3 offline tests: DoE, clone-run, report-draft APIs & pure-DOM UI."""

from __future__ import annotations

import io
import re
import shutil
import subprocess
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import polymer_kb.api.wave6d as wave6d_mod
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
from polymer_kb.api.ui import render_web_ui_html
from polymer_kb.api.wave6d import create_wave6d_router
from polymer_kb.experiments.clone_and_draft import (
    MAX_REPORT_BYTES,
    REPORT_DRAFT_REASON_CODE,
    CloneRunResponse,
    ReportDraftExtractResponse,
)
from polymer_kb.experiments.models import (
    ExperimentRunInput,
    FormulationComponentInput,
    ProcessParamInput,
    ProjectAnalysisSnapshot,
    RunPropertySummary,
    RunSummary,
    TargetSpecItem,
    ValidationIssue,
    deterministic_exp_doc_id,
)


class _FakeTx:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    def __enter__(self) -> Self:
        self._conn.tx_entered += 1
        return self

    def __exit__(self, exc_type: type[BaseException] | None, *_exc: object) -> None:
        if exc_type is not None:
            self._conn.tx_rollbacks += 1
        else:
            self._conn.tx_commits += 1


class _FakeConn:
    def __init__(self) -> None:
        self.tx_entered = 0
        self.tx_commits = 0
        self.tx_rollbacks = 0

    def transaction(self) -> _FakeTx:
        return _FakeTx(self)


class _FakeService:
    def __init__(
        self,
        *,
        conn: Any = None,
        database_url: str | None = None,
        retriever: Any = None,
        snapshots: dict[tuple[str, str], ProjectAnalysisSnapshot] | None = None,
    ) -> None:
        self._conn = conn
        self._database_url = database_url
        self._retriever = retriever
        self._snapshots = snapshots or {}

    @contextmanager
    def _connection(self) -> Iterator[Any]:
        yield self._conn if self._conn is not None else _FakeConn()

    def get_project_snapshot(
        self,
        project_code: str,
        *,
        caller_scope_filter: str = "public",
    ) -> ProjectAnalysisSnapshot | None:
        return self._snapshots.get((project_code, caller_scope_filter))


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


def _build_app(
    *,
    service: Any,
    auth_policy: AuthPolicy | None = None,
) -> FastAPI:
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


def _sample_snapshot(project_code: str = "pa66_fr_demo") -> ProjectAnalysisSnapshot:
    return ProjectAnalysisSnapshot(
        project_id="prj_0123456789ab",
        project_code=project_code,
        scope_tag=f"project:{project_code}",
        title="PA66 FR Demo",
        polymer_family="PA66",
        status="active",
        run_count=3,
        target_spec=[
            TargetSpecItem(
                property_name_std="tensile_strength",
                op=">=",
                target_value=140.0,
                unit="MPa",
                condition_state="dry",
                priority="must",
            )
        ],
        runs=[
            RunSummary(
                run_id="run_1",
                run_code="Run-01",
                overall_status="partial",
                formulation=[
                    FormulationComponentInput(
                        component_role="matrix", material_name="PA66", amount_value=58.0
                    ),
                    FormulationComponentInput(
                        component_role="filler", material_name="GF", amount_value=30.0
                    ),
                    FormulationComponentInput(
                        component_role="flame_retardant", material_name="ADP", amount_value=12.0
                    ),
                ],
                process_params=[
                    ProcessParamInput(
                        stage="injection", param_name_std="melt_temp", raw_value_str="280", si_value=280.0, si_unit="C"
                    )
                ],
                properties=[
                    RunPropertySummary(
                        prop_id="p1",
                        property_name_std="tensile_strength",
                        raw_value_str="145",
                        raw_unit="MPa",
                        si_lower=145.0,
                        si_upper=145.0,
                        si_unit="MPa",
                        condition_state="dry",
                    )
                ],
            ),
            RunSummary(
                run_id="run_2",
                run_code="Run-02",
                parent_run_code="Run-01",
                overall_status="partial",
                formulation=[
                    FormulationComponentInput(
                        component_role="matrix", material_name="PA66", amount_value=55.0
                    ),
                    FormulationComponentInput(
                        component_role="filler", material_name="GF", amount_value=30.0
                    ),
                    FormulationComponentInput(
                        component_role="flame_retardant", material_name="ADP", amount_value=15.0
                    ),
                ],
                process_params=[
                    ProcessParamInput(
                        stage="injection", param_name_std="melt_temp", raw_value_str="275", si_value=275.0, si_unit="C"
                    )
                ],
                properties=[
                    RunPropertySummary(
                        prop_id="p2",
                        property_name_std="tensile_strength",
                        raw_value_str="133",
                        raw_unit="MPa",
                        si_lower=133.0,
                        si_upper=133.0,
                        si_unit="MPa",
                        condition_state="dry",
                    )
                ],
            ),
            RunSummary(
                run_id="run_3",
                run_code="Run-03",
                parent_run_code="Run-02",
                overall_status="completed",
                formulation=[
                    FormulationComponentInput(
                        component_role="matrix", material_name="PA66", amount_value=56.0
                    ),
                    FormulationComponentInput(
                        component_role="filler", material_name="GF", amount_value=30.0
                    ),
                    FormulationComponentInput(
                        component_role="flame_retardant", material_name="ADP", amount_value=14.0
                    ),
                ],
                process_params=[
                    ProcessParamInput(
                        stage="injection", param_name_std="melt_temp", raw_value_str="278", si_value=278.0, si_unit="C"
                    )
                ],
                properties=[
                    RunPropertySummary(
                        prop_id="p3",
                        property_name_std="tensile_strength",
                        raw_value_str="138",
                        raw_unit="MPa",
                        si_lower=138.0,
                        si_upper=138.0,
                        si_unit="MPa",
                        condition_state="dry",
                    )
                ],
            ),
        ],
    )


def _sample_clone_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "parent_run_code": "Run-03",
        "new_run_code": "Run-04",
        "overall_status": "pending_test",
        "hypothesis_text": "Trim ADP by 1 wt%",
        "formulation": [
            {"component_role": "matrix", "material_name": "PA66", "amount_value": 57.0, "amount_unit": "wt%"},
            {"component_role": "filler", "material_name": "GF", "amount_value": 30.0, "amount_unit": "wt%"},
            {"component_role": "flame_retardant", "material_name": "ADP", "amount_value": 13.0, "amount_unit": "wt%"},
        ],
        "process_params": [
            {"stage": "injection", "param_name_std": "melt_temp", "raw_value_str": "278", "si_unit": "C"}
        ],
        "dry_run": True,
        "enqueue_outbox": True,
        "sync": False,
        "allow_v1_write": False,
    }
    body.update(overrides)
    return body


def _sample_clone_response(*, valid: bool = True, dry_run: bool = False) -> CloneRunResponse:
    return CloneRunResponse(
        project_code="pa66_fr_demo",
        parent_run_code="Run-03",
        new_run_code="Run-04",
        scope_tag="project:pa66_fr_demo",
        dry_run=dry_run,
        valid=valid,
        wt_sum=100.0 if valid else 95.0,
        changed_variables=["ADP: 14->13 wt%"],
        runs_imported=0 if (dry_run or not valid) else 1,
        outbox_enqueued=0 if (dry_run or not valid) else 1,
        issues=(
            []
            if valid
            else [
                ValidationIssue(
                    severity="error",
                    run_code="Run-04",
                    field="formulation",
                    message="wt% sum must be within 99.5~100.5",
                )
            ]
        ),
    )


def _sample_extract_response() -> ReportDraftExtractResponse:
    return ReportDraftExtractResponse(
        review_id=42,
        doc_id="doc_rep_001",
        project_code="pa66_fr_demo",
        scope_tag="project:pa66_fr_demo",
        source_name="weekly.txt",
        review_status="open",
        reason_code=REPORT_DRAFT_REASON_CODE,
        extractor_mode="heuristic",
        draft=ExperimentRunInput(
            run_code="Run-04",
            parent_run_code="Run-03",
            overall_status="pending_test",
            formulation=[
                FormulationComponentInput(
                    component_role="matrix", material_name="PA66", amount_value=57.0
                ),
                FormulationComponentInput(
                    component_role="filler", material_name="GF", amount_value=30.0
                ),
                FormulationComponentInput(
                    component_role="flame_retardant", material_name="ADP", amount_value=13.0
                ),
            ],
        ),
        valid=True,
        issues=[],
        warnings=[],
        raw_excerpt="Run-04 draft excerpt",
    )


def _minimal_docx_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Run-04 PA66 57 wt%</w:t></w:r></w:p></w:body></w:document>",
        )
    return buf.getvalue()


def test_wave6d_routes_excluded_from_openapi() -> None:
    app = _build_app(service=_FakeService())
    schema = app.openapi()
    assert schema["paths"] == {}


def test_doe_route_authorized_cross_scope_invalid_method_and_404() -> None:
    snap = _sample_snapshot("pa66_fr_demo")
    service = _FakeService(
        snapshots={("pa66_fr_demo", "project:pa66_fr_demo"): snap},
    )
    app = _build_app(service=service, auth_policy=_make_auth_policy())
    client = TestClient(app)

    # Authorized 200
    r_ok = client.get(
        "/api/v1/projects/pa66_fr_demo/doe",
        params={"caller_scope_filter": "project:pa66_fr_demo", "max_candidates": 4},
        headers={"X-API-Key": "key-prj-reader"},
    )
    assert r_ok.status_code == 200
    data = r_ok.json()
    assert data["n_runs_used"] == 3
    assert data["method"] in {
        "orthogonal_l4",
        "orthogonal_l8",
        "orthogonal_l9",
        "rsm_ccd",
        "steepest_ascent",
        "insufficient_data",
    }
    assert isinstance(data["active_factors"], list)
    assert isinstance(data["candidates"], list)

    # Cross-scope 403 (even when passing public caller_scope_filter)
    r_cross = client.get(
        "/api/v1/projects/pa66_fr_demo/doe",
        params={"caller_scope_filter": "public"},
        headers={"X-API-Key": "key-pub-reader"},
    )
    assert r_cross.status_code == 403

    # Invalid method -> 422
    r_bad_method = client.get(
        "/api/v1/projects/pa66_fr_demo/doe",
        params={"caller_scope_filter": "project:pa66_fr_demo", "method": "magic_doe"},
        headers={"X-API-Key": "key-prj-reader"},
    )
    assert r_bad_method.status_code == 422
    assert r_bad_method.json()["error"]["code"] == "INVALID_DOE_METHOD"

    # Missing project -> 404
    r_missing = client.get(
        "/api/v1/projects/missing_proj/doe",
        params={"caller_scope_filter": "project:missing_proj"},
        headers={"X-API-Key": "key-admin"},
    )
    assert r_missing.status_code == 404

    # Invalid project_code -> 404
    r_invalid_code = client.get(
        "/api/v1/projects/BAD!CODE/doe",
        params={"caller_scope_filter": "public"},
        headers={"X-API-Key": "key-admin"},
    )
    assert r_invalid_code.status_code == 404


def test_clone_run_dry_run_commit_rbac_frozen_v1_and_sync() -> None:
    from polymer_kb.sync.worker import SyncBatchSummary

    fake_settings = SimpleNamespace(
        pg_database="polymer_kb",
        database_url="postgresql://user:pass@localhost:5432/polymer_kb",
    )
    captured_sync: dict[str, Any] = {}

    class _FakeWorker:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def drain(self, *, doc_ids: list[str] | None = None) -> SyncBatchSummary:
            captured_sync["doc_ids"] = doc_ids
            return SyncBatchSummary(
                claimed_chunks=1,
                folded_events=1,
                upserted_property_cards=1,
                failed_chunks=1,
                errors=["RuntimeError: Bearer sk-clone-secret-9999 failed"],
            )

    retriever = SimpleNamespace(
        index_store=object(),
        embed_fn=lambda texts: [[0.0] * 1024 for _ in texts],
        database_url="postgresql://user:pass@localhost:5432/isolated_test_db",
    )
    service = _FakeService(
        conn=_FakeConn(),
        database_url="postgresql://user:pass@localhost:5432/isolated_test_db",
        retriever=retriever,
    )
    app = _build_app(service=service, auth_policy=_make_auth_policy())
    client = TestClient(app)

    # Dry-run valid
    with patch.object(
        wave6d_mod, "clone_and_commit_run", return_value=_sample_clone_response(valid=True, dry_run=True)
    ):
        r_dry = client.post(
            "/api/v1/projects/pa66_fr_demo/runs/clone",
            headers={"X-API-Key": "key-prj-reader"},
            json=_sample_clone_body(dry_run=True),
        )
    assert r_dry.status_code == 200
    assert r_dry.json()["valid"] is True
    assert r_dry.json()["changed_variables"] == ["ADP: 14->13 wt%"]

    # Dry-run conservation error
    with patch.object(
        wave6d_mod, "clone_and_commit_run", return_value=_sample_clone_response(valid=False, dry_run=True)
    ):
        r_err = client.post(
            "/api/v1/projects/pa66_fr_demo/runs/clone",
            headers={"X-API-Key": "key-prj-reader"},
            json=_sample_clone_body(dry_run=True),
        )
    assert r_err.status_code == 200
    assert r_err.json()["valid"] is False
    assert r_err.json()["issues"][0]["field"] == "formulation"

    # Reader cannot commit -> 403 FORBIDDEN_ROLE
    r_reader = client.post(
        "/api/v1/projects/pa66_fr_demo/runs/clone",
        headers={"X-API-Key": "key-prj-reader"},
        json=_sample_clone_body(dry_run=False),
    )
    assert r_reader.status_code == 403
    assert r_reader.json()["error"]["code"] == "FORBIDDEN_ROLE"

    # Cross-scope -> 403
    r_cross = client.post(
        "/api/v1/projects/pa66_fr_demo/runs/clone",
        headers={"X-API-Key": "key-other-reviewer"},
        json=_sample_clone_body(dry_run=False),
    )
    assert r_cross.status_code == 403

    # Real commit with scoped sync and secret redaction
    with (
        patch.object(
            wave6d_mod,
            "clone_and_commit_run",
            return_value=_sample_clone_response(valid=True, dry_run=False),
        ),
        patch("polymer_kb.sync.worker.MilvusSyncWorker", _FakeWorker),
    ):
        r_commit = client.post(
            "/api/v1/projects/pa66_fr_demo/runs/clone",
            headers={"X-API-Key": "key-prj-reviewer"},
            json=_sample_clone_body(dry_run=False, sync=True, enqueue_outbox=True),
        )
    assert r_commit.status_code == 200
    assert captured_sync["doc_ids"] == [deterministic_exp_doc_id("pa66_fr_demo", "Run-04")]
    assert "sk-clone-secret-9999" not in r_commit.text
    assert "[REDACTED]" in r_commit.json()["sync_summary"]["errors"][0]

    # Frozen v1 DB protection (conn is None, DSN points to polymer_kb)
    v1_service = _FakeService(
        conn=None,
        database_url="postgresql://user:pass@localhost:5432/polymer%5Fkb",
    )
    v1_client = TestClient(_build_app(service=v1_service, auth_policy=_make_auth_policy()))
    with patch.object(wave6d_mod, "get_settings", return_value=fake_settings):
        r_v1 = v1_client.post(
            "/api/v1/projects/pa66_fr_demo/runs/clone",
            headers={"X-API-Key": "key-prj-reviewer"},
            json=_sample_clone_body(dry_run=False, allow_v1_write=False),
        )
        assert r_v1.status_code == 409
        assert r_v1.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"

        r_rev_override = v1_client.post(
            "/api/v1/projects/pa66_fr_demo/runs/clone",
            headers={"X-API-Key": "key-prj-reviewer"},
            json=_sample_clone_body(dry_run=False, allow_v1_write=True),
        )
        assert r_rev_override.status_code == 403
        assert r_rev_override.json()["error"]["code"] == "FORBIDDEN_ROLE"

        with patch.object(
            wave6d_mod,
            "clone_and_commit_run",
            return_value=_sample_clone_response(valid=True, dry_run=False),
        ):
            r_admin = v1_client.post(
                "/api/v1/projects/pa66_fr_demo/runs/clone",
                headers={"X-API-Key": "key-admin"},
                json=_sample_clone_body(dry_run=False, allow_v1_write=True),
            )
        assert r_admin.status_code == 200


def test_report_draft_extract_rbac_limits_frozen_v1_and_staging() -> None:
    fake_settings = SimpleNamespace(
        pg_database="polymer_kb",
        database_url="postgresql://user:pass@localhost:5432/polymer_kb",
        dashscope_api_key="",
    )
    service = _FakeService(conn=_FakeConn())
    client = TestClient(_build_app(service=service, auth_policy=_make_auth_policy()))

    # Reader rejected BEFORE reading/validating extension
    r_reader = client.post(
        "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
        headers={"X-API-Key": "key-prj-reader"},
        files={"file": ("bad.exe", b"nope", "application/octet-stream")},
        data={"use_llm": "false"},
    )
    assert r_reader.status_code == 403
    assert r_reader.json()["error"]["code"] == "FORBIDDEN_ROLE"

    # Cross-scope rejected BEFORE reading/validating extension
    r_cross = client.post(
        "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
        headers={"X-API-Key": "key-other-reviewer"},
        files={"file": ("bad.exe", b"nope", "application/octet-stream")},
        data={"use_llm": "false"},
    )
    assert r_cross.status_code == 403

    # Bad extension -> 422
    r_ext = client.post(
        "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
        headers={"X-API-Key": "key-prj-reviewer"},
        files={"file": ("notes.csv", b"a,b\n1,2\n", "text/csv")},
        data={"use_llm": "false"},
    )
    assert r_ext.status_code == 422
    assert r_ext.json()["error"]["code"] == "UNSUPPORTED_FILE_TYPE"

    # Empty file -> 422
    r_empty = client.post(
        "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
        headers={"X-API-Key": "key-prj-reviewer"},
        files={"file": ("empty.txt", b"", "text/plain")},
        data={"use_llm": "false"},
    )
    assert r_empty.status_code == 422
    assert r_empty.json()["error"]["code"] == "EMPTY_FILE"

    # Oversized -> 413
    r_big = client.post(
        "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
        headers={"X-API-Key": "key-prj-reviewer"},
        files={"file": ("huge.txt", b"x" * (MAX_REPORT_BYTES + 1), "text/plain")},
        data={"use_llm": "false"},
    )
    assert r_big.status_code == 413
    assert r_big.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"

    # Valid .txt & .docx staging (offline use_llm=True falls back gracefully)
    for fname, content in [
        ("weekly.txt", b"Run-04 PA66 57 wt% GF 30 wt% ADP 13 wt%"),
        ("weekly.docx", _minimal_docx_bytes()),
    ]:
        with (
            patch.object(wave6d_mod, "get_settings", return_value=fake_settings),
            patch.object(
                wave6d_mod, "stage_report_draft_for_review", return_value=_sample_extract_response()
            ) as mock_stage,
        ):
            r_ok = client.post(
                "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
                headers={"X-API-Key": "key-prj-reviewer"},
                files={"file": (fname, content, "application/octet-stream")},
                data={"use_llm": "true"},
            )
        assert r_ok.status_code == 200
        assert r_ok.json()["review_id"] == 42
        assert r_ok.json()["reason_code"] == REPORT_DRAFT_REASON_CODE
        assert mock_stage.call_args.kwargs["llm_extract_fn"] is None

    # BadZipFile / ValueError -> 422 INVALID_REPORT (redacted)
    with patch.object(
        wave6d_mod,
        "stage_report_draft_for_review",
        side_effect=zipfile.BadZipFile("corrupt Bearer sk-zip-secret-777"),
    ):
        r_badzip = client.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
            headers={"X-API-Key": "key-prj-reviewer"},
            files={"file": ("broken.docx", b"not-a-zip", "application/octet-stream")},
            data={"use_llm": "false"},
        )
    assert r_badzip.status_code == 422
    assert r_badzip.json()["error"]["code"] == "INVALID_REPORT"
    assert "sk-zip-secret-777" not in r_badzip.text

    # Frozen v1 -> 409
    v1_client = TestClient(
        _build_app(
            service=_FakeService(conn=None, database_url="postgresql://user:pass@localhost/polymer_kb"),
            auth_policy=_make_auth_policy(),
        )
    )
    with patch.object(wave6d_mod, "get_settings", return_value=fake_settings):
        r_v1 = v1_client.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
            headers={"X-API-Key": "key-prj-reviewer"},
            files={"file": ("weekly.txt", b"Run-04", "text/plain")},
            data={"use_llm": "false", "allow_v1_write": "false"},
        )
    assert r_v1.status_code == 409
    assert r_v1.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"


def test_report_draft_extract_closes_owned_dashscope_and_respects_offline_stub(tmp_path: Path) -> None:
    import polymer_kb.clients.dashscope as dashscope_mod

    state = {"created": 0, "closed": 0}

    class _FakeDashScopeClient:
        def __init__(self, _cache_dir: Any, *, api_key: str, base_url: str) -> None:
            assert api_key == "sk-test-live-key"
            assert base_url
            state["created"] += 1

        def close(self) -> None:
            state["closed"] += 1

    fake_settings = SimpleNamespace(
        pg_database="polymer_kb",
        database_url="postgresql://user:pass@localhost:5432/isolated_db",
        dashscope_api_key="sk-test-live-key",
        dashscope_base_url="https://dashscope.example/v1",
        llm_cache_dir=tmp_path,
    )

    # 1) Service without _get_answer_client instantiates & closes owned DashScopeClient
    svc_live = _FakeService(conn=_FakeConn())
    client_live = TestClient(_build_app(service=svc_live, auth_policy=_make_auth_policy()))
    with (
        patch.object(wave6d_mod, "get_settings", return_value=fake_settings),
        patch.object(dashscope_mod, "DashScopeClient", _FakeDashScopeClient),
        patch.object(wave6d_mod, "dashscope_report_draft_extractor", return_value=lambda _t, _f: "{}"),
        patch.object(
            wave6d_mod, "stage_report_draft_for_review", return_value=_sample_extract_response()
        ) as mock_stage,
    ):
        r = client_live.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
            headers={"X-API-Key": "key-prj-reviewer"},
            files={"file": ("weekly.txt", b"Run-04 PA66 57 wt%", "text/plain")},
            data={"use_llm": "true"},
        )
    assert r.status_code == 200
    assert state == {"created": 1, "closed": 1}
    assert callable(mock_stage.call_args.kwargs["llm_extract_fn"])

    # 2) Owned client is still closed when staging raises ValueError (422 INVALID_REPORT)
    state["created"] = 0
    state["closed"] = 0
    with (
        patch.object(wave6d_mod, "get_settings", return_value=fake_settings),
        patch.object(dashscope_mod, "DashScopeClient", _FakeDashScopeClient),
        patch.object(wave6d_mod, "dashscope_report_draft_extractor", return_value=lambda _t, _f: "{}"),
        patch.object(
            wave6d_mod, "stage_report_draft_for_review", side_effect=ValueError("bad report")
        ),
    ):
        r_err = client_live.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
            headers={"X-API-Key": "key-prj-reviewer"},
            files={"file": ("weekly.txt", b"broken", "text/plain")},
            data={"use_llm": "true"},
        )
    assert r_err.status_code == 422
    assert state == {"created": 1, "closed": 1}

    # 3) Offline _synthesize_fn stub does NOT instantiate DashScopeClient
    state["created"] = 0
    state["closed"] = 0
    svc_stub = _FakeService(conn=_FakeConn())
    svc_stub._synthesize_fn = lambda *_a, **_kw: "offline"
    client_stub = TestClient(_build_app(service=svc_stub, auth_policy=_make_auth_policy()))
    with (
        patch.object(wave6d_mod, "get_settings", return_value=fake_settings),
        patch.object(dashscope_mod, "DashScopeClient", _FakeDashScopeClient),
        patch.object(
            wave6d_mod, "stage_report_draft_for_review", return_value=_sample_extract_response()
        ) as mock_stage_stub,
    ):
        r_stub = client_stub.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
            headers={"X-API-Key": "key-prj-reviewer"},
            files={"file": ("weekly.txt", b"Run-04 PA66 57 wt%", "text/plain")},
            data={"use_llm": "true"},
        )
    assert r_stub.status_code == 200
    assert state == {"created": 0, "closed": 0}
    assert mock_stage_stub.call_args.kwargs["llm_extract_fn"] is None

    # 4) Service-owned _answer_client is NOT closed
    owned_close_count = 0

    class _ServiceClient:
        def close(self) -> None:
            nonlocal owned_close_count
            owned_close_count += 1

    svc_cached = _FakeService(conn=_FakeConn())
    svc_cached._answer_client = _ServiceClient()
    client_cached = TestClient(_build_app(service=svc_cached, auth_policy=_make_auth_policy()))
    with (
        patch.object(wave6d_mod, "get_settings", return_value=fake_settings),
        patch.object(dashscope_mod, "DashScopeClient", _FakeDashScopeClient),
        patch.object(wave6d_mod, "dashscope_report_draft_extractor", return_value=lambda _t, _f: "{}"),
        patch.object(
            wave6d_mod, "stage_report_draft_for_review", return_value=_sample_extract_response()
        ),
    ):
        r_cached = client_cached.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
            headers={"X-API-Key": "key-prj-reviewer"},
            files={"file": ("weekly.txt", b"Run-04", "text/plain")},
            data={"use_llm": "true"},
        )
    assert r_cached.status_code == 200
    assert owned_close_count == 0
    assert state == {"created": 0, "closed": 0}


def test_confirm_report_draft_all_statuses_and_guards() -> None:
    service = _FakeService(conn=_FakeConn())
    client = TestClient(_build_app(service=service, auth_policy=_make_auth_policy()))

    # Unauthenticated review_id <= 0 -> 401 BEFORE 422 INVALID_REVIEW_ID
    r_unauth = client.post(
        "/api/v1/projects/pa66_fr_demo/report-drafts/0/confirm",
        json={},
    )
    assert r_unauth.status_code == 401

    # review_id <= 0 -> 422
    r_bad_id = client.post(
        "/api/v1/projects/pa66_fr_demo/report-drafts/0/confirm",
        headers={"X-API-Key": "key-prj-reviewer"},
        json={},
    )
    assert r_bad_id.status_code == 422
    assert r_bad_id.json()["error"]["code"] == "INVALID_REVIEW_ID"

    # ok -> 200
    with patch.object(
        wave6d_mod,
        "confirm_staged_report_draft",
        return_value=("ok", _sample_clone_response(valid=True, dry_run=False)),
    ):
        r_ok = client.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/42/confirm",
            headers={"X-API-Key": "key-prj-reviewer"},
            json={"reviewer_note": "verified"},
        )
    assert r_ok.status_code == 200
    assert r_ok.json()["new_run_code"] == "Run-04"

    # not_found -> 404
    with patch.object(wave6d_mod, "confirm_staged_report_draft", return_value=("not_found", None)):
        r_404 = client.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/999/confirm",
            headers={"X-API-Key": "key-prj-reviewer"},
            json={},
        )
    assert r_404.status_code == 404

    # already_closed -> 409
    with patch.object(
        wave6d_mod, "confirm_staged_report_draft", return_value=("already_closed", None)
    ):
        r_409 = client.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/42/confirm",
            headers={"X-API-Key": "key-prj-reviewer"},
            json={},
        )
    assert r_409.status_code == 409
    assert r_409.json()["error"]["code"] == "REVIEW_ALREADY_CLOSED"

    # wrong_kind -> 422
    with patch.object(wave6d_mod, "confirm_staged_report_draft", return_value=("wrong_kind", None)):
        r_wrong = client.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/42/confirm",
            headers={"X-API-Key": "key-prj-reviewer"},
            json={},
        )
    assert r_wrong.status_code == 422
    assert r_wrong.json()["error"]["code"] == "INVALID_DRAFT_REVIEW"

    # invalid -> 422 with CloneRunResponse issues payload
    with patch.object(
        wave6d_mod,
        "confirm_staged_report_draft",
        return_value=("invalid", _sample_clone_response(valid=False, dry_run=False)),
    ):
        r_invalid = client.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/42/confirm",
            headers={"X-API-Key": "key-prj-reviewer"},
            json={},
        )
    assert r_invalid.status_code == 422
    assert r_invalid.json()["valid"] is False
    assert len(r_invalid.json()["issues"]) == 1

    # reader -> 403
    r_reader = client.post(
        "/api/v1/projects/pa66_fr_demo/report-drafts/42/confirm",
        headers={"X-API-Key": "key-prj-reader"},
        json={},
    )
    assert r_reader.status_code == 403
    assert r_reader.json()["error"]["code"] == "FORBIDDEN_ROLE"


def test_ui_wave6d_dom_ids_security_redlines_and_js_syntax(tmp_path: Path) -> None:
    page = render_web_ui_html()

    required_markers = (
        'id="expDoeSection"',
        'id="expLoadDoeBtn"',
        'id="expDoeMethod"',
        'id="expDoeConfidence"',
        'id="expDoeFactorsBody"',
        'id="expDoeCandidatesBody"',
        'id="expCloneCard"',
        'id="expCloneParentSelect"',
        'id="expCloneNewCode"',
        'id="expCloneHypothesis"',
        'id="expCloneStatus"',
        'id="expCloneFormBody"',
        'id="expCloneAddCompBtn"',
        'id="expCloneWtSum"',
        'id="expCloneProcBody"',
        'id="expCloneAddProcBtn"',
        'id="expCloneDryRunBtn"',
        'id="expCloneSubmitBtn"',
        'id="expCloneResult"',
        'id="expReportDraftCard"',
        'id="expReportFileInput"',
        'id="expReportExtractBtn"',
        'id="expReportDraftPreview"',
        'id="expReportDraftJson"',
        'id="expReportConfirmNote"',
        'id="expReportConfirmBtn"',
        'id="expReportDismissBtn"',
        "/doe?caller_scope_filter=",
        "/runs/clone",
        "/report-drafts/extract",
        "/report-drafts/",
        "/confirm",
        "/api/v1/review/",
        "/decision",
        "formulation_wt_pct",
        "process_settings",
        "active_factors",
        "reportDraftProjectCode",
        "reportDraftScopeTag",
        "resetProjectWorkbenchSubpanels",
        "Array.isArray(parsedDraft)",
        "si_value",
        "parseLeadingFloat",
        "REVIEW_ALREADY_CLOSED",
        "tr.dataset.siValue",
    )
    for marker in required_markers:
        assert marker in page, f"Missing marker: {marker}"

    for forbidden in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "http://",
        "https://",
        "localStorage",
        "sessionStorage",
        "fonts.googleapis",
        "unpkg.com",
        "jsdelivr",
        "doeSection.hidden = true",
    ):
        assert forbidden not in page, f"Forbidden marker present: {forbidden}"

    script_match = re.search(r"<script>\s*(.*?)\s*</script>", page, re.DOTALL)
    assert script_match is not None
    node = shutil.which("node")
    assert node is not None, "node is required to validate inline JS syntax"
    js_file = tmp_path / "ui_wave6d.js"
    js_file.write_text(script_match.group(1), encoding="utf-8")
    proc = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_create_app_mounts_wave6d_without_polluting_openapi_and_supports_project_only_key() -> None:
    from polymer_kb.api.app import create_app
    from polymer_kb.api.middleware import is_heavy_llm_path
    from polymer_kb.api.service import PolymerKBService

    assert is_heavy_llm_path("/api/v1/projects/pa66_fr_demo/report-drafts/extract", "POST") is True
    assert is_heavy_llm_path("/api/v1/projects/pa66_fr_demo/doe", "GET") is False

    project_only_policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-only-pa66": AuthPrincipal(
                caller_id="pa66_only",
                role="reviewer",
                allowed_scopes=frozenset({"project:pa66_fr_demo"}),
                authenticated=True,
            ),
            "key-pub-only": AuthPrincipal(
                caller_id="pub_only",
                role="reviewer",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
        },
    )
    svc = PolymerKBService(conn=_FakeConn())
    app = create_app(svc, auth_policy=project_only_policy, enable_mcp_http=False)
    with TestClient(app) as client:
        paths = set(
            client.get(
                "/openapi.json",
                headers={"X-API-Key": "key-pub-only"},
            ).json()["paths"]
        )
        assert len(paths) == 15
        for p in (
            "/api/v1/projects/{project_code}/doe",
            "/api/v1/projects/{project_code}/runs/clone",
            "/api/v1/projects/{project_code}/report-drafts/extract",
            "/api/v1/projects/{project_code}/report-drafts/{review_id}/confirm",
        ):
            assert p not in paths

        # Project-only key works cleanly on /runs/clone without needing "public" scope
        with patch.object(
            wave6d_mod,
            "clone_and_commit_run",
            return_value=_sample_clone_response(valid=True, dry_run=True),
        ):
            r_clone = client.post(
                "/api/v1/projects/pa66_fr_demo/runs/clone",
                headers={"X-API-Key": "key-only-pa66"},
                json={
                    "parent_run_code": "Run-03",
                    "new_run_code": "Run-04",
                    "dry_run": True,
                },
            )
        assert r_clone.status_code == 200
        assert r_clone.json()["new_run_code"] == "Run-04"

        # Public-only key is blocked 403 on /doe and /runs/clone
        r_doe_forbid = client.get(
            "/api/v1/projects/pa66_fr_demo/doe?caller_scope_filter=project:pa66_fr_demo",
            headers={"X-API-Key": "key-pub-only"},
        )
        assert r_doe_forbid.status_code == 403
        r_clone_forbid = client.post(
            "/api/v1/projects/pa66_fr_demo/runs/clone",
            headers={"X-API-Key": "key-pub-only"},
            json={
                "parent_run_code": "Run-03",
                "new_run_code": "Run-04",
                "dry_run": True,
            },
        )
        assert r_clone_forbid.status_code == 403
