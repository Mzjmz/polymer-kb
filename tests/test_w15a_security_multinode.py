"""Wave 15-A Slice 15A-2 tests: scoped worker aliases, upload safety, SSRF, and ops."""

from __future__ import annotations

import json
import logging
import os
import time
import types
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Self
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from polymer_kb.api.auth import AuthPolicy, AuthPrincipal, validate_public_bind_policy
from polymer_kb.api.document_upload import (
    DocumentUploadJobManager,
    _run_upload_pipeline,
    cleanup_orphan_upload_dirs,
)
from polymer_kb.api.metrics import GatewayMetricsRegistry
from polymer_kb.api.middleware import (
    AUDIT_LOGGER_NAME,
    RedisTokenBucketRateLimiter,
    configure_audit_logger,
    get_redis_fallback_status,
    install_gateway_middleware,
)
from polymer_kb.api.portal_extras import create_portal_extras_router
from polymer_kb.api.wave6d import create_wave6d_router
from polymer_kb.clients.dashscope import get_active_cache_scope, scoped_llm_cache
from polymer_kb.clients.mineru import MinerUClient, MinerUExtractionError
from polymer_kb.config import Settings
from polymer_kb.domain.bilingual import (
    dashscope_bilingual_query_rewriter,
    dashscope_query_planner,
)
from polymer_kb.experiments.clone_and_draft import stage_report_draft_for_review
from polymer_kb.experiments.importer import CrossTenantOverwriteError
from polymer_kb.experiments.models import ProjectAnalysisSnapshot
from polymer_kb.ingestion.pipeline import IngestionResult
from polymer_kb.sync import worker as worker_mod
from polymer_kb.sync.worker import MilvusSyncWorker, load_approved_alias_registry

# ---------------------------------------------------------------------------
# 1. sync/worker.py scoped alias registry & redact_secrets delegation
# ---------------------------------------------------------------------------


