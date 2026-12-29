"""Wave 20 Slice 3 tests: Mode D cross-group wt%, single-review 26-code parity & audit,
DashScope account-error fast-fail, and idempotent legacy cleanup CLI.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from polymer_kb.api import workflows as workflows_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal
from polymer_kb.clients.dashscope import _RETRYABLE_STATUS, DashScopeHTTPError
from polymer_kb.experiments.advisor import _audit_wt_sum

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"


def _load_script(name: str) -> Any:
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_w20_test_{name}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _api_key_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-reviewer": AuthPrincipal(
                caller_id="reviewer-w20",
                role="reviewer",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
                auth_method="api_key",
            ),
            "key-admin": AuthPrincipal(
                caller_id="admin-w20",
                role="admin",
                allowed_scopes=frozenset({"*"}),
                authenticated=True,
                auth_method="api_key",
            ),
        },
    )


class _FakeConn:
    def __init__(self, handler: Any = None) -> None:
        self._handler = handler
        self.executed: list[tuple[str, Any]] = []
        self.committed = 0
        self.rolled_back = 0

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def transaction(self) -> Self:
        return self

    def commit(self) -> None:
        self.committed += 1

    def rollback(self) -> None:
        self.rolled_back += 1

    def cursor(self, row_factory: Any = None) -> Any:
        conn = self

        class _Cursor:
            def __init__(self) -> None:
                self._rows: list[Any] = []
                self.rowcount = 0

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def execute(self, sql: str, params: Any = None) -> None:
                conn.executed.append((sql, params))
                self._rows = list(conn._handler(sql, params)) if conn._handler is not None else []
                self.rowcount = len(self._rows)

            def fetchone(self) -> Any:
                return self._rows[0] if self._rows else None

            def fetchall(self) -> list[Any]:
                return list(self._rows)

        return _Cursor()


class _FakeService:
    def __init__(self, conn: _FakeConn) -> None:
        self._injected_conn = conn
        self._conn = None
        self._database_url = "postgresql://u:p@127.0.0.1/polymer_kb_v2"
        self._retriever = None

    def _connection(self) -> _FakeConn:
        return self._injected_conn

    def health(self) -> dict[str, str]:
        return {"status": "ok", "service": "polymer-kb"}

    def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
# 1. advisor.py: Mode D cross-group wt% precision fix (no blind blank flush)
# ---------------------------------------------------------------------------


def test_advisor_wt_sum_flushes_across_explicit_group_headers_no_false_positive() -> None:
    text = (
        "## 3. 下一轮对照实验建议方案（3组）\n"
        "- **第1组（基准对照）**：\n"
        "  - PA66 基体：54.0 wt%\n"
        "\n"
        "- **第2组（增韧优化）**：\n"
        "  - PA66 基体：54.0 wt%\n"
        "\n"
        "- **第3组（降阻燃微调）**：\n"
        "  - PA66 基体：54.0 wt%\n"
    )
    warnings = _audit_wt_sum(text, {"pa66", "pa"})
    assert [w for w in warnings if w.code == "formulation_wt_sum_violation"] == []


def test_advisor_wt_sum_flushes_on_repeated_primary_label_across_blank_line() -> None:
    text = (
        "## 3. 下一轮对照实验建议方案（3组）\n"
        "- 基体 PA66：54.0 wt%\n"
        "\n"
        "- 基体 PA66：54.0 wt%\n"
        "\n"
        "- 基体 PA66：54.0 wt%\n"
    )
    warnings = _audit_wt_sum(text, {"pa66", "pa"})
    assert [w for w in warnings if w.code == "formulation_wt_sum_violation"] == []


def test_advisor_wt_sum_flushes_on_numbered_bold_group_headers() -> None:
    text = (
        "## 3. 下一轮对照实验建议方案（3组）\n"
        "1. **基准实验**：PA66 54.0 wt%\n"
        "\n"
        "2. **对照实验**：PA66 54.0 wt%\n"
        "\n"
        "3. **优化方案**：PA66 54.0 wt%\n"
    )
    warnings = _audit_wt_sum(text, {"pa66", "pa"})
    assert [w for w in warnings if w.code == "formulation_wt_sum_violation"] == []


def test_advisor_wt_sum_still_catches_loose_blank_line_single_recipe() -> None:
    loose_recipe = (
        "## 3. 推荐候选方案\n"
        "- PA66 40 wt%\n"
        "\n"
        "- GF 40 wt%\n"
    )
    warnings = _audit_wt_sum(loose_recipe, {"pa66", "gf"})
    wt_warnings = [w for w in warnings if w.code == "formulation_wt_sum_violation"]
    assert len(wt_warnings) == 1
    assert "80" in wt_warnings[0].message

    # Bold component-noun labels ("A组分" / "B组分") must NOT trigger a false flush.
    bold_components = (
        "## 3. 推荐候选方案\n"
        "- **PA66组分**：40 wt%\n"
        "\n"
        "- **GF组分**：40 wt%\n"
    )
    warnings2 = _audit_wt_sum(bold_components, {"pa66", "gf"})
    wt_warnings2 = [w for w in warnings2 if w.code == "formulation_wt_sum_violation"]
    assert len(wt_warnings2) == 1
    assert "80" in wt_warnings2[0].message


def test_advisor_wt_sum_catches_single_note_120_and_shared_prefix_110() -> None:
    single_note_120 = (
        "## 3. 推荐候选方案\n"
        "- 环氧树脂 60 wt%\n"
        "\n"
        "- **总配方说明**: 固化温度 120°C\n"
        "\n"
        "- 固化剂 60 wt%\n"
    )
    warnings1 = _audit_wt_sum(single_note_120, {"环氧树脂", "epoxy"})
    wt1 = [w for w in warnings1 if w.code == "formulation_wt_sum_violation"]
    assert len(wt1) == 1
    assert "120" in wt1[0].message

    shared_prefix_110 = (
        "## 3. 推荐候选方案\n"
        "- PA66: 70 wt%\n"
        "\n"
        "- Filler: SiO2 20 wt%\n"
        "\n"
        "- Filler: Al2O3 20 wt%\n"
    )
    warnings2 = _audit_wt_sum(shared_prefix_110, {"pa66"})
    wt2 = [w for w in warnings2 if w.code == "formulation_wt_sum_violation"]
    assert len(wt2) == 1
    assert "110" in wt2[0].message


# ---------------------------------------------------------------------------
# 2. workflows.py: 26 blocked codes + single-review parity & audit logging
# ---------------------------------------------------------------------------


def test_blocklist_has_exact_27_codes_including_new_w20_codes() -> None:
    codes = workflows_mod._BATCH_APPROVE_BLOCKED_REASONS
    assert len(codes) == 27
    assert "reverse_notched_impact_mismatch" in codes
    assert "no_break_qualitative" in codes
    assert "notched_impact_mismatch" in codes


@pytest.mark.parametrize(
    ("reason_code", "verifier_report", "expected_blocked"),
    [
        ("reverse_notched_impact_mismatch", None, "reverse_notched_impact_mismatch"),
        ("no_break_qualitative", None, "no_break_qualitative"),
        ("notched_impact_mismatch", None, "notched_impact_mismatch"),
        (
            "low_confidence",
            {"reason_codes": ["condition_state_header_mismatch"]},
            "condition_state_header_mismatch",
        ),
        (
            "low_confidence",
            {"checks": {"impact": {"reasons": ["no_break_qualitative"]}}},
            "no_break_qualitative",
        ),
    ],
)
def test_single_review_blocks_high_risk_approve_and_allows_edit_or_reject(
    reason_code: str,
    verifier_report: dict[str, Any] | None,
    expected_blocked: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    row = {
        "review_id": 7,
        "prop_id": "prop_7",
        "status": "open",
        "doc_id": "doc_7",
        "reason_code": reason_code,
        "scope_tag": "public",
        "grade_id": "g_7",
        "property_name_std": "impact_strength_izod_notched",
        "verifier_report_json": verifier_report,
    }

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "current_database()" in sql:
            return [{"db_name": "polymer_kb_v2"}]
        if "FROM review_queue q" in sql:
            return [dict(row)]
        return []

    app = create_app(_FakeService(_FakeConn(_handler)), auth_policy=_api_key_policy(), enable_mcp_http=False)  # type: ignore[arg-type]
    client = TestClient(app)

    fake_result = SimpleNamespace(
        as_dict=lambda: {
            "prop_id": "prop_7",
            "review_status": "rejected",
            "trust_level": "human_reviewed",
            "conflict_group_id": None,
            "outbox_seq_ids": [1],
            "rechecked_singleton_ids": [],
            "restored_auto_approved_ids": [],
            "demoted_pending_ids": [],
            "secondary_conflict_groups": [],
        }
    )

    with (
        caplog.at_level(logging.INFO, logger="polymer_kb.gateway.audit"),
        patch.object(workflows_mod, "approve_property") as mock_approve,
    ):
        resp_block = client.post(
            "/api/v1/review/7/decision",
            json={"action": "approve", "reviewer_note": "looks fine"},
            headers={"X-API-Key": "key-reviewer"},
        )
    assert resp_block.status_code == 409
    err_body = resp_block.json()["error"]
    assert err_body["code"] == "HIGH_RISK_REQUIRES_MANUAL_EDIT"
    detail = err_body["message"]
    assert expected_blocked in detail
    assert "edit_approve" in detail
    assert "reject" in detail
    mock_approve.assert_not_called()
    assert not any("review_single_decide" in r.message for r in caplog.records)

    # reject must still succeed and bind principal.caller_id + emit structured audit event.
    caplog.clear()
    captured_notes: list[str] = []

    def _fake_reject(_conn: Any, _pid: str, **kw: Any) -> Any:
        captured_notes.append(str(kw.get("reviewer_note")))
        return fake_result

    with (
        caplog.at_level(logging.INFO, logger="polymer_kb.gateway.audit"),
        patch.object(workflows_mod, "reject_property", side_effect=_fake_reject),
    ):
        resp_rej = client.post(
            "/api/v1/review/7/decision",
            json={"action": "reject", "reviewer_note": "bad value"},
            headers={"X-API-Key": "key-reviewer"},
        )
    assert resp_rej.status_code == 200
    assert captured_notes == ["[reviewer-w20] bad value"]
    events = [
        json.loads(r.message)
        for r in caplog.records
        if r.name == "polymer_kb.gateway.audit" and "review_single_decide" in r.message
    ]
    assert len(events) == 1
    ev = events[0]
    assert ev["event"] == "review_single_decide"
    assert ev["decision_source"] == "single_api"
    assert ev["review_id"] == 7
    assert ev["property_id"] == "prop_7"
    assert ev["decision"] == "reject"
    assert ev["actor"] == "reviewer-w20"
    assert ev["reason_code"] == reason_code

    # edit_approve must still succeed and emit structured audit event.
    caplog.clear()
    ea_notes: list[str] = []

    def _fake_edit_approve(_conn: Any, _pid: str, **kw: Any) -> Any:
        ea_notes.append(str(kw.get("reviewer_note")))
        return SimpleNamespace(
            as_dict=lambda: {
                **fake_result.as_dict(),
                "review_status": "approved",
                "trust_level": "expert_verified",
            }
        )

    with (
        caplog.at_level(logging.INFO, logger="polymer_kb.gateway.audit"),
        patch.object(workflows_mod, "edit_approve_property", side_effect=_fake_edit_approve),
    ):
        resp_ea = client.post(
            "/api/v1/review/7/decision",
            json={"action": "edit_approve", "raw_value_str": "12", "raw_unit": "kJ/m2"},
            headers={"X-API-Key": "key-reviewer"},
        )
    assert resp_ea.status_code == 200
    assert ea_notes == ["reviewed_by=reviewer-w20"]
    ea_events = [
        json.loads(r.message)
        for r in caplog.records
        if r.name == "polymer_kb.gateway.audit" and "review_single_decide" in r.message
    ]
    assert len(ea_events) == 1
    assert ea_events[0]["decision"] == "edit_approve"
    assert ea_events[0]["actor"] == "reviewer-w20"


def test_single_review_rollback_emits_no_audit_and_openapi_stays_15_paths(
    caplog: pytest.LogCaptureFixture,
) -> None:
    row = {
        "review_id": 9,
        "prop_id": "prop_9",
        "status": "open",
        "doc_id": "doc_9",
        "reason_code": "low_confidence",
        "scope_tag": "public",
        "grade_id": "g_9",
        "property_name_std": "density",
        "verifier_report_json": None,
    }

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "current_database()" in sql:
            return [{"db_name": "polymer_kb_v2"}]
        if "FROM review_queue q" in sql:
            return [dict(row)]
        return []

    app = create_app(_FakeService(_FakeConn(_handler)), auth_policy=_api_key_policy(), enable_mcp_http=False)  # type: ignore[arg-type]
    assert len(app.openapi()["paths"]) == 15

    client = TestClient(app, raise_server_exceptions=False)
    with (
        caplog.at_level(logging.INFO, logger="polymer_kb.gateway.audit"),
        patch.object(workflows_mod, "approve_property", side_effect=RuntimeError("db_boom")),
    ):
        resp = client.post(
            "/api/v1/review/9/decision",
            json={"action": "approve"},
            headers={"X-API-Key": "key-reviewer"},
        )
    assert resp.status_code == 500
    assert not any("review_single_decide" in r.message for r in caplog.records)


def test_review_queue_exposes_precomputed_blocked_high_risk_reason_without_raw_report() -> None:
    row = {
        "review_id": 11,
        "prop_id": "prop_11",
        "block_id": "blk_11",
        "doc_id": "doc_11",
        "file_name": "tds.pdf",
        "scope_tag": "public",
        "reason_code": "low_confidence",
        "is_safe_deferral": False,
        "status": "open",
        "reviewer_note": None,
        "payload_json": None,
        "created_at": None,
        "resolved_at": None,
        "grade_id": "g_11",
        "canonical_grade": "PA66",
        "property_name_std": "impact_strength_izod_notched",
        "review_status": "pending_review",
        "trust_level": "extracted",
        "raw_value_str": "NB",
        "raw_unit": "kJ/m2",
        "value_role": "typical",
        "condition_state": "dry",
        "test_standard_raw": None,
        "test_standard_family": None,
        "condition_temp_c": None,
        "condition_thickness_mm": None,
        "condition_frequency_hz": None,
        "condition_load_mpa": None,
        "condition_load_kg": None,
        "condition_direction": None,
        "conflict_group_id": None,
        "si_lower": None,
        "si_upper": None,
        "condition_extra_json": None,
        "verifier_report_json": {"reason_codes": ["no_break_qualitative"]},
    }

    def _handler(sql: str, _params: Any) -> list[dict[str, Any]]:
        if "COUNT(*)" in sql:
            return [{"total": 1}]
        if "FROM review_queue q" in sql:
            return [dict(row)]
        return []

    app = create_app(_FakeService(_FakeConn(_handler)), auth_policy=_api_key_policy(), enable_mcp_http=False)  # type: ignore[arg-type]
    assert len(app.openapi()["paths"]) == 15
    client = TestClient(app)
    resp = client.get("/api/v1/review/queue", headers={"X-API-Key": "key-reviewer"})
    assert resp.status_code == 200
    item = resp.json()["items"][0]
    assert item["blocked_high_risk_reason"] == "no_break_qualitative"
    assert "verifier_report_json" not in item


# ---------------------------------------------------------------------------
# 3. dashscope.py & ingest_commercial_tds_batch.py: account-error fast-fail
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status_code", "message", "expected_code"),
    [
        (
            400,
            'DashScope HTTP 400: {"code":"Arrearage","message":"Access denied, overdue payment"}',
            "Arrearage",
        ),
        (
            401,
            'DashScope HTTP 401: {"error":{"code":"invalid_api_key","message":"bad key"}}',
            "InvalidApiKey",
        ),
        (
            403,
            'DashScope HTTP 403: {"code":"AccountSuspended","message":"suspended"}',
            "AccountSuspended",
        ),
        (
            403,
            'DashScope HTTP 403: {"code":"AccessDenied.Unpurchased","message":"not bought"}',
            "AccessDenied.Unpurchased",
        ),
        (
            429,
            'DashScope HTTP 429: {"code":"QuotaExhausted","message":"quota out"}',
            "QuotaExhausted",
        ),
        (
            400,
            'DashScope HTTP 400: {"code":"InvalidParameter","message":"bad param"}',
            None,
        ),
        (
            400,
            'HTTP 400: {"error":{"code":"InvalidParameter","message":"Prompt mentions arrearage check"}}',
            None,
        ),
        (
            400,
            'DashScope HTTP 400: {"code":"InvalidParameter","message":"quota_exhausted is not a valid enum"}',
            None,
        ),
        (
            403,
            'DashScope HTTP 403: {"message":"AccountSuspended please contact support"}',
            "AccountSuspended",
        ),
        (
            429,
            'DashScope HTTP 429: {"code":"Throttling","message":"rate limit"}',
            None,
        ),
        (500, "DashScope HTTP 500: internal server error", None),
    ],
)
def test_dashscope_http_error_account_error_properties(
    status_code: int,
    message: str,
    expected_code: str | None,
) -> None:
    assert _RETRYABLE_STATUS == frozenset({429, 500, 502, 503, 504})
    err = DashScopeHTTPError(status_code, message)
    assert err.account_error_code == expected_code
    assert err.is_non_retryable_account_error is (expected_code is not None)


def test_batch_cli_fast_fails_on_wrapped_account_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    batch_mod = _load_script("ingest_commercial_tds_batch")
    pdf_dir = tmp_path / "pdfs"
    pdf_dir.mkdir()
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        (pdf_dir / name).write_bytes(f"%PDF-1.4\n% {name}\n".encode("ascii"))
    report_path = tmp_path / "report.json"

    def _fake_connect(database_url: str | None = None) -> _FakeConn:
        assert database_url is not None
        return _FakeConn(lambda sql, _p: [{"db_name": "polymer_kb_commercial"}] if "current_database()" in sql else [])

    calls: list[str] = []

    def _fake_ingest(_conn: Any, pdf_path: str, _meta: Any, **_kw: Any) -> Any:
        fname = Path(pdf_path).name
        calls.append(fname)
        if fname == "a.pdf":
            return SimpleNamespace(
                doc_id="doc_a",
                blocks_total=2,
                properties_inserted=5,
                auto_approved_count=4,
                pending_review_count=1,
                outbox_parsed_chunk_count=2,
                outbox_property_card_count=1,
            )
        root_err = DashScopeHTTPError(
            400,
            'DashScope HTTP 400: {"code":"Arrearage","message":"account in arrears"}',
        )
        raise RuntimeError("pipeline extraction failed") from root_err

    class _DummyCtx:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    with (
        patch("polymer_kb.db.connection.connect", side_effect=_fake_connect),
        patch("polymer_kb.clients.mineru.MinerUClient", return_value=_DummyCtx()),
        patch("polymer_kb.clients.dashscope.DashScopeClient", return_value=_DummyCtx()),
        patch("polymer_kb.ingestion.pipeline.ingest_pdf_file", side_effect=_fake_ingest),
        patch("polymer_kb.sync.milvus_store.MilvusIndexStore") as mock_store,
    ):
        rc = batch_mod.main(
            [
                "--input-dir",
                str(pdf_dir),
                "--database-url",
                "postgresql://u:p@127.0.0.1:5432/polymer_kb_commercial",
                "--drain-outbox",
                "--reconcile",
                "--report-out",
                str(report_path),
            ]
        )

    captured = capsys.readouterr()
    assert rc == 3
    # Stopped right after b.pdf failed; c.pdf was NEVER attempted.
    assert calls == ["a.pdf", "b.pdf"]
    mock_store.assert_not_called()
    assert "Arrearage" in captured.err
    assert "--resume-from" in captured.err

    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["status"] == "aborted_account_error"
    assert report["aborted_early"] is True
    assert report["account_error"]["code"] == "Arrearage"
    assert report["summary"]["ingested"] == 1
    assert report["summary"]["failed"] == 1
    assert report["summary"]["remaining"] == 1
    assert [it["status"] for it in report["items"]] == ["ingested", "failed"]


# ---------------------------------------------------------------------------
# 4. scripts/cleanup_commercial_legacy_rows.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("db_name", ["polymer_kb", "polymer_kb_stress100"])
def test_cleanup_cli_refuses_protected_databases(
    db_name: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cleanup_mod = _load_script("cleanup_commercial_legacy_rows")
    rc = cleanup_mod.main(
        [
            "--database-url",
            f"postgresql://u:p@127.0.0.1:5432/{db_name}",
            "--report-out",
            str(tmp_path / "r.json"),
        ]
    )
    err = capsys.readouterr().err
    assert rc == 2
    assert db_name in err


def test_cleanup_cli_uses_reject_property_idempotent_and_safe_orphan_prune(
    tmp_path: Path,
) -> None:
    cleanup_mod = _load_script("cleanup_commercial_legacy_rows")
    source_text = (SCRIPTS_DIR / "cleanup_commercial_legacy_rows.py").read_text(encoding="utf-8")
    assert "UPDATE material_properties" not in source_text

    # Simulated live DB state mutated only by fake reject_property.
    props = [
        {
            "prop_id": "p_vr",
            "doc_id": "d1",
            "grade_id": "g_ok",
            "canonical_grade": "PA66 GF30",
            "property_name_std": "tensile_strength",
            "review_status": "approved",
            "verifier_report_json": {"reason_codes": ["condition_state_header_mismatch"]},
            "queue_reason_code": None,
        },
        {
            "prop_id": "p_q",
            "doc_id": "d2",
            "grade_id": "g_ok",
            "canonical_grade": "PA66 GF30",
            "property_name_std": "flexural_modulus",
            "review_status": "approved",
            "verifier_report_json": None,
            "queue_reason_code": "condition_state_header_mismatch",
        },
        {
            "prop_id": "p_dirty_grade",
            "doc_id": "d3",
            "grade_id": "g_dirty_ref",
            "canonical_grade": "% H@L UPR-2",
            "property_name_std": "density",
            "review_status": "approved",
            "verifier_report_json": None,
            "queue_reason_code": None,
        },
        {
            "prop_id": "p_clean",
            "doc_id": "d4",
            "grade_id": "g_ok",
            "canonical_grade": "PA66 GF30",
            "property_name_std": "density",
            "review_status": "approved",
            "verifier_report_json": {"reason_codes": []},
            "queue_reason_code": None,
        },
    ]
    grades = [
        {"grade_id": "g_ok", "canonical_grade": "PA66 GF30", "polymer_family": "PA66"},
        {"grade_id": "g_dirty_ref", "canonical_grade": "% H@L UPR-2", "polymer_family": "PA66"},
        {"grade_id": "g_dirty_orphan", "canonical_grade": "% H@L UPR-6", "polymer_family": "PA66"},
    ]

    def _handler(sql: str, params: Any) -> list[dict[str, Any]]:
        if "current_database()" in sql:
            return [{"db_name": "polymer_kb_commercial"}]
        if "FROM material_properties mp" in sql:
            return [dict(p) for p in props if p["review_status"] == "approved"]
        if "FROM material_grades" in sql and "WHERE" not in sql:
            return [dict(g) for g in grades]
        if "FROM pg_constraint" in sql:
            return [{"table_name": "material_properties", "column_name": "grade_id"}]
        if 'SELECT 1 FROM "material_properties"' in sql:
            gid = params[0]
            return [{"ok": 1}] if any(p["grade_id"] == gid for p in props) else []
        if "DELETE FROM material_grades" in sql:
            gid = params[0]
            before = len(grades)
            grades[:] = [g for g in grades if g["grade_id"] != gid]
            return [{}] if len(grades) < before else []
        return []

    conn = _FakeConn(_handler)
    reject_calls: list[tuple[str, str]] = []

    def _fake_reject(_conn: Any, prop_id: str, reviewer_note: str = "") -> Any:
        reject_calls.append((prop_id, reviewer_note))
        for p in props:
            if p["prop_id"] == prop_id:
                p["review_status"] = "rejected"
        return SimpleNamespace(
            summary=SimpleNamespace(touched_cards=()),
            as_dict=lambda: {"prop_id": prop_id, "review_status": "rejected"},
        )

    def _connect_exact_sig(database_url: str | None = None) -> _FakeConn:
        assert database_url is not None
        return conn

    dry_report_path = tmp_path / "dry.json"
    with (
        patch("polymer_kb.db.connection.connect", side_effect=_connect_exact_sig),
        patch("polymer_kb.ingestion.review_cli.reject_property", side_effect=_fake_reject),
    ):
        rc_dry = cleanup_mod.main(
            [
                "--database-url",
                "postgresql://u:p@127.0.0.1:5432/polymer_kb_commercial",
                "--prune-orphan-grades",
                "--report-out",
                str(dry_report_path),
            ]
        )
    assert rc_dry == 0
    dry_report = json.loads(dry_report_path.read_text(encoding="utf-8"))
    assert dry_report["dry_run"] is True
    assert dry_report["summary"]["matched_approved_rows"] == 3
    assert dry_report["summary"]["rejected_rows"] == 0
    assert reject_calls == []
    assert dry_report["prune_orphan_grades"]["orphan_grade_ids"] == ["g_dirty_orphan"]
    assert dry_report["prune_orphan_grades"]["pruned_grade_ids"] == []
    assert len(grades) == 3

    apply_report_path = tmp_path / "apply.json"
    with (
        patch("polymer_kb.db.connection.connect", side_effect=_connect_exact_sig),
        patch("polymer_kb.ingestion.review_cli.reject_property", side_effect=_fake_reject),
    ):
        rc_apply = cleanup_mod.main(
            [
                "--database-url",
                "postgresql://u:p@127.0.0.1:5432/polymer_kb_commercial",
                "--apply",
                "--prune-orphan-grades",
                "--report-out",
                str(apply_report_path),
            ]
        )
    assert rc_apply == 0
    apply_report = json.loads(apply_report_path.read_text(encoding="utf-8"))
    assert apply_report["status"] == "applied"
    assert sorted(pid for pid, _ in reject_calls) == ["p_dirty_grade", "p_q", "p_vr"]
    assert apply_report["prune_orphan_grades"]["pruned_grade_ids"] == ["g_dirty_orphan"]
    assert [g["grade_id"] for g in grades] == ["g_ok", "g_dirty_ref"]
    # p_clean must stay approved!
    assert next(p for p in props if p["prop_id"] == "p_clean")["review_status"] == "approved"

    # Second run is strictly idempotent: 0 matched approved rows, 0 new reject calls.
    reject_calls.clear()
    rerun_report_path = tmp_path / "rerun.json"
    with (
        patch("polymer_kb.db.connection.connect", side_effect=_connect_exact_sig),
        patch("polymer_kb.ingestion.review_cli.reject_property", side_effect=_fake_reject),
    ):
        rc_rerun = cleanup_mod.main(
            [
                "--database-url",
                "postgresql://u:p@127.0.0.1:5432/polymer_kb_commercial",
                "--apply",
                "--prune-orphan-grades",
                "--report-out",
                str(rerun_report_path),
            ]
        )
    assert rc_rerun == 0
    rerun_report = json.loads(rerun_report_path.read_text(encoding="utf-8"))
    assert rerun_report["summary"]["matched_approved_rows"] == 0
    assert rerun_report["summary"]["rejected_rows"] == 0
    assert reject_calls == []
    assert rerun_report["prune_orphan_grades"]["pruned_grade_ids"] == []


def test_cleanup_resume_drain_and_reconcile_run_when_targets_empty_with_real_signatures(
    tmp_path: Path,
) -> None:
    import inspect
    from dataclasses import dataclass

    from polymer_kb.sync.worker import dashscope_embedder as real_dashscope_embedder

    assert "model_id" in inspect.signature(real_dashscope_embedder).parameters
    assert "model" not in inspect.signature(real_dashscope_embedder).parameters

    cleanup_mod = _load_script("cleanup_commercial_legacy_rows")
    conn = _FakeConn(
        lambda sql, _p: [{"db_name": "polymer_kb_commercial"}]
        if "current_database()" in sql
        else []
    )

    def _connect_exact_sig(database_url: str | None = None) -> _FakeConn:
        assert database_url is not None
        return conn

    class _DummyCtx:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    @dataclass
    class _FakeDrainSummary:
        processed_chunks: int = 3
        failed_chunks: int = 0

    embed_calls: list[dict[str, Any]] = []
    worker_doc_ids: list[Any] = []
    drain_doc_ids: list[Any] = []
    reconcile_doc_ids: list[Any] = []

    def _fake_embedder(client: Any, *, model_id: str = "text-embedding-v3") -> Any:
        embed_calls.append({"client": client, "model_id": model_id})
        return lambda texts: [[0.0] * 1024 for _ in texts]

    class _FakeWorker:
        def __init__(
            self,
            database_url: str,
            index_store: Any,
            embed_fn: Any,
            *,
            doc_ids: Any = None,
        ) -> None:
            worker_doc_ids.append(doc_ids)

        def drain(self, *, doc_ids: Any = None) -> _FakeDrainSummary:
            drain_doc_ids.append(doc_ids)
            return _FakeDrainSummary()

    def _fake_reconcile(_conn: Any, _store: Any, *, doc_ids: Any = None) -> Any:
        reconcile_doc_ids.append(doc_ids)
        return SimpleNamespace(as_dict=lambda: {"total_diff": 0})

    report_path = tmp_path / "resume_drain.json"
    with (
        patch("polymer_kb.db.connection.connect", side_effect=_connect_exact_sig),
        patch("polymer_kb.clients.dashscope.DashScopeClient", return_value=_DummyCtx()),
        patch("polymer_kb.sync.milvus_store.MilvusIndexStore", return_value=object()),
        patch(
            "polymer_kb.sync.worker.resolve_embedding_model_for_store",
            return_value="qwen3.7-text-embedding",
        ),
        patch("polymer_kb.sync.worker.dashscope_embedder", side_effect=_fake_embedder),
        patch("polymer_kb.sync.worker.MilvusSyncWorker", _FakeWorker),
        patch("polymer_kb.sync.reconcile.check_reconcile", side_effect=_fake_reconcile),
    ):
        rc = cleanup_mod.main(
            [
                "--database-url",
                "postgresql://u:p@127.0.0.1:5432/polymer_kb_commercial",
                "--apply",
                "--drain-outbox",
                "--reconcile",
                "--report-out",
                str(report_path),
            ]
        )

    assert rc == 0
    assert embed_calls and embed_calls[0]["model_id"] == "qwen3.7-text-embedding"
    assert worker_doc_ids == [None]
    assert drain_doc_ids == [None]
    assert reconcile_doc_ids == [None]
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["status"] == "applied"
    assert payload["drain_outbox"]["processed_chunks"] == 3
    assert payload["reconcile"]["total_diff"] == 0
