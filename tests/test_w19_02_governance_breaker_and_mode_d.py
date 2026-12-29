"""Wave 19 Slice 2 tests: governance audit/blocking, breaker hardening, and Mode D recall."""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from polymer_kb.api import workflows as workflows_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal
from polymer_kb.clients.dashscope import (
    CancelableSettlement,
    DashScopeCancelledError,
    DashScopeClient,
    UpstreamCircuitBreaker,
)
from polymer_kb.domain.bilingual import (
    dashscope_bilingual_query_rewriter,
    dashscope_query_planner,
)
from polymer_kb.experiments.advisor import (
    _ROLE_SEARCH_HINTS,
    _build_broadened_fallback_query,
    _build_mechanism_topic_query,
    _clean_literature_query_text,
    advise_next_experiment,
    build_external_literature_queries,
)
from polymer_kb.experiments.models import (
    ExternalLiteratureRef,
    FormulationComponentInput,
    ProjectAnalysisSnapshot,
    RedlineItem,
    RunSummary,
    TargetGapItem,
    TargetSpecItem,
)


def _api_key_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-reviewer": AuthPrincipal(
                caller_id="reviewer-1",
                role="reviewer",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
                auth_method="api_key",
            ),
            "key-admin": AuthPrincipal(
                caller_id="admin-1",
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
        self.executed: list[tuple[str, dict[str, Any]]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def transaction(self) -> Self:
        return self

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

            def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
                p = dict(params or {})
                conn.executed.append((sql, p))
                self._rows = list(conn._handler(sql, p)) if conn._handler is not None else []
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
# 1. workflows.py: real verifier blocklist, default note, structured audit
# ---------------------------------------------------------------------------


def test_batch_approve_blocklist_replaces_dead_code_and_covers_all_codes() -> None:
    expected = {
        "grade_header_mismatch",
        "grade_header_contradiction",
        "unresolved_grade",
        "unnotched_impact_mismatch",
        "loi_out_of_bounds",
        "processing_temp_as_melting_temp",
        "amorphous_polymer_melting_temp",
        "saturated_water_absorption_as_24h",
        "invalid_interval",
        "out_of_physical_bounds",
        "unsupported_unit",
        "unknown_property",
        "unit_mismatch_with_source",
        "cell_value_mismatch",
        "value_role_header_contradiction",
        "property_value_conflict",
        "condition_state_header_mismatch",
        "condition_direction_mismatch",
        "unrelated_footnote_leak",
        "cte_scale_missing",
        "missing_mandatory_condition",
        "unsupported_enum",
        "invalid_condition_state",
        "plus_minus_unsupported",
        "reverse_notched_impact_mismatch",
        "no_break_qualitative",
        "notched_impact_mismatch",
    }
    assert "unit_inconsistent" not in workflows_mod._BATCH_APPROVE_BLOCKED_REASONS
    assert len(expected) == 27
    assert expected.issubset(workflows_mod._BATCH_APPROVE_BLOCKED_REASONS)


def test_batch_decide_blocks_new_codes_and_emits_audit_event(
    caplog: pytest.LogCaptureFixture,
) -> None:
    blocked_samples = [
        "unit_mismatch_with_source",
        "grade_header_contradiction",
        "unresolved_grade",
        "value_role_header_contradiction",
        "property_value_conflict",
        "condition_state_header_mismatch",
        "condition_direction_mismatch",
        "unrelated_footnote_leak",
        "cte_scale_missing",
        "missing_mandatory_condition",
        "unsupported_enum",
        "invalid_condition_state",
        "plus_minus_unsupported",
    ]
    rows: list[dict[str, Any]] = [
        {
            "review_id": idx + 1,
            "prop_id": f"p_{idx + 1}",
            "status": "open",
            "doc_id": "d1",
            "reason_code": code,
            "scope_tag": "public",
            "grade_id": "g1",
            "property_name_std": "tensile_strength",
            "verifier_report_json": None,
        }
        for idx, code in enumerate(blocked_samples)
    ]
    rows.append(
        {
            "review_id": 100,
            "prop_id": "p_ok",
            "status": "open",
            "doc_id": "d1",
            "reason_code": "low_confidence",
            "scope_tag": "public",
            "grade_id": "g1",
            "property_name_std": "density",
            "verifier_report_json": None,
        }
    )

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "current_database()" in sql:
            return [{"db_name": "polymer_kb_v2"}]
        if "FROM review_queue q" in sql:
            req_ids = set(params.get("review_ids", []))
            return [dict(r) for r in rows if r["review_id"] in req_ids]
        return []

    app = create_app(_FakeService(_FakeConn(_handler)), auth_policy=_api_key_policy(), enable_mcp_http=False)  # type: ignore[arg-type]
    client = TestClient(app)

    approved_notes: list[str] = []

    def _fake_approve(_conn: Any, prop_id: str, **kw: Any) -> Any:
        approved_notes.append(str(kw.get("reviewer_note")))
        return SimpleNamespace(summary=SimpleNamespace(touched_cards=()))

    with (
        caplog.at_level(logging.INFO, logger="polymer_kb.gateway.audit"),
        patch.object(workflows_mod, "approve_property", side_effect=_fake_approve),
    ):
        resp = client.post(
            "/api/v1/review-queue/batch-decide",
            json={"review_ids": [r["review_id"] for r in rows], "action": "approve"},
            headers={"X-API-Key": "key-reviewer"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["succeeded_ids"] == [100]
    assert len(body["failed"]) == len(blocked_samples)
    assert all(item["code"] == "high_risk_requires_manual_edit" for item in body["failed"])
    assert approved_notes == ["reviewed_by=reviewer-1"]

    audit_events = []
    for rec in caplog.records:
        if rec.name != "polymer_kb.gateway.audit":
            continue
        try:
            parsed = json.loads(rec.message)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and parsed.get("event") == "review_batch_decide":
            audit_events.append(parsed)
    assert len(audit_events) == 1
    ev = audit_events[0]
    assert ev["event"] == "review_batch_decide"
    assert ev["caller_id"] == "reviewer-1"
    assert ev["role"] == "reviewer"
    assert ev["action"] == "approve"
    assert ev["requested"] == len(rows)
    assert ev["succeeded"] == 1
    assert ev["skipped"] == 0
    assert ev["failed"] == len(blocked_samples)
    assert ev["blocked_high_risk_count"] == len(blocked_samples)
    assert ev["decision_source"] == "batch_api"
    assert "request_id" in ev
    assert "key-reviewer" not in json.dumps(ev)


def test_batch_decide_default_note_when_unauthenticated_and_no_audit_on_rollback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows = [
        {
            "review_id": 1,
            "prop_id": "p_1",
            "status": "open",
            "doc_id": "d1",
            "reason_code": "low_confidence",
            "scope_tag": "public",
            "grade_id": "g1",
            "property_name_std": "density",
            "verifier_report_json": None,
        }
    ]

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "current_database()" in sql:
            return [{"db_name": "polymer_kb_v2"}]
        if "FROM review_queue q" in sql:
            return [dict(r) for r in rows]
        return []

    app = create_app(_FakeService(_FakeConn(_handler)), auth_policy=AuthPolicy(mode="none"), enable_mcp_http=False)  # type: ignore[arg-type]
    client = TestClient(app, raise_server_exceptions=False)

    captured_notes: list[str] = []

    def _fake_approve(_conn: Any, _prop_id: str, **kw: Any) -> Any:
        captured_notes.append(str(kw.get("reviewer_note")))
        return SimpleNamespace(summary=SimpleNamespace(touched_cards=()))

    with (
        caplog.at_level(logging.INFO, logger="polymer_kb.gateway.audit"),
        patch.object(workflows_mod, "approve_property", side_effect=_fake_approve),
    ):
        resp = client.post(
            "/api/v1/review-queue/batch-decide",
            json={"review_ids": [1], "action": "approve"},
        )
    assert resp.status_code == 200
    assert captured_notes == ["[batch-decide]"]

    # Rollback / unexpected exception must NOT emit event="review_batch_decide" audit log.
    caplog.clear()
    with (
        caplog.at_level(logging.INFO, logger="polymer_kb.gateway.audit"),
        patch.object(workflows_mod, "approve_property", side_effect=RuntimeError("db_boom")),
    ):
        resp_err = client.post(
            "/api/v1/review-queue/batch-decide",
            json={"review_ids": [1], "action": "approve"},
        )
    assert resp_err.status_code == 500
    assert not any(
        '"event": "review_batch_decide"' in rec.message for rec in caplog.records
    )


# ---------------------------------------------------------------------------
# 2. lifecycle.py: document_force_retire INFO vs WARNING & truncated IDs
# ---------------------------------------------------------------------------


def test_document_force_retire_log_level_and_superseded_ids_truncation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "current_database()" in sql:
            return [{"db_name": "polymer_kb_v2"}]
        if "FROM raw_documents" in sql:
            return [{"doc_id": params["doc_id"], "scope_tag": "public"}]
        if "COUNT(*)" in sql and "review_queue" in sql:
            return [{"cnt": 0}]
        return []

    app = create_app(_FakeService(_FakeConn(_handler)), auth_policy=_api_key_policy(), enable_mcp_http=False)  # type: ignore[arg-type]
    client = TestClient(app)

    # already_retired=True -> INFO (never WARNING)
    caplog.clear()
    with (
        caplog.at_level(logging.INFO, logger="polymer_kb.gateway.audit"),
        patch(
            "polymer_kb.api.lifecycle.retire_document_for_deletion",
            return_value={"already_retired": True, "retired_blocks": 0, "superseded_properties": 0},
        ),
    ):
        r1 = client.delete(
            "/api/v1/documents/doc_1?caller_scope_filter=public&force=true",
            headers={"X-API-Key": "key-admin"},
        )
    assert r1.status_code == 200
    recs1 = [r for r in caplog.records if "document_force_retire" in r.message]
    assert len(recs1) == 1
    assert recs1[0].levelno == logging.INFO

    # properties_superseded == 0 -> INFO
    caplog.clear()
    with (
        caplog.at_level(logging.INFO, logger="polymer_kb.gateway.audit"),
        patch(
            "polymer_kb.api.lifecycle.retire_document_for_deletion",
            return_value={"already_retired": False, "retired_blocks": 2, "superseded_properties": 0},
        ),
    ):
        r2 = client.delete(
            "/api/v1/documents/doc_1?caller_scope_filter=public&force=true",
            headers={"X-API-Key": "key-admin"},
        )
    assert r2.status_code == 200
    recs2 = [r for r in caplog.records if "document_force_retire" in r.message]
    assert len(recs2) == 1
    assert recs2[0].levelno == logging.INFO

    # properties_superseded > 0 -> WARNING + truncated sample (max 20)
    caplog.clear()
    many_ids = [f"prop_{i}" for i in range(30)]
    with (
        caplog.at_level(logging.INFO, logger="polymer_kb.gateway.audit"),
        patch(
            "polymer_kb.api.lifecycle.retire_document_for_deletion",
            return_value={
                "already_retired": False,
                "retired_blocks": 1,
                "superseded_properties": 30,
                "superseded_property_ids": many_ids,
            },
        ),
    ):
        r3 = client.delete(
            "/api/v1/documents/doc_1?caller_scope_filter=public&force=true",
            headers={"X-API-Key": "key-admin"},
        )
    assert r3.status_code == 200
    recs3 = [r for r in caplog.records if "document_force_retire" in r.message]
    assert len(recs3) == 1
    assert recs3[0].levelno == logging.WARNING
    payload3 = json.loads(recs3[0].message)
    assert payload3["superseded_property_ids"] == many_ids[:20]


# ---------------------------------------------------------------------------
# 3. dashscope.py & bilingual.py: breaker clock, race release, stream_chat, duck wrapper
# ---------------------------------------------------------------------------


def test_breaker_reads_clock_inside_lock() -> None:
    held_states: list[bool] = []
    breaker: UpstreamCircuitBreaker

    def _clock() -> float:
        acquired = breaker._lock.acquire(blocking=False)
        held_states.append(acquired)
        if acquired:
            breaker._lock.release()
        return 100.0

    breaker = UpstreamCircuitBreaker(failure_threshold=1, reset_timeout_s=5.0, clock=_clock)
    breaker.record_failure()
    breaker.allow_request_with_token()
    # Non-blocking acquire must fail because _clock() ran while self._lock was held.
    assert held_states == [False, False]


def test_post_json_releases_probe_token_on_cancel_right_after_allow(tmp_path: Path) -> None:
    clock_val = [0.0]
    breaker = UpstreamCircuitBreaker(failure_threshold=1, reset_timeout_s=5.0, clock=lambda: clock_val[0])
    breaker.record_failure()
    clock_val[0] = 5.0

    settlement = CancelableSettlement(require_bound_token=True)
    orig_allow = breaker.allow_request_with_token

    def _allow_then_cancel() -> tuple[bool, int | None]:
        res = orig_allow()
        settlement.cancel_event.set()
        return res

    client = DashScopeClient(
        api_key="test-key",
        cache_dir=tmp_path / "cache",
        http_client=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True}))),
        circuit_breaker=breaker,
        max_retries=0,
    )
    try:
        with (
            patch.object(breaker, "allow_request_with_token", side_effect=_allow_then_cancel),
            pytest.raises(DashScopeCancelledError),
        ):
            client._post_json(
                "https://example.invalid/chat/completions",
                {"model": "qwen-plus"},
                circuit_breaker=breaker,
                settlement=settlement,
            )
        # Half-open probe slot MUST have been released immediately.
        assert breaker.state == "half_open"
        allowed_next, _tok_next = breaker.allow_request_with_token()
        assert allowed_next is True
    finally:
        client.close()


