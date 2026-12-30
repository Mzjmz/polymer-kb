"""Offline tests for Wave 7C.3 review queue and reviewer decision APIs."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import polymer_kb.api._helpers as helpers_mod
import polymer_kb.api.review_api as review_api_mod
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
from polymer_kb.api.review_api import create_review_router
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
        create_review_router(
            service,
            policy_provider=policy_provider,
            require_authenticated=_require_authenticated,
            enforce_scope=_enforce_scope,
            ui_db_name=ui_db_name,
        )
    )
    return app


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


def test_review_routes_excluded_from_openapi() -> None:
    app = _build_app(service=_FakeService(conn=_FakeConn()))
    schema = app.openapi()
    paths = set(schema.get("paths", {}).keys())
    for hidden in (
        "/api/v1/review/queue",
        "/api/v1/review/{review_id}/decision",
    ):
        assert hidden not in paths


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
        review_api_mod, "approve_property", return_value=_make_action_result(prop_id="prp_7")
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
        review_api_mod, "edit_approve_property", return_value=_make_action_result(prop_id="prp_7")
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
        review_api_mod,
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
        review_api_mod,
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
        review_api_mod,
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
# End-to-end create_app() wiring
# ---------------------------------------------------------------------------


def test_create_app_mounts_review_routes_without_polluting_openapi() -> None:
    from polymer_kb.api.app import create_app
    from polymer_kb.api.service import PolymerKBService

    conn = _FakeConn()
    app = create_app(
        PolymerKBService(conn=conn),
        auth_policy=_make_auth_policy(),
        enable_mcp_http=False,
    )
    with TestClient(app) as client:
        # 1) OpenAPI keeps exact 12 core REST paths (review routes stay include_in_schema=False)
        schema_json = client.get(
            "/openapi.json",
            headers={"X-API-Key": "key-pub-reader"},
        ).json()
        assert schema_json["info"]["version"] == "2.0.0"
        schema_paths = set(schema_json["paths"])
        assert len(schema_paths) == 12
        for hidden_path in (
            "/api/v1/review/queue",
            "/api/v1/review/{review_id}/decision",
        ):
            assert hidden_path not in schema_paths

        # 2) Cross-scope review queue blocked by middleware on create_app
        rev_forbid = client.get(
            "/api/v1/review/queue?caller_scope_filter=project:secret",
            headers={"X-API-Key": "key-pub-reader"},
        )
        assert rev_forbid.status_code == 403


# ---------------------------------------------------------------------------
# W7C-03 Adversarial Review Regression Tests (P0-1, P1-4, P1-10)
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
        with patch.object(review_api_mod, "approve_property") as mock_approve:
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
    with patch.object(review_api_mod, "approve_property") as mock_approve:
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
        review_api_mod, "approve_property", return_value=_make_action_result(prop_id="prp_21")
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
        review_api_mod,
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
        review_api_mod,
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
    fake_settings = SimpleNamespace(
        pg_database="polymer_kb",
        database_url="postgresql://user:pass@localhost:5432/polymer_kb",
    )

    with (
        patch.object(review_api_mod, "get_settings", return_value=fake_settings),
        patch.object(helpers_mod, "get_settings", return_value=fake_settings),
    ):
        resp = client.post(
            "/api/v1/review/1/decision",
            json={"action": "approve", "caller_scope_filter": "public"},
        )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"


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
