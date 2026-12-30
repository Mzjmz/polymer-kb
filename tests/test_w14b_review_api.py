"""Wave 14-B Slice B3 backend tests: review edit_approve standard/conditions + dual-DB safety."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Self
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from polymer_kb.api import review_api as review_api_mod
from polymer_kb.api.auth import AuthPolicy
from polymer_kb.api.schemas import ReviewDecisionRequest, ReviewQueueItemPayload
from polymer_kb.ingestion.conflicts import PropertyRowSnapshot
from polymer_kb.ingestion.review_cli import (
    _with_edits,
    _write_approved_row,
    edit_approve_property,
    list_review_queue,
)


def _sample_snapshot(**overrides: Any) -> PropertyRowSnapshot:
    base = PropertyRowSnapshot(
        prop_id="prp_1",
        doc_id="doc_1",
        block_id="blk_1",
        grade_id="grd_1",
        property_category="mechanical",
        property_name_std="tensile_strength",
        property_name_raw="Tensile Strength",
        value_role="typical",
        raw_value_str="80",
        raw_unit="MPa",
        value_relation="exact",
        si_lower=80.0,
        si_lower_inclusive=True,
        si_upper=80.0,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit="MPa",
        enum_value_std=None,
        test_standard_raw=None,
        test_standard_family=None,
        specimen_code=None,
        condition_state="dry",
        condition_temp_c=23.0,
        condition_humidity_pct=None,
        condition_frequency_hz=None,
        condition_thickness_mm=None,
        condition_load_mpa=None,
        condition_extra_json={},
        source_row_idx=0,
        source_col_idx=0,
        bound_col_header=None,
        bound_footnote_markers=(),
        evidence_quote="80 MPa",
        evidence_page=1,
        trust_level="raw_fact",
        review_status="pending_review",
        conflict_group_id=None,
        is_latest_revision=True,
        verifier_report_json={"passed": True},
        llm_self_note=None,
        extraction_meta_json=None,
    )
    return replace(base, **overrides)


class _CaptureConn:
    def __init__(self, handler=None) -> None:
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self._handler = handler

    def execute(self, sql: str, params: dict[str, Any] | None = None):
        self.executed.append((sql, dict(params or {})))

        class _Cur:
            def fetchone(self_inner):
                return (1,)

        return _Cur()

    def cursor(self, row_factory=None):
        conn = self

        class _Cursor:
            def __init__(self) -> None:
                self._rows: list[Any] = []

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
                p = dict(params or {})
                conn.executed.append((sql, p))
                if conn._handler is not None:
                    self._rows = list(conn._handler(sql, p))
                else:
                    self._rows = []

            def fetchone(self) -> Any:
                return self._rows[0] if self._rows else None

            def fetchall(self) -> list[Any]:
                return list(self._rows)

        return _Cursor()


class _FakeService:
    def __init__(self, conn: _CaptureConn) -> None:
        self._conn = conn
        self._database_url = None
        self._retriever = None


def _build_app(conn: _CaptureConn) -> FastAPI:
    policy = AuthPolicy(mode="none")
    app = FastAPI()
    app.include_router(
        review_api_mod.create_review_router(
            _FakeService(conn),
            policy_provider=lambda: policy,
            require_authenticated=lambda: None,
            enforce_scope=lambda scope: scope,
        )
    )
    return app


def test_with_edits_normalizes_standard_and_validates_conditions() -> None:
    snap = _sample_snapshot()
    edited = _with_edits(
        snap,
        raw_value_str="95",
        raw_unit="MPa",
        value_role="typical",
        condition_state="conditioned",
        test_standard_raw="DIN EN ISO 527-2/1A",
        condition_temp_c=23.0,
        condition_thickness_mm=4.0,
        condition_frequency_hz=1000.0,
        condition_load_mpa=1.8,
        condition_load_kg=2.16,
        condition_direction="MD",
    )
    assert edited.test_standard_raw == "DIN EN ISO 527-2/1A"
    assert edited.test_standard_family == "ISO 527"
    assert edited.specimen_code == "1A"
    assert edited.condition_temp_c == 23.0
    assert edited.condition_thickness_mm == 4.0
    assert edited.condition_frequency_hz == 1000.0
    assert edited.condition_load_mpa == 1.8
    assert edited.condition_load_kg == 2.16
    assert edited.condition_direction == "MD"
    assert edited.condition_extra_json["load_kg"] == 2.16
    assert edited.condition_extra_json["direction"] == "MD"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"condition_temp_c": -300.0},
        {"condition_temp_c": float("nan")},
        {"condition_thickness_mm": 0.0},
        {"condition_thickness_mm": -1.5},
        {"condition_frequency_hz": 0.0},
        {"condition_load_mpa": -0.5},
        {"condition_load_kg": float("inf")},
        {"condition_direction": "XY"},
        {"test_standard_raw": "ISO\x00527"},
        {"test_standard_raw": "   "},
        {"test_standard_raw": ""},
    ],
)
def test_with_edits_rejects_invalid_condition_bounds(kwargs: dict[str, Any]) -> None:
    snap = _sample_snapshot()
    with pytest.raises(ValueError):
        _with_edits(
            snap,
            raw_value_str=None,
            raw_unit=None,
            value_role=None,
            condition_state=None,
            **kwargs,
        )


def test_write_approved_row_dual_db_pre_009_and_post_009() -> None:
    row = _sample_snapshot(
        test_standard_raw="ISO 1133-1",
        test_standard_family="ISO 1133-1",
        condition_temp_c=230.0,
        condition_load_kg=2.16,
        condition_direction="TD",
        condition_extra_json={"load_kg": 2.16, "direction": "TD"},
    )

    # Pre-009 (v1): native columns absent, falls back to condition_extra_json only
    conn_v1 = _CaptureConn()
    with patch("polymer_kb.ingestion.review_cli._optional_009_columns", return_value=()):
        _write_approved_row(conn_v1, row)  # type: ignore[arg-type]
    sql_v1, params_v1 = conn_v1.executed[-1]
    assert "test_standard_family = %(test_standard_family)s" in sql_v1
    assert "condition_load_kg =" not in sql_v1
    assert "condition_direction =" not in sql_v1
    assert params_v1["condition_extra_json"].obj["load_kg"] == 2.16
    assert params_v1["condition_extra_json"].obj["direction"] == "TD"

    # Post-009 (v2): native columns present and written alongside extra_json
    conn_v2 = _CaptureConn()
    with patch(
        "polymer_kb.ingestion.review_cli._optional_009_columns",
        return_value=("condition_load_kg", "condition_direction"),
    ):
        _write_approved_row(conn_v2, row)  # type: ignore[arg-type]
    sql_v2, params_v2 = conn_v2.executed[-1]
    assert "condition_load_kg = %(condition_load_kg)s" in sql_v2
    assert "condition_direction = %(condition_direction)s" in sql_v2
    assert params_v2["condition_load_kg"] == 2.16
    assert params_v2["condition_direction"] == "TD"


def test_review_queue_dual_db_fallback_and_decision_passthrough() -> None:
    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "SELECT COUNT(*)" in sql:
            return [{"total": 1}]
        if "FROM review_queue q" in sql and "FOR UPDATE" not in sql:
            return [
                {
                    "review_id": 42,
                    "prop_id": "prp_42",
                    "block_id": "blk_42",
                    "doc_id": "doc_42",
                    "file_name": "tds.pdf",
                    "scope_tag": "public",
                    "reason_code": "conflict_detected",
                    "is_safe_deferral": True,
                    "status": "open",
                    "reviewer_note": None,
                    "payload_json": {"reason": "two values"},
                    "created_at": None,
                    "resolved_at": None,
                    "grade_id": "grd_1",
                    "canonical_grade": "PA66-GF30",
                    "property_name_std": "mfr",
                    "review_status": "conflict",
                    "trust_level": "raw_fact",
                    "raw_value_str": "20",
                    "raw_unit": "g/10min",
                    "value_role": "typical",
                    "condition_state": "dry",
                    "test_standard_raw": "ISO 1133",
                    "test_standard_family": "ISO 1133",
                    "condition_temp_c": 275.0,
                    "condition_thickness_mm": None,
                    "condition_frequency_hz": None,
                    "condition_load_mpa": None,
                    "condition_extra_json": {"load_kg": 2.16, "direction": "MD"},
                    "conflict_group_id": "cg_1",
                    "si_lower": 20.0,
                    "si_upper": 20.0,
                }
            ]
        if "FOR UPDATE OF q" in sql:
            return [
                {
                    "review_id": 42,
                    "prop_id": "prp_42",
                    "status": "open",
                    "doc_id": "doc_42",
                    "scope_tag": "public",
                    "grade_id": "grd_1",
                    "property_name_std": "mfr",
                }
            ]
        return []

    conn = _CaptureConn(handler=_handler)
    app = _build_app(conn)
    client = TestClient(app)

    # Pre-009 queue read: omits native 009 columns in SQL and reads fallback from extra_json
    with patch.object(review_api_mod, "_optional_009_columns", return_value=()):
        resp = client.get("/api/v1/review/queue?caller_scope_filter=public&status=open")
    assert resp.status_code == 200
    item = resp.json()["items"][0]
    assert item["test_standard_raw"] == "ISO 1133"
    assert item["condition_temp_c"] == 275.0
    assert item["condition_load_kg"] == 2.16
    assert item["condition_direction"] == "MD"
    select_sql = next(sql for sql, _ in conn.executed if "FROM review_queue q" in sql and "COUNT" not in sql)
    assert "p.condition_load_kg" not in select_sql
    assert "p.condition_direction" not in select_sql

    # Decision passthrough with NUL check and edit_approve kwargs
    captured_kwargs: dict[str, Any] = {}

    def _fake_edit_approve(c: Any, prop_id: str, **kwargs: Any):
        captured_kwargs["prop_id"] = prop_id
        captured_kwargs.update(kwargs)

        class _Res:
            def as_dict(self) -> dict[str, Any]:
                return {
                    "prop_id": prop_id,
                    "review_status": "approved",
                    "trust_level": "expert_verified",
                    "conflict_group_id": None,
                    "outbox_seq_ids": [1],
                    "rechecked_singleton_ids": [],
                    "restored_auto_approved_ids": [],
                    "demoted_pending_ids": [],
                    "secondary_conflict_groups": [],
                }

        return _Res()

    with patch.object(review_api_mod, "edit_approve_property", side_effect=_fake_edit_approve):
        res_ok = client.post(
            "/api/v1/review/42/decision",
            json={
                "action": "edit_approve",
                "caller_scope_filter": "public",
                "raw_value_str": "22",
                "raw_unit": "g/10min",
                "test_standard_raw": "ISO 1133-1",
                "condition_temp_c": 275.0,
                "condition_thickness_mm": 1.6,
                "condition_frequency_hz": 50.0,
                "condition_load_mpa": 1.8,
                "condition_load_kg": 5.0,
                "condition_direction": "ISO",
            },
        )
    assert res_ok.status_code == 200
    assert captured_kwargs["prop_id"] == "prp_42"
    assert captured_kwargs["test_standard_raw"] == "ISO 1133-1"
    assert captured_kwargs["condition_load_kg"] == 5.0
    assert captured_kwargs["condition_direction"] == "ISO"

    # NUL byte in test_standard_raw -> 422
    res_nul = client.post(
        "/api/v1/review/42/decision",
        json={
            "action": "edit_approve",
            "caller_scope_filter": "public",
            "test_standard_raw": "ISO\x001133",
        },
    )
    assert res_nul.status_code == 422

    # Verify Pydantic schemas expose all new optional fields and reject NaN/Inf
    assert "condition_load_kg" in ReviewQueueItemPayload.model_fields
    assert "condition_direction" in ReviewDecisionRequest.model_fields
    for field_name in (
        "condition_temp_c",
        "condition_thickness_mm",
        "condition_frequency_hz",
        "condition_load_mpa",
        "condition_load_kg",
    ):
        with pytest.raises(ValidationError):
            ReviewDecisionRequest(action="edit_approve", **{field_name: float("nan")})
        with pytest.raises(ValidationError):
            ReviewDecisionRequest(action="edit_approve", **{field_name: float("inf")})
    assert callable(edit_approve_property)


def test_list_review_queue_dual_db_condition_fields() -> None:
    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "review_id": 1,
                "prop_id": "prp_1",
                "block_id": "blk_1",
                "doc_id": "doc_1",
                "reason_code": "conflict_detected",
                "is_safe_deferral": False,
                "status": "open",
                "reviewer_note": None,
                "payload_json": None,
                "created_at": None,
                "resolved_at": None,
                "grade_id": "grd_1",
                "property_name_std": "mfr",
                "review_status": "conflict",
                "trust_level": "raw_fact",
                "raw_value_str": "12",
                "raw_unit": "g/10min",
                "value_role": "typical",
                "conflict_group_id": "cg_1",
                "si_lower": 12.0,
                "si_upper": 12.0,
                "test_standard_raw": "ISO 1133",
                "test_standard_family": "ISO 1133",
                "condition_temp_c": 230.0,
                "condition_thickness_mm": 1.6,
                "condition_frequency_hz": None,
                "condition_load_mpa": None,
                "condition_extra_json": {"load_kg": 2.16, "direction": "TD"},
            }
        ]

    conn_v1 = _CaptureConn(handler=_handler)
    with patch("polymer_kb.ingestion.review_cli._optional_009_columns", return_value=()):
        rows = list_review_queue(conn_v1)  # type: ignore[arg-type]
    assert len(rows) == 1
    assert rows[0]["test_standard_raw"] == "ISO 1133"
    assert rows[0]["test_standard_family"] == "ISO 1133"
    assert rows[0]["condition_temp_c"] == 230.0
    assert rows[0]["condition_thickness_mm"] == 1.6
    assert rows[0]["condition_load_kg"] == 2.16
    assert rows[0]["condition_direction"] == "TD"
    assert "condition_extra_json" not in rows[0]
    sql_v1, _ = conn_v1.executed[-1]
    assert "p.condition_load_kg" not in sql_v1
    assert "p.condition_direction" not in sql_v1

    conn_v2 = _CaptureConn(handler=_handler)
    with patch(
        "polymer_kb.ingestion.review_cli._optional_009_columns",
        return_value=("condition_load_kg", "condition_direction"),
    ):
        list_review_queue(conn_v2)  # type: ignore[arg-type]
    sql_v2, _ = conn_v2.executed[-1]
    assert "p.condition_load_kg" in sql_v2
    assert "p.condition_direction" in sql_v2