class _AliasCursor:
    def __init__(self, conn: _AliasConn) -> None:
        self._conn = conn
        self._rows: list[dict[str, Any]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self._conn.queries.append((sql, params or {}))
        low = " ".join(sql.lower().split())
        if "information_schema.columns" in low and "entity_aliases" in low:
            self._rows = [{"has_col": self._conn.has_alias_scope_col}]
            return
        if "from entity_aliases ea" in low:
            scope = (params or {}).get("scope_tag")
            if scope is None:
                self._rows = list(self._conn.aliases)
            elif "ea.scope_tag = %(scope_tag)s" in low:
                self._rows = [r for r in self._conn.aliases if r["scope_tag"] == scope]
            elif "exists (" in low and "material_properties mp" in low:
                self._rows = [
                    r
                    for r in self._conn.aliases
                    if scope in self._conn.grade_scopes.get(r["grade_id"], set())
                ]
            else:
                self._rows = []
            return
        if "from raw_documents" in low:
            doc_id = (params or {}).get("doc_id")
            doc = self._conn.docs.get(str(doc_id))
            self._rows = [doc] if doc is not None else []
            return
        self._rows = []

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None


class _AliasConn:
    def __init__(
        self,
        *,
        has_alias_scope_col: bool,
        aliases: list[dict[str, Any]],
        grade_scopes: dict[str, set[str]] | None = None,
        docs: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.has_alias_scope_col = has_alias_scope_col
        self.aliases = aliases
        self.grade_scopes = grade_scopes or {}
        self.docs = docs or {}
        self.queries: list[tuple[str, dict[str, Any]]] = []
        self.autocommit = False
        self.info = types.SimpleNamespace(transaction_status=0)

    def cursor(self, **_kwargs: Any) -> _AliasCursor:
        return _AliasCursor(self)

    def rollback(self) -> None:
        return None


def test_load_approved_alias_registry_post009_and_pre009_isolation() -> None:
    aliases = [
        {
            "grade_id": "g_pub",
            "alias_text": "PubAlias",
            "alias_normalized": "pubalias",
            "canonical_grade": "PA66-PUB",
            "scope_tag": "public",
        },
        {
            "grade_id": "g_b",
            "alias_text": "SecretTenantB",
            "alias_normalized": "secrettenantb",
            "canonical_grade": "PA66-B",
            "scope_tag": "project:beta",
        },
    ]

    conn_post = _AliasConn(has_alias_scope_col=True, aliases=aliases)
    reg_pub = load_approved_alias_registry(conn_post, scope_tag="public")
    assert "PubAlias" in reg_pub
    assert "SecretTenantB" not in reg_pub
    reg_b = load_approved_alias_registry(conn_post, scope_tag="project:beta")
    assert "SecretTenantB" in reg_b
    assert "PubAlias" not in reg_b

    # pre-009 fallback filters via material_properties + raw_documents.scope_tag
    conn_pre = _AliasConn(
        has_alias_scope_col=False,
        aliases=aliases,
        grade_scopes={"g_pub": {"public"}, "g_b": {"project:beta"}},
    )
    pre_pub = load_approved_alias_registry(conn_pre, scope_tag="public")
    assert "PubAlias" in pre_pub
    assert "SecretTenantB" not in pre_pub
    assert any("material_properties mp" in sql for sql, _ in conn_pre.queries)

    # Unscoped call remains backward compatible
    reg_all = load_approved_alias_registry(conn_post)
    assert "PubAlias" in reg_all and "SecretTenantB" in reg_all


def test_worker_plan_from_rows_isolates_alias_registry_per_doc_scope() -> None:
    aliases = [
        {
            "grade_id": "g_pub",
            "alias_text": "PubAlias",
            "alias_normalized": "pubalias",
            "canonical_grade": "PA66-PUB",
            "scope_tag": "public",
        },
        {
            "grade_id": "g_beta",
            "alias_text": "BetaSecret",
            "alias_normalized": "betasecret",
            "canonical_grade": "PA66-BETA",
            "scope_tag": "project:beta",
        },
    ]
    docs = {
        "doc_a": {"doc_id": "doc_a", "parse_status": "ready", "scope_tag": "public"},
        "doc_b": {"doc_id": "doc_b", "parse_status": "ready", "scope_tag": "project:beta"},
    }
    conn = _AliasConn(has_alias_scope_col=True, aliases=aliases, docs=docs)
    seen_registries: dict[str, dict[str, Any]] = {}

    def _fake_load_chunk(_conn: Any, chunk_id: str, registry: Any) -> Any:
        seen_registries[chunk_id] = dict(registry)
        return types.SimpleNamespace(chunk_id=chunk_id)

    fake_store = types.SimpleNamespace(is_v2_schema=False)
    worker = MilvusSyncWorker(
        database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_test",
        index_store=fake_store,  # type: ignore[arg-type]
        embed_fn=lambda texts: [[0.0] * 1024 for _ in texts],
    )
    cache: dict[str, dict[str, list[str]]] = {}
    with patch.object(worker_mod, "load_admissible_parsed_chunk", side_effect=_fake_load_chunk):
        worker._plan_from_rows(
            conn,  # type: ignore[arg-type]
            [{"seq_id": 1, "chunk_id": "c_a", "chunk_kind": "parsed_chunk", "doc_id": "doc_a", "grade_id": None}],
            None,
            scope_registry_cache=cache,
        )
        worker._plan_from_rows(
            conn,  # type: ignore[arg-type]
            [{"seq_id": 2, "chunk_id": "c_b", "chunk_kind": "parsed_chunk", "doc_id": "doc_b", "grade_id": None}],
            None,
            scope_registry_cache=cache,
        )
        # Re-hit cache for public doc should not re-query entity_aliases
        alias_queries_before = sum(1 for sql, _ in conn.queries if "FROM entity_aliases ea" in sql)
        worker._plan_from_rows(
            conn,  # type: ignore[arg-type]
            [{"seq_id": 3, "chunk_id": "c_a2", "chunk_kind": "parsed_chunk", "doc_id": "doc_a", "grade_id": None}],
            None,
            scope_registry_cache=cache,
        )
        alias_queries_after = sum(1 for sql, _ in conn.queries if "FROM entity_aliases ea" in sql)

    assert "PubAlias" in seen_registries["c_a"]
    assert "BetaSecret" not in seen_registries["c_a"]
    assert "BetaSecret" in seen_registries["c_b"]
    assert "PubAlias" not in seen_registries["c_b"]
    assert alias_queries_after == alias_queries_before


def test_worker_redact_secrets_scrubs_pg_password_and_urls() -> None:
    fake_settings = types.SimpleNamespace(
        dashscope_api_key="sk-ds-test-secret",
        mineru_api_key="mn-test-secret",
        pg_password="super_secret_pg_pw!",
        minio_secret_key="minio_secret_xyz",
    )
    with patch("polymer_kb.runtime.get_settings", return_value=fake_settings), patch(
        "polymer_kb.sync.worker.get_settings", return_value=fake_settings
    ):
        text = (
            "Error connecting postgresql://polymer:super_secret_pg_pw!@db:5432/kb "
            "Authorization: Bearer tok_999 redis://:rd_pw@redis:6379/0"
        )
        redacted = worker_mod.redact_secrets(text)
    assert "super_secret_pg_pw!" not in redacted
    assert "tok_999" not in redacted
    assert "rd_pw" not in redacted
    assert "[REDACTED]" in redacted


# ---------------------------------------------------------------------------
# 2. document_upload.py multi-worker orphan safety & pypdf_fallback review_queue
# ---------------------------------------------------------------------------


def test_cleanup_orphan_upload_dirs_respects_min_age_seconds(tmp_path: Path) -> None:
    uploads = tmp_path / "_uploads"
    fresh = uploads / "job_fresh"
    old = uploads / "job_old"
    active = uploads / "job_active"
    for d in (fresh, old, active):
        d.mkdir(parents=True)
        (d / "part.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")

    old_ts = time.time() - 1200.0
    os.utime(old, (old_ts, old_ts))
    os.utime(active, (old_ts, old_ts))

    # Default 600s grace window protects fresh in-flight directory
    removed = cleanup_orphan_upload_dirs(tmp_path, active_job_ids=["job_active"])
    assert removed == 1
    assert fresh.exists()
    assert active.exists()
    assert not old.exists()

    # Explicit min_age_seconds=0.0 cleans immediately
    removed_now = cleanup_orphan_upload_dirs(
        tmp_path,
        active_job_ids=["job_active"],
        min_age_seconds=0.0,
    )
    assert removed_now == 1
    assert not fresh.exists()
    assert active.exists()


def test_active_cluster_job_ids_union_and_fail_closed() -> None:
    class _ClusterCur:
        def __init__(self, rows: list[dict[str, str]], fail: bool = False) -> None:
            self._rows = rows
            self._fail = fail

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, _sql: str, _params: Any = None) -> None:
            if self._fail:
                raise RuntimeError("pg down")

        def fetchall(self) -> list[dict[str, str]]:
            return list(self._rows)

    class _ClusterConn:
        def __init__(self, rows: list[dict[str, str]], fail: bool = False) -> None:
            self._rows = rows
            self._fail = fail
            self.info = types.SimpleNamespace(dbname="polymer_kb_dev")

        def cursor(self, **_kwargs: Any) -> _ClusterCur:
            return _ClusterCur(self._rows, fail=self._fail)

        def rollback(self) -> None:
            return None

    mgr_ok = DocumentUploadJobManager(
        database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_dev",
        conn_provider=lambda: _ClusterConn([{"job_id": "job_remote_worker_a"}]),
    )
    try:
        local = mgr_ok.create_job(
            file_name="a.pdf", doc_type="TDS", polymer_family="PA66", scope_tag="public"
        )
        cluster = mgr_ok.active_cluster_job_ids()
        assert cluster is not None
        assert local.job_id in cluster
        assert "job_remote_worker_a" in cluster
    finally:
        mgr_ok.shutdown(wait=True)

    mgr_fail = DocumentUploadJobManager(
        database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_dev",
        conn_provider=lambda: _ClusterConn([], fail=True),
    )
    try:
        assert mgr_fail.active_cluster_job_ids() is None
    finally:
        mgr_fail.shutdown(wait=True)


def test_pypdf_fallback_enqueues_review_queue_reminder(tmp_path: Path) -> None:
    review_rows: list[dict[str, Any]] = []

    class _UploadCur:
        def __init__(self) -> None:
            self._row: dict[str, Any] | None = None
            self._rows: list[dict[str, Any]] = []

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            low = " ".join(sql.lower().split())
            p = params or {}
            if "from raw_documents" in low:
                self._rows = []
                self._row = None
            elif "from review_queue" in low:
                found = [
                    r
                    for r in review_rows
                    if r["doc_id"] == p.get("doc_id")
                    and r["reason_code"] == p.get("reason_code")
                    and r["status"] == "open"
                ]
                self._rows = found
                self._row = found[0] if found else None
            elif "from parsed_blocks" in low:
                self._row = {"block_id": "blk_001"}
                self._rows = [self._row]
            elif "insert into review_queue" in low:
                review_rows.append(
                    {
                        "block_id": p["block_id"],
                        "doc_id": p["doc_id"],
                        "reason_code": p["reason_code"],
                        "payload_json": json.loads(p["payload_json"]),
                        "status": "open",
                    }
                )
            else:
                self._row = None
                self._rows = []

        def fetchone(self) -> dict[str, Any] | None:
            return self._row

        def fetchall(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class _UploadConn:
        info = types.SimpleNamespace(dbname="polymer_kb_dev", transaction_status=0)
        autocommit = False

        def cursor(self, **_kwargs: Any) -> _UploadCur:
            return _UploadCur()

        @contextmanager
        def transaction(self) -> Iterator[None]:
            yield

        def rollback(self) -> None:
            return None

    class _UploadService:
        _conn = _UploadConn()

    upload_dir = tmp_path / "_uploads" / "job_123"
    upload_dir.mkdir(parents=True)
    pdf_path = upload_dir / "input.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n%%EOF\n")

    mgr = DocumentUploadJobManager()
    job = mgr.create_job(
        job_id="job_123",
        file_name="sample.pdf",
        doc_type="TDS",
        polymer_family="PA66",
        scope_tag="project:alpha",
    )
    fake_settings = types.SimpleNamespace(
        parsed_cache_dir=tmp_path,
        llm_cache_dir=tmp_path / "llm",
        mineru_api_key="",
        mineru_api_token="",
        dashscope_api_key="",
        dashscope_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        llm_cache_tenant_prefix="",
        gateway_circuit_breaker_threshold=5,
        gateway_circuit_breaker_reset_s=30.0,
    )
    fake_result = IngestionResult(
        doc_id="doc_abc123",
        sha256="a" * 64,
        revision_group_key="sample",
        doc_revision="v1",
        parser_fingerprint="pypdf_fallback:v1",
        parse_status="parsed",
        blocks_total=1,
        tables_total=0,
        tables_merged=0,
        headerless_safe_deferrals=0,
        blocks_extracted=1,
        candidates_extracted=0,
        properties_inserted=0,
        auto_approved_count=0,
        pending_review_count=0,
        conflict_count=0,
        safe_deferral_count=0,
        grades_created=0,
        outbox_parsed_chunk_count=1,
        outbox_property_card_count=0,
        superseded_doc_ids=[],
    )
    try:
        with (
            patch(
                "polymer_kb.api.document_upload.get_settings",
                return_value=fake_settings,
            ),
            patch(
                "polymer_kb.api.document_upload._extract_pypdf_content_list",
                return_value=([{"type": "text", "page_idx": 0, "text": "hello"}], []),
            ),
            patch(
                "polymer_kb.api.document_upload.ingest_mineru_payload",
                return_value=fake_result,
            ),
        ):
            _run_upload_pipeline(
                manager=mgr,
                service=_UploadService(),
                job_id=job.job_id,
                upload_dir=upload_dir,
                upload_path=pdf_path,
                cache_root=tmp_path,
                file_name="sample.pdf",
                doc_type="TDS",
                polymer_family="PA66",
                manufacturer=None,
                title=None,
                scope_tag="project:alpha",
                sync=False,
            )
        final = mgr.get_job(job.job_id)
        assert final is not None and final.status == "completed"
        assert final.blocks_count == 1
        assert len(review_rows) == 1
        assert review_rows[0]["reason_code"] == "pypdf_fallback_degraded"
        assert review_rows[0]["doc_id"] == "doc_abc123"
        assert review_rows[0]["payload_json"]["parser_backend"] == "pypdf_fallback"
    finally:
        mgr.shutdown(wait=True)


# ---------------------------------------------------------------------------
# 3. clone_and_draft cross-tenant guard, wave6d cache scope, bilingual LRU scope
# ---------------------------------------------------------------------------


def test_stage_report_draft_blocks_cross_tenant_raw_document_overwrite() -> None:
    class _ConflictCur:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows

        def fetchall(self) -> list[dict[str, Any]]:
            return list(self._rows)

        def fetchone(self) -> dict[str, Any] | None:
            return self._rows[0] if self._rows else None

    class _ConflictConn:
        def execute(self, sql: str, _params: Any = None) -> _ConflictCur:
            low = " ".join(sql.lower().split())
            if "from raw_documents" in low and "for update" in low:
                return _ConflictCur([{"doc_id": "doc_rpt_x", "scope_tag": "project:other"}])
            raise AssertionError(f"Unexpected SQL after cross-tenant conflict: {sql}")

    fake_snapshot = ProjectAnalysisSnapshot(
        project_id="p_alpha",
        project_code="ALPHA",
        scope_tag="project:alpha",
        title="Alpha",
        polymer_family="PA66",
        status="active",
        target_spec=[],
        constraints={},
        runs=[],
    )
    with (
        patch(
            "polymer_kb.experiments.clone_and_draft.load_project_snapshot",
            return_value=fake_snapshot,
        ),
        pytest.raises(CrossTenantOverwriteError),
    ):
        stage_report_draft_for_review(
            _ConflictConn(),
            project_code="ALPHA",
            caller_scope_filter="project:alpha",
            raw_bytes=b"Run ALPHA-R99 PA66 80 wt% tensile 120 MPa\n",
            filename="report.txt",
        )


def test_wave6d_stage_report_sets_scoped_llm_cache() -> None:
    observed_scopes: list[str | None] = []

    def _fake_stage(*_args: Any, **_kwargs: Any) -> None:
        observed_scopes.append(get_active_cache_scope())

    class _Svc:
        @contextmanager
        def _connection(self) -> Iterator[Any]:
            yield types.SimpleNamespace(info=types.SimpleNamespace(dbname="polymer_kb_dev"))

    app = FastAPI()
    app.include_router(
        create_wave6d_router(
            _Svc(),
            policy_provider=lambda: AuthPolicy(mode="none"),
            require_authenticated=lambda: None,
            enforce_scope=lambda s: s,
        )
    )
    with (
        patch("polymer_kb.api.wave6d.stage_report_draft_for_review", side_effect=_fake_stage),
        patch(
            "polymer_kb.api.wave6d._check_conn_frozen_v1_write",
            return_value=None,
        ),
        patch(
            "polymer_kb.api.wave6d._resolve_target_db_name",
            return_value="polymer_kb_dev",
        ),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/v1/projects/alpha/report-drafts/extract",
            files={"file": ("report.txt", b"hello report", "text/plain")},
            data={"use_llm": "false"},
        )
    assert resp.status_code == 404
    assert observed_scopes == ["project:alpha"]


def test_bilingual_in_memory_lru_caches_are_scope_isolated() -> None:
    planner_calls = 0
    rewrite_calls = 0

    class _FakeClient:
        def extract_structured(
            self,
            _content_hash: str,
            messages: list[dict[str, str]],
            _model: str,
            _prompt_version: str = "",
            _schema_version: str = "",
            **_kwargs: Any,
        ) -> Any:
            nonlocal planner_calls, rewrite_calls
            payload = json.loads(messages[-1]["content"])
            scope = get_active_cache_scope() or "none"
            if "query_zh" in payload:
                rewrite_calls += 1
                return types.SimpleNamespace(
                    content=json.dumps({"en_query": f"PA66 tensile {scope}"}),
                    raw_text=json.dumps({"en_query": f"PA66 tensile {scope}"}),
                )
            planner_calls += 1
            body = json.dumps(
                {
                    "query_lang": "en",
                    "intent": "property_lookup",
                    "standalone_query": f"PA66 tensile {scope}",
                    "zh_query": f"PA66 拉伸强度 {scope}",
                    "en_query": f"PA66 tensile strength {scope}",
                    "sub_queries": [],
                    "soft_families": ["PA66"],
                    "soft_entities": [],
                    "lexical_synonyms": [],
                }
            )
            return types.SimpleNamespace(content=body, raw_text=body)

    client = _FakeClient()
    planner = dashscope_query_planner(client, model_id="m1", fallback_model_id=None)  # type: ignore[arg-type]
    rewriter = dashscope_bilingual_query_rewriter(client, model_id="m1", fallback_model_id=None)  # type: ignore[arg-type]

    with scoped_llm_cache("project:alpha"):
        p_a1 = planner("PA66 tensile strength")
        p_a2 = planner("PA66 tensile strength")
        r_a1 = rewriter("PA66拉伸强度是多少")
        r_a2 = rewriter("PA66拉伸强度是多少")
    with scoped_llm_cache("project:beta"):
        p_b = planner("PA66 tensile strength")
        r_b = rewriter("PA66拉伸强度是多少")

    assert planner_calls == 2
    assert rewrite_calls == 2
    assert p_a1 == p_a2
    assert p_a1.en_query != p_b.en_query
    assert r_a1 == r_a2
    assert r_a1 != r_b


# ---------------------------------------------------------------------------
# 4. portal_extras forced fb_ request_id & mineru._upload_pdf SSRF validation
# ---------------------------------------------------------------------------


def test_feedback_forces_server_fb_request_id_ignoring_headers_and_body(
    caplog: pytest.LogCaptureFixture,
) -> None:
    inserted_rows: list[dict[str, Any]] = []

    class _FbCur:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, sql: str, params: dict[str, Any]) -> None:
            if "insert into answer_feedback" in sql.lower():
                inserted_rows.append(dict(params))

        def fetchone(self) -> dict[str, Any]:
            return {"feedback_id": 1, "created_at": "2026-12-25T00:00:00+00:00"}

    class _FbConn:
        info = types.SimpleNamespace(dbname="polymer_kb_dev", transaction_status=0)
        autocommit = False

        def cursor(self, **_kwargs: Any) -> _FbCur:
            return _FbCur()

        def transaction(self) -> Any:
            return nullcontext()

    class _FbSvc:
        _conn = _FbConn()

    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "k-reader": AuthPrincipal(
                caller_id="r1",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            )
        },
    )
    app = FastAPI()
    app.include_router(
        create_portal_extras_router(
            _FbSvc(),
            policy_provider=policy,
            require_authenticated=lambda: None,
            enforce_scope=lambda s: s,
        )
    )
    install_gateway_middleware(app, auth_policy=policy, audit_log_enabled=False)

    local_settings = types.SimpleNamespace(
        gateway_deployment_profile="local_dev",
        gateway_feedback_min_role="",
        frozen_v1_db_names=("polymer_kb",),
        pg_database="polymer_kb_dev",
        database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_dev",
    )
    with (
        patch("polymer_kb.api.portal_extras.get_settings", return_value=local_settings),
        caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/v1/feedback",
            headers={"X-API-Key": "k-reader", "X-Request-ID": "spoofed_hdr_123"},
            json={
                "query": "PA66 Tg?",
                "rating": "up",
                "request_id": "spoofed_body_999",
            },
        )
    assert resp.status_code == 201
    data = resp.json()
    assert data["request_id"].startswith("fb_")
    assert data["request_id"] not in {"spoofed_hdr_123", "spoofed_body_999"}
    assert inserted_rows[0]["request_id"] == data["request_id"]
    audit = [
        json.loads(rec.getMessage())
        for rec in caplog.records
        if "answer_feedback_submitted" in rec.getMessage()
    ][-1]
    assert audit["request_id"] == data["request_id"]
    assert audit["http_request_id"] == "spoofed_hdr_123"
    assert audit["client_correlation_id"] == "spoofed_body_999"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://cdn.test/upload",
        "https://169.254.169.254/latest/meta-data",
        "https://127.0.0.1/upload",
        "https://evil.example.com/upload",
        "https://cdn.test\\@evil.example.com/upload",
    ],
)
def test_mineru_upload_pdf_rejects_ssrf_and_non_allowlisted_urls(
    tmp_path: Path,
    bad_url: str,
) -> None:
    calls: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    with (
        MinerUClient(
            tmp_path,
            api_key="mn-secret",
            base_url="https://mineru.test/api/v4",
            transport=httpx.MockTransport(_handler),
            allowed_download_hosts=("cdn.test", "oss.test"),
        ) as client,
        pytest.raises(MinerUExtractionError),
    ):
        client._upload_pdf(bad_url, b"%PDF-1.4\n%%EOF\n")
    assert calls == []


