"""Offline tests for Wave 7C.3 web workflows (template, import, review queue/decisions)."""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import polymer_kb.api.workflows as workflows_mod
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
from polymer_kb.api.workflows import create_workflows_router
from polymer_kb.experiments.importer import ImportResult
from polymer_kb.experiments.models import ValidationIssue, ValidationReport
from polymer_kb.experiments.spreadsheet import (
    SHEET_FORMULATION,
    SHEET_OUTCOMES,
    SHEET_PROCESS,
    SHEET_PROJECT,
    SHEET_RESULTS,
    SHEET_RUNS,
    SHEET_TARGETS,
    STANDARD_SHEETS,
    read_xlsx_sheets,
    write_experiment_template_xlsx,
)
from polymer_kb.ingestion.conflicts import ConflictCheckSummary, ExpertConflictBlockedError
from polymer_kb.ingestion.review_cli import ReviewActionResult

# ---------------------------------------------------------------------------
# Fakes and helpers
# ---------------------------------------------------------------------------


class _FakeCursor:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn
        self._rows: list[dict[str, Any]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> _FakeCursor:
        self._conn.executed.append((sql, dict(params) if params else {}))
        self._rows = list(self._conn.handler(sql, params or {}))
        return self

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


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
    def __init__(self, handler: Any | None = None) -> None:
        self.handler = handler or (lambda _sql, _params: [])
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self.tx_entered = 0
        self.tx_commits = 0
        self.tx_rollbacks = 0

    def cursor(self, row_factory: Any = None) -> _FakeCursor:
        return _FakeCursor(self)

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> _FakeCursor:
        cur = _FakeCursor(self)
        return cur.execute(sql, params)

    def transaction(self) -> _FakeTx:
        return _FakeTx(self)


class _FakeService:
    def __init__(
        self,
        *,
        conn: _FakeConn | None = None,
        database_url: str | None = None,
        retriever: Any = None,
    ) -> None:
        self._conn = conn
        self._database_url = database_url
        self._retriever = retriever

    @contextmanager
    def _connection(self) -> Iterator[_FakeConn]:
        assert self._conn is not None, "fake service requires conn for DB routes"
        yield self._conn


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
            "key-pub-reviewer": AuthPrincipal(
                caller_id="pub_reviewer",
                role="reviewer",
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
    ui_db_name: str | None = None,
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

    install_gateway_middleware(
        app,
        auth_policy=policy_provider,
        audit_log_enabled=False,
    )
    app.include_router(
        create_workflows_router(
            service,
            policy_provider=policy_provider,
            require_authenticated=_require_authenticated,
            enforce_scope=_enforce_scope,
            ui_db_name=ui_db_name,
        )
    )
    return app


def _sample_xlsx_bytes(tmp_path: Path, *, include_sample: bool = True) -> bytes:
    path = tmp_path / "sample.xlsx"
    write_experiment_template_xlsx(path, include_sample=include_sample)
    return path.read_bytes()


def _sample_json_dict(
    *,
    project_code: str = "pa66_fr_demo",
    wt_pct_matrix: float = 70.0,
) -> dict[str, list[dict[str, Any]]]:
    return {
        SHEET_PROJECT: [
            {"field": "project_code", "value": project_code},
            {"field": "title", "value": "PA66 FR Test"},
            {"field": "polymer_family", "value": "PA66"},
            {"field": "status", "value": "active"},
        ],
        SHEET_TARGETS: [
            {
                "property_name_std": "tensile_strength",
                "op": ">=",
                "target_value": 135,
                "unit": "MPa",
                "condition_state": "dry",
                "priority": "must",
            }
        ],
        SHEET_RUNS: [
            {
                "run_code": "R1",
                "parent_run_code": "",
                "run_date": "2026-04-01",
                "overall_status": "partial",
                "hypothesis_text": "Baseline",
            }
        ],
        SHEET_FORMULATION: [
            {
                "run_code": "R1",
                "component_role": "matrix",
                "material_name": "PA66",
                "amount_value": wt_pct_matrix,
                "amount_unit": "wt%",
            },
            {
                "run_code": "R1",
                "component_role": "filler",
                "material_name": "GF",
                "amount_value": 30.0,
                "amount_unit": "wt%",
            },
        ],
        SHEET_PROCESS: [
            {
                "run_code": "R1",
                "stage": "injection",
                "param_name_std": "melt_temp",
                "raw_value_str": "285 C",
                "si_value": 285,
                "si_unit": "C",
            }
        ],
        SHEET_RESULTS: [
            {
                "run_code": "R1",
                "property_name_std": "tensile_strength",
                "raw_value_str": "140",
                "raw_unit": "MPa",
                "condition_state": "dry",
                "value_role": "typical",
            }
        ],
        SHEET_OUTCOMES: [
            {
                "run_code": "R1",
                "outcome_type": "observation",
                "severity": "info",
                "summary_text": "Passed tensile target.",
            }
        ],
    }


def _make_action_result(
    *,
    prop_id: str = "prp_1",
    review_status: str = "approved",
    trust_level: str = "expert_verified",
    conflict_group_id: str | None = None,
    outbox_seq_ids: tuple[int, ...] = (101,),
) -> ReviewActionResult:
    return ReviewActionResult(
        prop_id=prop_id,
        review_status=review_status,
        trust_level=trust_level,
        conflict_group_id=conflict_group_id,
        summary=ConflictCheckSummary(
            partitions=(("grd_1", "tensile_strength"),),
            rechecked_singleton_ids=("prp_s1",),
            restored_auto_approved_ids=("prp_r1",),
            demoted_pending_ids=(),
            secondary_conflict_groups=(("cg_2", ("prp_a", "prp_b")),),
            touched_cards=(),
        ),
        outbox_seq_ids=outbox_seq_ids,
    )


# ---------------------------------------------------------------------------
# OpenAPI exclusion
# ---------------------------------------------------------------------------


def test_workflow_routes_excluded_from_openapi() -> None:
    app = _build_app(service=_FakeService(conn=_FakeConn()))
    schema = app.openapi()
    paths = set(schema.get("paths", {}).keys())
    for hidden in (
        "/api/v1/projects/template.xlsx",
        "/api/v1/projects/import",
        "/api/v1/review/queue",
        "/api/v1/review/{review_id}/decision",
    ):
        assert hidden not in paths


# ---------------------------------------------------------------------------
# Template download tests
# ---------------------------------------------------------------------------


def test_template_download_sample_and_blank(tmp_path: Path) -> None:
    app = _build_app(service=_FakeService(conn=_FakeConn()))
    client = TestClient(app)

    resp_sample = client.get("/api/v1/projects/template.xlsx?sample=true")
    assert resp_sample.status_code == 200
    assert (
        resp_sample.headers["content-type"]
        == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert "experiment_template_sample.xlsx" in resp_sample.headers["content-disposition"]
    assert resp_sample.headers["cache-control"] == "no-store"

    sample_file = tmp_path / "dl_sample.xlsx"
    sample_file.write_bytes(resp_sample.content)
    sheets = read_xlsx_sheets(sample_file)
    assert tuple(sheets.keys()) == STANDARD_SHEETS
    assert len(sheets[SHEET_RUNS]) == 3

    resp_blank = client.get("/api/v1/projects/template.xlsx?sample=false")
    assert resp_blank.status_code == 200
    assert "experiment_template_blank.xlsx" in resp_blank.headers["content-disposition"]
    blank_file = tmp_path / "dl_blank.xlsx"
    blank_file.write_bytes(resp_blank.content)
    blank_sheets = read_xlsx_sheets(blank_file)
    assert tuple(blank_sheets.keys()) == STANDARD_SHEETS
    assert all(rows == [] for rows in blank_sheets.values())


def test_template_download_requires_auth_in_api_key_mode() -> None:
    app = _build_app(service=_FakeService(conn=_FakeConn()), auth_policy=_make_auth_policy())
    client = TestClient(app)

    assert client.get("/api/v1/projects/template.xlsx").status_code == 401
    resp = client.get(
        "/api/v1/projects/template.xlsx",
        headers={"X-API-Key": "key-pub-reader"},
    )
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Import endpoint tests
# ---------------------------------------------------------------------------


def test_import_xlsx_dry_run_valid_and_invalid(tmp_path: Path) -> None:
    app = _build_app(service=_FakeService(conn=_FakeConn()))
    client = TestClient(app)

    raw_xlsx = _sample_xlsx_bytes(tmp_path, include_sample=True)
    resp = client.post(
        "/api/v1/projects/import",
        files={"file": ("demo.xlsx", raw_xlsx, "application/octet-stream")},
        data={"dry_run": "true"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["project_code"] == "pa66_fr_demo"
    assert body["scope_tag"] == "project:pa66_fr_demo"
    assert body["dry_run"] is True
    assert body["valid"] is True
    assert body["runs_imported"] == 0
    assert body["issues"] == []

    # Invalid formulation sum (80 wt%) in JSON dry-run
    bad_json = json.dumps(_sample_json_dict(wt_pct_matrix=50.0)).encode("utf-8")
    bad_resp = client.post(
        "/api/v1/projects/import",
        files={"file": ("bad.json", bad_json, "application/json")},
        data={"dry_run": "true"},
    )
    assert bad_resp.status_code == 200
    bad_body = bad_resp.json()
    assert bad_body["valid"] is False
    assert any(issue["sheet"] == SHEET_FORMULATION for issue in bad_body["issues"])


def test_import_json_real_import_and_sync_skipped_warning() -> None:
    conn = _FakeConn()
    app = _build_app(service=_FakeService(conn=conn, retriever=None))
    client = TestClient(app)

    payload = json.dumps(_sample_json_dict()).encode("utf-8")
    resp = client.post(
        "/api/v1/projects/import",
        files={"file": ("exp.json", payload, "application/json")},
        data={"dry_run": "false", "enqueue_outbox": "true", "sync": "true"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is True
    assert body["dry_run"] is False
    assert body["runs_imported"] == 1
    assert body["properties_imported"] == 1
    assert body["outcomes_imported"] == 1
    assert body["outbox_enqueued"] >= 1
    assert body["sync_summary"] is None
    assert any("sync_skipped" in w for w in body["warnings"])


def test_import_rejects_bad_ext_empty_and_oversized(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _build_app(service=_FakeService(conn=_FakeConn()))
    client = TestClient(app)

    bad_ext = client.post(
        "/api/v1/projects/import",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert bad_ext.status_code == 422
    assert bad_ext.json()["error"]["code"] == "UNSUPPORTED_FILE_TYPE"

    empty = client.post(
        "/api/v1/projects/import",
        files={"file": ("empty.json", b"", "application/json")},
    )
    assert empty.status_code == 422
    assert empty.json()["error"]["code"] == "EMPTY_FILE"

    monkeypatch.setattr(workflows_mod, "MAX_IMPORT_BYTES", 64)
    big = client.post(
        "/api/v1/projects/import",
        files={"file": ("big.json", b"{" + b" " * 128 + b"}", "application/json")},
    )
    assert big.status_code == 413
    assert big.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


def test_import_xlsx_zip_safety_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _build_app(service=_FakeService(conn=_FakeConn()))
    client = TestClient(app)

    # Corrupt zip
    bad_zip = client.post(
        "/api/v1/projects/import",
        files={"file": ("corrupt.xlsx", b"not-a-zip", "application/octet-stream")},
    )
    assert bad_zip.status_code == 422
    assert bad_zip.json()["error"]["code"] == "INVALID_XLSX"

    # Path traversal member
    traversal_buf = io.BytesIO()
    with zipfile.ZipFile(traversal_buf, "w") as zf:
        zf.writestr("../evil.xml", "<x/>")
    trav = client.post(
        "/api/v1/projects/import",
        files={"file": ("trav.xlsx", traversal_buf.getvalue(), "application/octet-stream")},
    )
    assert trav.status_code == 422
    assert trav.json()["error"]["code"] == "INVALID_XLSX"

    # Backslash traversal member (patch raw zip entry name since writestr normalizes on Windows)
    bs_buf = io.BytesIO()
    with zipfile.ZipFile(bs_buf, "w") as zf:
        zf.writestr("xl/evil.xml", "<x/>")
    bs_raw = bs_buf.getvalue().replace(b"xl/evil.xml", b"xl\\evil.xml")
    bs = client.post(
        "/api/v1/projects/import",
        files={"file": ("bs.xlsx", bs_raw, "application/octet-stream")},
    )
    assert bs.status_code == 422
    assert bs.json()["error"]["code"] == "INVALID_XLSX"

    # Uncompressed size limit (real decompressed bytes)
    bomb_buf = io.BytesIO()
    with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", b"A" * 4096)
    monkeypatch.setattr(workflows_mod, "MAX_XLSX_UNCOMPRESSED_BYTES", 1024)
    bomb = client.post(
        "/api/v1/projects/import",
        files={"file": ("bomb.xlsx", bomb_buf.getvalue(), "application/octet-stream")},
    )
    assert bomb.status_code == 422
    assert bomb.json()["error"]["code"] == "INVALID_XLSX"

    # Member count limit
    monkeypatch.setattr(workflows_mod, "MAX_XLSX_UNCOMPRESSED_BYTES", 30 * 1024 * 1024)
    monkeypatch.setattr(workflows_mod, "MAX_XLSX_MEMBERS", 2)
    many_buf = io.BytesIO()
    with zipfile.ZipFile(many_buf, "w") as zf:
        for i in range(3):
            zf.writestr(f"xl/s{i}.xml", "<x/>")
    many = client.post(
        "/api/v1/projects/import",
        files={"file": ("many.xlsx", many_buf.getvalue(), "application/octet-stream")},
    )
    assert many.status_code == 422
    assert many.json()["error"]["code"] == "INVALID_XLSX"


def test_import_auth_scope_and_rbac() -> None:
    conn = _FakeConn()
    app = _build_app(service=_FakeService(conn=conn), auth_policy=_make_auth_policy())
    client = TestClient(app)
    payload = json.dumps(_sample_json_dict(project_code="pa66_fr_demo")).encode("utf-8")

    # 401 unauthenticated
    r_unauth = client.post(
        "/api/v1/projects/import",
        files={"file": ("exp.json", payload, "application/json")},
    )
    assert r_unauth.status_code == 401

    # 403 public-only key cannot import project:pa66_fr_demo
    r_scope = client.post(
        "/api/v1/projects/import",
        headers={"X-API-Key": "key-pub-reviewer"},
        files={"file": ("exp.json", payload, "application/json")},
        data={"dry_run": "true"},
    )
    assert r_scope.status_code == 403
    assert r_scope.json()["error"]["code"] == "FORBIDDEN_SCOPE"

    # 200 reader WITH project scope can dry_run=true
    r_reader_dry = client.post(
        "/api/v1/projects/import",
        headers={"X-API-Key": "key-prj-reader"},
        files={"file": ("exp.json", payload, "application/json")},
        data={"dry_run": "true"},
    )
    assert r_reader_dry.status_code == 200
    assert r_reader_dry.json()["valid"] is True

    # 403 reader WITH project scope blocked on dry_run=false
    r_reader_write = client.post(
        "/api/v1/projects/import",
        headers={"X-API-Key": "key-prj-reader"},
        files={"file": ("exp.json", payload, "application/json")},
        data={"dry_run": "false"},
    )
    assert r_reader_write.status_code == 403
    assert r_reader_write.json()["error"]["code"] == "FORBIDDEN_ROLE"

    # 200 reviewer and admin can write
    for api_key in ("key-prj-reviewer", "key-admin"):
        r_ok = client.post(
            "/api/v1/projects/import",
            headers={"X-API-Key": api_key},
            files={"file": ("exp.json", payload, "application/json")},
            data={"dry_run": "false"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["runs_imported"] == 1

    # Invalid project_code in api_key mode -> 422
    bad_code = json.dumps(_sample_json_dict(project_code="!!!")).encode("utf-8")
    r_bad_code = client.post(
        "/api/v1/projects/import",
        headers={"X-API-Key": "key-admin"},
        files={"file": ("bad.json", bad_code, "application/json")},
        data={"dry_run": "true"},
    )
    assert r_bad_code.status_code == 422
    assert r_bad_code.json()["error"]["code"] == "INVALID_PROJECT_CODE"


def test_import_frozen_v1_write_protection() -> None:
    service = _FakeService(
        conn=None,
        database_url="postgresql://user:pass@localhost:5432/polymer_kb",
    )
    app = _build_app(service=service)
    client = TestClient(app)
    payload = json.dumps(_sample_json_dict()).encode("utf-8")
    fake_settings = SimpleNamespace(pg_database="polymer_kb")

    with patch.object(workflows_mod, "get_settings", return_value=fake_settings):
        blocked = client.post(
            "/api/v1/projects/import",
            files={"file": ("exp.json", payload, "application/json")},
            data={"dry_run": "false", "allow_v1_write": "false"},
        )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"

    stub_result = ImportResult(
        project_code="pa66_fr_demo",
        project_id="prj_000000000001",
        scope_tag="project:pa66_fr_demo",
        dry_run=False,
        valid=True,
        validation=ValidationReport(
            valid=True,
            issues=[ValidationIssue(severity="warning", field="runs[0]", message="note")],
        ),
        runs_imported=1,
        properties_imported=1,
        outcomes_imported=1,
        outbox_enqueued=1,
    )
    with (
        patch.object(workflows_mod, "get_settings", return_value=fake_settings),
        patch.object(workflows_mod, "import_experiment_workbook", return_value=stub_result),
    ):
        allowed = client.post(
            "/api/v1/projects/import",
            files={"file": ("exp.json", payload, "application/json")},
            data={"dry_run": "false", "allow_v1_write": "true"},
        )
    assert allowed.status_code == 200
    assert allowed.json()["runs_imported"] == 1
    assert allowed.json()["issues"][0]["sheet"] == SHEET_RUNS


# ---------------------------------------------------------------------------
# Review queue tests
# ---------------------------------------------------------------------------


def test_review_queue_pagination_filters_and_scope_isolation() -> None:
    now = datetime(2026, 4, 2, 12, 0, tzinfo=UTC)

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "COUNT(*)" in sql:
            return [{"total": 2}]
        return [
            {
                "review_id": 11,
                "prop_id": "prp_11",
                "block_id": "blk_11",
                "doc_id": "doc_1",
                "file_name": "tds_a.pdf",
                "scope_tag": params["scope"],
                "reason_code": "conflict_detected",
                "is_safe_deferral": True,
                "status": params["status"],
                "reviewer_note": None,
                "payload_json": {"hint": "check unit"},
                "created_at": now,
                "resolved_at": None,
                "grade_id": "grd_1",
                "canonical_grade": "PA66-GF30",
                "property_name_std": "tensile_strength",
                "review_status": "pending_review",
                "trust_level": "raw_fact",
                "raw_value_str": "150",
                "raw_unit": "MPa",
                "value_role": "typical",
                "condition_state": "dry",
                "conflict_group_id": "cg_1",
                "si_lower": 150.0,
                "si_upper": 150.0,
            }
        ]

    conn = _FakeConn(handler=_handler)
    app = _build_app(service=_FakeService(conn=conn), auth_policy=_make_auth_policy())
    client = TestClient(app)

    # 401 unauthenticated
    assert client.get("/api/v1/review/queue").status_code == 401

    # 403 cross-scope access blocked
    forbidden = client.get(
        "/api/v1/review/queue?caller_scope_filter=project:secret",
        headers={"X-API-Key": "key-pub-reader"},
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "FORBIDDEN_SCOPE"

    # 422 NUL byte rejected (encoded as %00)
    nul_resp = client.get(
        "/api/v1/review/queue?doc_id=bad%00id",
        headers={"X-API-Key": "key-pub-reader"},
    )
    assert nul_resp.status_code == 422

    # 200 filtered & paginated query
    resp = client.get(
        "/api/v1/review/queue",
        headers={"X-API-Key": "key-pub-reader"},
        params={
            "status": "open",
            "caller_scope_filter": "public",
            "doc_id": "doc_1",
            "reason_code": "conflict_detected",
            "safe_deferral_only": "true",
            "limit": 5,
            "offset": 10,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["scope_tag"] == "public"
    assert body["status"] == "open"
    assert body["total"] == 2
    assert body["limit"] == 5
    assert body["offset"] == 10
    assert len(body["items"]) == 1
    assert body["items"][0]["review_id"] == 11
    assert body["items"][0]["canonical_grade"] == "PA66-GF30"
    assert body["items"][0]["condition_state"] == "dry"

    count_sql, count_params = conn.executed[-2]
    assert "rd.scope_tag = %(scope)s" in count_sql
    assert "q.is_safe_deferral = TRUE" in count_sql
    assert count_params["doc_id"] == "doc_1"
    assert count_params["reason_code"] == "conflict_detected"


# ---------------------------------------------------------------------------
# Review decision tests
# ---------------------------------------------------------------------------


def test_review_decision_approve_edit_reject_dismiss() -> None:
    row_state: dict[str, Any] = {
        "review_id": 7,
        "prop_id": "prp_7",
        "status": "open",
        "doc_id": "doc_7",
        "scope_tag": "public",
        "grade_id": "grd_7",
        "property_name_std": "tensile_strength",
    }

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "FROM review_queue q" in sql:
            return [dict(row_state)] if params["review_id"] == 7 else []
        if "FROM material_properties mp" in sql:
            ids = set(params.get("ids") or [])
            if params.get("scope") == "public" and "prp_old" in ids:
                return [
                    {
                        "prop_id": "prp_old",
                        "grade_id": "grd_7",
                        "property_name_std": "tensile_strength",
                        "scope_tag": "public",
                    }
                ]
            return []
        if "UPDATE review_queue" in sql:
            row_state["status"] = "dismissed"
            return []
        return []

    conn = _FakeConn(handler=_handler)
    app = _build_app(service=_FakeService(conn=conn), auth_policy=_make_auth_policy())
    client = TestClient(app)

    # Approve
    with patch.object(
        workflows_mod, "approve_property", return_value=_make_action_result(prop_id="prp_7")
    ) as mock_approve:
        r_app = client.post(
            "/api/v1/review/7/decision",
            headers={"X-API-Key": "key-pub-reviewer"},
            json={
                "action": "approve",
                "caller_scope_filter": "public",
                "reviewer_note": "Verified against TDS page 2.",
                "supersede_existing": ["prp_old"],
            },
        )
    assert r_app.status_code == 200
    assert r_app.json()["review_status"] == "approved"
    assert r_app.json()["trust_level"] == "expert_verified"
    assert r_app.json()["outbox_seq_ids"] == [101]
    assert r_app.json()["secondary_conflict_groups"] == [
        {"conflict_group_id": "cg_2", "prop_ids": ["prp_a", "prp_b"]}
    ]
    mock_approve.assert_called_once()

    # Edit approve
    with patch.object(
        workflows_mod, "edit_approve_property", return_value=_make_action_result(prop_id="prp_7")
    ) as mock_edit:
        r_edit = client.post(
            "/api/v1/review/7/decision",
            headers={"X-API-Key": "key-pub-reviewer"},
            json={
                "action": "edit_approve",
                "caller_scope_filter": "public",
                "raw_value_str": "148",
                "raw_unit": "MPa",
                "value_role": "typical",
                "condition_state": "dry",
                "reviewer_note": "OCR fix",
            },
        )
    assert r_edit.status_code == 200
    assert r_edit.json()["action"] == "edit_approve"
    mock_edit.assert_called_once()

    # Reject
    with patch.object(
        workflows_mod,
        "reject_property",
        return_value=_make_action_result(
            prop_id="prp_7", review_status="rejected", trust_level="raw_fact"
        ),
    ) as mock_reject:
        r_rej = client.post(
            "/api/v1/review/7/decision",
            headers={"X-API-Key": "key-pub-reviewer"},
            json={"action": "reject", "caller_scope_filter": "public", "reviewer_note": "bad"},
        )
    assert r_rej.status_code == 200
    assert r_rej.json()["review_status"] == "rejected"
    mock_reject.assert_called_once()

    # Dismiss non-property row
    row_state["prop_id"] = None
    r_no_prop = client.post(
        "/api/v1/review/7/decision",
        headers={"X-API-Key": "key-pub-reviewer"},
        json={"action": "approve", "caller_scope_filter": "public"},
    )
    assert r_no_prop.status_code == 422
    assert r_no_prop.json()["error"]["code"] == "NO_LINKED_PROPERTY"

    r_dis = client.post(
        "/api/v1/review/7/decision",
        headers={"X-API-Key": "key-pub-reviewer"},
        json={"action": "dismiss", "caller_scope_filter": "public", "reviewer_note": "noise"},
    )
    assert r_dis.status_code == 200
    assert r_dis.json()["review_status"] == "dismissed"
    assert r_dis.json()["prop_id"] is None


def test_review_decision_security_conflicts_and_errors() -> None:
    row_state: dict[str, Any] = {
        "review_id": 9,
        "prop_id": "prp_9",
        "status": "open",
        "doc_id": "doc_9",
        "scope_tag": "public",
        "grade_id": "grd_9",
        "property_name_std": "tensile_strength",
    }

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "FROM review_queue q" in sql:
            if params["review_id"] == 9 and params["scope"] == row_state["scope_tag"]:
                return [dict(row_state)]
            return []
        if "FROM material_properties mp" in sql:
            if params.get("scope") == "public":
                return [
                    {"prop_id": pid}
                    for pid in (params.get("ids") or [])
                    if pid in {"prp_exp_1", "prp_exp_2"}
                ]
            return []
        return []

    conn = _FakeConn(handler=_handler)
    app = _build_app(service=_FakeService(conn=conn), auth_policy=_make_auth_policy())
    client = TestClient(app)

    # Reader role -> 403 FORBIDDEN_ROLE
    r_reader = client.post(
        "/api/v1/review/9/decision",
        headers={"X-API-Key": "key-pub-reader"},
        json={"action": "approve", "caller_scope_filter": "public"},
    )
    assert r_reader.status_code == 403
    assert r_reader.json()["error"]["code"] == "FORBIDDEN_ROLE"

    # Cross-scope body blocked by middleware -> 403 FORBIDDEN_SCOPE
    r_scope = client.post(
        "/api/v1/review/9/decision",
        headers={"X-API-Key": "key-pub-reviewer"},
        json={"action": "approve", "caller_scope_filter": "project:secret"},
    )
    assert r_scope.status_code == 403
    assert r_scope.json()["error"]["code"] == "FORBIDDEN_SCOPE"

    # Non-positive review_id -> 422
    r_bad_id = client.post(
        "/api/v1/review/0/decision",
        headers={"X-API-Key": "key-pub-reviewer"},
        json={"action": "approve", "caller_scope_filter": "public"},
    )
    assert r_bad_id.status_code == 422
    assert r_bad_id.json()["error"]["code"] == "INVALID_REVIEW_ID"

    # NUL byte in reviewer_note -> 422
    r_nul = client.post(
        "/api/v1/review/9/decision",
        headers={"X-API-Key": "key-pub-reviewer"},
        json={"action": "approve", "caller_scope_filter": "public", "reviewer_note": "a\x00b"},
    )
    assert r_nul.status_code == 422

    # Missing / cross-scope review row -> 404
    r_missing = client.post(
        "/api/v1/review/999/decision",
        headers={"X-API-Key": "key-pub-reviewer"},
        json={"action": "approve", "caller_scope_filter": "public"},
    )
    assert r_missing.status_code == 404
    assert r_missing.json()["detail"] == "not_found_or_out_of_scope"

    # Defense B ExpertConflictBlockedError -> 409
    with patch.object(
        workflows_mod,
        "approve_property",
        side_effect=ExpertConflictBlockedError(["prp_exp_1", "prp_exp_2"]),
    ):
        r_conflict = client.post(
            "/api/v1/review/9/decision",
            headers={"X-API-Key": "key-pub-reviewer"},
            json={"action": "approve", "caller_scope_filter": "public"},
        )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["code"] == "EXPERT_CONFLICT_BLOCKED"
    assert r_conflict.json()["conflicting_prop_ids"] == ["prp_exp_1", "prp_exp_2"]

    # Invalid edited value -> 422
    with patch.object(
        workflows_mod,
        "edit_approve_property",
        side_effect=ValueError("edited value is not approvable"),
    ):
        r_val = client.post(
            "/api/v1/review/9/decision",
            headers={"X-API-Key": "key-pub-reviewer"},
            json={"action": "edit_approve", "caller_scope_filter": "public", "raw_value_str": "bad"},
        )
    assert r_val.status_code == 422
    assert r_val.json()["error"]["code"] == "INVALID_REVIEW_REQUEST"

    # Already closed row -> 409
    row_state["status"] = "resolved"
    r_closed = client.post(
        "/api/v1/review/9/decision",
        headers={"X-API-Key": "key-pub-reviewer"},
        json={"action": "approve", "caller_scope_filter": "public"},
    )
    assert r_closed.status_code == 409
    assert r_closed.json()["error"]["code"] == "REVIEW_ALREADY_CLOSED"


# ---------------------------------------------------------------------------
# End-to-end create_app() wiring + pure-DOM Web UI workbench tests
# ---------------------------------------------------------------------------


def test_create_app_mounts_workflows_without_polluting_openapi() -> None:
    from polymer_kb.api.app import create_app
    from polymer_kb.api.service import PolymerKBService

    conn = _FakeConn()
    app = create_app(
        PolymerKBService(conn=conn),
        auth_policy=_make_auth_policy(),
        enable_mcp_http=False,
    )
    with TestClient(app) as client:
        # 1) OpenAPI keeps exact 15 core REST paths (workflows stay include_in_schema=False)
        schema_paths = set(
            client.get(
                "/openapi.json",
                headers={"X-API-Key": "key-pub-reader"},
            ).json()["paths"]
        )
        for workflow_path in (
            "/api/v1/projects/template.xlsx",
            "/api/v1/projects/import",
            "/api/v1/review/queue",
            "/api/v1/review/{review_id}/decision",
        ):
            assert workflow_path not in schema_paths

        # 2) Template download works end-to-end through create_app + middleware
        tpl_resp = client.get(
            "/api/v1/projects/template.xlsx?sample=true",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert tpl_resp.status_code == 200
        assert (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            in tpl_resp.headers["content-type"]
        )
        with zipfile.ZipFile(io.BytesIO(tpl_resp.content)) as zf:
            assert "xl/workbook.xml" in zf.namelist()

        # 3) Dry-run import works end-to-end with sample template bytes
        imp_resp = client.post(
            "/api/v1/projects/import",
            headers={"X-API-Key": "key-prj-reviewer"},
            files={
                "file": (
                    "sample.xlsx",
                    tpl_resp.content,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
            data={"dry_run": "true"},
        )
        assert imp_resp.status_code == 200
        imp_body = imp_resp.json()
        assert imp_body["project_code"] == "pa66_fr_demo"
        assert imp_body["dry_run"] is True
        assert imp_body["valid"] is True

        # 4) Cross-scope review queue blocked by middleware on create_app
        rev_forbid = client.get(
            "/api/v1/review/queue?caller_scope_filter=project:secret",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert rev_forbid.status_code == 403


def test_web_ui_workbench_upload_dropdown_review_zero_innerhtml_zero_cdn_and_node_check(
    tmp_path: Path,
) -> None:
    import re
    import shutil
    import subprocess

    from polymer_kb.api.ui import render_web_ui_html

    page = render_web_ui_html()
    for required_token in (
        'id="api-key-input"',
        'id="expProjectSelect"',
        'id="expRefreshProjectsBtn"',
        'id="expImportCard"',
        'id="expDownloadSampleBtn"',
        'id="expDownloadBlankBtn"',
        'id="expDropzone"',
        'id="expFileInput"',
        'id="expDryRunBtn"',
        'id="expConfirmImportBtn"',
        'id="expImportResult"',
        'id="tab-review"',
        'id="panel-review"',
        'id="reviewFilterCard"',
        'id="reviewTableBody"',
        'id="reviewActionCard"',
        'id="reviewApproveBtn"',
        'id="reviewEditApproveBtn"',
        'id="reviewRejectBtn"',
        'id="reviewDismissBtn"',
        'id="reviewConflictBox"',
        'id="reviewSupersedeCheck"',
        "/api/v1/projects?discover=true",
        "/api/v1/projects/template.xlsx",
        "/api/v1/projects/import",
        "/api/v1/review/queue",
        "/decision",
    ):
        assert required_token in page, f"Missing UI token: {required_token}"

    for forbidden in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "http://",
        "https://",
        "localStorage",
        "sessionStorage",
    ):
        assert forbidden not in page, f"Forbidden token in ui.py: {forbidden}"

    match = re.search(r"<script>\s*(.*?)\s*</script>", page, re.DOTALL)
    assert match is not None
    node = shutil.which("node")
    if node is not None:
        js_path = tmp_path / "ui_w7c3.js"
        js_path.write_text(match.group(1), encoding="utf-8")
        proc = subprocess.run(
            [node, "--check", str(js_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout


# ---------------------------------------------------------------------------
# W7C-03 Adversarial Review Regression Tests (P0-1, P1-4..7, P1-10, P2-3..7)
# ---------------------------------------------------------------------------


def test_p0_1_supersede_cross_scope_and_mismatch_blocked_and_conflict_filtered() -> None:
    target_row: dict[str, Any] = {
        "review_id": 21,
        "prop_id": "prp_21",
        "status": "open",
        "doc_id": "doc_21",
        "scope_tag": "public",
        "grade_id": "grd_a",
        "property_name_std": "tensile_strength",
    }
    catalog: dict[str, dict[str, Any]] = {
        "prp_pub_same": {
            "prop_id": "prp_pub_same",
            "grade_id": "grd_a",
            "property_name_std": "tensile_strength",
            "scope_tag": "public",
        },
        "prp_secret": {
            "prop_id": "prp_secret",
            "grade_id": "grd_a",
            "property_name_std": "tensile_strength",
            "scope_tag": "project:secret",
        },
        "prp_other_grade": {
            "prop_id": "prp_other_grade",
            "grade_id": "grd_b",
            "property_name_std": "tensile_strength",
            "scope_tag": "public",
        },
        "prp_other_prop": {
            "prop_id": "prp_other_prop",
            "grade_id": "grd_a",
            "property_name_std": "hdt",
            "scope_tag": "public",
        },
    }

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "FROM review_queue q" in sql:
            if params["review_id"] == 21 and params["scope"] == target_row["scope_tag"]:
                return [dict(target_row)]
            return []
        if "FROM material_properties mp" in sql:
            scope = params.get("scope")
            ids = params.get("ids") or []
            return [
                dict(catalog[pid])
                for pid in ids
                if pid in catalog and catalog[pid]["scope_tag"] == scope
            ]
        return []

    conn = _FakeConn(handler=_handler)
    app = _build_app(service=_FakeService(conn=conn), auth_policy=_make_auth_policy())
    client = TestClient(app)

    # Cross-scope, mismatched grade, mismatched property -> uniform 404, zero mutation
    for bad_list in (
        ["prp_secret"],
        ["prp_pub_same", "prp_secret"],
        ["prp_other_grade"],
        ["prp_other_prop"],
        ["prp_does_not_exist"],
    ):
        with patch.object(workflows_mod, "approve_property") as mock_approve:
            resp = client.post(
                "/api/v1/review/21/decision",
                headers={"X-API-Key": "key-pub-reviewer"},
                json={
                    "action": "approve",
                    "caller_scope_filter": "public",
                    "supersede_existing": bad_list,
                },
            )
        assert resp.status_code == 404, bad_list
        assert resp.json() == {"detail": "not_found_or_out_of_scope"}
        mock_approve.assert_not_called()

    # Blank entry -> 422
    with patch.object(workflows_mod, "approve_property") as mock_approve:
        r_blank = client.post(
            "/api/v1/review/21/decision",
            headers={"X-API-Key": "key-pub-reviewer"},
            json={
                "action": "approve",
                "caller_scope_filter": "public",
                "supersede_existing": ["prp_pub_same", "   "],
            },
        )
    assert r_blank.status_code == 422
    assert r_blank.json()["error"]["code"] == "INVALID_REVIEW_REQUEST"
    mock_approve.assert_not_called()

    # Duplicate valid IDs deduplicated before calling approve_property
    with patch.object(
        workflows_mod, "approve_property", return_value=_make_action_result(prop_id="prp_21")
    ) as mock_approve:
        r_ok = client.post(
            "/api/v1/review/21/decision",
            headers={"X-API-Key": "key-pub-reviewer"},
            json={
                "action": "approve",
                "caller_scope_filter": "public",
                "supersede_existing": ["prp_pub_same", "prp_pub_same"],
            },
        )
    assert r_ok.status_code == 200
    assert mock_approve.call_args.kwargs["supersede_existing"] == ["prp_pub_same"]

    # Defense B 409: mixed scope hides foreign ID from both list and message
    with patch.object(
        workflows_mod,
        "approve_property",
        side_effect=ExpertConflictBlockedError(["prp_pub_same", "prp_secret"]),
    ):
        r_mixed = client.post(
            "/api/v1/review/21/decision",
            headers={"X-API-Key": "key-pub-reviewer"},
            json={"action": "approve", "caller_scope_filter": "public"},
        )
    assert r_mixed.status_code == 409
    assert r_mixed.json()["conflicting_prop_ids"] == ["prp_pub_same"]
    assert "prp_secret" not in r_mixed.text
    assert r_mixed.json()["message"] == "Approval blocked by an existing conflicting expert value."

    # Defense B 409: all-foreign returns empty list and generic message
    with patch.object(
        workflows_mod,
        "approve_property",
        side_effect=ExpertConflictBlockedError(["prp_secret"]),
    ):
        r_foreign = client.post(
            "/api/v1/review/21/decision",
            headers={"X-API-Key": "key-pub-reviewer"},
            json={"action": "approve", "caller_scope_filter": "public"},
        )
    assert r_foreign.status_code == 409
    assert r_foreign.json()["conflicting_prop_ids"] == []
    assert "prp_secret" not in r_foreign.text
    assert r_foreign.json()["message"] == "Approval blocked by an existing conflicting expert value."


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://user:pass@localhost:5432/polymer%5Fkb",
        "postgresql://user:pass@localhost:5432/other_db?dbname=polymer_kb",
        "host=127.0.0.1 dbname=polymer_kb",
        "postgresql://user:pass@localhost:5432/polymer_kb/",
        "postgresql://user:pass@localhost:5432/POLYMER_KB",
        "not-a-valid-dsn://???",
    ],
)
def test_p1_4_frozen_v1_dsn_bypasses_all_blocked(dsn: str) -> None:
    service = _FakeService(conn=None, database_url=dsn)
    # ui_db_name is display-only and must never bypass the guard
    app = _build_app(service=service, ui_db_name="display_only_label")
    client = TestClient(app)
    payload = json.dumps(_sample_json_dict()).encode("utf-8")
    fake_settings = SimpleNamespace(
        pg_database="polymer_kb",
        database_url="postgresql://user:pass@localhost:5432/polymer_kb",
    )

    with patch.object(workflows_mod, "get_settings", return_value=fake_settings):
        resp = client.post(
            "/api/v1/projects/import",
            files={"file": ("exp.json", payload, "application/json")},
            data={"dry_run": "false", "allow_v1_write": "false"},
        )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"


def test_p2_7_allow_v1_write_requires_admin_in_api_key_mode() -> None:
    service = _FakeService(
        conn=None,
        database_url="postgresql://user:pass@localhost:5432/polymer_kb",
    )
    app = _build_app(service=service, auth_policy=_make_auth_policy())
    client = TestClient(app)
    payload = json.dumps(_sample_json_dict()).encode("utf-8")
    fake_settings = SimpleNamespace(
        pg_database="polymer_kb",
        database_url="postgresql://user:pass@localhost:5432/polymer_kb",
    )
    stub_result = ImportResult(
        project_code="pa66_fr_demo",
        project_id="prj_000000000001",
        scope_tag="project:pa66_fr_demo",
        dry_run=False,
        valid=True,
        validation=ValidationReport(valid=True, issues=[]),
        runs_imported=1,
        properties_imported=1,
        outcomes_imported=1,
        outbox_enqueued=1,
    )

    # Reviewer -> 403 FORBIDDEN_ROLE
    with patch.object(workflows_mod, "get_settings", return_value=fake_settings):
        r_rev = client.post(
            "/api/v1/projects/import",
            headers={"X-API-Key": "key-prj-reviewer"},
            files={"file": ("exp.json", payload, "application/json")},
            data={"dry_run": "false", "allow_v1_write": "true"},
        )
    assert r_rev.status_code == 403
    assert r_rev.json()["error"]["code"] == "FORBIDDEN_ROLE"

    # Admin -> 200
    with (
        patch.object(workflows_mod, "get_settings", return_value=fake_settings),
        patch.object(workflows_mod, "import_experiment_workbook", return_value=stub_result),
    ):
        r_admin = client.post(
            "/api/v1/projects/import",
            headers={"X-API-Key": "key-admin"},
            files={"file": ("exp.json", payload, "application/json")},
            data={"dry_run": "false", "allow_v1_write": "true"},
        )
    assert r_admin.status_code == 200
    assert r_admin.json()["runs_imported"] == 1


def test_p1_5_p2_6_xxe_dtd_deep_nesting_and_nul_blocked() -> None:
    import xml.etree.ElementTree as ET

    from polymer_kb.experiments.spreadsheet import _extract_text_skip_phonetic

    app = _build_app(service=_FakeService(conn=_FakeConn()))
    client = TestClient(app)

    # DTD / ENTITY declarations in UTF-8 and UTF-16LE (and .rels)
    bad_xml_payloads = [
        ("xl/workbook.xml", b'<?xml version="1.0"?><!DOCTYPE foo><workbook/>'),
        ("xl/workbook.xml", b'<?xml version="1.0"?><!entity x "1"><workbook/>'),
        (
            "xl/sharedStrings.xml",
            '<?xml version="1.0" encoding="UTF-16LE"?><!DOCTYPE sst><sst/>'.encode("utf-16le"),
        ),
        (
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-16BE"?><!ENTITY a "b"><Relationships/>'.encode(
                "utf-16be"
            ),
        ),
    ]
    for member, content in bad_xml_payloads:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(member, content)
        resp = client.post(
            "/api/v1/projects/import",
            files={"file": ("xxe.xlsx", buf.getvalue(), "application/octet-stream")},
            data={"dry_run": "true"},
        )
        assert resp.status_code == 422, member
        assert resp.json()["error"]["code"] == "INVALID_XLSX"

    # Deeply nested XML (1,200 tags) extracts iteratively without RecursionError
    root = ET.Element("si")
    curr = root
    for _ in range(1200):
        curr = ET.SubElement(curr, "r")
    t_node = ET.SubElement(curr, "t")
    t_node.text = "deep-ok"
    rph = ET.SubElement(root, "rPh")
    rph_t = ET.SubElement(rph, "t")
    rph_t.text = "skip-me"
    assert _extract_text_skip_phonetic(root) == "deep-ok"

    # RecursionError from parse_experiment_workbook returns 422 (never 500)
    payload = json.dumps(_sample_json_dict()).encode("utf-8")
    with patch.object(
        workflows_mod,
        "parse_experiment_workbook",
        side_effect=RecursionError("maximum recursion depth exceeded"),
    ):
        r_rec = client.post(
            "/api/v1/projects/import",
            files={"file": ("deep.json", payload, "application/json")},
            data={"dry_run": "true"},
        )
    assert r_rec.status_code == 422
    assert r_rec.json()["error"]["code"] == "INVALID_WORKBOOK"

    # JSON workbook containing NUL byte rejected 422 before DB insert
    nul_dict = _sample_json_dict()
    nul_dict[SHEET_OUTCOMES][0]["summary_text"] = "bad\x00value"
    r_nul = client.post(
        "/api/v1/projects/import",
        files={
            "file": ("nul.json", json.dumps(nul_dict).encode("utf-8"), "application/json")
        },
        data={"dry_run": "false"},
    )
    assert r_nul.status_code == 422
    assert r_nul.json()["error"]["code"] == "INVALID_WORKBOOK"


def test_p1_6_p2_3_sync_drain_scoped_to_imported_doc_ids_and_redacts_errors() -> None:
    from polymer_kb.experiments.models import deterministic_exp_doc_id
    from polymer_kb.sync.worker import SyncBatchSummary

    fake_retriever = SimpleNamespace(
        index_store=object(),
        embed_fn=lambda texts: [[0.0] * 1024 for _ in texts],
        database_url="postgresql://user:pass@localhost:5432/isolated_test_db",
    )
    service = _FakeService(
        conn=_FakeConn(),
        database_url="postgresql://user:pass@localhost:5432/isolated_test_db",
        retriever=fake_retriever,
    )
    app = _build_app(service=service)
    client = TestClient(app)
    payload = json.dumps(_sample_json_dict(project_code="pa66_fr_demo")).encode("utf-8")

    captured: dict[str, Any] = {}

    class _FakeWorker:
        def __init__(self, **kwargs: Any) -> None:
            captured["init"] = kwargs

        def drain(self, *, doc_ids: list[str] | None = None) -> SyncBatchSummary:
            captured["doc_ids"] = doc_ids
            return SyncBatchSummary(
                claimed_chunks=1,
                folded_events=1,
                upserted_property_cards=1,
                failed_chunks=1,
                errors=["RuntimeError: Authorization: Bearer sk-live-secret-12345 failed"],
            )

    with patch("polymer_kb.sync.worker.MilvusSyncWorker", _FakeWorker):
        resp = client.post(
            "/api/v1/projects/import",
            files={"file": ("exp.json", payload, "application/json")},
            data={"dry_run": "false", "enqueue_outbox": "true", "sync": "true"},
        )
    assert resp.status_code == 200
    expected_doc_id = deterministic_exp_doc_id("pa66_fr_demo", "R1")
    assert captured["doc_ids"] == [expected_doc_id]
    errors = resp.json()["sync_summary"]["errors"]
    assert len(errors) == 1
    assert "sk-live-secret-12345" not in errors[0]
    assert "[REDACTED]" in errors[0]


def test_p1_7_reader_rejected_before_file_validation_on_write() -> None:
    app = _build_app(service=_FakeService(conn=_FakeConn()), auth_policy=_make_auth_policy())
    client = TestClient(app)

    resp = client.post(
        "/api/v1/projects/import",
        headers={"X-API-Key": "key-prj-reader"},
        files={"file": ("x.xlsx", b"corrupt-not-a-zip", "application/octet-stream")},
        data={"dry_run": "false"},
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "FORBIDDEN_ROLE"


def test_p1_10_dismiss_rejected_for_property_linked_row() -> None:
    row_state: dict[str, Any] = {
        "review_id": 7,
        "prop_id": "prp_7",
        "status": "open",
        "doc_id": "doc_7",
        "scope_tag": "public",
        "grade_id": "grd_7",
        "property_name_std": "tensile_strength",
    }

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "FROM review_queue q" in sql:
            return [dict(row_state)] if params["review_id"] == 7 else []
        if "UPDATE review_queue" in sql:
            row_state["status"] = "dismissed"
            return []
        return []

    conn = _FakeConn(handler=_handler)
    app = _build_app(service=_FakeService(conn=conn), auth_policy=_make_auth_policy())
    client = TestClient(app)

    # Property-linked row -> 422 USE_REJECT_FOR_PROPERTY
    r_blocked = client.post(
        "/api/v1/review/7/decision",
        headers={"X-API-Key": "key-pub-reviewer"},
        json={"action": "dismiss", "caller_scope_filter": "public", "reviewer_note": "skip"},
    )
    assert r_blocked.status_code == 422
    assert r_blocked.json()["error"]["code"] == "USE_REJECT_FOR_PROPERTY"
    assert row_state["status"] == "open"

    # Non-property row -> 200 dismissed
    row_state["prop_id"] = None
    r_ok = client.post(
        "/api/v1/review/7/decision",
        headers={"X-API-Key": "key-pub-reviewer"},
        json={"action": "dismiss", "caller_scope_filter": "public", "reviewer_note": "noise"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["review_status"] == "dismissed"
