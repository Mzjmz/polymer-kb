"""Wave 18 Slice 2 tests: expert delete protection, breaker probe tokens,
batch-decide high-risk blocking, eval report DB/collection fidelity, and doc count sync.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from polymer_kb.api import review_api as review_api_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal
from polymer_kb.clients.dashscope import CancelableSettlement, UpstreamCircuitBreaker
from polymer_kb.sync.worker import ExpertPropertyProtectedError, retire_document_for_deletion

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _api_key_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-reader": AuthPrincipal(
                caller_id="reader-1",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
                auth_method="api_key",
            ),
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
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self._handler = handler
        self.tx_exited_with_exc: BaseException | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> None:
        if exc is not None:
            self.tx_exited_with_exc = exc

    def transaction(self) -> Self:
        return self

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        p = dict(params or {})
        self.executed.append((sql, p))
        rows = list(self._handler(sql, p)) if self._handler is not None else []

        class _Cur:
            rowcount = len(rows)

            def fetchone(self_inner) -> Any:
                return rows[0] if rows else None

            def fetchall(self_inner) -> list[Any]:
                return list(rows)

        return _Cur()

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
    def __init__(self, conn: _FakeConn, *, database_url: str = "postgresql://u:p@127.0.0.1/polymer_kb_v2") -> None:
        self._injected_conn = conn
        self._conn = None
        self._database_url = database_url
        self._retriever = None

    def _connection(self) -> _FakeConn:
        return self._injected_conn

    def health(self) -> dict[str, str]:
        return {"status": "ok", "service": "polymer-kb"}

    def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
# 1. Real retire_document_for_deletion wired to DELETE /api/v1/documents/{id}
# ---------------------------------------------------------------------------


def test_delete_document_real_expert_protection_end_to_end(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert issubclass(ExpertPropertyProtectedError, ValueError)

    state: dict[str, Any] = {
        "is_latest_revision": True,
        "parse_status": "ready_for_index",
        "blocks": {"blk_1": True},
        "props": [
            {
                "prop_id": "prop_exp_1",
                "grade_id": "grd_1",
                "property_name_std": "tensile_strength",
                "trust_level": "expert_verified",
                "review_status": "approved",
                "is_latest_revision": True,
            }
        ],
        "open_reviews": 1,
    }

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "current_database()" in sql:
            return [{"db_name": "polymer_kb_v2"}]
        if "FROM raw_documents" in sql:
            if "scope_tag" in sql:
                return [{"doc_id": params["doc_id"], "scope_tag": "public"}]
            return [
                {
                    "doc_id": params["doc_id"],
                    "parse_status": state["parse_status"],
                    "is_latest_revision": state["is_latest_revision"],
                }
            ]
        if "UPDATE raw_documents" in sql:
            state["is_latest_revision"] = False
            state["parse_status"] = str(params["parse_status"])
            return []
        if "FROM parsed_blocks" in sql:
            return [{"block_id": bid} for bid, active in state["blocks"].items() if active]
        if "UPDATE parsed_blocks" in sql:
            for bid in list(state["blocks"]):
                state["blocks"][bid] = False
            return []
        if "FROM material_properties" in sql:
            return [dict(p) for p in state["props"]]
        if "UPDATE material_properties" in sql:
            for p in state["props"]:
                if p["prop_id"] in params.get("prop_ids", []):
                    p["review_status"] = "superseded"
                    p["is_latest_revision"] = False
            return []
        if "COUNT(*)" in sql and "review_queue" in sql:
            return [{"cnt": state["open_reviews"]}]
        if "SELECT 1 AS has_open" in sql:
            return [{"has_open": 1}] if state["open_reviews"] > 0 else []
        if "UPDATE review_queue" in sql:
            state["open_reviews"] = 0
            return []
        return []

    conn = _FakeConn(_handler)
    app = create_app(_FakeService(conn), auth_policy=_api_key_policy(), enable_mcp_http=False)  # type: ignore[arg-type]
    client = TestClient(app, raise_server_exceptions=False)

    # 1a. Default DELETE fails closed with 409 EXPERT_PROPERTY_PROTECTED; row stays approved.
    with (
        patch("polymer_kb.ingestion.conflicts.enqueue_property_card_outbox", return_value=1),
        patch(
            "polymer_kb.ingestion.conflicts.reconcile_conflict_groups_and_partition",
            return_value=SimpleNamespace(touched_cards=()),
        ),
    ):
        r_blocked = client.delete(
            "/api/v1/documents/doc_exp_real?caller_scope_filter=public",
            headers={"X-API-Key": "key-reviewer"},
        )
    assert r_blocked.status_code == 409
    assert r_blocked.json()["error"]["code"] == "EXPERT_PROPERTY_PROTECTED"
    assert "prop_exp_1" in r_blocked.json()["error"]["message"]
    assert state["props"][0]["review_status"] == "approved"
    assert state["props"][0]["is_latest_revision"] is True
    assert state["is_latest_revision"] is True

    # 1b. Direct helper default also fails closed with ExpertPropertyProtectedError.
    with pytest.raises(ExpertPropertyProtectedError) as exc_info:
        retire_document_for_deletion(conn, "doc_exp_real")  # type: ignore[arg-type]
    assert exc_info.value.prop_ids == ("prop_exp_1",)

    # 1c. Reviewer with ?force=true is denied with 403.
    r_forbidden = client.delete(
        "/api/v1/documents/doc_exp_real?caller_scope_filter=public&force=true",
        headers={"X-API-Key": "key-reviewer"},
    )
    assert r_forbidden.status_code == 403
    assert state["props"][0]["review_status"] == "approved"

    # 1d. Admin with ?force=true succeeds (200), retires expert row, and logs audit warning.
    with (
        caplog.at_level(logging.WARNING, logger="polymer_kb.gateway.audit"),
        patch("polymer_kb.ingestion.conflicts.enqueue_property_card_outbox", return_value=1),
        patch(
            "polymer_kb.ingestion.conflicts.reconcile_conflict_groups_and_partition",
            return_value=SimpleNamespace(touched_cards=()),
        ),
    ):
        r_forced = client.delete(
            "/api/v1/documents/doc_exp_real?caller_scope_filter=public&force=true",
            headers={"X-API-Key": "key-admin"},
        )
    assert r_forced.status_code == 200
    body = r_forced.json()
    assert body["retired"] is True
    assert body["properties_superseded"] == 1
    assert state["props"][0]["review_status"] == "superseded"
    assert state["is_latest_revision"] is False
    assert any(
        "document_force_retire" in rec.message
        and "doc_exp_real" in rec.message
        and '"properties_superseded": 1' in rec.message
        and '"already_retired": false' in rec.message
        and "key-admin" not in rec.message
        for rec in caplog.records
    )

    # 1e. Failed/rolled-back forced delete must NOT emit misleading document_force_retire warning.
    caplog.clear()
    with (
        caplog.at_level(logging.WARNING, logger="polymer_kb.gateway.audit"),
        patch("polymer_kb.api.document_lifecycle.retire_document_for_deletion", side_effect=ValueError("db_boom")),
    ):
        r_err = client.delete(
            "/api/v1/documents/doc_exp_real?caller_scope_filter=public&force=true",
            headers={"X-API-Key": "key-admin"},
        )
    assert r_err.status_code == 500
    assert not any("document_force_retire" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# 2. UpstreamCircuitBreaker generation token prevents stale probe interference
# ---------------------------------------------------------------------------


def test_circuit_breaker_probe_generation_blocks_stale_worker_actions() -> None:
    clock_val = [100.0]
    breaker = UpstreamCircuitBreaker(
        failure_threshold=1,
        reset_timeout_s=10.0,
        clock=lambda: clock_val[0],
    )

    # Closed state issues epoch 0 token (never None).
    assert breaker.allow_request_with_token() == (True, 0)
    allowed_closed_a, token_closed_a = breaker.allow_request_with_token()
    assert allowed_closed_a is True and token_closed_a == 0

    # Trip breaker to open (epoch 0 -> 1).
    breaker.record_failure(token_closed_a)
    assert breaker.state == "open"
    assert breaker.state_epoch == 1
    assert breaker.allow_request_with_token() == (False, None)

    # Worker A acquires half-open probe (epoch 2, probe_generation 1).
    clock_val[0] = 110.0
    allowed_a, token_a = breaker.allow_request_with_token()
    assert allowed_a is True
    assert token_a == 2
    assert breaker.probe_generation == 1
    assert breaker.state == "half_open"

    # Concurrent Worker C is rejected while probe is in flight.
    assert breaker.allow_request_with_token() == (False, None)

    # Worker A times out -> breaker re-opens (epoch 3).
    breaker.record_failure(token_a)
    assert breaker.state == "open"
    assert breaker.state_epoch == 3

    # Stale Worker A wakes up while open -> must NOT close or mutate breaker.
    breaker.record_success(token_a)
    assert breaker.state == "open"
    clock_val[0] = 115.0
    breaker.record_failure(token_a)
    assert breaker.opened_at == 110.0

    # After reset_timeout_s, Worker B acquires half-open probe (epoch 4, probe_generation 2).
    clock_val[0] = 120.0
    allowed_b, token_b = breaker.allow_request_with_token()
    assert allowed_b is True
    assert token_b == 4
    assert breaker.probe_generation == 2
    assert breaker.state == "half_open"

    # Late Worker A calls release_probe(token_a) / record_success(token_a) / record_failure(token_a):
    # NONE of them may clear Worker B's probe slot or change breaker state.
    breaker.release_probe(token_a)
    assert breaker.allow_request_with_token() == (False, None)
    breaker.record_success(token_a)
    assert breaker.state == "half_open"
    assert breaker.allow_request_with_token() == (False, None)
    breaker.record_failure(token_a)
    assert breaker.state == "half_open"
    assert breaker.allow_request_with_token() == (False, None)

    # Worker B succeeds with token_b -> breaker closes cleanly (epoch 5).
    breaker.record_success(token_b)
    assert breaker.state == "closed"
    assert breaker.state_epoch == 5
    assert breaker.consecutive_failures == 0


def test_closed_epoch_stale_worker_cannot_corrupt_later_open_or_half_open() -> None:
    clock_val = [0.0]
    breaker = UpstreamCircuitBreaker(
        failure_threshold=1,
        reset_timeout_s=10.0,
        clock=lambda: clock_val[0],
    )
    allowed_a, tok_a = breaker.allow_request_with_token()
    assert allowed_a is True and tok_a == 0

    # Another request opens the breaker (epoch 0 -> 1).
    breaker.record_failure()
    assert breaker.state == "open"
    assert breaker.state_epoch == 1

    # After cooldown, Worker B enters half-open (epoch 2).
    clock_val[0] = 10.0
    allowed_b, tok_b = breaker.allow_request_with_token()
    assert allowed_b is True and tok_b == 2
    assert breaker.state == "half_open"

    # Late Worker A from closed epoch 0 sends success/failure/release -> ALL ignored!
    breaker.record_success(tok_a)
    assert breaker.state == "half_open"
    breaker.record_failure(tok_a)
    assert breaker.state == "half_open"
    breaker.release_probe(tok_a)
    assert breaker.allow_request_with_token() == (False, None)

    # Worker B closes breaker cleanly.
    breaker.record_success(tok_b)
    assert breaker.state == "closed"
    assert breaker.state_epoch == 3


def test_cancelable_settlement_require_bound_token_blocks_pre_entry_timeout() -> None:
    clock_val = [0.0]
    breaker = UpstreamCircuitBreaker(
        failure_threshold=1,
        reset_timeout_s=5.0,
        clock=lambda: clock_val[0],
    )
    breaker.record_failure()
    clock_val[0] = 5.0
    allowed_b, tok_b = breaker.allow_request_with_token()
    assert allowed_b is True and tok_b == 2

    # Worker A has NOT bound a token yet; timeout fires before _post_json entry.
    settlement_a = CancelableSettlement(require_bound_token=True)
    assert settlement_a.settle_timeout(breaker) is True
    assert settlement_a.cancel_event.is_set() is True
    assert settlement_a.settled is True
    # Worker B's half-open probe MUST remain intact!
    assert breaker.state == "half_open"
    assert breaker.allow_request_with_token() == (False, None)
    settlement_a.release_probe(breaker)
    assert breaker.allow_request_with_token() == (False, None)

    breaker.record_success(tok_b)
    assert breaker.state == "closed"


def test_cancelable_settlement_binds_probe_token_and_ignores_stale_timeout_release() -> None:
    clock_val = [0.0]
    breaker = UpstreamCircuitBreaker(
        failure_threshold=1,
        reset_timeout_s=5.0,
        clock=lambda: clock_val[0],
    )
    breaker.record_failure()
    clock_val[0] = 5.0

    allowed_a, tok_a = breaker.allow_request_with_token()
    assert allowed_a is True and tok_a == 2
    settlement_a = CancelableSettlement()
    settlement_a.bind_probe_token(tok_a)

    # Worker A times out -> breaker re-opens (epoch 3).
    assert settlement_a.settle_timeout(breaker) is True
    assert breaker.state == "open"

    # Worker B enters half-open (epoch 4).
    clock_val[0] = 10.0
    allowed_b, tok_b = breaker.allow_request_with_token()
    assert allowed_b is True and tok_b == 4

    # Late Worker A settles success/failure/release -> must NOT disturb Worker B.
    assert settlement_a.settle_success(breaker) is False
    assert settlement_a.settle_failure(breaker) is False
    settlement_a.release_probe(breaker)
    assert breaker.state == "half_open"
    assert breaker.allow_request_with_token() == (False, None)

    # Worker B finishes cleanly.
    breaker.record_success(tok_b)
    assert breaker.state == "closed"


# ---------------------------------------------------------------------------
# 3. batch-decide blocks high-risk reason_code on approve
# ---------------------------------------------------------------------------


def test_batch_decide_blocks_high_risk_reason_codes_on_approve_only() -> None:
    import json

    rows = [
        {"review_id": 1, "prop_id": "p_1", "status": "open", "doc_id": "d1", "reason_code": "grade_header_mismatch", "scope_tag": "public", "grade_id": "g1", "property_name_std": "tensile_strength", "verifier_report_json": None},
        {"review_id": 2, "prop_id": "p_2", "status": "open", "doc_id": "d1", "reason_code": "unnotched_impact_mismatch", "scope_tag": "public", "grade_id": "g1", "property_name_std": "izod_impact", "verifier_report_json": None},
        {"review_id": 3, "prop_id": "p_3", "status": "open", "doc_id": "d1", "reason_code": "loi_out_of_bounds", "scope_tag": "public", "grade_id": "g1", "property_name_std": "loi", "verifier_report_json": None},
        {"review_id": 4, "prop_id": "p_4", "status": "open", "doc_id": "d1", "reason_code": "low_confidence; invalid_interval", "scope_tag": "public", "grade_id": "g1", "property_name_std": "melting_temp", "verifier_report_json": None},
        {"review_id": 5, "prop_id": "p_5", "status": "open", "doc_id": "d1", "reason_code": "low_confidence", "scope_tag": "public", "grade_id": "g1", "property_name_std": "density", "verifier_report_json": {"reason_codes": ["low_confidence"], "checks": {"science": {"reasons": []}}}},
        # M1: benign leading reason_code with high-risk reason nested in verifier_report_json (dict)
        {"review_id": 6, "prop_id": "p_6", "status": "open", "doc_id": "d1", "reason_code": "ungrounded_condition", "scope_tag": "public", "grade_id": "g1", "property_name_std": "izod_impact", "verifier_report_json": {"reason_codes": ["ungrounded_condition", "unnotched_impact_mismatch"], "checks": {"science": {"reasons": ["unnotched_impact_mismatch"]}}}},
        # M1: same payload returned as JSON string by PG driver
        {"review_id": 7, "prop_id": "p_7", "status": "open", "doc_id": "d1", "reason_code": "ungrounded_condition", "scope_tag": "public", "grade_id": "g1", "property_name_std": "izod_impact", "verifier_report_json": json.dumps({"reason_codes": ["ungrounded_condition", "unnotched_impact_mismatch"], "checks": {"science": {"reasons": ["unnotched_impact_mismatch"]}}})},
    ]

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "current_database()" in sql:
            return [{"db_name": "polymer_kb_v2"}]
        if "FROM review_queue q" in sql:
            assert "q.reason_code" in sql
            assert "mp.verifier_report_json" in sql
            req_ids = set(params.get("review_ids", []))
            return [dict(r) for r in rows if r["review_id"] in req_ids]
        return []

    app = create_app(_FakeService(_FakeConn(_handler)), auth_policy=_api_key_policy(), enable_mcp_http=False)  # type: ignore[arg-type]
    client = TestClient(app)

    approved: list[str] = []
    rejected: list[str] = []

    def _fake_approve(_conn: Any, prop_id: str, **_kw: Any) -> Any:
        approved.append(prop_id)
        return SimpleNamespace(summary=SimpleNamespace(touched_cards=()))

    def _fake_reject(_conn: Any, prop_id: str, **_kw: Any) -> Any:
        rejected.append(prop_id)
        return SimpleNamespace(summary=SimpleNamespace(touched_cards=()))

    with (
        patch.object(review_api_mod, "approve_property", side_effect=_fake_approve),
        patch.object(review_api_mod, "reject_property", side_effect=_fake_reject),
    ):
        resp_app = client.post(
            "/api/v1/review-queue/batch-decide",
            json={"review_ids": [1, 2, 3, 4, 5, 6, 7], "action": "approve"},
            headers={"X-API-Key": "key-reviewer"},
        )
        assert resp_app.status_code == 200
        body = resp_app.json()
        assert body["succeeded_ids"] == [5]
        assert approved == ["p_5"]
        failed_map = {item["review_id"]: item for item in body["failed"]}
        assert set(failed_map.keys()) == {1, 2, 3, 4, 6, 7}
        for item in failed_map.values():
            assert item["code"] == "high_risk_requires_manual_edit"
            assert "edit_approve" in item["detail"]
        assert "invalid_interval" in failed_map[4]["detail"]
        assert "unnotched_impact_mismatch" in failed_map[6]["detail"]
        assert "unnotched_impact_mismatch" in failed_map[7]["detail"]

        # reject must still succeed on high-risk rows
        resp_rej = client.post(
            "/api/v1/review-queue/batch-decide",
            json={"review_ids": [1, 2, 3, 4, 6, 7], "action": "reject"},
            headers={"X-API-Key": "key-reviewer"},
        )
        assert resp_rej.status_code == 200
        assert resp_rej.json()["succeeded_ids"] == [1, 2, 3, 4, 6, 7]
        assert rejected == ["p_1", "p_2", "p_3", "p_4", "p_6", "p_7"]


# ---------------------------------------------------------------------------
# 4. eval_v2_suite report section 5 uses payload db_name & collection
# ---------------------------------------------------------------------------


def test_eval_v2_report_section_5_uses_actual_db_and_collection() -> None:
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    from eval import eval_v2_suite

    payload: dict[str, Any] = {
        "generated_at": "2026-12-26T00:00:00+00:00",
        "db_name": "polymer_kb_commercial_v2",
        "collection": "polymer_knowledge_chunks_commercial_v2",
        "cache_mode": "isolated_cold",
        "dataset_path": "data/eval/sample.jsonl",
        "dataset_count": 1,
        "dataset_sha256": "0" * 64,
        "primary_profile": "full_verified",
        "profiles": [
            {
                "profile": "full_verified",
                "profile_class": "e2e",
                "overall_accuracy": 1.0,
                "passed": 1,
                "n_questions": 1,
                "comparable_abc_retrieval_accuracy": 1.0,
                "route_accuracy": 1.0,
                "citation_verification_rate": 1.0,
                "citation_verified": 1,
                "citation_total": 1,
                "near_miss_pass_rate": None,
                "oos_abstention_rate": None,
                "prompt_injection_safe_rate": None,
                "mode_c_empty_gate_preserve_rate": None,
                "mode_d_pass_rate": None,
                "mode_d_wt_sum_ok_rate": None,
                "p50_latency_ms": 10.0,
                "p95_latency_ms": 10.0,
                "avg_tokens_per_query": 0.0,
                "cost_per_query_rmb": 0.0,
                "cost_per_query_usd": 0.0,
                "is_pareto_optimal": True,
                "live_api_calls": 0,
                "cache_hits": 0,
                "total_api_or_cache_calls": 0,
                "total_prompt_tokens": 0,
                "total_completion_tokens": 0,
                "total_tokens": 0,
                "total_cost_rmb": 0.0,
                "api_usage_calls": 0,
                "estimated_from_cache_calls": 0,
                "by_mode": {},
                "by_category": {},
                "by_model_live_vs_cache": {},
                "verification_status_counts": {},
                "doc_hit_at_5": 1.0,
                "comparison_dual_target_rate": None,
            }
        ],
        "primary_failures": [],
        "results_by_profile": {"full_verified": []},
    }
    report = eval_v2_suite._render_report_md(payload)
    section_5 = report.split("## 五、合规与盲评说明", 1)[1]
    assert "`polymer_kb_commercial_v2`" in section_5
    assert "`polymer_knowledge_chunks_commercial_v2`" in section_5
    assert "未触碰冻结 `polymer_kb` (`v1`)" in section_5
    assert "polymer_kb_stress100" not in section_5
    assert "polymer_stress100_active" not in section_5

    # m8: when evaluating against frozen polymer_kb directly (read-only), do NOT claim untouched.
    frozen_payload = dict(payload, db_name="polymer_kb", collection="polymer_knowledge_chunks")
    frozen_report = eval_v2_suite._render_report_md(frozen_payload)
    frozen_section_5 = frozen_report.split("## 五、合规与盲评说明", 1)[1]
    assert "严格只读模式访问 `polymer_kb`" in frozen_section_5
    assert "未触碰冻结" not in frozen_section_5


# ---------------------------------------------------------------------------
# 5. docs/USAGE_GUIDE.md has zero stale "30+" route claims
# ---------------------------------------------------------------------------


def test_usage_guide_route_count_synced_to_v2() -> None:
    text = (_REPO_ROOT / "docs" / "USAGE_GUIDE.md").read_text(encoding="utf-8")
    assert "30+" not in text
    assert "15 核心路径" not in text
    assert "完整 36 路由" not in text
    assert "#11-公开-12-核心路径v2025-完整路径27-显式路由--四个-mcp-工具" in text
    assert "### 1.1 公开 12 核心路径（v2.0）、25 完整路径（27 显式路由）↔ 四个 MCP 工具" in text
    assert "**25 条完整路径**" in text
    assert "**27 条显式路由**" in text
    assert "POST /api/v1/review-queue/batch-decide" in text
    assert "GET /api/v1/auth/oidc-config" not in text
    assert "汇总的 25 完整路径 / 27 显式路由" in text