# ---------------------------------------------------------------------------
# 5. Redis fallback Prometheus gauge, per-worker audit logs & prod Redis auth
# ---------------------------------------------------------------------------


def test_redis_fallback_status_and_prometheus_gauge() -> None:
    limiter = RedisTokenBucketRateLimiter(
        rate_per_min=60,
        burst=10,
        redis_url="",
        limiter_name="test_w15a_rl",
    )
    assert limiter.using_fallback is True
    status = get_redis_fallback_status()
    assert status["test_w15a_rl"] == 1

    registry = GatewayMetricsRegistry()
    rendered = registry.render_prometheus()
    assert 'polymer_kb_redis_fallback_active{limiter="test_w15a_rl"} 1' in rendered
    assert "# TYPE polymer_kb_redis_fallback_active gauge" in rendered


def test_configure_audit_logger_per_worker_derives_pid_filename(tmp_path: Path) -> None:
    base_file = tmp_path / "audit.jsonl"
    single_cfg = Settings(
        gateway_audit_log_enabled=True,
        gateway_audit_log_file=base_file,
        gateway_audit_log_per_worker=False,
        gateway_workers=1,
    )
    h_single = configure_audit_logger(single_cfg)
    assert h_single is not None
    assert Path(h_single.baseFilename).name == "audit.jsonl"  # type: ignore[attr-defined]

    multi_cfg = Settings(
        gateway_audit_log_enabled=True,
        gateway_audit_log_file=base_file,
        gateway_audit_log_per_worker=True,
        gateway_workers=1,
    )
    h_multi = configure_audit_logger(multi_cfg)
    assert h_multi is not None
    assert Path(h_multi.baseFilename).name == f"audit.{os.getpid()}.jsonl"  # type: ignore[attr-defined]

    # Cleanup handler so tests don't hold open file descriptors
    logger = logging.getLogger(AUDIT_LOGGER_NAME)
    logger.removeHandler(h_multi)
    h_multi.close()