def test_stream_chat_accepts_settlement_and_releases_on_pre_entry_cancel(tmp_path: Path) -> None:
    clock_val = [0.0]
    breaker = UpstreamCircuitBreaker(failure_threshold=1, reset_timeout_s=5.0, clock=lambda: clock_val[0])
    breaker.record_failure()
    clock_val[0] = 5.0

    settlement = CancelableSettlement(require_bound_token=True)
    orig_allow = breaker.allow_request_with_token

    def _allow_then_cancel() -> tuple[bool, int | None]:
        res = orig_allow()
        settlement.cancel_event.set()
        return res

    client = DashScopeClient(
        api_key="test-key",
        cache_dir=tmp_path / "cache",
        http_client=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"choices": []}))),
        circuit_breaker=breaker,
        max_retries=0,
    )
    try:
        with patch.object(breaker, "allow_request_with_token", side_effect=_allow_then_cancel):
            resp = client.stream_chat(
                "h_cancel",
                [{"role": "user", "content": "hi"}],
                "qwen-plus",
                "v1",
                "s1",
                settlement=settlement,
            )
        assert resp.content == ""
        assert breaker.state == "half_open"
        allowed_next, _tok_next = breaker.allow_request_with_token()
        assert allowed_next is True
    finally:
        client.close()


