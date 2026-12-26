"""Wave 15-B Slice 15B-1 tests: OpenAPI full, auth/me, lifecycle APIs, clear_fields, metrics."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Self
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from polymer_kb.api import lifecycle as lifecycle_mod
from polymer_kb.api import workflows as workflows_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal, OIDCConfig
from polymer_kb.api.metrics import _normalize_path_group
from polymer_kb.api.middleware import _classify_action, _is_rate_limited_path
from polymer_kb.api.schemas import ReviewDecisionRequest
from polymer_kb.ingestion.conflicts import PropertyRowSnapshot
from polymer_kb.ingestion.review_cli import (
    _with_edits,
    _write_approved_row,
    edit_approve_property,
)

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

_HS256_SECRET = "wave15b-oidc-test-secret-with-at-least-32-bytes!"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign_hs256_jwt(payload: dict[str, Any], secret: str = _HS256_SECRET) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    seg1 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    seg2 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{seg1}.{seg2}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{seg1}.{seg2}.{_b64url(sig)}"


def _principals_map() -> dict[str, AuthPrincipal]:
    return {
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
            allowed_scopes=frozenset({"project:alpha", "public"}),
            authenticated=True,
            auth_method="api_key",
        ),
        "key-proj-only": AuthPrincipal(
            caller_id="proj-only-1",
            role="reviewer",
            allowed_scopes=frozenset({"project:beta"}),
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
    }


def _api_key_policy(*, oidc_config: OIDCConfig | None = None) -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key=_principals_map(),
        oidc_config=oidc_config,
    )


class _FakeConn:
    """Minimal DB connection stub for lifecycle and review tests."""

    def __init__(self, handler=None) -> None:
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self._handler = handler

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        p = dict(params or {})
        self.executed.append((sql, p))
        rows = list(self._handler(sql, p)) if self._handler is not None else [(1,)]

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


class _FakeService:
    def __init__(
        self,
        conn: _FakeConn | None = None,
        *,
        database_url: str | None = None,
        retriever: Any = None,
    ) -> None:
        self._conn = conn
        self._database_url = database_url
        self._retriever = retriever

    def health(self) -> dict[str, str]:
        return {"status": "ok", "service": "polymer-kb"}

    def close(self) -> None:
        return None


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
        test_standard_raw="DIN EN ISO 527-2/1A",
        test_standard_family="ISO 527",
        specimen_code="1A",
        condition_state="dry",
        condition_temp_c=23.0,
        condition_humidity_pct=None,
        condition_frequency_hz=1000.0,
        condition_thickness_mm=4.0,
        condition_load_mpa=1.8,
        condition_extra_json={"load_kg": 2.16, "direction": "MD", "other_note": "keep"},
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
        condition_load_kg=2.16,
        condition_direction="MD",
    )
    return replace(base, **overrides)


# ---------------------------------------------------------------------------
# 1. /openapi.json (15 paths) & /openapi-full.json (auth + 30+ paths)
# ---------------------------------------------------------------------------


def test_openapi_public_remains_15_and_full_requires_auth() -> None:
    app = create_app(
        _FakeService(_FakeConn()),  # type: ignore[arg-type]
        auth_policy=_api_key_policy(),
        enable_mcp_http=False,
        enable_openai_compat=True,
    )
    client = TestClient(app)

    pub_resp = client.get("/openapi.json", headers={"X-API-Key": "key-reader"})
    assert pub_resp.status_code == 200
    pub_paths = set(pub_resp.json()["paths"].keys())
    assert len(pub_paths) == 15
    assert pub_paths == _EXPECTED_PUBLIC_PATHS

    # Unauthenticated /openapi-full.json -> 401
    unauth = client.get("/openapi-full.json")
    assert unauth.status_code == 401

    # Authenticated /openapi-full.json -> complete 30+ API paths
    full_resp = client.get("/openapi-full.json", headers={"X-API-Key": "key-reader"})
    assert full_resp.status_code == 200
    full_spec = full_resp.json()
    assert full_spec["openapi"].startswith("3.1")
    full_paths = full_spec["paths"]
    assert len(full_paths) >= 35
    for expected in (
        "/api/v1/auth/me",
        "/api/v1/answer/stream",
        "/api/v1/documents/upload",
        "/api/v1/documents/{doc_id}",
        "/api/v1/projects",
        "/api/v1/projects/{project_code}",
        "/api/v1/projects/import",
        "/api/v1/projects/{project_code}/doe",
        "/api/v1/review/queue",
        "/api/v1/review/{review_id}/decision",
        "/api/v1/feedback",
        "/api/v1/evidence/{block_id}/page-image",
        "/v1/models",
        "/v1/chat/completions",
    ):
        assert expected in full_paths, f"missing {expected} in /openapi-full.json"

    assert "post" in full_paths["/api/v1/projects"]
    assert "get" in full_paths["/api/v1/projects"]
    assert "patch" in full_paths["/api/v1/projects/{project_code}"]
    assert "delete" in full_paths["/api/v1/documents/{doc_id}"]

    for excluded in (
        "/openapi-full.json",
        "/",
        "/explorer",
        "/catalog",
        "/integrations",
        "/workbench",
        "/favicon.ico",
        "/assets/{asset_path:path}",
    ):
        assert excluded not in full_paths

    # Cached response & public /openapi.json still strictly 15 paths
    full_resp2 = client.get("/openapi-full.json", headers={"X-API-Key": "key-admin"})
    assert full_resp2.status_code == 200
    assert full_resp2.json()["paths"].keys() == full_paths.keys()
    pub_resp2 = client.get("/openapi.json", headers={"X-API-Key": "key-reader"})
    assert set(pub_resp2.json()["paths"].keys()) == _EXPECTED_PUBLIC_PATHS


# ---------------------------------------------------------------------------
# 2. GET /api/v1/auth/me
# ---------------------------------------------------------------------------


def test_auth_me_none_mode() -> None:
    app = create_app(
        _FakeService(_FakeConn()),  # type: ignore[arg-type]
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
    )
    client = TestClient(app)
    resp = client.get("/api/v1/auth/me")
    assert resp.status_code == 200
    assert resp.json() == {
        "authenticated": False,
        "auth_mode": "none",
        "caller_id": "anonymous",
        "role": "admin",
        "allowed_scopes": ["*"],
        "auth_method": "none",
        "can_write": True,
        "can_admin": True,
    }


def test_auth_me_api_key_roles_and_oidc() -> None:
    oidc = OIDCConfig(
        issuer="https://idp.example.com",
        audience="polymer-kb",
        hs256_secret=_HS256_SECRET,
    )
    policy = _api_key_policy(oidc_config=oidc)
    app = create_app(
        _FakeService(_FakeConn()),  # type: ignore[arg-type]
        auth_policy=policy,
        enable_mcp_http=False,
    )
    client = TestClient(app)

    assert client.get("/api/v1/auth/me").status_code == 401

    r_reader = client.get("/api/v1/auth/me", headers={"X-API-Key": "key-reader"})
    assert r_reader.status_code == 200
    assert r_reader.json() == {
        "authenticated": True,
        "auth_mode": "api_key",
        "caller_id": "reader-1",
        "role": "reader",
        "allowed_scopes": ["project:alpha", "public"],
        "auth_method": "api_key",
        "can_write": False,
        "can_admin": False,
    }

    r_reviewer = client.get("/api/v1/auth/me", headers={"X-API-Key": "key-reviewer"})
    assert r_reviewer.status_code == 200
    assert r_reviewer.json()["can_write"] is True
    assert r_reviewer.json()["can_admin"] is False

    r_admin = client.get("/api/v1/auth/me", headers={"X-API-Key": "key-admin"})
    assert r_admin.status_code == 200
    assert r_admin.json()["can_write"] is True
    assert r_admin.json()["can_admin"] is True

    now = int(time.time())
    token = _sign_hs256_jwt(
        {
            "iss": "https://idp.example.com",
            "aud": "polymer-kb",
            "sub": "alice@example.com",
            "exp": now + 300,
            "iat": now,
            "role": "reviewer",
            "scopes": ["public", "project:alpha"],
        }
    )
    r_oidc = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert r_oidc.status_code == 200
    assert r_oidc.json() == {
        "authenticated": True,
        "auth_mode": "api_key",
        "caller_id": "alice@example.com",
        "role": "reviewer",
        "allowed_scopes": ["project:alpha", "public"],
        "auth_method": "oidc",
        "can_write": True,
        "can_admin": False,
    }


# ---------------------------------------------------------------------------
# 3. POST /api/v1/projects & PATCH /api/v1/projects/{project_code}
# ---------------------------------------------------------------------------


def test_project_create_update_conflict_rbac_and_frozen_guard() -> None:
    store: dict[str, dict[str, Any]] = {}
    now_dt = datetime(2026, 12, 25, tzinfo=UTC)

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "SELECT current_database()" in sql:
            return [{"db_name": "polymer_kb_v2"}]
        if "FROM research_projects" in sql and "FOR UPDATE" in sql and "INSERT" not in sql:
            code = params.get("project_code") or params.get("code")
            row = store.get(str(code))
            if row is None:
                return []
            if "scope_tag = %(scope)s" in sql and row["scope_tag"] != params["scope"]:
                return []
            return [dict(row)]
        if sql.lstrip().startswith("INSERT INTO research_projects"):
            row = {
                "project_id": params["project_id"],
                "project_code": params["project_code"],
                "scope_tag": params["scope_tag"],
                "title": params["title"],
                "polymer_family": params["polymer_family"],
                "status": params["status"],
                "target_spec_json": json.loads(params["target_spec_json"]),
                "constraints_json": json.loads(params["constraints_json"]),
                "notes": params["notes"],
                "created_at": now_dt,
                "updated_at": now_dt,
            }
            store[row["project_code"]] = row
            return [dict(row)]
        if sql.lstrip().startswith("UPDATE research_projects"):
            row = store.get(str(params["code"]))
            if row is None or row["scope_tag"] != params["scope"]:
                return []
            for col in ("title", "polymer_family", "status", "notes"):
                if col in params:
                    row[col] = params[col]
            if "target_spec_json" in params:
                row["target_spec_json"] = json.loads(params["target_spec_json"])
            if "constraints_json" in params:
                row["constraints_json"] = json.loads(params["constraints_json"])
            row["updated_at"] = now_dt
            return [dict(row)]
        return []

    conn = _FakeConn(handler=_handler)
    app = create_app(
        _FakeService(conn),  # type: ignore[arg-type]
        auth_policy=_api_key_policy(),
        enable_mcp_http=False,
    )
    client = TestClient(app)

    # Create project (201)
    r_create = client.post(
        "/api/v1/projects",
        headers={"X-API-Key": "key-reviewer"},
        json={
            "project_code": "Alpha",
            "title": "PA66 High-Flow Program",
            "polymer_family": "PA66",
            "target_spec": [
                {
                    "property_name_std": "tensile_strength",
                    "op": ">=",
                    "target_value": 150.0,
                    "unit": "MPa",
                }
            ],
            "constraints": {"max_cost": 4.5},
            "notes": "Initial charter",
        },
    )
    assert r_create.status_code == 201
    created = r_create.json()
    assert created["project_code"] == "alpha"
    assert created["scope_tag"] == "project:alpha"
    assert created["status"] == "active"
    assert created["polymer_family"] == "PA66"
    assert created["constraints"] == {"max_cost": 4.5}

    # Duplicate -> 409 PROJECT_ALREADY_EXISTS (even from another tenant, no leakage)
    r_dup = client.post(
        "/api/v1/projects",
        headers={"X-API-Key": "key-admin"},
        json={
            "project_code": "alpha",
            "title": "Overwrite attempt",
            "polymer_family": "PC",
        },
    )
    assert r_dup.status_code == 409
    assert r_dup.json()["error"]["code"] == "PROJECT_ALREADY_EXISTS"
    assert store["alpha"]["title"] == "PA66 High-Flow Program"

    # Cross-scope -> 403
    r_scope = client.post(
        "/api/v1/projects",
        headers={"X-API-Key": "key-proj-only"},
        json={"project_code": "alpha", "title": "Cross", "polymer_family": "PA66"},
    )
    assert r_scope.status_code == 403

    # Reader role -> 403
    r_reader = client.post(
        "/api/v1/projects",
        headers={"X-API-Key": "key-reader"},
        json={"project_code": "alpha", "title": "ReadOnly", "polymer_family": "PA66"},
    )
    assert r_reader.status_code == 403

    # Validation errors: invalid family, empty update, null non-nullable, NUL byte
    assert (
        client.post(
            "/api/v1/projects",
            headers={"X-API-Key": "key-reviewer"},
            json={"project_code": "alpha", "title": "Bad", "polymer_family": "UNKNOWN_RESIN"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/projects",
            headers={"X-API-Key": "key-reviewer"},
            json={"project_code": "alpha", "title": "Bad\x00Title", "polymer_family": "PA66"},
        ).status_code
        == 422
    )
    assert (
        client.patch(
            "/api/v1/projects/alpha",
            headers={"X-API-Key": "key-reviewer"},
            json={},
        ).status_code
        == 422
    )
    assert (
        client.patch(
            "/api/v1/projects/alpha",
            headers={"X-API-Key": "key-reviewer"},
            json={"title": None},
        ).status_code
        == 422
    )

    # Invalid project_code on PATCH -> 404
    assert (
        client.patch(
            "/api/v1/projects/INVALID!CODE",
            headers={"X-API-Key": "key-admin"},
            json={"status": "archived"},
        ).status_code
        == 404
    )

    # Update & archive (200)
    r_patch = client.patch(
        "/api/v1/projects/alpha",
        headers={"X-API-Key": "key-reviewer"},
        json={"status": "archived", "notes": None, "title": "PA66 Archived"},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["status"] == "archived"
    assert r_patch.json()["title"] == "PA66 Archived"
    assert r_patch.json()["notes"] is None

    # Frozen v1 DB write protection -> 409; non-admin override -> 403
    def _frozen_handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "SELECT current_database()" in sql:
            return [{"db_name": "polymer_kb"}]
        return _handler(sql, params)

    frozen_conn = _FakeConn(handler=_frozen_handler)
    frozen_app = create_app(
        _FakeService(frozen_conn),  # type: ignore[arg-type]
        auth_policy=_api_key_policy(),
        enable_mcp_http=False,
    )
    frozen_client = TestClient(frozen_app)
    r_frozen = frozen_client.post(
        "/api/v1/projects",
        headers={"X-API-Key": "key-reviewer"},
        json={"project_code": "alpha", "title": "Frozen", "polymer_family": "PA66"},
    )
    assert r_frozen.status_code == 409
    assert r_frozen.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"

    r_non_admin_override = frozen_client.patch(
        "/api/v1/projects/alpha",
        headers={"X-API-Key": "key-reviewer"},
        json={"status": "completed", "allow_v1_write": True},
    )
    assert r_non_admin_override.status_code == 403


# ---------------------------------------------------------------------------
# 4. DELETE /api/v1/documents/{doc_id}
# ---------------------------------------------------------------------------


def test_delete_document_soft_retire_scope_rbac_and_sync() -> None:
    docs = {
        "doc_pub_1": "public",
        "doc_beta_1": "project:beta",
    }

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "SELECT current_database()" in sql:
            return [{"db_name": "polymer_kb_v2"}]
        if "FROM raw_documents" in sql and "FOR UPDATE" in sql:
            doc_id = str(params["doc_id"])
            scope = docs.get(doc_id)
            if scope is not None and scope == params["scope"]:
                return [{"doc_id": doc_id, "scope_tag": scope}]
            return []
        if "FROM review_queue" in sql and "COUNT" in sql:
            return [{"cnt": 2}]
        return []

    mock_retriever = MagicMock()
    mock_retriever.index_store = MagicMock()
    mock_retriever.embed_fn = MagicMock()
    mock_retriever.database_url = "postgresql://u:p@localhost/polymer_kb_v2"

    conn = _FakeConn(handler=_handler)
    app = create_app(
        _FakeService(conn, retriever=mock_retriever),  # type: ignore[arg-type]
        auth_policy=_api_key_policy(),
        enable_mcp_http=False,
    )
    client = TestClient(app)

    # Reader -> 403
    r_reader = client.delete(
        "/api/v1/documents/doc_pub_1?caller_scope_filter=public",
        headers={"X-API-Key": "key-reader"},
    )
    assert r_reader.status_code == 403

    # Default scope is public -> project-only caller gets 403
    r_default_scope = client.delete(
        "/api/v1/documents/doc_beta_1",
        headers={"X-API-Key": "key-proj-only"},
    )
    assert r_default_scope.status_code == 403

    # Cross-scope doc_id -> 404 (no existence leak)
    r_cross = client.delete(
        "/api/v1/documents/doc_beta_1?caller_scope_filter=public",
        headers={"X-API-Key": "key-reviewer"},
    )
    assert r_cross.status_code == 404
    assert r_cross.json()["detail"] == "document_not_found_or_out_of_scope"

    # NUL byte -> 422
    assert (
        client.delete(
            "/api/v1/documents/doc%00bad?caller_scope_filter=public",
            headers={"X-API-Key": "key-reviewer"},
        ).status_code
        == 422
    )

    retire_result = {
        "doc_id": "doc_pub_1",
        "retired_blocks": 5,
        "superseded_properties": 3,
        "deleted_parsed_chunk_events": 5,
        "deleted_property_card_events": 2,
        "touched_peer_cards": [("grd_1", "doc_peer_1")],
        "immediate_deleted_v2_chunks": 0,
    }

    fake_summary = MagicMock()
    fake_summary.deleted_parsed_chunks = 5
    fake_summary.deleted_property_cards = 2
    fake_summary.upserted_property_cards = 1
    fake_worker = MagicMock()
    fake_worker.drain.return_value = fake_summary

    with (
        patch.object(lifecycle_mod, "retire_document_for_deletion", return_value=retire_result) as m_retire,
        patch("polymer_kb.sync.worker.MilvusSyncWorker", return_value=fake_worker) as m_worker_cls,
    ):
        r_ok = client.delete(
            "/api/v1/documents/doc_pub_1?caller_scope_filter=public&sync=true",
            headers={"X-API-Key": "key-reviewer"},
        )
    assert r_ok.status_code == 200
    assert r_ok.json() == {
        "doc_id": "doc_pub_1",
        "scope_tag": "public",
        "retired": True,
        "already_retired": False,
        "blocks_deactivated": 5,
        "properties_superseded": 3,
        "reviews_dismissed": 2,
        "outbox_enqueued": 8,
        "synced_chunks": 8,
        "warnings": [],
    }
    m_retire.assert_called_once()
    m_worker_cls.assert_called_once()
    fake_worker.drain.assert_called_once_with(doc_ids=["doc_peer_1", "doc_pub_1"])

    # sync=True failure appends warning without rolling back 200
    failing_worker = MagicMock()
    failing_worker.drain.side_effect = RuntimeError("milvus unavailable")
    with (
        patch.object(lifecycle_mod, "retire_document_for_deletion", return_value=retire_result),
        patch("polymer_kb.sync.worker.MilvusSyncWorker", return_value=failing_worker),
    ):
        r_warn = client.delete(
            "/api/v1/documents/doc_pub_1?caller_scope_filter=public&sync=true",
            headers={"X-API-Key": "key-reviewer"},
        )
    assert r_warn.status_code == 200
    assert r_warn.json()["retired"] is True
    assert r_warn.json()["synced_chunks"] == 0
    assert any("sync_failed" in w for w in r_warn.json()["warnings"])

    # Frozen v1 DB -> 409
    frozen_conn = _FakeConn(
        handler=lambda sql, params: [{"db_name": "polymer_kb"}]
        if "SELECT current_database()" in sql
        else _handler(sql, params)
    )
    frozen_app = create_app(
        _FakeService(frozen_conn),  # type: ignore[arg-type]
        auth_policy=_api_key_policy(),
        enable_mcp_http=False,
    )
    r_frozen = TestClient(frozen_app).delete(
        "/api/v1/documents/doc_pub_1?caller_scope_filter=public",
        headers={"X-API-Key": "key-reviewer"},
    )
    assert r_frozen.status_code == 409
    assert r_frozen.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"


# ---------------------------------------------------------------------------
# 5. Review edit_approve clear_fields & mandatory condition gate
# ---------------------------------------------------------------------------


def test_review_clear_fields_schema_edit_dual_db_and_mandatory_gate() -> None:
    # Conflict between value and clear_fields -> ValidationError
    with pytest.raises(ValidationError):
        ReviewDecisionRequest(
            action="edit_approve",
            condition_temp_c=23.0,
            clear_fields=["condition_temp_c"],
        )

    snap = _sample_snapshot()
    cleared = _with_edits(
        snap,
        raw_value_str=None,
        raw_unit=None,
        value_role=None,
        condition_state=None,
        clear_fields=[
            "test_standard_raw",
            "condition_temp_c",
            "condition_thickness_mm",
            "condition_frequency_hz",
            "condition_load_mpa",
            "condition_load_kg",
            "condition_direction",
        ],
    )
    assert cleared.test_standard_raw is None
    assert cleared.test_standard_family is None
    assert cleared.specimen_code is None
    assert cleared.condition_temp_c is None
    assert cleared.condition_thickness_mm is None
    assert cleared.condition_frequency_hz is None
    assert cleared.condition_load_mpa is None
    assert cleared.condition_load_kg is None
    assert cleared.condition_direction is None
    assert "load_kg" not in cleared.condition_extra_json
    assert "direction" not in cleared.condition_extra_json
    assert cleared.condition_extra_json == {"other_note": "keep"}

    # Pre-009 & post-009 write NULL cleanly
    conn_v1 = _FakeConn()
    with patch("polymer_kb.ingestion.review_cli._optional_009_columns", return_value=()):
        _write_approved_row(conn_v1, cleared)  # type: ignore[arg-type]
    sql_v1, params_v1 = conn_v1.executed[-1]
    assert "condition_load_kg =" not in sql_v1
    assert params_v1["test_standard_raw"] is None
    assert params_v1["test_standard_family"] is None
    assert params_v1["condition_temp_c"] is None
    assert "load_kg" not in params_v1["condition_extra_json"].obj
    assert "direction" not in params_v1["condition_extra_json"].obj

    conn_v2 = _FakeConn()
    with patch(
        "polymer_kb.ingestion.review_cli._optional_009_columns",
        return_value=("condition_load_kg", "condition_direction"),
    ):
        _write_approved_row(conn_v2, cleared)  # type: ignore[arg-type]
    sql_v2, params_v2 = conn_v2.executed[-1]
    assert "condition_load_kg = %(condition_load_kg)s" in sql_v2
    assert "condition_direction = %(condition_direction)s" in sql_v2
    assert params_v2["condition_load_kg"] is None
    assert params_v2["condition_direction"] is None

    # MFR mandatory condition gate blocks clearing condition_load_kg
    mfr_snap = _sample_snapshot(
        property_name_std="melt_flow_rate",
        raw_value_str="12",
        raw_unit="g/10min",
        si_lower=12.0,
        si_upper=12.0,
        si_unit="g/10min",
        condition_temp_c=230.0,
        condition_load_kg=2.16,
        condition_extra_json={"load_kg": 2.16},
    )
    with (
        patch("polymer_kb.ingestion.review_cli.load_property_snapshot", return_value=mfr_snap),
        pytest.raises(ValueError, match="missing_mandatory_condition"),
    ):
        edit_approve_property(
            _FakeConn(),  # type: ignore[arg-type]
            mfr_snap.prop_id,
            clear_fields=["condition_load_kg"],
        )

    # HTTP passthrough of clear_fields
    def _q_handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "FOR UPDATE OF q" in sql:
            return [
                {
                    "review_id": 9,
                    "prop_id": "prp_9",
                    "status": "open",
                    "doc_id": "doc_9",
                    "scope_tag": "public",
                    "grade_id": "grd_1",
                    "property_name_std": "tensile_strength",
                }
            ]
        return []

    captured: dict[str, Any] = {}

    def _fake_edit(c: Any, prop_id: str, **kwargs: Any) -> Any:
        captured.update(kwargs)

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

    app = create_app(
        _FakeService(_FakeConn(handler=_q_handler)),  # type: ignore[arg-type]
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
    )
    client = TestClient(app)
    with patch.object(workflows_mod, "edit_approve_property", side_effect=_fake_edit):
        r_ok = client.post(
            "/api/v1/review/9/decision",
            json={
                "action": "edit_approve",
                "clear_fields": ["condition_direction", "test_standard_raw"],
            },
        )
    assert r_ok.status_code == 200
    assert captured["clear_fields"] == ["condition_direction", "test_standard_raw"]

    # Conflict in HTTP payload -> 422
    r_conflict = client.post(
        "/api/v1/review/9/decision",
        json={
            "action": "edit_approve",
            "condition_direction": "MD",
            "clear_fields": ["condition_direction"],
        },
    )
    assert r_conflict.status_code == 422


# ---------------------------------------------------------------------------
# 6. Middleware & Metrics low-cardinality normalization
# ---------------------------------------------------------------------------


def test_middleware_cors_rate_limit_actions_and_metrics_groups() -> None:
    app = create_app(
        _FakeService(_FakeConn()),  # type: ignore[arg-type]
        auth_policy=AuthPolicy(mode="none"),
        cors_origins=["https://portal.example.com"],
        enable_mcp_http=False,
    )
    client = TestClient(app)
    preflight = client.options(
        "/api/v1/documents/doc_1",
        headers={
            "Origin": "https://portal.example.com",
            "Access-Control-Request-Method": "DELETE",
        },
    )
    assert preflight.status_code == 204
    assert "DELETE" in preflight.headers.get("access-control-allow-methods", "")

    assert _is_rate_limited_path("/api/v1/projects", "POST") is True
    assert _is_rate_limited_path("/api/v1/projects/alpha", "PATCH") is True
    assert _is_rate_limited_path("/api/v1/projects/import", "PATCH") is False
    assert _is_rate_limited_path("/api/v1/documents/doc_123", "DELETE") is True
    assert _is_rate_limited_path("/api/v1/documents/upload", "DELETE") is False

    assert _classify_action("GET", "/api/v1/auth/me") == "auth_me"
    assert _classify_action("GET", "/openapi-full.json") == "openapi_full"
    assert _classify_action("POST", "/api/v1/projects") == "create_project"
    assert _classify_action("GET", "/api/v1/projects") == "list_projects"
    assert _classify_action("PATCH", "/api/v1/projects/alpha") == "update_project"
    assert _classify_action("DELETE", "/api/v1/documents/doc_123") == "retire_document"

    assert _normalize_path_group("/api/v1/auth/me") == "/api/v1/auth/me"
    assert _normalize_path_group("/openapi-full.json") == "/openapi-full.json"
    assert _normalize_path_group("/api/v1/projects/import") == "/api/v1/projects/import"
    assert _normalize_path_group("/api/v1/projects/template.xlsx") == "/api/v1/projects/template.xlsx"
    assert _normalize_path_group("/api/v1/projects/proj_alpha_42") == "/api/v1/projects/{code}"
    assert _normalize_path_group("/api/v1/documents/upload") == "/api/v1/documents/upload"
    assert _normalize_path_group("/api/v1/documents/jobs") == "/api/v1/documents/jobs"
    assert _normalize_path_group("/api/v1/documents/doc_abc_99") == "/api/v1/documents/{id}"


# ---------------------------------------------------------------------------
# 7. Round-1 Toxic-Reviewer Regression Tests (m2, m3, m4, m6-backend)
# ---------------------------------------------------------------------------


def test_retire_document_only_selects_and_updates_active_parsed_blocks() -> None:
    from polymer_kb.sync.worker import retire_document_for_deletion

    executed_sql: list[str] = []
    blocks_state = {
        "blk_active": True,
        "blk_inactive": False,
    }

    class _RetireConn:
        def execute(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            executed_sql.append(sql)
            p = dict(params or {})
            if "UPDATE parsed_blocks" in sql:
                assert "is_active_parse = TRUE" in sql
                for bid, active in list(blocks_state.items()):
                    if active:
                        blocks_state[bid] = False

            class _Cur:
                def fetchone(self_inner) -> Any:
                    if "FROM raw_documents" in sql:
                        return {"doc_id": p.get("doc_id"), "parse_status": "ready_for_index"}
                    return None

                def fetchall(self_inner) -> list[dict[str, Any]]:
                    if "FROM raw_documents" in sql:
                        return [{"doc_id": p.get("doc_id"), "parse_status": "ready_for_index"}]
                    if "FROM parsed_blocks" in sql:
                        assert "is_active_parse = TRUE" in sql
                        return [
                            {"block_id": bid}
                            for bid, active in sorted(blocks_state.items())
                            if active
                        ]
                    return []

            return _Cur()

        def cursor(self, row_factory=None) -> Any:
            conn = self

            class _Cursor:
                def __init__(self) -> None:
                    self._cur: Any = None

                def __enter__(self) -> Self:
                    return self

                def __exit__(self, *args: object) -> None:
                    return None

                def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
                    self._cur = conn.execute(sql, params)

                def fetchone(self) -> Any:
                    return self._cur.fetchone() if self._cur else None

                def fetchall(self) -> list[Any]:
                    return self._cur.fetchall() if self._cur else []

            return _Cursor()

    conn = _RetireConn()
    first = retire_document_for_deletion(conn, "doc_r1")  # type: ignore[arg-type]
    assert first["retired_blocks"] == 1
    assert first["deleted_parsed_chunk_events"] == 1
    assert blocks_state == {"blk_active": False, "blk_inactive": False}

    # Repeat retirement does not re-retire blocks or re-enqueue parsed_chunk DELETEs
    executed_sql.clear()
    second = retire_document_for_deletion(conn, "doc_r1")  # type: ignore[arg-type]
    assert second["retired_blocks"] == 0
    assert second["deleted_parsed_chunk_events"] == 0
    assert not any("INSERT INTO milvus_sync_outbox" in sql for sql in executed_sql)


def test_audit_log_records_scope_tag_for_project_create_and_patch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    now_dt = datetime(2026, 12, 26, tzinfo=UTC)
    store: dict[str, dict[str, Any]] = {}

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "SELECT current_database()" in sql:
            return [{"db_name": "polymer_kb_v2"}]
        if "FROM research_projects" in sql and "FOR UPDATE" in sql and "INSERT" not in sql:
            code = params.get("project_code") or params.get("code")
            row = store.get(str(code))
            return [dict(row)] if row is not None else []
        if sql.lstrip().startswith("INSERT INTO research_projects"):
            row = {
                "project_id": params["project_id"],
                "project_code": params["project_code"],
                "scope_tag": params["scope_tag"],
                "title": params["title"],
                "polymer_family": params["polymer_family"],
                "status": params["status"],
                "target_spec_json": json.loads(params["target_spec_json"]),
                "constraints_json": json.loads(params["constraints_json"]),
                "notes": params["notes"],
                "created_at": now_dt,
                "updated_at": now_dt,
            }
            store[row["project_code"]] = row
            return [dict(row)]
        if sql.lstrip().startswith("UPDATE research_projects"):
            row = store.get(str(params["code"]))
            if row is None:
                return []
            if "notes" in params:
                row["notes"] = params["notes"]
            if "status" in params:
                row["status"] = params["status"]
            row["updated_at"] = now_dt
            return [dict(row)]
        return []

    app = create_app(
        _FakeService(_FakeConn(handler=_handler)),  # type: ignore[arg-type]
        auth_policy=_api_key_policy(),
        audit_log_enabled=True,
        enable_mcp_http=False,
    )
    client = TestClient(app)

    with caplog.at_level(logging.INFO, logger="polymer_kb.gateway.audit"):
        r_post = client.post(
            "/api/v1/projects",
            headers={"X-API-Key": "key-reviewer"},
            json={
                "project_code": "Alpha",
                "title": "Audit Scope Test",
                "polymer_family": "PA66",
                "notes": "keep note",
            },
        )
        assert r_post.status_code == 201
        r_patch = client.patch(
            "/api/v1/projects/alpha",
            headers={"X-API-Key": "key-reviewer"},
            json={"notes": ""},
        )
        assert r_patch.status_code == 200
        assert r_patch.json()["notes"] is None

    events = [
        json.loads(rec.getMessage())
        for rec in caplog.records
        if rec.getMessage().startswith("{")
    ]
    post_ev = next(e for e in events if e["action"] == "create_project")
    patch_ev = next(e for e in events if e["action"] == "update_project")
    assert post_ev["scope_tag"] == "project:alpha"
    assert patch_ev["scope_tag"] == "project:alpha"


def test_review_cli_parser_supports_repeatable_clear_field() -> None:
    from polymer_kb.ingestion import review_cli

    parser = review_cli._parser()
    args = parser.parse_args(
        [
            "edit-approve",
            "prp_1",
            "--clear-field",
            "test_standard_raw",
            "--clear-field",
            "condition_direction",
        ]
    )
    assert args.clear_fields == ["test_standard_raw", "condition_direction"]

    captured: dict[str, Any] = {}

    def _fake_edit(conn: Any, prop_id: str, **kwargs: Any) -> Any:
        captured["prop_id"] = prop_id
        captured.update(kwargs)

        class _Res:
            def as_dict(self) -> dict[str, Any]:
                return {
                    "prop_id": prop_id,
                    "review_status": "approved",
                    "trust_level": "expert_verified",
                    "conflict_group_id": None,
                    "outbox_seq_ids": [],
                    "rechecked_singleton_ids": [],
                    "restored_auto_approved_ids": [],
                    "demoted_pending_ids": [],
                    "secondary_conflict_groups": [],
                }

        return _Res()

    with patch.object(review_cli, "edit_approve_property", side_effect=_fake_edit):
        out = review_cli._dispatch(_FakeConn(), args)  # type: ignore[arg-type]
    assert out["ok"] is True
    assert captured["clear_fields"] == ("test_standard_raw", "condition_direction")


def test_list_projects_populates_notes_via_scope_filtered_lookup() -> None:
    from polymer_kb.api.service import PolymerKBService

    def _handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "SELECT project_id, scope_tag, notes" in sql:
            return [
                {
                    "project_id": "prj_1",
                    "scope_tag": "project:alpha",
                    "notes": "alpha remark",
                },
                {
                    # Cross-tenant mismatch must be ignored
                    "project_id": "prj_2",
                    "scope_tag": "project:other",
                    "notes": "LEAKED",
                },
            ]
        return []

    conn = _FakeConn(handler=_handler)
    service = PolymerKBService(conn=conn)  # type: ignore[arg-type]

    fake_rows = [
        {
            "project_id": "prj_1",
            "project_code": "alpha",
            "scope_tag": "project:alpha",
            "title": "Alpha",
            "polymer_family": "PA66",
            "status": "active",
            "run_count": 2,
        },
        {
            "project_id": "prj_2",
            "project_code": "beta",
            "scope_tag": "project:beta",
            "title": "Beta",
            "polymer_family": "PC",
            "status": "active",
            "run_count": 0,
        },
    ]

    with (
        patch("polymer_kb.experiments.analytics.list_projects_in_scope", return_value=[fake_rows[0]]),
        patch("polymer_kb.experiments.analytics.list_projects_for_scopes", return_value=fake_rows),
        patch("polymer_kb.api.service.psycopg.Connection", _FakeConn),
    ):
        scoped = service.list_projects(caller_scope_filter="project:alpha")
        assert len(scoped.projects) == 1
        assert scoped.projects[0].notes == "alpha remark"

        principal = AuthPrincipal(
            caller_id="admin-1",
            role="admin",
            allowed_scopes=frozenset({"*"}),
            authenticated=True,
            auth_method="api_key",
        )
        authed = service.list_authorized_projects(principal)
        assert [p.notes for p in authed.projects] == ["alpha remark", None]

    # When rows already carry "notes", no extra DB lookup is needed even for non-psycopg stubs
    with patch(
        "polymer_kb.experiments.analytics.list_projects_in_scope",
        return_value=[{**fake_rows[0], "notes": "inline note"}],
    ):
        inline_res = service.list_projects(caller_scope_filter="project:alpha")
        assert inline_res.projects[0].notes == "inline note"