def test_production_policy_rejects_unauthenticated_or_weak_redis_url() -> None:
    base_kwargs = {
        "host": "127.0.0.1",
        "auth_mode": "api_key",
        "deployment_profile": "production",
        "pg_password": "StrongUniquePgPassword!2026",
        "minio_secret_key": "StrongUniqueMinioSecret!2026",
        "has_auth_credentials": True,
        "trusted_proxies": "127.0.0.1/32",
    }
    # Empty redis_url allowed in production (single-node)
    validate_public_bind_policy(**base_kwargs, redis_url="")

    # Missing password rejected
    with pytest.raises(ValueError, match="Redis URL password"):
        validate_public_bind_policy(**base_kwargs, redis_url="redis://redis:6379/0")

    # Weak password rejected
    with pytest.raises(ValueError, match="Redis URL password"):
        validate_public_bind_policy(**base_kwargs, redis_url="redis://:changeme@redis:6379/0")

    # Strong password accepted
    validate_public_bind_policy(
        **base_kwargs,
        redis_url="redis://:StrongUniqueRedisPass!2026@redis:6379/0",
    )

    # local_dev allows passwordless redis_url
    validate_public_bind_policy(
        host="127.0.0.1",
        auth_mode="none",
        deployment_profile="local_dev",
        redis_url="redis://127.0.0.1:6379/0",
    )

    # Unsupported scheme rejected
    with pytest.raises(ValueError, match="unsupported Redis URL scheme"):
        validate_public_bind_policy(
            **base_kwargs,
            redis_url="http://:StrongUniqueRedisPass!2026@redis:6379/0",
        )

    # Missing hostname on non-unix scheme rejected
    with pytest.raises(ValueError, match="missing hostname"):
        validate_public_bind_policy(
            **base_kwargs,
            redis_url="redis://:StrongUniqueRedisPass!2026@:6379/0",
        )

    # Short (<8) and weak ("redis", "secret", URL-encoded "changeme") passwords rejected
    for weak_url in (
        "redis://:short1!@redis:6379/0",
        "redis://:redis@redis:6379/0",
        "redis://:secret@redis:6379/0",
        "redis://:%63hangeme@redis:6379/0",
    ):
        with pytest.raises(ValueError, match="Redis URL password"):
            validate_public_bind_policy(**base_kwargs, redis_url=weak_url)

    # rediss:// and unix:// with strong password accepted
    validate_public_bind_policy(
        **base_kwargs,
        redis_url="rediss://:StrongUniqueRedisPass!2026@redis:6380/0",
    )
    validate_public_bind_policy(
        **base_kwargs,
        redis_url="unix://:StrongUniqueRedisPass!2026@/var/run/redis.sock?db=0",
    )