def test_bilingual_duck_wrapper_enables_require_bound_token() -> None:
    captured_planner: list[CancelableSettlement] = []
    captured_rewriter: list[CancelableSettlement] = []

    class _DuckWrapper:
        def __init__(self, sink: list[CancelableSettlement]) -> None:
            self._sink = sink

        def extract_structured(
            self,
            content_hash: str,
            messages: Any,
            model_id: str,
            prompt_version: str,
            schema_version: str,
            *,
            temperature: float = 0.0,
            response_format: dict[str, Any] | None = None,
            max_tokens: int | None = None,
            cancel_event: threading.Event | None = None,
            circuit_breaker: UpstreamCircuitBreaker | None = None,
            settlement: CancelableSettlement | None = None,
        ) -> Any:
            assert settlement is not None
            self._sink.append(settlement)
            return SimpleNamespace(parsed_json={"en_query": "epoxy aging", "intent": "explain", "rewritten_query": "epoxy aging"})

    br = UpstreamCircuitBreaker(failure_threshold=1, reset_timeout_s=5.0)
    planner = dashscope_query_planner(
        _DuckWrapper(captured_planner),  # type: ignore[arg-type]
        fallback_model_id=None,
        circuit_breaker=br,
    )
    planner("环氧树脂湿热老化机理")
    assert len(captured_planner) == 1
    assert captured_planner[0]._require_bound_token is True

    rewriter = dashscope_bilingual_query_rewriter(
        _DuckWrapper(captured_rewriter),  # type: ignore[arg-type]
        fallback_model_id=None,
        circuit_breaker=br,
    )
    assert rewriter("环氧树脂湿热老化机理") == "epoxy aging"
    assert len(captured_rewriter) == 1
    assert captured_rewriter[0]._require_bound_token is True

    # Legacy mock without settlement keeps working cleanly.
    class _LegacyMock:
        def extract_structured(self, *_args: Any, **_kwargs: Any) -> Any:
            return SimpleNamespace(parsed_json={"en_query": "epoxy"})

    legacy_rw = dashscope_bilingual_query_rewriter(
        _LegacyMock(),  # type: ignore[arg-type]
        fallback_model_id=None,
        circuit_breaker=UpstreamCircuitBreaker(failure_threshold=2, reset_timeout_s=5.0),
    )
    assert legacy_rw("环氧树脂湿热老化机理") == "epoxy"


