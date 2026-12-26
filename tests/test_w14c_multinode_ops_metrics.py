"""Wave 14-C Slice C3 tests: multi-node ops, upload PG strictness, lifecycle, metrics & compose."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import threading
import time
import types
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self

import pytest
import yaml
from fastapi.testclient import TestClient

from polymer_kb import cli as cli_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal
from polymer_kb.api.document_upload import (
    _CROSS_TENANT_CONFLICT_MSG,
    DocumentUploadJobManager,
    UploadJobStoreUnavailableError,
    cleanup_orphan_upload_dirs,
    create_document_upload_router,
)
from polymer_kb.api.metrics import GatewayMetricsRegistry, attach_milvus_metrics_observer
from polymer_kb.api.schemas import HealthResponse
from polymer_kb.sync import milvus_store as milvus_store_mod

ROOT = Path(__file__).resolve().parents[1]
_MINIMAL_PDF = (
    b"%PDF-1.4\n1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
    b"2 0 obj << /Type /Pages /Kids [] /Count 0 >> endobj\n%%EOF\n"
)


class _SimpleCursor:
    def __init__(self, existing_docs: list[dict[str, str]] | None = None, fail_with: Exception | None = None) -> None:
        self._existing_docs = existing_docs or []
        self._fail_with = fail_with
        self._rows: list[dict[str, Any]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        if self._fail_with is not None:
            raise self._fail_with
        if "current_database()" in sql:
            self._rows = [{"db_name": "polymer_kb_v2"}]
        elif "FROM raw_documents" in sql:
            sha = params.get("sha256") if isinstance(params, dict) else None
            doc_id = params.get("doc_id") if isinstance(params, dict) else None
            self._rows = [
                row
                for row in self._existing_docs
                if row.get("sha256") == sha or row.get("doc_id") == doc_id
            ]
        else:
            self._rows = []

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _SimpleConn:
    def __init__(
        self,
        *,
        existing_docs: list[dict[str, str]] | None = None,
        fail_with: Exception | None = None,
    ) -> None:
        self.autocommit = False
        self.info = SimpleNamespace(dbname="polymer_kb_v2")
        self.existing_docs = existing_docs or []
        self.fail_with = fail_with
        self.rollbacks = 0

    def cursor(self, **_kwargs: Any) -> _SimpleCursor:
        return _SimpleCursor(self.existing_docs, fail_with=self.fail_with)

    def rollback(self) -> None:
        self.rollbacks += 1

    def commit(self) -> None:
        return None

    @contextmanager
    def transaction(self) -> Any:
        yield self


class _FakeUploadService:
    default_verify_answer = False

    def __init__(self, conn: _SimpleConn, *, database_url: str | None = None) -> None:
        self._conn = conn
        self._database_url = database_url
        self.closed = False
        self.close_time: float | None = None

    def health(self) -> HealthResponse:
        return HealthResponse(status="ok", service="polymer-kb")

    def close(self) -> None:
        self.closed = True
        self.close_time = time.monotonic()


# ---------------------------------------------------------------------------
# 1. Cross-tenant conflict precheck blocks MinerU call BEFORE Stage 1
# ---------------------------------------------------------------------------


def test_cross_tenant_precheck_blocks_mineru_call_before_parsing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sha = hashlib.sha256(_MINIMAL_PDF).hexdigest()
    conn = _SimpleConn(
        existing_docs=[
            {"doc_id": f"doc_{sha[:12]}", "sha256": sha, "scope_tag": "project:other"}
        ]
    )
    service = _FakeUploadService(conn)
    mineru_calls = 0

    def _spy_mineru(_raw: bytes, _name: str) -> Any:
        nonlocal mineru_calls
        mineru_calls += 1
        raise AssertionError("MinerU must NOT be called on cross-tenant conflict!")

    mgr = DocumentUploadJobManager(mineru_parse_fn=_spy_mineru, max_workers=1)
    monkeypatch.setattr(
        "polymer_kb.api.document_upload.get_settings",
        lambda: SimpleNamespace(
            parsed_cache_dir=tmp_path,
            llm_cache_dir=tmp_path / "llm_cache",
            frozen_v1_db_names=("polymer_kb",),
            pg_database="polymer_kb_v2",
            mineru_api_key="",
            mineru_api_token="",
            dashscope_api_key="",
        ),
    )
    app = create_app(
        service,
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    # Swap router manager by mounting standalone router app
    from fastapi import FastAPI

    mini = FastAPI()
    mini.include_router(
        create_document_upload_router(
            service,
            policy_provider=lambda: AuthPolicy(mode="none"),
            require_authenticated=lambda: None,
            enforce_scope=lambda s: s,
            job_manager=mgr,
        )
    )
    del app
    try:
        with TestClient(mini) as client:
            resp = client.post(
                "/api/v1/documents/upload",
                files={"file": ("dup.pdf", _MINIMAL_PDF, "application/pdf")},
                data={"caller_scope_filter": "public", "polymer_family": "PA66"},
            )
            assert resp.status_code == 202
            job_id = resp.json()["job_id"]
            final = mgr.wait_for_job(job_id, timeout=5.0)
            assert final is not None
            assert final.status == "failed"
            assert final.error == _CROSS_TENANT_CONFLICT_MSG
            assert mineru_calls == 0
            assert conn.rollbacks >= 1
    finally:
        mgr.shutdown(wait=True)


# ---------------------------------------------------------------------------
# 2. Transient PG job store failure returns explicit HTTP 503 (no split-brain)
# ---------------------------------------------------------------------------


def test_transient_pg_job_store_failure_returns_503_and_releases_slots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI

    def _failing_conn() -> _SimpleConn:
        return _SimpleConn(fail_with=RuntimeError("pg connection reset"))

    mgr = DocumentUploadJobManager(conn_provider=_failing_conn)
    monkeypatch.setattr(
        "polymer_kb.api.document_upload.get_settings",
        lambda: SimpleNamespace(
            parsed_cache_dir=tmp_path,
            frozen_v1_db_names=("polymer_kb",),
            pg_database="polymer_kb_v2",
        ),
    )

    with pytest.raises(UploadJobStoreUnavailableError):
        mgr.reserve_slot()
    assert mgr._reserved_slots == 0

    with pytest.raises(UploadJobStoreUnavailableError):
        mgr.peek_job("job_abc123")

    with pytest.raises(UploadJobStoreUnavailableError):
        mgr.list_jobs("public")

    # reap_stale_jobs logs warning and does not crash background loop
    assert mgr.reap_stale_jobs() == 0

    mini = FastAPI()
    mini.include_router(
        create_document_upload_router(
            _FakeUploadService(_SimpleConn()),
            policy_provider=lambda: AuthPolicy(mode="none"),
            require_authenticated=lambda: None,
            enforce_scope=lambda s: s,
            job_manager=mgr,
        )
    )
    try:
        with TestClient(mini) as client:
            r_up = client.post(
                "/api/v1/documents/upload",
                files={"file": ("a.pdf", _MINIMAL_PDF, "application/pdf")},
                data={"caller_scope_filter": "public", "polymer_family": "PA66"},
            )
            assert r_up.status_code == 503
            assert r_up.json()["error"]["code"] == "SERVICE_UNAVAILABLE"

            r_get = client.get("/api/v1/documents/jobs/job_missing")
            assert r_get.status_code == 503
            assert r_get.json()["error"]["code"] == "SERVICE_UNAVAILABLE"

            r_list = client.get("/api/v1/documents/jobs")
            assert r_list.status_code == 503
            assert r_list.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    finally:
        mgr.shutdown(wait=True)


# ---------------------------------------------------------------------------
# 3. Orphan _uploads/ cleanup & queue_metrics_snapshot & bounded shutdown
# ---------------------------------------------------------------------------


def test_cleanup_orphan_upload_dirs_and_queue_metrics_snapshot(tmp_path: Path) -> None:
    # Zero IO when _uploads does not exist
    assert cleanup_orphan_upload_dirs(tmp_path) == 0
    assert not (tmp_path / "_uploads").exists()

    uploads = tmp_path / "_uploads"
    orphan = uploads / "job_orphan"
    active = uploads / "job_active"
    orphan.mkdir(parents=True)
    active.mkdir(parents=True)
    (orphan / "part.pdf").write_bytes(_MINIMAL_PDF)
    (active / "part.pdf").write_bytes(_MINIMAL_PDF)

    removed = cleanup_orphan_upload_dirs(
        tmp_path,
        active_job_ids=["job_active"],
        min_age_seconds=0.0,
    )
    assert removed == 1
    assert not orphan.exists()
    assert active.exists()

    mgr = DocumentUploadJobManager(max_active_jobs=4, stale_job_timeout_s=60.0)
    try:
        j = mgr.create_job(
            file_name="x.pdf", doc_type="TDS", polymer_family="PP", scope_tag="public"
        )
        mgr._jobs[j.job_id].status = mgr._jobs[j.job_id].status.model_copy(
            update={"updated_at": (datetime.now(UTC) - timedelta(seconds=120)).isoformat()}
        )
        slot = mgr.reserve_slot()
        snap = mgr.queue_metrics_snapshot()
        assert snap == {"active": 1, "reserved": 1, "stale": 1}
        assert slot.startswith("job_")
        mgr.release_slot()
    finally:
        mgr.shutdown(wait=True)


def test_bounded_shutdown_waits_and_times_out_safely() -> None:
    started = threading.Event()
    release = threading.Event()
    mgr = DocumentUploadJobManager(max_workers=1)
    job = mgr.create_job(
        file_name="slow.pdf", doc_type="TDS", polymer_family="PA66", scope_tag="public"
    )

    def _slow_task() -> None:
        started.set()
        release.wait(timeout=5.0)

    mgr.submit(job.job_id, _slow_task)
    assert started.wait(timeout=2.0)

    t0 = time.monotonic()
    mgr.shutdown(wait=True, cancel_futures=True, timeout_s=0.15)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.5
    release.set()


# ---------------------------------------------------------------------------
# 4. Lifespan: orphan cleanup, reaper, graceful order, bg outbox worker
# ---------------------------------------------------------------------------


def test_lifespan_shutdown_order_reaper_and_bg_outbox_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orphan = tmp_path / "_uploads" / "job_stale_crash"
    orphan.mkdir(parents=True)
    old_ts = time.time() - 1200.0
    os.utime(orphan, (old_ts, old_ts))
    events: list[str] = []

    fake_settings = SimpleNamespace(
        parsed_cache_dir=tmp_path,
        gateway_upload_reap_interval_s=0.05,
        gateway_upload_shutdown_timeout_s=2.0,
        gateway_outbox_bg_sync_enabled=True,
        gateway_outbox_bg_sync_interval_s=0.05,
        frozen_v1_db_names=("polymer_kb",),
        pg_database="polymer_kb_v2",
    )
    monkeypatch.setattr("polymer_kb.config.get_settings", lambda: fake_settings)

    class _LifespanService:
        default_verify_answer = False
        _database_url = "postgresql://u:p@127.0.0.1:5432/polymer_kb_v2"
        _conn = None
        _retriever = SimpleNamespace(index_store=object(), embed_fn=lambda texts: [[0.0] * 1024 for _ in texts])

        def health(self) -> HealthResponse:
            return HealthResponse(status="ok", service="polymer-kb")

        def close(self) -> None:
            events.append("service_close")

    class _SpyManager(DocumentUploadJobManager):
        def active_cluster_job_ids(self) -> set[str]:
            return set()

        def reap_stale_jobs(self, *, stale_after_s: float | None = None) -> int:
            events.append("reap")
            return 0

        def shutdown(self, *, wait: bool = False, cancel_futures: bool = True, timeout_s: float | None = None) -> None:
            events.append(f"upload_shutdown:{wait}:{timeout_s}")
            super().shutdown(wait=wait, cancel_futures=cancel_futures, timeout_s=timeout_s)

    app_mod = sys.modules["polymer_kb.api.app"]

    spy_mgr = _SpyManager(database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_v2")
    monkeypatch.setattr(app_mod, "create_upload_job_manager_for_service", lambda _s: spy_mgr)
    monkeypatch.setattr(
        app_mod,
        "_run_outbox_sync_once",
        lambda _s, **_kw: (events.append("outbox_tick") or 0),
    )

    # Patch PolymerKBService used when owns_service=True so lifespan calls resolved.close()
    monkeypatch.setattr(app_mod, "PolymerKBService", _LifespanService)

    app = create_app(
        None,
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        time.sleep(0.18)

    assert not orphan.exists()
    assert "reap" in events
    assert "outbox_tick" in events
    # Upload manager shuts down with bounded wait BEFORE service.close()
    up_idx = next(i for i, e in enumerate(events) if e.startswith("upload_shutdown:True:"))
    close_idx = events.index("service_close")
    assert up_idx < close_idx


# ---------------------------------------------------------------------------
# 5. Metrics: per-route HTTP latency (excl. SSE), PG pool, Milvus, upload/outbox & RBAC
# ---------------------------------------------------------------------------


def test_metrics_per_route_excludes_sse_and_exports_pg_milvus_upload_outbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reg = GatewayMetricsRegistry()
    reg.record_http_request("GET", "/api/v1/catalog/overview", 200, 0.05)
    reg.record_http_request("POST", "/api/v1/answer/stream", 200, 12.5)
    reg.record_http_request("POST", "/api/v1/projects/alpha/advise/stream", 200, 9.0)

    # Milvus observer
    assert attach_milvus_metrics_observer(reg) is True
    milvus_store_mod._notify_milvus_metrics("hybrid_search", 0.08, error_type=None)
    milvus_store_mod._notify_milvus_metrics("channel_search", 0.25, error_type="TimeoutError")

    # Upload & outbox TTL-cached providers
    outbox_calls = 0

    def _outbox_provider() -> dict[str, int]:
        nonlocal outbox_calls
        outbox_calls += 1
        return {"pending": 7, "failed": 2}

    reg.register_upload_metrics_provider(lambda: {"active": 2, "reserved": 1, "stale": 0}, ttl_s=5.0)
    reg.register_outbox_metrics_provider(_outbox_provider, ttl_s=5.0)

    # Fake pg connection pool module already in sys.modules
    fake_conn_mod = types.SimpleNamespace(
        pool_stats=lambda: {
            "pool_enabled": True,
            "active": 3,
            "idle": 5,
            "max_size": 16,
            "created": 8,
            "reused": 42,
            "discarded": 1,
        }
    )
    monkeypatch.setitem(sys.modules, "polymer_kb.db.connection", fake_conn_mod)

    prom = reg.render_prometheus()
    # Second scrape hits TTL cache
    _ = reg.render_prometheus()
    assert outbox_calls == 1

    # Non-SSE request appears in http_request_duration_seconds with labels
    assert 'polymer_kb_http_request_duration_seconds_count{method="GET",path_group="/api/v1/catalog/overview"} 1' in prom
    # SSE streams excluded from http_request_duration_seconds, recorded separately
    assert 'path_group="/api/v1/answer/stream"' not in prom.split(
        "# HELP polymer_kb_sse_stream_duration_seconds"
    )[0].split("# HELP polymer_kb_http_request_duration_seconds")[1]
    assert 'polymer_kb_sse_stream_duration_seconds_count{method="POST",path_group="/api/v1/answer/stream"} 1' in prom
    assert 'polymer_kb_sse_stream_duration_seconds_count{method="POST",path_group="/api/v1/projects/{code}/advise/stream"} 1' in prom

    # Milvus metrics
    assert 'polymer_kb_milvus_search_duration_seconds_count{operation="hybrid_search"} 1' in prom
    assert 'polymer_kb_milvus_errors_total{error_type="TimeoutError",operation="channel_search"} 1' in prom

    # PG pool metrics
    assert 'polymer_kb_pg_pool_connections{state="active"} 3' in prom
    assert 'polymer_kb_pg_pool_connections{state="idle"} 5' in prom
    assert 'polymer_kb_pg_pool_events_total{event="reused"} 42' in prom

    # Upload & outbox metrics
    assert 'polymer_kb_upload_queue_jobs{state="active"} 2' in prom
    assert 'polymer_kb_upload_queue_jobs{state="reserved"} 1' in prom
    assert 'polymer_kb_outbox_events{status="pending"} 7' in prom
    assert 'polymer_kb_outbox_events{status="failed"} 2' in prom


def test_metrics_endpoint_requires_admin_role_in_api_key_mode() -> None:
    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pk-reader": AuthPrincipal(
                caller_id="alice", role="reader", allowed_scopes=frozenset({"public"}), authenticated=True
            ),
            "pk-admin": AuthPrincipal(
                caller_id="root", role="admin", allowed_scopes=frozenset({"public"}), authenticated=True
            ),
        },
    )
    app = create_app(
        _FakeUploadService(_SimpleConn()),
        auth_policy=policy,
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    with TestClient(app) as client:
        assert client.get("/metrics").status_code == 401
        r_reader = client.get("/metrics", headers={"X-API-Key": "pk-reader"})
        assert r_reader.status_code == 403
        assert r_reader.json()["error"]["code"] == "FORBIDDEN_ROLE"
        assert client.get("/metrics", headers={"X-API-Key": "pk-admin"}).status_code == 200


# ---------------------------------------------------------------------------
# 6. CLI --workers & factory mode + docker-compose 2g & REDIS_PASSWORD
# ---------------------------------------------------------------------------


def test_cli_serve_multiworker_uses_factory_and_forwards_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class _Settings:
        gateway_auth_mode = "none"
        gateway_allow_insecure_public_bind = False
        gateway_enable_mcp_http = False
        gateway_enable_openai_compat = False
        gateway_deployment_profile = "local_dev"
        cors_origins_list = ()
        gateway_max_concurrent_llm = 8
        gateway_audit_log_enabled = False
        gateway_workers = 1
        gateway_limit_concurrency = 0
        gateway_timeout_graceful_shutdown = 30

    class _Target:
        profile = "v1"
        db_name = "polymer_kb"
        collection_name = "polymer_knowledge_chunks"
        database_url = "postgresql://u:p@127.0.0.1:5432/polymer_kb"

    monkeypatch.setattr(cli_mod, "resolve_profile_target", lambda **_k: _Target())
    monkeypatch.setattr(cli_mod, "get_settings", lambda: _Settings())
    monkeypatch.setattr(
        cli_mod.uvicorn,
        "run",
        lambda app_ref, **kw: captured.update({"app_ref": app_ref, **kw}),
    )

    args = cli_mod._build_parser().parse_args(
        ["serve", "--workers", "2", "--limit-concurrency", "128", "--timeout-graceful-shutdown", "20"]
    )
    assert cli_mod._cmd_serve(args) == 0
    assert captured["app_ref"] == "polymer_kb.cli:create_serve_app_from_env"
    assert captured["factory"] is True
    assert captured["workers"] == 2
    assert captured["limit_concurrency"] == 128
    assert captured["timeout_graceful_shutdown"] == 20


def test_docker_compose_2g_and_redis_password_contract() -> None:
    raw = (ROOT / "docker-compose.gateway.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    gw = doc["services"]["gateway"]
    assert gw["mem_limit"] == "2g"
    for key in (
        "GATEWAY_WORKERS",
        "GATEWAY_LIMIT_CONCURRENCY",
        "GATEWAY_TIMEOUT_GRACEFUL_SHUTDOWN",
        "GATEWAY_PROBE_TOKEN",
        "GATEWAY_PROBE_ALLOW_CIDRS",
        "GATEWAY_METRICS_TOKEN",
        "GATEWAY_OUTBOX_BG_SYNC_ENABLED",
        "GATEWAY_FEEDBACK_MIN_ROLE",
        "GATEWAY_FEEDBACK_RATE_LIMIT_PER_MIN",
    ):
        assert key in gw["environment"], f"missing {key} in gateway environment"
    # M3(2)(3): safe defaults in compose & .env.example
    assert gw["environment"]["GATEWAY_FEEDBACK_RATE_LIMIT_PER_MIN"] == (
        "${GATEWAY_FEEDBACK_RATE_LIMIT_PER_MIN:-30}"
    )
    assert gw["environment"]["GATEWAY_FEEDBACK_MIN_ROLE"] == "${GATEWAY_FEEDBACK_MIN_ROLE:-}"

    raw_env = (ROOT / ".env.example").read_text(encoding="utf-8")
    parsed_env: dict[str, str] = {}
    for line in raw_env.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, _, v = stripped.partition("=")
        parsed_env[k.strip()] = v.strip()
    assert parsed_env["GATEWAY_FEEDBACK_RATE_LIMIT_PER_MIN"] == "30"
    assert parsed_env["GATEWAY_FEEDBACK_MIN_ROLE"] == ""

    redis_svc = doc["services"]["redis"]
    assert redis_svc["environment"]["REDIS_PASSWORD"] == "${REDIS_PASSWORD:-}"
    cmd = [str(c) for c in redis_svc["command"]]
    assert cmd[:3] == ["sh", "-eu", "-c"]
    cmd_script = cmd[3]
    assert 'pw="$${REDIS_PASSWORD:-}"' in cmd_script
    assert 'trimmed="$$(printf' in cmd_script
    assert '"$${#trimmed}" -lt 8' in cmd_script
    assert "exit 1" in cmd_script
    assert "exec redis-server" in cmd_script
    assert '--requirepass "$$pw"' in cmd_script
    hc = " ".join(str(x) for x in redis_svc["healthcheck"]["test"])
    assert "else redis-cli ping" not in hc
    assert 'if [ -z "$$REDIS_PASSWORD" ]; then exit 1; fi;' in hc
    assert 'REDISCLI_AUTH="$$REDIS_PASSWORD" redis-cli ping' in hc

    if shutil.which("docker") is not None:
        proc = subprocess.run(
            [
                "docker",
                "compose",
                "-f",
                str(ROOT / "docker-compose.yml"),
                "-f",
                str(ROOT / "docker-compose.gateway.yml"),
                "--profile",
                "redis",
                "config",
                "--quiet",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# 7. DEV-FIX regression tests (M5, m1, m5, m6, m7)
# ---------------------------------------------------------------------------


def test_update_job_and_append_warning_do_not_mutate_local_on_pg_failure() -> None:
    store_state: dict[str, Any] = {"fail": False, "rows": {}}

    class _TxCursor:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def execute(self, sql: str, params: Any = None) -> None:
            if store_state["fail"]:
                raise RuntimeError("pg blip")
            if sql.lstrip().startswith("INSERT INTO document_upload_jobs"):
                store_state["rows"][params["job_id"]] = {
                    "job_id": params["job_id"],
                    "status": params["status"],
                    "file_name": params["file_name"],
                    "doc_type": params["doc_type"],
                    "polymer_family": params["polymer_family"],
                    "scope_tag": params["scope_tag"],
                    "parser_backend": params["parser_backend"],
                    "doc_id": params["doc_id"],
                    "blocks_count": params["blocks_count"],
                    "properties_count": params["properties_count"],
                    "outbox_enqueued": params["outbox_enqueued"],
                    "synced_chunks": params["synced_chunks"],
                    "warnings_json": params["warnings_json"],
                    "error": params["error"],
                    "created_at": datetime.now(UTC),
                    "updated_at": datetime.now(UTC),
                }
            elif sql.lstrip().startswith("UPDATE document_upload_jobs"):
                row = store_state["rows"][params["job_id"]]
                row["status"] = params["status"]
                row["warnings_json"] = params["warnings_json"]
                row["updated_at"] = datetime.now(UTC)

        def fetchone(self) -> dict[str, Any] | None:
            # Used by SELECT COUNT(*) and SELECT job
            return None

    class _TxConn:
        autocommit = False
        info = SimpleNamespace(dbname="polymer_kb_v2")

        def cursor(self, **_kw: Any) -> Any:
            return _TxCursor()

        def commit(self) -> None:
            return None

        def rollback(self) -> None:
            return None

    class _SelectCursor(_TxCursor):
        def __init__(self) -> None:
            self._last: dict[str, Any] | None = None

        def execute(self, sql: str, params: Any = None) -> None:
            if store_state["fail"]:
                raise RuntimeError("pg blip")
            if "COUNT(*)" in sql:
                self._last = {"active_count": 0}
            elif sql.lstrip().startswith("SELECT ") and "WHERE job_id" in sql:
                self._last = store_state["rows"].get(params["job_id"])
            else:
                super().execute(sql, params)
                self._last = None

        def fetchone(self) -> dict[str, Any] | None:
            return self._last

    class _RealLikeConn(_TxConn):
        def cursor(self, **_kw: Any) -> Any:
            return _SelectCursor()

    mgr = DocumentUploadJobManager(conn_provider=_RealLikeConn)
    try:
        job = mgr.create_job(
            file_name="m5.pdf",
            doc_type="TDS",
            polymer_family="PA66",
            scope_tag="public",
        )
        # Simulate transient PG failure during terminal update and append_warning
        store_state["fail"] = True
        with pytest.raises(UploadJobStoreUnavailableError):
            mgr.update_job(job.job_id, status="completed")
        # Local memory MUST NOT have committed false terminal "completed" state
        assert mgr._jobs[job.job_id].status.status == "queued"
        assert not mgr._jobs[job.job_id].done.is_set()

        with pytest.raises(UploadJobStoreUnavailableError):
            mgr.append_warning(job.job_id, "transient warning")
        assert mgr._jobs[job.job_id].status.warnings == []

        # Next get_job while PG is still down explicitly raises 503-mapped error
        with pytest.raises(UploadJobStoreUnavailableError):
            mgr.get_job(job.job_id)

        # Once PG recovers, get_job agrees with authoritative PG state
        store_state["fail"] = False
        store_state["rows"][job.job_id]["status"] = "failed"
        store_state["rows"][job.job_id]["error"] = "real pg terminal"
        refreshed = mgr.get_job(job.job_id)
        assert refreshed is not None
        assert refreshed.status == "failed"
        assert refreshed.error == "real pg terminal"
        assert mgr._jobs[job.job_id].done.is_set()
    finally:
        mgr.shutdown(wait=True)


def test_precheck_cross_tenant_conflict_preserves_caller_intrans_connection() -> None:
    from psycopg.pq import TransactionStatus

    from polymer_kb.api.document_upload import _precheck_cross_tenant_conflict

    executed: list[str] = []

    class _InTransCursor:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def execute(self, sql: str, _params: Any = None) -> None:
            executed.append(sql.strip())

        def fetchall(self) -> list[dict[str, Any]]:
            return []

    class _InTransConn:
        autocommit = False
        info = SimpleNamespace(
            dbname="polymer_kb_v2",
            transaction_status=TransactionStatus.INTRANS,
        )
        rollbacks = 0

        def cursor(self, **_kw: Any) -> _InTransCursor:
            return _InTransCursor()

        def rollback(self) -> None:
            self.rollbacks += 1

    conn = _InTransConn()
    service = SimpleNamespace(_conn=conn)
    _precheck_cross_tenant_conflict(service, sha256="a" * 64, doc_id="doc_aaa", scope_tag="public")
    assert conn.rollbacks == 0
    assert any(sql.startswith("SAVEPOINT ") for sql in executed)
    assert any(sql.startswith("RELEASE SAVEPOINT ") for sql in executed)


def test_lifespan_waits_for_inflight_outbox_thread_before_service_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    tick_started = threading.Event()
    fake_settings = SimpleNamespace(
        parsed_cache_dir=tmp_path,
        gateway_upload_reap_interval_s=0.0,
        gateway_upload_shutdown_timeout_s=2.0,
        gateway_outbox_bg_sync_enabled=True,
        gateway_outbox_bg_sync_interval_s=0.03,
        frozen_v1_db_names=("polymer_kb",),
        pg_database="polymer_kb_v2",
    )
    monkeypatch.setattr("polymer_kb.config.get_settings", lambda: fake_settings)

    class _SlowBgService:
        default_verify_answer = False
        _database_url = "postgresql://u:p@127.0.0.1:5432/polymer_kb_v2"
        _conn = None
        _retriever = SimpleNamespace(
            index_store=object(),
            embed_fn=lambda texts: [[0.0] * 1024 for _ in texts],
        )

        def health(self) -> HealthResponse:
            return HealthResponse(status="ok", service="polymer-kb")

        def close(self) -> None:
            events.append("service_close")

    def _slow_outbox(_svc: Any, **_kw: Any) -> int:
        events.append("outbox_start")
        tick_started.set()
        time.sleep(0.25)
        events.append("outbox_finish")
        return 0

    app_mod = sys.modules["polymer_kb.api.app"]
    monkeypatch.setattr(app_mod, "_run_outbox_sync_once", _slow_outbox)
    monkeypatch.setattr(app_mod, "PolymerKBService", _SlowBgService)

    app = create_app(
        None,
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert tick_started.wait(timeout=2.0)

    assert "outbox_finish" in events
    assert "service_close" in events
    assert events.index("outbox_finish") < events.index("service_close")


def test_metrics_is_sse_flag_and_provider_single_flight() -> None:
    reg = GatewayMetricsRegistry()
    reg.record_http_request("POST", "/v1/chat/completions", 200, 15.0, is_sse=True)
    reg.record_http_request("POST", "/v1/chat/completions", 200, 0.2, is_sse=False)

    calls = 0
    call_lock = threading.Lock()
    barrier = threading.Barrier(8)

    def _slow_outbox_provider() -> dict[str, int]:
        nonlocal calls
        with call_lock:
            calls += 1
        time.sleep(0.08)
        return {"pending": 3, "failed": 1}

    reg.register_outbox_metrics_provider(_slow_outbox_provider, ttl_s=5.0)

    results: list[str] = []

    def _scrape() -> None:
        barrier.wait(timeout=2.0)
        results.append(reg.render_prometheus())

    threads = [threading.Thread(target=_scrape) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(results) == 8
    assert calls == 1

    prom = results[0]
    assert 'polymer_kb_http_request_duration_seconds_count{method="POST",path_group="/v1/chat/completions"} 1' in prom
    assert 'polymer_kb_sse_stream_duration_seconds_count{method="POST",path_group="/v1/chat/completions"} 1' in prom


def test_worker_lifespan_closes_resources_when_startup_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from contextlib import asynccontextmanager

    closed = 0

    def _close_all() -> None:
        nonlocal closed
        closed += 1

    @asynccontextmanager
    async def _failing_lifespan(_app: Any) -> Any:
        raise RuntimeError("startup boom")
        yield  # pragma: no cover

    fake_router = SimpleNamespace(lifespan_context=_failing_lifespan)
    fake_app = SimpleNamespace(router=fake_router)

    class _FakeSettings:
        gateway_auth_mode = "none"
        gateway_enable_mcp_http = False
        gateway_enable_openai_compat = False
        gateway_deployment_profile = "local_dev"
        cors_origins_list = ()
        gateway_max_concurrent_llm = 4
        gateway_audit_log_enabled = False

    monkeypatch.setattr(cli_mod, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(cli_mod, "resolve_profile_target", lambda **_k: SimpleNamespace(
        profile="v1", db_name="polymer_kb", collection_name="c", database_url="postgresql://u:p@localhost/polymer_kb"
    ))
    monkeypatch.setattr(cli_mod, "build_cli_service", lambda *_a, **_k: (object(), _close_all))
    monkeypatch.setattr(cli_mod, "create_app", lambda *_a, **_k: fake_app)

    built = cli_mod.create_serve_app_from_env()

    async def _run() -> None:
        async with built.router.lifespan_context(built):
            pass

    with pytest.raises(RuntimeError, match="startup boom"):
        asyncio.run(_run())
    assert closed == 1