def test_multi_worker_audit_log_persists_pid_filename_after_http_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_file = tmp_path / "audit.jsonl"
    monkeypatch.setenv("GATEWAY_AUDIT_LOG_PER_WORKER", "1")
    single_cfg = Settings(
        gateway_audit_log_enabled=True,
        gateway_audit_log_file=base_file,
        gateway_audit_log_per_worker=False,
        gateway_workers=1,
    )
    # Explicit settings must ignore stale GATEWAY_AUDIT_LOG_PER_WORKER env var
    h_single = configure_audit_logger(single_cfg)
    assert h_single is not None
    assert Path(h_single.baseFilename).name == "audit.jsonl"  # type: ignore[attr-defined]

    app = FastAPI()

    @app.get("/api/v1/ping-audit")
    def _ping() -> dict[str, bool]:
        return {"ok": True}

    install_gateway_middleware(
        app,
        auth_policy=AuthPolicy(mode="none"),
        audit_log_enabled=True,
        audit_log_per_worker=True,
    )
    logger = logging.getLogger(AUDIT_LOGGER_NAME)
    with (
        patch("polymer_kb.api.middleware.get_settings", return_value=single_cfg),
        TestClient(app) as client,
    ):
        resp = client.get("/api/v1/ping-audit")
    assert resp.status_code == 200
    pid_handlers = [
        h
        for h in logger.handlers
        if getattr(h, "_polymer_kb_audit_handler", False)
    ]
    assert pid_handlers
    expected_name = f"audit.{os.getpid()}.jsonl"
    assert Path(pid_handlers[-1].baseFilename).name == expected_name  # type: ignore[attr-defined]
    assert (tmp_path / expected_name).exists()
    for handler in list(pid_handlers):
        logger.removeHandler(handler)
        handler.close()