def test_bilingual_duck_wrapper_hang_timeout_without_bind_opens_breaker() -> None:
    import time

    class _HangingDuckWrapper:
        def extract_structured(
            self,
            content_hash: str,
            messages: Any,
            model_id: str,
            prompt_version: str,
            schema_version: str,
            *,
            temperature: float = 0.0,
            response_format: dict[str, Any] | None = None,
            max_tokens: int | None = None,
            cancel_event: threading.Event | None = None,
            circuit_breaker: UpstreamCircuitBreaker | None = None,
            settlement: CancelableSettlement | None = None,
        ) -> Any:
            time.sleep(0.25)
            return SimpleNamespace(parsed_json={"en_query": "late"})

    br_p = UpstreamCircuitBreaker(failure_threshold=1, reset_timeout_s=30.0)
    planner = dashscope_query_planner(
        _HangingDuckWrapper(),  # type: ignore[arg-type]
        fallback_model_id=None,
        timeout_s=0.03,
        circuit_breaker=br_p,
    )
    assert planner("环氧树脂湿热老化机理").used_fallback is True
    assert br_p.state == "open"
    assert br_p.consecutive_failures == 1

    br_r = UpstreamCircuitBreaker(failure_threshold=1, reset_timeout_s=30.0)
    rewriter = dashscope_bilingual_query_rewriter(
        _HangingDuckWrapper(),  # type: ignore[arg-type]
        fallback_model_id=None,
        timeout_s=0.03,
        circuit_breaker=br_r,
    )
    rewriter("环氧树脂湿热老化机理")
    assert br_r.state == "open"
    assert br_r.consecutive_failures == 1


