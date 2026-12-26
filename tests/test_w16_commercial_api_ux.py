"""Wave 16 Slice 3 tests: cold-start retire sync, idempotent retire, batch review, docs-full."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from polymer_kb.api import lifecycle as lifecycle_mod
from polymer_kb.api import workflows as workflows_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal
from polymer_kb.api.metrics import _normalize_path_group
from polymer_kb.api.middleware import _DOCS_PATHS, _classify_action, _is_rate_limited_path
from polymer_kb.api.schemas import ReviewBatchDecideRequest
from polymer_kb.ingestion.conflicts import ExpertConflictBlockedError
from polymer_kb.sync.worker import retire_document_for_deletion

_EXPECTED_PUBLIC_PATHS = frozenset(
    {
        "/healthz",
        "/readyz",
        "/api/v1/entities/resolve",
        "/api/v1/query/properties",
        "/api/v1/query",
        "/api/v1/answer",
        "/api/v1/search/literature",
        "/api/v1/evidence/{block_id}",
        "/api/v1/documents/{doc_id}/revisions",
        "/api/v1/projects",
        "/api/v1/projects/{project_code}/snapshot",
        "/api/v1/projects/{project_code}/advise",
        "/api/v1/catalog/overview",
        "/api/v1/catalog/documents",
        "/api/v1/catalog/grades",
    }
)


def _api_key_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-reader": AuthPrincipal(
                caller_id="reader-1",
                role="reader",
                allowed_scopes=frozenset({"public", "project:alpha"}),
                authenticated=True,
                auth_method="api_key",
            ),
            "key-reviewer": AuthPrincipal(
                caller_id="reviewer-1",
                role="reviewer",
                allowed_scopes=frozenset({"project:alpha"}),
                authenticated=True,
                auth_method="api_key",
            ),
            "key-reviewer-pub": AuthPrincipal(
                caller_id="reviewer-pub",
                role="reviewer",
                allowed_scopes=frozenset({"public", "project:alpha"}),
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
    def __init__(self, handler=None) -> None:
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self._handler = handler

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def transaction(self) -> Self:
        return self

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        p = dict(params or {})
        self.executed.append((sql, p))
        rows = list(self._handler(sql, p)) if self._handler is not None else []

        class _Cur:
            def fetchone(self_inner) -> Any:
                return rows[0] if rows else None

            def fetchall(self_inner) -> list[Any]:
                return list(rows)

        return _Cur()

    def cursor(self, row_factory=None) -> Any:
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
                self._rows = list(conn._handler(sql, p)) if conn._handler is not None else []

            def fetchone(self) -> Any:
                return self._rows[0] if self._rows else None

            def fetchall(self) -> list[Any]:
                return list(self._rows)

        return _Cursor()


class _LazyRetrieverService:
    def __init__(
        self,
        conn: _FakeConn,
        *,
        database_url: str = "postgresql://u:p@localhost/polymer_kb_v2",
        retriever: Any = None,
    ) -> None:
        self._injected_conn = conn
        self._conn = None
        self._database_url = database_url
        self._retriever = None
        self._next_retriever = retriever
        self.ensure_calls = 0

    def _connection(self) -> _FakeConn:
        return self._injected_conn

    def _ensure_retriever(self) -> Any:
        self.ensure_calls += 1
        self._retriever = self._next_retriever
        return self._retriever

    def health(self) -> dict[str, str]:
        return {"status": "ok", "service": "polymer-kb"}

    def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
# 1. OpenAPI contract & /docs-full auth/CSP
# ---------------------------------------------------------------------------


def test_openapi_public_15_and_docs_full_auth_and_schema() -> None:
    app = create_app(
        _LazyRetrieverService(_FakeConn()),  # type: ignore[arg-type]
        auth_policy=_api_key_policy(),
        enable_mcp_http=False,
    )
    client = TestClient(app)

    pub_resp = client.get("/openapi.json", headers={"X-API-Key": "key-reader"})
    assert pub_resp.status_code == 200
    pub_paths = set(pub_resp.json()["paths"].keys())
    assert len(pub_paths) == 15
    assert pub_paths == _EXPECTED_PUBLIC_PATHS
    assert "/api/v1/review-queue/batch-decide" not in pub_paths
    assert "/docs-full" not in pub_paths

    full_resp = client.get("/openapi-full.json", headers={"X-API-Key": "key-reader"})
    assert full_resp.status_code == 200
    full_paths = set(full_resp.json()["paths"].keys())
    assert "/api/v1/review-queue/batch-decide" in full_paths
    assert "/docs-full" not in full_paths

    # /docs-full must require authentication in api_key mode
    unauth_docs = client.get("/docs-full")
    assert unauth_docs.status_code == 401

    auth_docs = client.get("/docs-full", headers={"X-API-Key": "key-reader"})
    assert auth_docs.status_code == 200
    assert "text/html" in auth_docs.headers["content-type"]
    assert "/openapi-full.json" in auth_docs.text
    assert "Polymer-KB Full Commercial API Docs" in auth_docs.text
    assert "cdn.jsdelivr.net" in auth_docs.headers.get("content-security-policy", "")


def test_middleware_classifications_and_low_cardinality_metrics() -> None:
    assert "/docs-full" in _DOCS_PATHS
    assert _classify_action("GET", "/docs-full") == "docs_full"
    assert _classify_action("POST", "/api/v1/review-queue/batch-decide") == "review_batch_decide"
    assert _is_rate_limited_path("/api/v1/review-queue/batch-decide", "POST") is True
    assert _normalize_path_group("/api/v1/review-queue/batch-decide") == "/api/v1/review-queue/batch-decide"
    assert _normalize_path_group("/docs-full") == "/docs-full"


# ---------------------------------------------------------------------------
# 2. retire_document_for_deletion idempotency & cold-start lazy sync
# ---------------------------------------------------------------------------


def test_retire_document_idempotent_zero_duplicate_outbox() -> None:
    state = {
        "is_latest_revision": True,
        "parse_status": "ready_for_index",
        "blocks": {"blk_1": True},
        "props": [
            {
                "prop_id": "prop_1",
                "grade_id": "grd_1",
                "property_name_std": "tensile_strength",
                "trust_level": "model_extracted",
                "review_status": "auto_approved",
                "is_latest_revision": True,
            }
        ],
        "open_reviews": 1,
    }
    outbox_inserts: list[tuple[str, dict[str, Any]]] = []

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "FROM raw_documents" in sql:
            return [
                {
                    "doc_id": params["doc_id"],
                    "parse_status": state["parse_status"],
                    "is_latest_revision": state["is_latest_revision"],
                }
            ]
        if "UPDATE raw_documents" in sql:
            state["is_latest_revision"] = False
            state["parse_status"] = "failed"
            return []
        if "FROM parsed_blocks" in sql:
            return [{"block_id": bid} for bid, active in state["blocks"].items() if active]
        if "UPDATE parsed_blocks" in sql:
            for bid in list(state["blocks"].keys()):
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
        if "FROM review_queue" in sql and "SELECT 1" in sql:
            return [{"has_open": 1}] if state["open_reviews"] > 0 else []
        if "UPDATE review_queue" in sql:
            state["open_reviews"] = 0
            return []
        if "INSERT INTO milvus_sync_outbox" in sql:
            outbox_inserts.append((sql, dict(params)))
            return []
        return []

    conn = _FakeConn(_handler)
    with (
        patch("polymer_kb.ingestion.conflicts.enqueue_property_card_outbox", return_value=1) as m_card,
        patch(
            "polymer_kb.ingestion.conflicts.reconcile_conflict_groups_and_partition",
            return_value=SimpleNamespace(touched_cards=()),
        ),
    ):
        first = retire_document_for_deletion(conn, "doc_idem")  # type: ignore[arg-type]
        assert first["already_retired"] is False
        assert first["retired_blocks"] == 1
        assert first["superseded_properties"] == 1
        assert first["deleted_parsed_chunk_events"] == 1
        assert first["deleted_property_card_events"] == 1
        assert m_card.call_count == 1
        assert len(outbox_inserts) == 1

        # Second call sees fully retired state -> idempotent zero-enqueue return
        outbox_inserts.clear()
        m_card.reset_mock()
        second = retire_document_for_deletion(conn, "doc_idem")  # type: ignore[arg-type]
        assert second["already_retired"] is True
        assert second["retired_blocks"] == 0
        assert second["superseded_properties"] == 0
        assert second["deleted_parsed_chunk_events"] == 0
        assert second["deleted_property_card_events"] == 0
        assert second["touched_peer_cards"] == []
        assert m_card.call_count == 0
        assert outbox_inserts == []


def test_delete_document_sync_true_lazy_initializes_retriever() -> None:
    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "SELECT current_database()" in sql:
            return [{"db_name": "polymer_kb_v2"}]
        if "FROM raw_documents" in sql:
            return [{"doc_id": "doc_cold", "scope_tag": "public"}]
        if "SELECT COUNT(*)" in sql:
            return [{"cnt": 0}]
        return []

    fake_retriever = SimpleNamespace(
        index_store=object(),
        embed_fn=lambda texts: [[0.0] * 4 for _ in texts],
        database_url="postgresql://u:p@localhost/polymer_kb_v2",
    )
    service = _LazyRetrieverService(_FakeConn(_handler), retriever=fake_retriever)
    app = create_app(service, auth_policy=_api_key_policy(), enable_mcp_http=False)  # type: ignore[arg-type]
    client = TestClient(app)

    fake_worker = MagicMock()
    fake_worker.drain.return_value = SimpleNamespace(
        deleted_parsed_chunks=2,
        deleted_property_cards=1,
        upserted_property_cards=0,
    )
    retire_result = {
        "doc_id": "doc_cold",
        "already_retired": False,
        "retired_blocks": 2,
        "superseded_properties": 1,
        "deleted_parsed_chunk_events": 2,
        "deleted_property_card_events": 1,
        "touched_peer_cards": [],
    }
    with (
        patch.object(lifecycle_mod, "retire_document_for_deletion", return_value=retire_result),
        patch("polymer_kb.sync.worker.MilvusSyncWorker", return_value=fake_worker),
    ):
        resp = client.delete(
            "/api/v1/documents/doc_cold?caller_scope_filter=public&sync=true",
            headers={"X-API-Key": "key-reviewer-pub"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert service.ensure_calls == 1
    assert body["already_retired"] is False
    assert body["synced_chunks"] == 3
    assert body["warnings"] == []
    fake_worker.drain.assert_called_once_with(doc_ids=["doc_cold"])


# ---------------------------------------------------------------------------
# 3. POST /api/v1/review-queue/batch-decide
# ---------------------------------------------------------------------------


def test_batch_decide_request_validation_and_dedupe() -> None:
    req = ReviewBatchDecideRequest(review_ids=[5, 2, 5, 3, 2], action="approve")
    assert req.review_ids == [5, 2, 3]

    with pytest.raises(ValidationError):
        ReviewBatchDecideRequest(review_ids=[], action="approve")

    with pytest.raises(ValidationError):
        ReviewBatchDecideRequest(review_ids=list(range(1, 202)), action="approve")

    with pytest.raises(ValidationError):
        ReviewBatchDecideRequest(review_ids=[0], action="approve")


def test_batch_decide_rbac_frozen_v1_scope_isolation_and_sync(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_name = "polymer_kb_v2"
    dismissed_ids: list[int] = []
    approved_props: list[str] = []

    rows = [
        # In-scope open linked to prop -> approve succeeds
        {"review_id": 10, "prop_id": "p_10", "status": "open", "doc_id": "doc_a", "scope_tag": "project:alpha", "grade_id": "g1", "property_name_std": "tensile_strength"},
        # Out-of-scope open -> forbidden_scope (no content leak, no write)
        {"review_id": 20, "prop_id": "secret_prop_20", "status": "open", "doc_id": "secret_doc", "scope_tag": "project:beta", "grade_id": "g2", "property_name_std": "hd_temp"},
        # Already closed -> skipped_ids
        {"review_id": 30, "prop_id": "p_30", "status": "resolved", "doc_id": "doc_a", "scope_tag": "project:alpha", "grade_id": "g1", "property_name_std": "impact"},
        # In-scope open without prop -> no_linked_property on approve, succeeds on dismiss
        {"review_id": 40, "prop_id": None, "status": "open", "doc_id": "doc_a", "scope_tag": "project:alpha", "grade_id": None, "property_name_std": None},
        # In-scope open conflicting expert -> expert_conflict_blocked
        {"review_id": 50, "prop_id": "p_50", "status": "open", "doc_id": "doc_b", "scope_tag": "project:alpha", "grade_id": "g1", "property_name_std": "tensile_strength"},
    ]

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "SELECT current_database()" in sql:
            return [{"db_name": db_name}]
        if "FROM review_queue q" in sql:
            req_ids = set(params.get("review_ids", []))
            allowed_exact = set(params.get("allowed_exact_scopes", []))
            assert "rd.scope_tag = ANY(%(allowed_exact_scopes)s)" in sql
            return [
                dict(r)
                for r in rows
                if r["review_id"] in req_ids and r["scope_tag"] in allowed_exact
            ]
        if "UPDATE review_queue" in sql:
            dismissed_ids.append(int(params["review_id"]))
            return []
        return []

    fake_retriever = SimpleNamespace(
        index_store=object(),
        embed_fn=lambda texts: [[0.0] * 4 for _ in texts],
        database_url="postgresql://u:p@localhost/polymer_kb_v2",
    )
    service = _LazyRetrieverService(_FakeConn(_handler), retriever=fake_retriever)
    app = create_app(service, auth_policy=_api_key_policy(), enable_mcp_http=False)  # type: ignore[arg-type]
    client = TestClient(app)

    # Reader -> 403
    r_reader = client.post(
        "/api/v1/review-queue/batch-decide",
        json={"review_ids": [10], "action": "approve"},
        headers={"X-API-Key": "key-reader"},
    )
    assert r_reader.status_code == 403

    # Reviewer cannot override frozen v1 -> 403
    r_rev_v1 = client.post(
        "/api/v1/review-queue/batch-decide",
        json={"review_ids": [10], "action": "approve", "allow_v1_write": True},
        headers={"X-API-Key": "key-reviewer"},
    )
    assert r_rev_v1.status_code == 403

    # Frozen v1 DB blocks write without allow_v1_write=True -> 409
    db_name = "polymer_kb"
    r_frozen = client.post(
        "/api/v1/review-queue/batch-decide",
        json={"review_ids": [10], "action": "approve", "allow_v1_write": False},
        headers={"X-API-Key": "key-reviewer"},
    )
    assert r_frozen.status_code == 409
    db_name = "polymer_kb_v2"

    def _fake_approve(_conn: Any, prop_id: str, **_kwargs: Any) -> Any:
        if prop_id == "p_50":
            raise ExpertConflictBlockedError(["foreign_secret_prop"])
        approved_props.append(prop_id)
        return SimpleNamespace(
            summary=SimpleNamespace(touched_cards=(("g1", "doc_a"), ("g1", "doc_peer"))),
            as_dict=lambda: {"prop_id": prop_id},
        )

    fake_worker = MagicMock()

    def _fake_drain(*, doc_ids: list[str]) -> Any:
        if doc_ids == ["doc_peer"]:
            return SimpleNamespace(failed_chunks=5, errors=[])
        return SimpleNamespace(failed_chunks=0, errors=[])

    fake_worker.drain.side_effect = _fake_drain

    with (
        caplog.at_level(logging.INFO, logger="polymer_kb.gateway.audit"),
        patch.object(workflows_mod, "approve_property", side_effect=_fake_approve),
        patch("polymer_kb.sync.worker.MilvusSyncWorker", return_value=fake_worker),
    ):
        resp = client.post(
            "/api/v1/review-queue/batch-decide",
            json={
                "review_ids": [10, 20, 30, 40, 50, 999, 10],
                "action": "approve",
                "note": "batch checked",
                "reviewer_id": "rev_bob",
                "sync": True,
            },
            headers={"X-API-Key": "key-reviewer"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["action"] == "approve"
    assert body["requested_count"] == 6
    assert body["succeeded_ids"] == [10]
    assert body["skipped_ids"] == [30]
    # doc_a synced cleanly (failed_chunks=0), doc_peer had failed_chunks=5 -> synced_docs=1
    assert body["synced_docs"] == 1
    assert any("sync_failed_chunks:doc_peer:5" in w for w in body["warnings"])
    assert approved_props == ["p_10"]
    assert "secret_prop_20" not in resp.text
    assert "secret_doc" not in resp.text
    assert "foreign_secret_prop" not in resp.text

    failed_by_id = {item["review_id"]: item["code"] for item in body["failed"]}
    assert failed_by_id == {
        20: "not_found_or_out_of_scope",
        40: "no_linked_property",
        50: "expert_conflict_blocked",
        999: "not_found_or_out_of_scope",
    }
    assert [c.kwargs["doc_ids"] for c in fake_worker.drain.call_args_list] == [
        ["doc_a"],
        ["doc_peer"],
    ]
    assert any("review_batch_decide" in rec.message for rec in caplog.records)

    # Dismiss batch
    resp_d = client.post(
        "/api/v1/review-queue/batch-decide",
        json={"review_ids": [10, 40, 20], "action": "dismiss", "note": "close"},
        headers={"X-API-Key": "key-reviewer"},
    )
    assert resp_d.status_code == 200
    d_body = resp_d.json()
    assert d_body["succeeded_ids"] == [40]
    assert dismissed_ids == [40]
    d_failed = {item["review_id"]: item["code"] for item in d_body["failed"]}
    assert d_failed == {10: "use_reject_for_property", 20: "not_found_or_out_of_scope"}

    # Reject batch (reuses reject_property + post-commit sync)
    rejected_props: list[str] = []

    def _fake_reject(_conn: Any, prop_id: str, **_kwargs: Any) -> Any:
        rejected_props.append(prop_id)
        return SimpleNamespace(
            summary=SimpleNamespace(touched_cards=()),
            as_dict=lambda: {"prop_id": prop_id},
        )

    fake_worker.drain.reset_mock()
    fake_worker.drain.side_effect = None
    fake_worker.drain.return_value = SimpleNamespace(failed_chunks=0, errors=[])
    with (
        patch.object(workflows_mod, "reject_property", side_effect=_fake_reject),
        patch("polymer_kb.sync.worker.MilvusSyncWorker", return_value=fake_worker),
    ):
        resp_r = client.post(
            "/api/v1/review-queue/batch-decide",
            json={
                "review_ids": [10, 20, 30, 40, 999],
                "action": "reject",
                "note": "batch reject",
                "sync": True,
            },
            headers={"X-API-Key": "key-reviewer"},
        )
    assert resp_r.status_code == 200
    r_body = resp_r.json()
    assert r_body["action"] == "reject"
    assert r_body["succeeded_ids"] == [10]
    assert r_body["skipped_ids"] == [30]
    assert r_body["synced_docs"] == 1
    assert rejected_props == ["p_10"]
    r_failed = {item["review_id"]: item["code"] for item in r_body["failed"]}
    assert r_failed == {
        20: "not_found_or_out_of_scope",
        40: "no_linked_property",
        999: "not_found_or_out_of_scope",
    }
    fake_worker.drain.assert_called_once_with(doc_ids=["doc_a"])


def test_retire_preserves_historical_rejected_and_handles_historical_approved() -> None:
    state = {
        "is_latest_revision": True,
        "parse_status": "ready_for_index",
        "props": [
            {
                "prop_id": "p_hist_rej",
                "grade_id": "g1",
                "property_name_std": "tensile_strength",
                "trust_level": "model_extracted",
                "review_status": "rejected",
                "is_latest_revision": False,
            },
            {
                "prop_id": "p_hist_app",
                "grade_id": "g1",
                "property_name_std": "tensile_modulus",
                "trust_level": "expert_verified",
                "review_status": "approved",
                "is_latest_revision": False,
            },
        ],
    }

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "FROM raw_documents" in sql:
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
            return []
        if "FROM material_properties" in sql:
            return [dict(p) for p in state["props"]]
        if "UPDATE material_properties" in sql:
            for p in state["props"]:
                if p["prop_id"] in params.get("prop_ids", []):
                    p["review_status"] = "superseded"
            return []
        return []

    conn = _FakeConn(_handler)
    with patch("polymer_kb.ingestion.conflicts.enqueue_property_card_outbox", return_value=1) as m_card:
        first = retire_document_for_deletion(
            conn, "doc_hist", force_supersede_expert=False  # type: ignore[arg-type]
        )
        assert first["already_retired"] is False
        assert first["superseded_properties"] == 0
        assert state["props"][0]["review_status"] == "rejected"
        assert state["props"][1]["review_status"] == "approved"

        m_card.reset_mock()
        second = retire_document_for_deletion(
            conn, "doc_hist", force_supersede_expert=False  # type: ignore[arg-type]
        )
        assert second["already_retired"] is True
        assert second["deleted_property_card_events"] == 0
        assert m_card.call_count == 0


def test_batch_decide_wildcard_scope_and_dismiss_rowcount_zero() -> None:
    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "SELECT current_database()" in sql:
            return [{"db_name": "polymer_kb_v2"}]
        if "FROM review_queue q" in sql:
            assert "rd.scope_tag LIKE" in sql
            assert "char_length(rd.scope_tag) >" in sql
            return [
                {
                    "review_id": 11,
                    "prop_id": None,
                    "status": "open",
                    "doc_id": "doc_p",
                    "scope_tag": "project:foo",
                    "grade_id": None,
                    "property_name_std": None,
                }
            ]
        return []

    class _ZeroRowCountConn(_FakeConn):
        def cursor(self, row_factory=None) -> Any:
            conn = self

            class _Cur:
                rowcount = 0

                def __init__(self) -> None:
                    self._rows: list[Any] = []

                def __enter__(self) -> Self:
                    return self

                def __exit__(self, *args: object) -> None:
                    return None

                def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
                    self._rows = list(conn._handler(sql, dict(params or {})))
                    self.rowcount = 0 if "UPDATE review_queue" in sql else len(self._rows)

                def fetchone(self) -> Any:
                    return self._rows[0] if self._rows else None

                def fetchall(self) -> list[Any]:
                    return list(self._rows)

            return _Cur()

    wildcard_policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-wild": AuthPrincipal(
                caller_id="wild-1",
                role="reviewer",
                allowed_scopes=frozenset({"project:*"}),
                authenticated=True,
                auth_method="api_key",
            )
        },
    )
    service = _LazyRetrieverService(_ZeroRowCountConn(_handler))
    app = create_app(service, auth_policy=wildcard_policy, enable_mcp_http=False)  # type: ignore[arg-type]
    client = TestClient(app)

    resp = client.post(
        "/api/v1/review-queue/batch-decide",
        json={"review_ids": [11], "action": "dismiss"},
        headers={"X-API-Key": "key-wild"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["succeeded_ids"] == []
    assert body["skipped_ids"] == [11]
