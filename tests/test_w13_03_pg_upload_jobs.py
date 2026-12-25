"""Tests for W13-03 Slice 1: PostgreSQL persistent multi-worker upload jobs."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.errors import UndefinedTable
from psycopg.rows import dict_row

from polymer_kb.api.auth import AuthPolicy, AuthPrincipal, GatewayAuthError
from polymer_kb.api.document_upload import (
    DocumentUploadJobManager,
    UploadQueueFullError,
    create_document_upload_router,
)
from polymer_kb.config import get_settings

ROOT = Path(__file__).resolve().parents[1]
SQL_008_PATH = ROOT / "sql" / "008_document_upload_jobs.sql"


class _InMemoryPgJobStore:
    """Thread-safe fake PostgreSQL store supporting the parameterized job SQL."""

    def __init__(self, *, db_name: str = "polymer_kb_test") -> None:
        self.db_name = db_name
        self.rows: dict[str, dict[str, Any]] = {}
        self.fail_with: BaseException | None = None
        self.fail_on_ops: dict[str, BaseException] = {}
        self.executed_sql: list[str] = []
        self.commits = 0
        self.rollbacks = 0

    def _check_error(self, sql: str) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        upper = sql.upper()
        for op, exc in self.fail_on_ops.items():
            if op.upper() in upper:
                raise exc

    def _parse_dt(self, val: Any) -> datetime:
        if isinstance(val, datetime):
            return val if val.tzinfo is not None else val.replace(tzinfo=UTC)
        if isinstance(val, str):
            parsed = datetime.fromisoformat(val)
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        return datetime.now(UTC)

    @contextmanager
    def connection(self) -> Iterator[_FakeJobConn]:
        conn = _FakeJobConn(self)
        yield conn


_STATUS_RANK = {
    "queued": 0,
    "parsing": 1,
    "ingesting": 2,
    "syncing": 3,
    "completed": 4,
    "failed": 4,
}


class _FakeJobCursor:
    def __init__(self, store: _InMemoryPgJobStore) -> None:
        self._store = store
        self._rows: list[dict[str, Any]] = []
        self.rowcount = 0

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        normalized = " ".join(sql.split())
        self._store.executed_sql.append(normalized)
        self._store._check_error(normalized)
        p = params or {}
        now = datetime.now(UTC)
        self._rows = []
        self.rowcount = 0

        if "pg_advisory_xact_lock" in normalized:
            self.rowcount = 1
            return

        if normalized.startswith("INSERT INTO document_upload_jobs"):
            job_id = str(p["job_id"])
            warnings_raw = p.get("warnings_json", "[]")
            warnings = (
                json.loads(warnings_raw) if isinstance(warnings_raw, str) else list(warnings_raw)
            )
            new_status = str(p["status"])
            existing = self._store.rows.get(job_id)
            if existing is not None:
                if existing["status"] in {"completed", "failed"}:
                    return
                if _STATUS_RANK.get(new_status, -1) < _STATUS_RANK.get(existing["status"], -1):
                    return
            record = {
                "job_id": job_id,
                "status": new_status,
                "file_name": str(p["file_name"]),
                "doc_type": str(p["doc_type"]),
                "polymer_family": str(p["polymer_family"]),
                "scope_tag": str(p["scope_tag"]),
                "parser_backend": p.get("parser_backend"),
                "doc_id": p.get("doc_id"),
                "blocks_count": int(p.get("blocks_count") or 0),
                "properties_count": int(p.get("properties_count") or 0),
                "outbox_enqueued": int(p.get("outbox_enqueued") or 0),
                "synced_chunks": int(p.get("synced_chunks") or 0),
                "warnings_json": warnings,
                "error": p.get("error"),
                "worker_id": p.get("worker_id"),
                "created_at": existing["created_at"] if existing is not None else now,
                "updated_at": now,
                "completed_at": now if p.get("is_terminal") else None,
            }
            self._store.rows[job_id] = record
            self.rowcount = 1
            return

        if normalized.startswith("UPDATE document_upload_jobs") and "RETURNING job_id" in normalized:
            cutoff = now - timedelta(seconds=float(p["stale_s"]))
            reaped: list[dict[str, Any]] = []
            for job_id, row in self._store.rows.items():
                if row["status"] in {"queued", "parsing", "ingesting", "syncing"} and (
                    row["updated_at"] < cutoff
                ):
                    row["status"] = "failed"
                    row["error"] = str(p["error"])
                    row["updated_at"] = now
                    row["completed_at"] = now
                    reaped.append({"job_id": job_id})
            self._rows = reaped
            self.rowcount = len(reaped)
            return

        if normalized.startswith("UPDATE document_upload_jobs"):
            job_id = str(p["job_id"])
            row = self._store.rows.get(job_id)
            if row is None:
                return
            if row["status"] in {"completed", "failed"}:
                return
            if int(p.get("status_rank", -1)) < _STATUS_RANK.get(row["status"], -1):
                return
            warnings_raw = p.get("warnings_json", "[]")
            warnings = (
                json.loads(warnings_raw) if isinstance(warnings_raw, str) else list(warnings_raw)
            )
            row["status"] = str(p["status"])
            row["parser_backend"] = p.get("parser_backend")
            row["doc_id"] = p.get("doc_id")
            row["blocks_count"] = int(p.get("blocks_count") or 0)
            row["properties_count"] = int(p.get("properties_count") or 0)
            row["outbox_enqueued"] = int(p.get("outbox_enqueued") or 0)
            row["synced_chunks"] = int(p.get("synced_chunks") or 0)
            row["warnings_json"] = warnings
            row["error"] = p.get("error")
            row["worker_id"] = p.get("worker_id")
            row["updated_at"] = now
            if p.get("is_terminal"):
                row["completed_at"] = row["completed_at"] or now
            else:
                row["completed_at"] = None
            self.rowcount = 1
            return

        if normalized.startswith("DELETE FROM document_upload_jobs"):
            job_id = str(p["job_id"])
            if job_id in self._store.rows:
                del self._store.rows[job_id]
                self.rowcount = 1
            return

        if "COUNT(*)::int AS active_count" in normalized:
            cutoff = now - timedelta(seconds=float(p["stale_s"]))
            exclude_id = p.get("job_id")
            count = sum(
                1
                for row in self._store.rows.values()
                if row["status"] in {"queued", "parsing", "ingesting", "syncing"}
                and row["updated_at"] >= cutoff
                and (exclude_id is None or row["job_id"] != str(exclude_id))
            )
            self._rows = [{"active_count": count}]
            self.rowcount = 1
            return

        if "FROM document_upload_jobs WHERE job_id =" in normalized:
            row = self._store.rows.get(str(p["job_id"]))
            if row is not None:
                self._rows = [dict(row)]
                self.rowcount = 1
            return

        if "FROM document_upload_jobs WHERE scope_tag =" in normalized:
            scope_tag = str(p["scope_tag"])
            limit = int(p["limit"])
            matching = [
                dict(row) for row in self._store.rows.values() if row["scope_tag"] == scope_tag
            ]
            matching.sort(key=lambda r: r["created_at"], reverse=True)
            self._rows = matching[:limit]
            self.rowcount = len(self._rows)
            return

        raise AssertionError(f"Unexpected SQL in fake store: {normalized}")

    def fetchone(self) -> dict[str, Any] | None:
        return dict(self._rows[0]) if self._rows else None

    def fetchall(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._rows]


class _FakeJobConn:
    def __init__(self, store: _InMemoryPgJobStore) -> None:
        self._store = store
        self.autocommit = False
        self.info = SimpleNamespace(dbname=store.db_name)

    def cursor(self, **_kwargs: Any) -> _FakeJobCursor:
        return _FakeJobCursor(self._store)

    def commit(self) -> None:
        self._store.commits += 1

    def rollback(self) -> None:
        self._store.rollbacks += 1


def _build_scoped_app(
    manager: DocumentUploadJobManager,
    *,
    allowed_scope: str,
) -> FastAPI:
    app = FastAPI()
    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "test-key": AuthPrincipal(
                caller_id="caller-1",
                key_id="k1",
                role="writer",
                allowed_scopes=frozenset({allowed_scope}),
                authenticated=True,
            )
        },
    )

    def _enforce_scope(requested: str) -> str:
        if requested != allowed_scope:
            raise GatewayAuthError(status_code=403, code="FORBIDDEN_SCOPE", message="forbidden")
        return allowed_scope

    app.include_router(
        create_document_upload_router(
            SimpleNamespace(),
            policy_provider=lambda: policy,
            require_authenticated=lambda: None,
            enforce_scope=_enforce_scope,
            job_manager=manager,
        )
    )
    return app


def _derive_stress_db_url() -> str | None:
    try:
        raw_url = (get_settings().database_url or "").strip()
    except Exception:  # noqa: BLE001 - optional live PG test
        return None
    if not raw_url:
        return None
    parsed = urlsplit(raw_url)
    target = urlunsplit(
        (parsed.scheme, parsed.netloc, "/polymer_kb_stress100", parsed.query, parsed.fragment)
    )
    return target


def test_sql_008_exists_idempotent_and_001_to_007_untouched() -> None:
    assert SQL_008_PATH.is_file()
    sql_text = SQL_008_PATH.read_text(encoding="utf-8")

    assert "CREATE TABLE IF NOT EXISTS document_upload_jobs" in sql_text
    for col in (
        "job_id VARCHAR(64) PRIMARY KEY",
        "status VARCHAR(24) NOT NULL",
        "file_name VARCHAR(256) NOT NULL",
        "doc_type VARCHAR(32) NOT NULL",
        "polymer_family VARCHAR(32) NOT NULL",
        "scope_tag VARCHAR(128) NOT NULL",
        "parser_backend VARCHAR(32)",
        "doc_id VARCHAR(64)",
        "blocks_count INTEGER NOT NULL DEFAULT 0",
        "properties_count INTEGER NOT NULL DEFAULT 0",
        "outbox_enqueued INTEGER NOT NULL DEFAULT 0",
        "synced_chunks INTEGER NOT NULL DEFAULT 0",
        "warnings_json JSONB NOT NULL DEFAULT '[]'::jsonb",
        "error TEXT",
        "worker_id VARCHAR(128)",
        "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
        "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
        "completed_at TIMESTAMPTZ",
    ):
        assert col in sql_text

    assert "CREATE INDEX IF NOT EXISTS idx_doc_upload_jobs_scope_created" in sql_text
    assert "CREATE INDEX IF NOT EXISTS idx_doc_upload_jobs_active_status" in sql_text
    assert re.search(
        r"WHERE\s+status\s+IN\s*\(\s*'queued'\s*,\s*'parsing'\s*,\s*'ingesting'\s*,\s*'syncing'\s*\)",
        sql_text,
    )

    # Confirm sql/001..007 have zero tracked modifications
    diff = subprocess.run(
        ["git", "diff", "--name-only", "--", "sql"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    changed = [line.strip() for line in diff.stdout.splitlines() if line.strip()]
    for path_str in changed:
        assert not re.search(r"sql/00[1-7]_", path_str), f"Forbidden edit to {path_str}"


def test_import_performs_no_db_or_network_io() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import polymer_kb.api.document_upload as m; assert m.DocumentUploadJobManager",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0


def test_cross_worker_persistence_peek_list_and_discard() -> None:
    store = _InMemoryPgJobStore()
    worker_a = DocumentUploadJobManager(conn_provider=store.connection, worker_id="worker-a:101")
    worker_b = DocumentUploadJobManager(conn_provider=store.connection, worker_id="worker-b:202")

    job_id = worker_a.reserve_slot()
    created = worker_a.commit_reserved_job(
        job_id,
        file_name="pa66_tds.pdf",
        doc_type="TDS",
        polymer_family="PA66",
        scope_tag="tenant_a",
    )
    assert created.status == "queued"
    assert store.rows[job_id]["worker_id"] == "worker-a:101"

    worker_a.update_job(job_id, status="parsing")
    worker_a.update_job(
        job_id,
        status="ingesting",
        parser_backend="pypdf_fallback",
        warnings=["fallback warning"],
    )
    worker_a.append_warning(job_id, "no dashscope key")
    worker_a.update_job(
        job_id,
        status="completed",
        doc_id="doc_abc123456789",
        blocks_count=12,
        properties_count=7,
        outbox_enqueued=19,
        synced_chunks=19,
    )

    # Worker B has completely empty in-memory _jobs and reads purely from PG
    assert job_id not in worker_b._jobs
    seen = worker_b.peek_job(job_id)
    assert seen is not None
    assert seen.job_id == job_id
    assert seen.status == "completed"
    assert seen.file_name == "pa66_tds.pdf"
    assert seen.doc_type == "TDS"
    assert seen.polymer_family == "PA66"
    assert seen.scope_tag == "tenant_a"
    assert seen.parser_backend == "pypdf_fallback"
    assert seen.doc_id == "doc_abc123456789"
    assert seen.blocks_count == 12
    assert seen.properties_count == 7
    assert seen.outbox_enqueued == 19
    assert seen.synced_chunks == 19
    assert seen.warnings == ["fallback warning", "no dashscope key"]

    # Create a job in tenant_b on Worker A; Worker B must strictly isolate scopes
    job_b = worker_a.create_job(
        file_name="secret_b.pdf",
        doc_type="PAPER",
        polymer_family="PEEK",
        scope_tag="tenant_b",
    )
    listed_a = worker_b.list_jobs("tenant_a", limit=20)
    assert [j.job_id for j in listed_a] == [job_id]
    listed_b = worker_b.list_jobs("tenant_b", limit=20)
    assert [j.job_id for j in listed_b] == [job_b.job_id]

    # Discard deletes from both memory and PG
    worker_a.discard_job(job_b.job_id)
    assert worker_b.peek_job(job_b.job_id) is None
    assert worker_b.list_jobs("tenant_b", limit=20) == []


def test_cross_worker_http_anti_enumeration_and_list_isolation() -> None:
    store = _InMemoryPgJobStore()
    worker_a = DocumentUploadJobManager(conn_provider=store.connection, worker_id="worker-a:1")
    worker_b = DocumentUploadJobManager(conn_provider=store.connection, worker_id="worker-b:2")

    job_a = worker_a.create_job(
        file_name="tenant_a_doc.pdf",
        doc_type="TDS",
        polymer_family="PA66",
        scope_tag="tenant_a",
    )
    worker_a.update_job(
        job_a.job_id,
        status="completed",
        doc_id="doc_tenant_a",
        blocks_count=5,
        properties_count=2,
        warnings=["ok"],
    )
    job_b = worker_a.create_job(
        file_name="tenant_b_doc.pdf",
        doc_type="PATENT",
        polymer_family="PC",
        scope_tag="tenant_b",
    )

    # Tenant A polls Worker B (empty memory) -> 200
    client_a = TestClient(_build_scoped_app(worker_b, allowed_scope="tenant_a"))
    resp_ok = client_a.get(f"/api/v1/documents/jobs/{job_a.job_id}")
    assert resp_ok.status_code == 200
    payload = resp_ok.json()
    assert payload["job_id"] == job_a.job_id
    assert payload["status"] == "completed"
    assert payload["blocks_count"] == 5
    assert payload["warnings"] == ["ok"]

    # Tenant B polls Worker B for Tenant A's job -> 404 (anti-enumeration)
    client_b = TestClient(_build_scoped_app(worker_b, allowed_scope="tenant_b"))
    resp_denied = client_b.get(f"/api/v1/documents/jobs/{job_a.job_id}")
    assert resp_denied.status_code == 404
    assert resp_denied.json() == {"detail": "job_not_found"}

    # Scoped listing isolates tenants cleanly
    list_a = client_a.get("/api/v1/documents/jobs", params={"caller_scope_filter": "tenant_a"})
    assert list_a.status_code == 200
    assert [j["job_id"] for j in list_a.json()["jobs"]] == [job_a.job_id]

    list_b = client_b.get("/api/v1/documents/jobs", params={"caller_scope_filter": "tenant_b"})
    assert list_b.status_code == 200
    assert [j["job_id"] for j in list_b.json()["jobs"]] == [job_b.job_id]

    # When PG read fails transiently, endpoints fail explicitly with HTTP 503
    # (no silent single-worker memory split-brain).
    local_job = worker_b.create_job(
        file_name="local_only.pdf",
        doc_type="TDS",
        polymer_family="ABS",
        scope_tag="tenant_a",
    )
    store.fail_with = RuntimeError("pg down")
    r_get_down = client_a.get(f"/api/v1/documents/jobs/{local_job.job_id}")
    assert r_get_down.status_code == 503
    assert r_get_down.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    list_down = client_a.get(
        "/api/v1/documents/jobs", params={"caller_scope_filter": "tenant_a"}
    )
    assert list_down.status_code == 503
    assert list_down.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


def test_list_jobs_merges_local_and_remote_preferring_newer_terminal_state() -> None:
    store = _InMemoryPgJobStore()
    worker_a = DocumentUploadJobManager(conn_provider=store.connection, worker_id="worker-a")
    worker_b = DocumentUploadJobManager(conn_provider=store.connection, worker_id="worker-b")

    job = worker_a.create_job(
        file_name="merge_test.pdf",
        doc_type="TDS",
        polymer_family="PA6",
        scope_tag="public",
    )
    # Force an older local copy in worker_b while store advances to completed
    old_local = job.model_copy(
        update={
            "status": "parsing",
            "updated_at": (datetime.now(UTC) - timedelta(seconds=30)).isoformat(),
        }
    )
    from polymer_kb.api.document_upload import _JobRecord

    worker_b._jobs[job.job_id] = _JobRecord(status=old_local, seq=1, done=threading.Event())
    worker_a.update_job(job.job_id, status="completed", blocks_count=9)

    merged = worker_b.list_jobs("public", limit=10)
    assert len(merged) == 1
    assert merged[0].status == "completed"
    assert merged[0].blocks_count == 9


def test_cluster_capacity_and_reap_stale_jobs() -> None:
    store = _InMemoryPgJobStore()
    worker_a = DocumentUploadJobManager(
        conn_provider=store.connection,
        max_active_jobs=2,
        worker_id="worker-a",
        stale_job_timeout_s=60.0,
    )
    worker_b = DocumentUploadJobManager(
        conn_provider=store.connection,
        max_active_jobs=2,
        worker_id="worker-b",
        stale_job_timeout_s=60.0,
    )

    # Worker A occupies both cluster slots
    j1 = worker_a.create_job(
        file_name="a1.pdf", doc_type="TDS", polymer_family="PA66", scope_tag="public"
    )
    j2 = worker_a.create_job(
        file_name="a2.pdf", doc_type="TDS", polymer_family="PA66", scope_tag="public"
    )
    assert worker_b.count_cluster_active_jobs() == 2

    # Worker B cannot reserve a slot because cluster capacity is full
    with pytest.raises(UploadQueueFullError):
        worker_b.reserve_slot()
    assert worker_b._reserved_slots == 0

    # Simulate j1 timing out (stale beyond 60s)
    store.rows[j1.job_id]["updated_at"] = datetime.now(UTC) - timedelta(seconds=120)
    worker_a._jobs[j1.job_id].status = worker_a._jobs[j1.job_id].status.model_copy(
        update={"updated_at": (datetime.now(UTC) - timedelta(seconds=120)).isoformat()}
    )

    assert worker_b.count_cluster_active_jobs(stale_after_s=60.0) == 1
    reaped = worker_a.reap_stale_jobs(stale_after_s=60.0)
    assert reaped == 1

    # Reaped job is marked failed in both PG and worker_a memory
    assert store.rows[j1.job_id]["status"] == "failed"
    assert (
        store.rows[j1.job_id]["error"] == "Worker terminated or timed out before completing job."
    )
    assert store.rows[j1.job_id]["completed_at"] is not None
    assert worker_a.peek_job(j1.job_id).status == "failed"  # type: ignore[union-attr]
    assert worker_a.peek_job(j2.job_id).status == "queued"  # type: ignore[union-attr]

    # Cluster slot is now freed for Worker B
    slot = worker_b.reserve_slot()
    assert slot.startswith("job_")
    worker_b.release_slot()

    # Transient PG failure on count_active must fail explicitly (no silent split-brain)
    # and release the reserved slot cleanly.
    from polymer_kb.api.document_upload import UploadJobStoreUnavailableError

    store.fail_with = RuntimeError("network blip")
    with pytest.raises(UploadJobStoreUnavailableError):
        worker_b.reserve_slot()
    assert worker_b._reserved_slots == 0


def test_undefined_table_and_frozen_v1_degrade_safely() -> None:
    # 1. UndefinedTable degrades cleanly to in-memory mode
    missing_table_store = _InMemoryPgJobStore()
    missing_table_store.fail_with = UndefinedTable('relation "document_upload_jobs" does not exist')
    mgr = DocumentUploadJobManager(conn_provider=missing_table_store.connection)

    slot = mgr.reserve_slot()
    job = mgr.commit_reserved_job(
        slot,
        file_name="offline.pdf",
        doc_type="TDS",
        polymer_family="PP",
        scope_tag="public",
    )
    assert mgr.update_job(job.job_id, status="completed", blocks_count=3) is not None
    assert mgr.peek_job(job.job_id).status == "completed"  # type: ignore[union-attr]
    assert len(mgr.list_jobs("public")) == 1
    assert mgr.count_cluster_active_jobs() == 0
    assert mgr.reap_stale_jobs() == 0
    mgr.discard_job(job.job_id)
    assert mgr.peek_job(job.job_id) is None

    # 2. Frozen v1 database (polymer_kb) refuses writes silently
    frozen_store = _InMemoryPgJobStore(db_name="polymer_kb")
    frozen_mgr = DocumentUploadJobManager(conn_provider=frozen_store.connection)
    fj = frozen_mgr.create_job(
        file_name="no_write.pdf",
        doc_type="TDS",
        polymer_family="PE",
        scope_tag="public",
    )
    frozen_mgr.update_job(fj.job_id, status="completed")
    assert frozen_store.rows == {}
    assert frozen_store.executed_sql == []

    # DSN guard blocks even opening a connection to frozen v1 on ALL read/write paths
    called = 0

    def _boom_provider() -> Any:
        nonlocal called
        called += 1
        raise AssertionError("Must not open connection to frozen v1 DSN")

    dsn_frozen_mgr = DocumentUploadJobManager(
        database_url="postgresql://user:pass@localhost:5432/polymer_kb",
        conn_provider=_boom_provider,
    )
    rs = dsn_frozen_mgr.reserve_slot()
    cj = dsn_frozen_mgr.commit_reserved_job(
        rs,
        file_name="no_conn.pdf",
        doc_type="TDS",
        polymer_family="PE",
        scope_tag="public",
    )
    dsn_frozen_mgr.update_job(cj.job_id, status="parsing")
    dsn_frozen_mgr.peek_job(cj.job_id)
    dsn_frozen_mgr.peek_job("job_missing_on_frozen")
    dsn_frozen_mgr.get_job(cj.job_id)
    dsn_frozen_mgr.get_job("job_missing_on_frozen")
    dsn_frozen_mgr.list_jobs("public")
    dsn_frozen_mgr.count_cluster_active_jobs()
    dsn_frozen_mgr.reap_stale_jobs()
    dsn_frozen_mgr.discard_job(cj.job_id)
    assert called == 0


def test_real_postgres_008_migration_and_multi_worker_roundtrip() -> None:
    db_url = _derive_stress_db_url()
    if not db_url:
        pytest.skip("No DATABASE_URL configured for live PG check")
    assert urlsplit(db_url).path.lstrip("/").lower() != "polymer_kb"

    try:
        probe = psycopg.connect(db_url, connect_timeout=2)
        probe.close()
    except (psycopg.OperationalError, OSError):
        pytest.skip("Local polymer_kb_stress100 PostgreSQL is unreachable")

    schema_name = f"w13_03_test_{uuid.uuid4().hex[:10]}"
    sql_008 = SQL_008_PATH.read_text(encoding="utf-8")

    @contextmanager
    def _schema_conn() -> Iterator[psycopg.Connection[Any]]:
        with psycopg.connect(db_url, row_factory=dict_row) as conn:
            conn.execute(f'SET search_path TO "{schema_name}"')
            yield conn

    admin_conn = psycopg.connect(db_url, autocommit=True)
    try:
        admin_conn.execute(f'CREATE SCHEMA "{schema_name}"')
        with _schema_conn() as conn:
            # Execute migration TWICE to verify real PostgreSQL idempotency
            conn.execute(sql_008)
            conn.execute(sql_008)
            conn.commit()

        worker_a = DocumentUploadJobManager(
            conn_provider=_schema_conn,
            worker_id="pg-worker-a",
            max_active_jobs=2,
        )
        worker_b = DocumentUploadJobManager(
            conn_provider=_schema_conn,
            worker_id="pg-worker-b",
            max_active_jobs=2,
        )

        slot = worker_a.reserve_slot()
        job = worker_a.commit_reserved_job(
            slot,
            file_name="real_pg.pdf",
            doc_type="TDS",
            polymer_family="PA66",
            scope_tag="tenant_real",
        )
        assert worker_b.count_cluster_active_jobs() == 1

        worker_a.update_job(
            job.job_id,
            status="completed",
            parser_backend="mineru",
            doc_id="doc_real123456",
            blocks_count=8,
            properties_count=4,
            outbox_enqueued=12,
            synced_chunks=12,
            warnings=["warn-1"],
        )

        fetched = worker_b.peek_job(job.job_id)
        assert fetched is not None
        assert fetched.status == "completed"
        assert fetched.doc_id == "doc_real123456"
        assert fetched.warnings == ["warn-1"]
        assert [j.job_id for j in worker_b.list_jobs("tenant_real")] == [job.job_id]
        assert worker_b.list_jobs("tenant_other") == []

        # Insert stale active row directly and verify reaper cleans it up
        stale_id = f"job_stale_{uuid.uuid4().hex[:8]}"
        with _schema_conn() as conn:
            conn.execute(
                """
                INSERT INTO document_upload_jobs (
                    job_id, status, file_name, doc_type, polymer_family, scope_tag,
                    worker_id, created_at, updated_at
                ) VALUES (
                    %(job_id)s, 'parsing', 'stale.pdf', 'TDS', 'PEEK', 'tenant_real',
                    'crashed-worker', NOW() - interval '2 hours', NOW() - interval '2 hours'
                )
                """,
                {"job_id": stale_id},
            )
            conn.commit()

        assert worker_b.count_cluster_active_jobs(stale_after_s=60.0) == 0
        assert worker_b.reap_stale_jobs(stale_after_s=60.0) == 1
        reaped_job = worker_b.peek_job(stale_id)
        assert reaped_job is not None
        assert reaped_job.status == "failed"
        assert reaped_job.error == "Worker terminated or timed out before completing job."

        # Delayed update cannot overwrite reaped failed row in real PostgreSQL
        worker_a._persist_update_job(reaped_job.model_copy(update={"status": "completed"}))
        worker_a._persist_upsert_job(reaped_job.model_copy(update={"status": "completed"}))
        still_failed = worker_b.peek_job(stale_id)
        assert still_failed is not None
        assert still_failed.status == "failed"

        # Delayed regression cannot overwrite completed row in real PostgreSQL
        worker_a._persist_update_job(fetched.model_copy(update={"status": "ingesting"}))
        still_done = worker_b.peek_job(job.job_id)
        assert still_done is not None
        assert still_done.status == "completed"

        worker_a.discard_job(job.job_id)
        assert worker_b.peek_job(job.job_id) is None
    finally:
        admin_conn.execute(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE')
        admin_conn.close()


def test_router_auto_binds_non_frozen_service_only() -> None:
    from polymer_kb.api.document_upload import _build_service_conn_provider

    # Fake non-psycopg _conn with no _database_url -> pure in-memory (None, None)
    fake_service = SimpleNamespace(_conn=SimpleNamespace(info=SimpleNamespace(dbname="test_db")))
    assert _build_service_conn_provider(fake_service) == (None, None)

    # Frozen v1 _database_url -> refused (None, None)
    frozen_service = SimpleNamespace(_database_url="postgresql://u:p@localhost:5432/polymer_kb")
    assert _build_service_conn_provider(frozen_service) == (None, None)

    # Non-frozen _database_url without _connection factory -> uses pooled connect(db_url)
    live_service = SimpleNamespace(
        _database_url="postgresql://u:p@localhost:5432/polymer_kb_isolated_test"
    )
    db_url, provider = _build_service_conn_provider(live_service)
    assert db_url == live_service._database_url
    assert provider is None

    # Non-frozen _database_url with _connection factory and no shared _conn -> binds factory
    store = _InMemoryPgJobStore(db_name="polymer_kb_isolated_test")
    pooled_service = SimpleNamespace(
        _database_url="postgresql://u:p@localhost:5432/polymer_kb_isolated_test",
        _connection=store.connection,
    )
    db_url2, provider2 = _build_service_conn_provider(pooled_service)
    assert db_url2 == pooled_service._database_url
    assert callable(provider2)

    # Explicit custom job_manager is reused untouched
    custom_mgr = DocumentUploadJobManager(worker_id="custom-mgr")
    policy = AuthPolicy(mode="none")
    router = create_document_upload_router(
        live_service,
        policy_provider=lambda: policy,
        require_authenticated=lambda: None,
        enforce_scope=lambda s: s,
        job_manager=custom_mgr,
    )
    job = custom_mgr.create_job(
        file_name="reused.pdf",
        doc_type="TDS",
        polymer_family="PA66",
        scope_tag="public",
    )
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    resp = client.get(f"/api/v1/documents/jobs/{job.job_id}")
    assert resp.status_code == 200
    assert resp.json()["job_id"] == job.job_id


def test_create_app_binds_pg_persistence_for_non_frozen_db_only() -> None:
    from polymer_kb.api.app import create_app
    from polymer_kb.api.schemas import HealthResponse

    store = _InMemoryPgJobStore(db_name="polymer_kb_isolated_test")
    live_service = SimpleNamespace(
        _database_url="postgresql://u:p@localhost:5432/polymer_kb_isolated_test",
        _connection=store.connection,
        health=lambda: HealthResponse(status="ok"),
    )
    app_live = create_app(service=live_service, auth_policy=AuthPolicy(mode="none"))
    live_mgr = app_live.state.document_upload_manager
    assert live_mgr._has_persistence() is True

    # /healthz must not perform any DB queries
    with TestClient(app_live) as client_live:
        health = client_live.get("/healthz")
        assert health.status_code == 200
        assert store.executed_sql == []

        # Job created on app_live is persisted and visible to a second worker
        job = live_mgr.create_job(
            file_name="app_live.pdf",
            doc_type="TDS",
            polymer_family="PA66",
            scope_tag="public",
        )
        worker_b = DocumentUploadJobManager(conn_provider=store.connection, worker_id="worker-b")
        fetched = worker_b.peek_job(job.job_id)
        assert fetched is not None
        assert fetched.job_id == job.job_id
        assert fetched.file_name == "app_live.pdf"

        # And a job created by worker_b is visible via app_live HTTP endpoint
        job_b = worker_b.create_job(
            file_name="from_worker_b.pdf",
            doc_type="PAPER",
            polymer_family="PEEK",
            scope_tag="public",
        )
        resp = client_live.get(f"/api/v1/documents/jobs/{job_b.job_id}")
        assert resp.status_code == 200
        assert resp.json()["file_name"] == "from_worker_b.pdf"

    # Frozen v1 service stays strictly in-memory and never touches its connection factory
    frozen_called = False

    def _forbid_conn() -> Any:
        nonlocal frozen_called
        frozen_called = True
        raise AssertionError("Frozen v1 connection must never be opened")

    frozen_service = SimpleNamespace(
        _database_url="postgresql://u:p@localhost:5432/polymer_kb",
        _connection=_forbid_conn,
    )
    app_frozen = create_app(service=frozen_service, auth_policy=AuthPolicy(mode="none"))
    frozen_mgr = app_frozen.state.document_upload_manager
    assert frozen_mgr._has_persistence() is False
    frozen_job = frozen_mgr.create_job(
        file_name="frozen_mem_only.pdf",
        doc_type="TDS",
        polymer_family="PP",
        scope_tag="public",
    )
    assert frozen_mgr.peek_job(frozen_job.job_id) is not None
    assert frozen_called is False


def test_b1_upload_document_runs_manager_db_ops_off_event_loop() -> None:
    import asyncio
    import io
    from unittest.mock import patch

    from fastapi import UploadFile

    from polymer_kb.api import document_upload as upload_mod

    loop_thread_id: int | None = None
    observed: dict[str, int] = {}

    class _TrackingManager(DocumentUploadJobManager):
        def reserve_slot(self, *, job_id: str | None = None) -> str:
            observed["reserve_slot"] = threading.get_ident()
            return super().reserve_slot(job_id=job_id)

        def commit_reserved_job(self, job_id: str, **kwargs: Any) -> Any:
            observed["commit_reserved_job"] = threading.get_ident()
            return super().commit_reserved_job(job_id, **kwargs)

        def discard_job(self, job_id: str) -> None:
            observed["discard_job"] = threading.get_ident()
            super().discard_job(job_id)

    mgr = _TrackingManager()
    policy = AuthPolicy(mode="none")
    router = create_document_upload_router(
        SimpleNamespace(_conn=SimpleNamespace(info=SimpleNamespace(dbname="polymer_kb_test"))),
        policy_provider=lambda: policy,
        require_authenticated=lambda: None,
        enforce_scope=lambda s: s,
        job_manager=mgr,
    )
    upload_endpoint = next(
        r.endpoint for r in router.routes if getattr(r, "path", "") == "/api/v1/documents/upload"
    )

    async def _invoke() -> Any:
        nonlocal loop_thread_id
        loop_thread_id = threading.get_ident()
        fake_pdf = UploadFile(
            filename="loop_check.pdf",
            file=io.BytesIO(b"%PDF-1.4\n1 0 obj\n%%EOF\n"),
        )
        with patch.object(upload_mod, "_run_upload_pipeline", lambda **_kw: None):
            return await upload_endpoint(file=fake_pdf, allow_v1_write=True)

    result = asyncio.run(_invoke())
    assert result.status == "queued"
    assert loop_thread_id is not None
    assert observed["reserve_slot"] != loop_thread_id
    assert observed["commit_reserved_job"] != loop_thread_id
    mgr.shutdown(wait=True, cancel_futures=False)


def test_b2_never_borrows_shared_service_conn() -> None:
    from polymer_kb.api.document_upload import _build_service_conn_provider

    shared_conn = SimpleNamespace(info=SimpleNamespace(dbname="polymer_kb_isolated_test"))
    # Even with an isolated _database_url, presence of shared _conn disables borrowing
    svc_with_conn = SimpleNamespace(
        _database_url="postgresql://u:p@localhost:5432/polymer_kb_isolated_test",
        _conn=shared_conn,
        _connection=lambda: shared_conn,
    )
    assert _build_service_conn_provider(svc_with_conn) == (None, None)


def test_m1_active_non_frozen_pg_database_keeps_persistence_enabled() -> None:
    from unittest.mock import patch

    from polymer_kb.api import document_upload as upload_mod
    from polymer_kb.api.app import create_app

    store = _InMemoryPgJobStore(db_name="polymer_kb_stress100")
    stress_settings = SimpleNamespace(
        pg_database="polymer_kb_stress100",
        database_url="postgresql://u:p@localhost:5432/polymer_kb_stress100",
    )
    stress_service = SimpleNamespace(
        _database_url="postgresql://u:p@localhost:5432/polymer_kb_stress100",
        _connection=store.connection,
    )
    with patch.object(upload_mod, "get_settings", return_value=stress_settings):
        app = create_app(service=stress_service, auth_policy=AuthPolicy(mode="none"))
        assert app.state.document_upload_manager._has_persistence() is True
        job = app.state.document_upload_manager.create_job(
            file_name="stress.pdf",
            doc_type="TDS",
            polymer_family="PA66",
            scope_tag="public",
        )
        assert job.job_id in store.rows

    # Fail-closed when get_settings() raises
    def _boom_settings() -> Any:
        raise RuntimeError("settings unavailable")

    with patch.object(upload_mod, "get_settings", side_effect=_boom_settings):
        assert upload_mod._build_service_conn_provider(stress_service) == (None, None)


def test_m2_monotonic_state_terminal_immutability_and_discard_tombstone() -> None:
    store = _InMemoryPgJobStore()
    worker_a = DocumentUploadJobManager(conn_provider=store.connection, worker_id="worker-a")

    job = worker_a.create_job(
        file_name="mono.pdf", doc_type="TDS", polymer_family="PA66", scope_tag="public"
    )
    worker_a.update_job(job.job_id, status="ingesting")
    # Attempting to regress in-memory status is ignored
    regressed = worker_a.update_job(job.job_id, status="parsing")
    assert regressed is not None
    assert regressed.status == "ingesting"

    worker_a.update_job(job.job_id, status="completed", blocks_count=10)
    # Late ingesting update cannot overwrite completed (memory or PG)
    after = worker_a.update_job(job.job_id, status="ingesting", blocks_count=1)
    assert after is not None
    assert after.status == "completed"
    assert store.rows[job.job_id]["status"] == "completed"
    assert store.rows[job.job_id]["blocks_count"] == 10

    # Direct delayed SQL upsert/update against PG cannot overwrite reaped failed row
    reaped_job = worker_a.create_job(
        file_name="reaped.pdf", doc_type="TDS", polymer_family="PC", scope_tag="public"
    )
    store.rows[reaped_job.job_id]["updated_at"] = datetime.now(UTC) - timedelta(hours=2)
    worker_a._jobs[reaped_job.job_id].status = worker_a._jobs[
        reaped_job.job_id
    ].status.model_copy(
        update={"updated_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat()}
    )
    assert worker_a.reap_stale_jobs(stale_after_s=60.0) == 1
    stale_snapshot = reaped_job.model_copy(update={"status": "completed", "blocks_count": 99})
    worker_a._persist_upsert_job(stale_snapshot)
    worker_a._persist_update_job(stale_snapshot)
    assert store.rows[reaped_job.job_id]["status"] == "failed"

    # Discarded job cannot be resurrected by delayed upsert/update
    ghost_job = worker_a.create_job(
        file_name="ghost.pdf", doc_type="TDS", polymer_family="PP", scope_tag="public"
    )
    worker_a.discard_job(ghost_job.job_id)
    assert ghost_job.job_id not in store.rows
    worker_a._persist_upsert_job(ghost_job.model_copy(update={"status": "parsing"}))
    worker_a._persist_update_job(ghost_job.model_copy(update={"status": "completed"}))
    assert ghost_job.job_id not in store.rows


def test_m3_reserve_slot_rolls_back_on_base_exception_and_validates_job_id() -> None:
    store = _InMemoryPgJobStore()
    mgr = DocumentUploadJobManager(conn_provider=store.connection, max_active_jobs=2)

    for bad_id in ("", "   ", "a" * 65, "bad\x00id"):
        with pytest.raises(ValueError):
            mgr.reserve_slot(job_id=bad_id)

    class _BoomBase(BaseException):
        pass

    store.fail_with = _BoomBase("simulated cancellation")
    with pytest.raises(_BoomBase):
        mgr.reserve_slot()
    assert mgr._reserved_slots == 0


def test_m4_non_terminal_local_cache_refreshes_from_pg_when_reaped() -> None:
    store = _InMemoryPgJobStore()
    worker_a = DocumentUploadJobManager(conn_provider=store.connection, worker_id="worker-a")
    worker_b = DocumentUploadJobManager(conn_provider=store.connection, worker_id="worker-b")

    job = worker_a.create_job(
        file_name="stale_refresh.pdf", doc_type="TDS", polymer_family="PEEK", scope_tag="public"
    )
    # Age only in PG and let Worker B reap it as failed
    store.rows[job.job_id]["updated_at"] = datetime.now(UTC) - timedelta(hours=2)
    assert worker_b.reap_stale_jobs(stale_after_s=60.0) == 1

    # Worker A still has non-terminal copy in memory; peek_job must refresh from PG
    refreshed = worker_a.peek_job(job.job_id)
    assert refreshed is not None
    assert refreshed.status == "failed"
    assert refreshed.error == "Worker terminated or timed out before completing job."
    assert worker_a._jobs[job.job_id].done.is_set()


def test_commit_admission_full_returns_429_and_preserves_sibling_slot(tmp_path: Path) -> None:
    from unittest.mock import patch

    from polymer_kb.api import document_upload as upload_mod

    store = _InMemoryPgJobStore(db_name="polymer_kb_isolated_test")
    mgr = DocumentUploadJobManager(
        conn_provider=store.connection,
        max_active_jobs=2,
        worker_id="worker-a",
    )

    # Sibling concurrent request holds 1 reserved slot
    sibling_slot = mgr.reserve_slot()
    assert mgr._reserved_slots == 1

    # Simulate pg_advisory_xact_lock admission rejecting the commit as queue-full
    def _reject_admission(_status: Any, *, enforce_admission: bool = False) -> None:
        if enforce_admission:
            raise UploadQueueFullError("Document upload queue is full. Please retry shortly.")

    policy = AuthPolicy(mode="none")
    app = FastAPI()
    app.include_router(
        create_document_upload_router(
            SimpleNamespace(_conn=SimpleNamespace(info=SimpleNamespace(dbname="polymer_kb_test"))),
            policy_provider=lambda: policy,
            require_authenticated=lambda: None,
            enforce_scope=lambda s: s,
            job_manager=mgr,
        )
    )
    client = TestClient(app)

    fake_settings = SimpleNamespace(
        parsed_cache_dir=str(tmp_path),
        mineru_api_key="",
        mineru_api_token="",
        dashscope_api_key="",
    )
    with (
        patch.object(mgr, "_persist_upsert_job", side_effect=_reject_admission),
        patch.object(upload_mod, "get_settings", return_value=fake_settings),
    ):
        resp = client.post(
            "/api/v1/documents/upload",
            files={"file": ("busy.pdf", b"%PDF-1.4\n1 0 obj\n%%EOF\n", "application/pdf")},
            data={
                "doc_type": "TDS",
                "polymer_family": "PA66",
                "caller_scope_filter": "public",
                "allow_v1_write": "true",
            },
        )

    assert resp.status_code == 429
    assert resp.headers.get("Retry-After") == "1"
    assert resp.json()["error"]["code"] == "TOO_MANY_REQUESTS"

    # Temp upload dir cleaned up and no orphan job left in local _jobs
    uploads_dir = tmp_path / "_uploads"
    if uploads_dir.exists():
        assert list(uploads_dir.iterdir()) == []
    assert len(mgr._jobs) == 0

    # Sibling request's reserved slot MUST NOT have been stolen
    assert mgr._reserved_slots == 1
    mgr.release_slot()
    assert mgr._reserved_slots == 0
    assert sibling_slot.startswith("job_")