# ---------------------------------------------------------------------------
# 4. advisor.py: Mode D literature query hygiene & broadened Q3 fallback
# ---------------------------------------------------------------------------


def _epoxy_aging_snapshot() -> ProjectAnalysisSnapshot:
    return ProjectAnalysisSnapshot(
        project_id="prj_epoxy",
        project_code="nist_epoxy_aging",
        scope_tag="project:nist_epoxy_aging",
        title="NIST Epoxy Al2O3 Hygrothermal Aging",
        polymer_family="EPOXY",
        status="active",
        target_spec=[
            TargetSpecItem(
                property_name_std="glass_transition_temp",
                op=">=",
                target_value=165.0,
                unit="°C",
                priority="must",
            )
        ],
        run_count=2,
        runs=[
            RunSummary(
                run_id="r1",
                run_code="Run-01",
                overall_status="completed",
                formulation=[
                    FormulationComponentInput(
                        component_role="matrix",
                        material_name="epoxy resin",
                        amount_value=80.0,
                        amount_unit="wt%",
                    ),
                    FormulationComponentInput(
                        component_role="filler",
                        material_name="Al2O3",
                        amount_value=20.0,
                        amount_unit="wt%",
                    ),
                ],
            )
        ],
        target_gaps=[
            TargetGapItem(
                property_name_std="glass_transition_temp",
                op=">=",
                target_display=">= 165 °C",
                priority="must",
                met=False,
            )
        ],
        redlines=[
            RedlineItem(
                run_code="Run-02",
                severity="warning",
                failure_category="thermal_degradation",
                summary_text="湿热老化后 Tg 下降",
            )
        ],
    )