def test_reconcile_isolates_alias_registry_per_doc_scope_v1_and_v2() -> None:
    from polymer_kb.sync import reconcile as reconcile_mod

    aliases = [
        {
            "grade_id": "g_pub",
            "alias_text": "PubAlias",
            "alias_normalized": "pubalias",
            "canonical_grade": "PA66-PUB",
            "scope_tag": "public",
        },
        {
            "grade_id": "g_beta",
            "alias_text": "BetaSecret",
            "alias_normalized": "betasecret",
            "canonical_grade": "PA66-BETA",
            "scope_tag": "project:beta",
        },
    ]

    class _ReconcileCur:
        def __init__(self, conn: _ReconcileConn) -> None:
            self._conn = conn
            self._rows: list[dict[str, Any]] = []

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            low = " ".join(sql.lower().split())
            p = params or {}
            if "information_schema.columns" in low and "entity_aliases" in low:
                self._rows = [{"has_col": True}]
            elif "from entity_aliases ea" in low:
                scope = p.get("scope_tag")
                if scope is None:
                    self._rows = list(aliases)
                else:
                    self._rows = [r for r in aliases if r["scope_tag"] == scope]
            elif "from parsed_blocks pb" in low and "join raw_documents rd" in low:
                self._rows = [
                    {
                        "block_id": "b_pub",
                        "doc_id": "doc_pub",
                        "doc_type": "TDS",
                        "polymer_family": "PA66",
                        "manufacturer": "DuPont",
                        "scope_tag": "public",
                        "file_name": "pub.pdf",
                        "page_no": 1,
                        "block_type": "text",
                        "content_text": "PubAlias BetaSecret material",
                        "bbox_json": "[]",
                        "section_path": "Body",
                        "linked_footnote_text": "",
                    },
                    {
                        "block_id": "b_beta",
                        "doc_id": "doc_beta",
                        "doc_type": "TDS",
                        "polymer_family": "PA66",
                        "manufacturer": "DuPont",
                        "scope_tag": "project:beta",
                        "file_name": "beta.pdf",
                        "page_no": 1,
                        "block_type": "text",
                        "content_text": "PubAlias BetaSecret material",
                        "bbox_json": "[]",
                        "section_path": "Body",
                        "linked_footnote_text": "",
                    },
                ]
            elif "from raw_documents" in low:
                self._rows = [
                    {"doc_id": "doc_pub", "scope_tag": "public"},
                    {"doc_id": "doc_beta", "scope_tag": "project:beta"},
                ]
            else:
                self._rows = []

        def fetchall(self) -> list[dict[str, Any]]:
            return list(self._rows)

        def fetchone(self) -> dict[str, Any] | None:
            return self._rows[0] if self._rows else None

    class _ReconcileConn:
        autocommit = False
        info = types.SimpleNamespace(transaction_status=0)

        def cursor(self, **_kwargs: Any) -> _ReconcileCur:
            return _ReconcileCur(self)

        def rollback(self) -> None:
            return None

    conn = _ReconcileConn()
    seen_v1: dict[str, dict[str, Any]] = {}
    with patch.object(
        reconcile_mod,
        "load_admissible_parsed_chunk",
        side_effect=lambda _c, cid, reg: seen_v1.__setitem__(cid, dict(reg)) or None,
    ):
        report = reconcile_mod.ReconcileReport(
            expected_parsed_chunks=2,
            actual_parsed_chunks=0,
            missing_parsed_chunks=["b_pub", "b_beta"],
            extra_parsed_chunks=[],
            expected_property_cards=0,
            actual_property_cards=0,
            missing_property_cards=[],
            extra_property_cards=[],
        )
        reconcile_mod._build_missing(conn, report, {})  # type: ignore[arg-type]

    assert "PubAlias" in seen_v1["b_pub"]
    assert "BetaSecret" not in seen_v1["b_pub"]
    assert "BetaSecret" in seen_v1["b_beta"]
    assert "PubAlias" not in seen_v1["b_beta"]

    seen_v2: dict[str, dict[str, Any]] = {}
    with patch.object(
        reconcile_mod,
        "build_v2_parsed_chunks",
        side_effect=lambda row, _doc, alias_registry: (
            seen_v2.__setitem__(row["block_id"], dict(alias_registry)) or []
        ),
    ):
        reconcile_mod._expected_parsed_v2(conn, None, None)  # type: ignore[arg-type]

    assert "PubAlias" in seen_v2["b_pub"]
    assert "BetaSecret" not in seen_v2["b_pub"]
    assert "BetaSecret" in seen_v2["b_beta"]
    assert "PubAlias" not in seen_v2["b_beta"]