def test_advisor_filler_hint_and_epoxy_aging_query_hygiene() -> None:
    assert "纤维增强" not in _ROLE_SEARCH_HINTS["filler"]
    assert "composite filler" in _ROLE_SEARCH_HINTS["filler"]

    raw_q = "结合已有湿热与高温老化的实验数据，如何优化配方或固化工艺，以将玻璃化转变温度 Tg 稳定维持在 165 °C 以上（当前下降至 152 °C）？"
    cleaned, _ = _clean_literature_query_text(raw_q)
    for boilerplate in ("结合已有", "的实验数据", "如何优化", "稳定维持在", "下降至", "以上"):
        assert boilerplate not in cleaned
    assert "湿热" in cleaned
    assert "Tg" in cleaned

    # [m3] Preserves unique "湿热" and "Tg" inside Chinese boilerplate phrasing.
    m3_cleaned, _ = _clean_literature_query_text(
        "结合湿热与热氧老化，如何优化固化工艺以将Tg稳定维持在160℃以上"
    )
    assert "湿热" in m3_cleaned
    assert "Tg" in m3_cleaned
    assert "结合" not in m3_cleaned
    assert "如何优化固化工艺" not in m3_cleaned
    assert "以将" not in m3_cleaned
    assert "稳定维持在" not in m3_cleaned
    assert "以上" not in m3_cleaned

    snap = _epoxy_aging_snapshot()
    topic_q = _build_mechanism_topic_query(snap, cleaned, ["glass_transition_temp"])
    topic_lower = topic_q.lower()
    assert "hygrothermal aging" in topic_lower
    assert "thermal aging" in topic_lower
    assert not topic_lower.endswith(" thermal")

    queries = build_external_literature_queries(snap, raw_q)
    assert len(queries) == 2
    assert "纤维增强" not in queries[0]
    assert "hygrothermal aging" in queries[1].lower()
    assert "湿热老化" in queries[1]

    # Pure melt-processing thermal_degradation must NOT emit a bogus hygrothermal aging Q2.
    melt_snap = ProjectAnalysisSnapshot(
        project_id="prj_pa",
        project_code="pa_melt",
        scope_tag="project:pa_melt",
        title="PA66 Processing",
        polymer_family="PA66",
        status="active",
        target_spec=[
            TargetSpecItem(
                property_name_std="tensile_strength",
                op=">=",
                target_value=100.0,
                unit="MPa",
                priority="must",
            )
        ],
        run_count=1,
        runs=[
            RunSummary(
                run_id="r1",
                run_code="Run-01",
                overall_status="failed",
                formulation=[
                    FormulationComponentInput(
                        component_role="matrix",
                        material_name="PA66",
                        amount_value=100.0,
                        amount_unit="wt%",
                    )
                ],
            )
        ],
        target_gaps=[
            TargetGapItem(
                property_name_std="tensile_strength",
                op=">=",
                target_display=">= 100 MPa",
                priority="must",
                met=False,
            )
        ],
        redlines=[
            RedlineItem(
                run_code="Run-01",
                severity="blocker",
                failure_category="thermal_degradation",
                summary_text="熔体温度过高导致降解",
            )
        ],
    )
    melt_queries = build_external_literature_queries(melt_snap, "如何避免熔体降解？")
    assert len(melt_queries) == 1
    assert "hygrothermal" not in melt_queries[0].lower()


def test_advise_next_experiment_triggers_broadened_q3_when_primary_hits_zero() -> None:
    snap = _epoxy_aging_snapshot()
    user_q = "结合已有湿热与高温老化的实验数据，如何优化配方以维持 Tg？"
    seen_queries: list[str] = []

    def _search(q: str) -> list[ExternalLiteratureRef]:
        seen_queries.append(q)
        # Fail primary Q1/Q2; return hit only for broadened Q3.
        if len(seen_queries) <= 2:
            return []
        return [
            ExternalLiteratureRef(
                doc_id="ext_doc_1",
                block_id="blk_1",
                page_no=3,
                excerpt="Epoxy hygrothermal aging affects glass transition temperature Tg retention.",
            )
        ]

    res = advise_next_experiment(
        snap,
        user_q,
        literature_search_fn=_search,
        synthesize_fn=None,
    )
    assert len(seen_queries) == 3
    q3 = seen_queries[2]
    assert q3 == _build_broadened_fallback_query(snap, user_q)
    assert "epoxy" in q3.lower()
    assert "glass transition temperature" in q3.lower()
    assert "aging" in q3.lower()
    assert len(res.literature_refs) == 1
    assert res.literature_refs[0].doc_id == "ext_doc_1"

    # When primary query already hits refs, broadened Q3 must NOT run.
    calls_hit: list[str] = []

    def _search_hit(q: str) -> list[ExternalLiteratureRef]:
        calls_hit.append(q)
        return [
            ExternalLiteratureRef(doc_id="ext_hit", block_id="b1", page_no=1, excerpt="ok")
        ]

    res_hit = advise_next_experiment(
        snap,
        user_q,
        literature_search_fn=_search_hit,
        synthesize_fn=None,
    )
    assert len(calls_hit) == 2
    assert len(res_hit.literature_refs) == 1
