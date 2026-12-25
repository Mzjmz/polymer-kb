"""Wave 14-C Slice C1 tests: tenant alias isolation, overwrite guards, cache scoping, SSRF, redaction."""

from __future__ import annotations

import io
import json
import re
import socket
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import httpx
import pytest

from polymer_kb.api.schemas import (
    AnswerRequest,
    ExperimentAdviseRequest,
    LiteratureSearchRequest,
    RoutedQueryRequest,
)
from polymer_kb.api.service import PolymerKBService
from polymer_kb.clients import dashscope as ds_mod
from polymer_kb.clients import mineru as mineru_mod
from polymer_kb.clients.dashscope import (
    ACTIVE_LLM_CACHE_SCOPE,
    DashScopeCancelledError,
    DashScopeClient,
    compute_embedding_cache_key,
    gc_llm_cache,
    get_active_cache_scope,
    scope_to_cache_prefix,
    scoped_llm_cache,
)
from polymer_kb.clients.mineru import (
    MAX_ZIP_DOWNLOAD_BYTES,
    MinerUClient,
    MinerUExtractionError,
)
from polymer_kb.db.trgm_search import fuzzy_search_grades_trgm
from polymer_kb.experiments.importer import (
    CrossTenantOverwriteError as ImportCrossTenantOverwriteError,
)
from polymer_kb.experiments.importer import _execute_import
from polymer_kb.experiments.models import (
    ExperimentRunInput,
    ExperimentWorkbook,
    ProjectSpecInput,
    ValidationReport,
)
from polymer_kb.ingestion.grade_resolver import GradeStore
from polymer_kb.ingestion.pipeline import (
    CrossTenantOverwriteError as IngestCrossTenantOverwriteError,
)
from polymer_kb.ingestion.pipeline import (
    _insert_alias,
    _upsert_document,
    load_grade_store_from_db,
    sync_grade_store_to_db,
)
from polymer_kb.query.grade_resolver import _has_exact_scoped_grade
from polymer_kb.query.models import MultiPropertyFilterQuery, PropertyPredicate
from polymer_kb.query.pg_gate import _has_entity_alias_scope_column, execute_pg_gate
from polymer_kb.query.sql_builder import build_multi_property_query
from polymer_kb.runtime import collect_configured_secrets, redact_secrets

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeTxStatus:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeCursor:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self._rows = list(rows or [])

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> Self:
        return self

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[Any]:
        return list(self._rows)


class _RecordingConn:
    """Minimal DB mock tracking SQL, params, rollbacks, and transaction state."""

    def __init__(
        self,
        *,
        has_alias_scope: bool,
        has_pg_trgm: bool = True,
        has_exp_runs: bool = False,
        tx_status: str = "IDLE",
        autocommit: bool = False,
        existing_docs: list[dict[str, Any]] | None = None,
        existing_projects: list[dict[str, Any]] | None = None,
    ) -> None:
        self.has_alias_scope = has_alias_scope
        self.has_pg_trgm = has_pg_trgm
        self.has_exp_runs = has_exp_runs
        self.autocommit = autocommit
        self.info = SimpleNamespace(transaction_status=_FakeTxStatus(tx_status))
        self.queries: list[tuple[str, Any]] = []
        self.rollbacks = 0
        self.existing_docs = list(existing_docs or [])
        self.existing_projects = list(existing_projects or [])

    def _rows_for(self, sql: str) -> list[Any]:
        low = sql.lower()
        if "information_schema.columns" in low and "entity_aliases" in low:
            return [{"has_col": self.has_alias_scope}]
        if "pg_extension" in low and "pg_trgm" in low:
            return [(self.has_pg_trgm,)]
        if "to_regclass('experiment_runs')" in low:
            return [{"tbl": "experiment_runs" if self.has_exp_runs else None}] if "as tbl" in low else [(self.has_exp_runs,)]
        if "from raw_documents" in low and "for update" in low:
            return list(self.existing_docs)
        if "from research_projects" in low and "for update" in low:
            return list(self.existing_projects)
        return []

    def execute(self, sql: str, params: Any = None) -> _FakeCursor:
        self.queries.append((sql, params))
        return _FakeCursor(self._rows_for(sql))

    def cursor(self, **_kwargs: Any) -> _FakeCursor:
        parent = self

        class _BoundCursor(_FakeCursor):
            def execute(self, sql: str, params: Any = None) -> Self:
                parent.queries.append((sql, params))
                self._rows = parent._rows_for(sql)
                return self

        return _BoundCursor()

    def rollback(self) -> None:
        self.rollbacks += 1


def _sample_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "content_list.json",
            json.dumps([{"type": "text", "page_idx": 0, "text": "ok"}]).encode("utf-8"),
        )
    return buf.getvalue()


def _public_dns(_host: str, _port: int) -> list[tuple[Any, ...]]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", _port))]


# ---------------------------------------------------------------------------
# 1. entity_aliases.scope_tag dual-compat tenant isolation
# ---------------------------------------------------------------------------


def test_sql_builder_alias_scope_flag_single_and_multi_grade() -> None:
    pred = PropertyPredicate(property_name_std="density", comparator="gte", value_si=1000.0)
    q_single = MultiPropertyFilterQuery(
        caller_scope_filter="project:alpha",
        grade="AliasA",
        predicates=[pred],
    )
    built_pre = build_multi_property_query(q_single)
    assert "ea.scope_tag = v.scope_tag" not in built_pre.sql

    built_post = build_multi_property_query(q_single, alias_scope_column=True)
    assert "ea.scope_tag = v.scope_tag" in built_post.sql

    q_multi = MultiPropertyFilterQuery(
        caller_scope_filter="project:alpha",
        grades=["AliasA", "AliasB"],
        predicates=[pred],
    )
    built_multi = build_multi_property_query(q_multi, alias_scope_column=True)
    assert built_multi.sql.count("ea.scope_tag = v.scope_tag") == 2


def test_pg_gate_probes_alias_scope_and_restores_idle_conn() -> None:
    pred = PropertyPredicate(property_name_std="density", comparator="gte", value_si=1000.0)
    q = MultiPropertyFilterQuery(
        caller_scope_filter="project:alpha",
        grade="AliasA",
        predicates=[pred],
        enable_near_miss=True,
    )

    conn_post = _RecordingConn(has_alias_scope=True, tx_status="IDLE", autocommit=False)
    res_post = execute_pg_gate(q, conn=conn_post)
    assert res_post.abstained is True
    assert conn_post.rollbacks == 1
    gate_sql = next(sql for sql, _ in conn_post.queries if "WITH pred_0" in sql)
    nm_sql = next(sql for sql, _ in conn_post.queries if "LIMIT 5000" in sql)
    assert "ea.scope_tag = v.scope_tag" in gate_sql
    assert "ea.scope_tag = v.scope_tag" in nm_sql

    conn_pre = _RecordingConn(has_alias_scope=False, tx_status="INTRANS", autocommit=False)
    execute_pg_gate(q, conn=conn_pre)
    assert conn_pre.rollbacks == 0
    assert any("SAVEPOINT" in sql for sql, _ in conn_pre.queries)
    assert any("RELEASE SAVEPOINT" in sql for sql, _ in conn_pre.queries)
    gate_sql_pre = next(sql for sql, _ in conn_pre.queries if "WITH pred_0" in sql)
    assert "ea.scope_tag = v.scope_tag" not in gate_sql_pre


def test_query_grade_resolver_alias_scope_dual_compat() -> None:
    conn_post = _RecordingConn(has_alias_scope=True)
    assert _has_exact_scoped_grade(
        conn_post,
        "AliasX",
        scope_tag="project:alpha",
        has_experiment_runs=False,
        has_alias_scope=True,
    ) is False
    sql_post, params_post = next(
        (sql, p) for sql, p in conn_post.queries if "FROM material_grades mg" in sql
    )
    assert "ea.scope_tag = %(scope_tag)s" in sql_post
    assert params_post["scope_tag"] == "project:alpha"

    conn_pre = _RecordingConn(has_alias_scope=False)
    _has_exact_scoped_grade(
        conn_pre,
        "AliasX",
        scope_tag="project:alpha",
        has_experiment_runs=False,
        has_alias_scope=False,
    )
    sql_pre, _ = next(
        (sql, p) for sql, p in conn_pre.queries if "FROM material_grades mg" in sql
    )
    assert "ea.scope_tag" not in sql_pre


def test_trgm_search_alias_scope_pg_and_python_fallback() -> None:
    for use_pg_trgm in (True, False):
        conn_post = _RecordingConn(has_alias_scope=True, has_pg_trgm=use_pg_trgm)
        fuzzy_search_grades_trgm(conn_post, "Zytel", scope_tag="project:alpha")
        sql_post, params_post = conn_post.queries[-1]
        assert "ea.scope_tag = %(scope_tag)s" in sql_post
        assert params_post["scope_tag"] == "project:alpha"

        conn_pre = _RecordingConn(has_alias_scope=False, has_pg_trgm=use_pg_trgm)
        fuzzy_search_grades_trgm(conn_pre, "Zytel", scope_tag="project:alpha")
        sql_pre, params_pre = conn_pre.queries[-1]
        assert "ea.scope_tag" not in sql_pre
        assert params_pre["scope_tag"] == "project:alpha"


def test_service_resolve_material_entity_alias_scope_dual_compat() -> None:
    for has_col in (True, False):
        conn = _RecordingConn(has_alias_scope=has_col)
        svc = PolymerKBService(conn=conn)
        svc.resolve_material_entity("Zytel", caller_scope_filter="project:beta")
        alias_sql = next(sql for sql, _ in conn.queries if "FROM entity_aliases ea" in sql)
        if has_col:
            assert "ea.scope_tag = %(scope)s" in alias_sql
        else:
            assert "ea.scope_tag" not in alias_sql


def test_has_entity_alias_scope_column_handles_non_bool_mock() -> None:
    class _DummyConn:
        def execute(self, _sql: str) -> _FakeCursor:
            return _FakeCursor([{"prop_id": "p1"}])

    assert _has_entity_alias_scope_column(_DummyConn()) is False


def test_ingestion_grade_store_and_pipeline_alias_scope_dual_compat() -> None:
    store = GradeStore()
    grade = store.register_grade(canonical_grade="Zytel 70G33L", polymer_family="PA66")
    alias = store.register_alias("Zytel-A", grade.grade_id, scope_tag="project:alpha")
    assert alias.scope_tag == "project:alpha"
    # M1: explicit alias scope is preserved; unscoped alias inherits export scope_tag.
    unscoped_alias = store.register_alias("Zytel-B", grade.grade_id)
    assert unscoped_alias.scope_tag is None
    exported_override = store.export_rows(scope_tag="project:beta")
    by_norm = {row["alias_normalized"]: row["scope_tag"] for row in exported_override["entity_aliases"]}
    assert by_norm["zytel-a"] == "project:alpha"
    assert by_norm["zytel-b"] == "project:beta"

    conn_post = _RecordingConn(has_alias_scope=True)
    load_grade_store_from_db(conn_post, scope_tag="project:alpha")
    load_sql, load_params = conn_post.queries[-1]
    assert "WHERE scope_tag = %(scope_tag)s" in load_sql
    assert load_params == {"scope_tag": "project:alpha"}

    conn_pre = _RecordingConn(has_alias_scope=False)
    load_grade_store_from_db(conn_pre, scope_tag="project:alpha")
    load_sql_pre, _ = conn_pre.queries[-1]
    assert "WHERE scope_tag" not in load_sql_pre

    sync_conn_post = _RecordingConn(has_alias_scope=True)
    sync_grade_store_to_db(sync_conn_post, store, scope_tag="project:alpha")
    ins_sql, ins_params = sync_conn_post.queries[-1]
    assert "scope_tag" in ins_sql
    assert ins_params["scope_tag"] == "project:alpha"

    sync_conn_pre = _RecordingConn(has_alias_scope=False)
    _insert_alias(sync_conn_pre, exported_override["entity_aliases"][0], has_scope_col=False)
    ins_sql_pre, _ = sync_conn_pre.queries[-1]
    assert "scope_tag" not in ins_sql_pre


# ---------------------------------------------------------------------------
# 2. Cross-tenant overwrite protection
# ---------------------------------------------------------------------------


def test_pipeline_upsert_document_blocks_cross_tenant_overwrite() -> None:
    conn = _RecordingConn(
        has_alias_scope=True,
        existing_docs=[{"doc_id": "doc_1", "sha256": "a" * 64, "scope_tag": "project:alpha"}],
    )
    with pytest.raises(IngestCrossTenantOverwriteError, match="cross-tenant overwrite"):
        _upsert_document(
            conn,
            doc_id="doc_1",
            sha256="b" * 64,
            revision_group_key="grp",
            doc_revision="v1",
            doc_type="TDS",
            polymer_family="PA66",
            manufacturer=None,
            scope_tag="project:beta",
            parser_fingerprint="fp:1",
            source_url=None,
            file_name="x.pdf",
            parse_status="pending",
        )
    assert not any("INSERT INTO raw_documents" in sql for sql, _ in conn.queries)

    # Same-tenant re-upsert is allowed.
    _upsert_document(
        conn,
        doc_id="doc_1",
        sha256="a" * 64,
        revision_group_key="grp",
        doc_revision="v1",
        doc_type="TDS",
        polymer_family="PA66",
        manufacturer=None,
        scope_tag="project:alpha",
        parser_fingerprint="fp:1",
        source_url=None,
        file_name="x.pdf",
        parse_status="pending",
    )
    assert any("INSERT INTO raw_documents" in sql for sql, _ in conn.queries)


def test_importer_blocks_cross_tenant_project_and_doc_overwrite() -> None:
    wb = ExperimentWorkbook(
        project=ProjectSpecInput(project_code="proj_a", title="A", polymer_family="PA66"),
        runs=[ExperimentRunInput(run_code="R1")],
    )
    report = ValidationReport(valid=True, errors=[], warnings=[])

    conn_proj = _RecordingConn(
        has_alias_scope=True,
        existing_projects=[{"project_id": "proj_1", "project_code": "proj_a", "scope_tag": "project:other"}],
    )
    with pytest.raises(ImportCrossTenantOverwriteError, match="project_code"):
        _execute_import(
            conn_proj,
            wb,
            project_code="proj_a",
            project_id="proj_1",
            scope_tag="project:proj_a",
            source_name="a.xlsx",
            enqueue_outbox=False,
            validation=report,
        )
    assert not any("INSERT INTO research_projects" in sql for sql, _ in conn_proj.queries)

    conn_doc = _RecordingConn(
        has_alias_scope=True,
        existing_docs=[{"doc_id": "doc_r1", "sha256": "c" * 64, "scope_tag": "project:other"}],
    )
    with pytest.raises(ImportCrossTenantOverwriteError, match="doc_id"):
        _execute_import(
            conn_doc,
            wb,
            project_code="proj_a",
            project_id="proj_1",
            scope_tag="project:proj_a",
            source_name="a.xlsx",
            enqueue_outbox=False,
            validation=report,
        )
    assert not any("INSERT INTO raw_documents" in sql for sql, _ in conn_doc.queries)


# ---------------------------------------------------------------------------
# 3. DashScope scoped_llm_cache + pooled cooperative cancel
# ---------------------------------------------------------------------------


def test_scope_to_cache_prefix_validation_and_determinism() -> None:
    assert scope_to_cache_prefix("public") == "scope_public"
    p1 = scope_to_cache_prefix("project:alpha")
    p2 = scope_to_cache_prefix("project:alpha")
    p3 = scope_to_cache_prefix("project:beta")
    p_trav = scope_to_cache_prefix("../../etc/passwd")
    assert p1 == p2
    assert p1 != p3
    assert re.fullmatch(r"^[A-Za-z0-9._-]{1,64}$", p1)
    assert re.fullmatch(r"^[A-Za-z0-9._-]{1,64}$", p_trav)
    assert ".." not in p_trav and "/" not in p_trav

    for bad in ("", "   ", "a\x00b"):
        with pytest.raises(ValueError):
            scope_to_cache_prefix(bad)


def test_dashscope_scoped_cache_prevents_cross_tenant_and_legacy_fallback(tmp_path: Path) -> None:
    key = compute_embedding_cache_key("hello", "text-embedding-v3", 1024)
    legacy_path = tmp_path / "embedding" / f"{key}.json"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_record = {
        "cache_key": key,
        "cached_at": "2026-01-01T00:00:00Z",
        "model_id": "text-embedding-v3",
        "payload": {"vector": [0.1] * 1024},
        "prompt_version": "",
        "schema_version": "",
        "temperature": 0,
        "usage": {},
    }
    legacy_path.write_text(json.dumps(legacy_record), encoding="utf-8")

    client = DashScopeClient(tmp_path, offline_replay_only=True, api_key="sk-test")
    assert client._client._transport._pool._max_connections == 64  # type: ignore[attr-defined]
    assert client._client._transport._pool._max_keepalive_connections == 32  # type: ignore[attr-defined]

    # Public scope can read legacy flat cache when tenant_prefix is empty.
    with scoped_llm_cache("public"):
        assert client._load("embedding", key) is not None
        assert get_active_cache_scope() == "public"

    # Non-public tenant MUST NOT fall back to legacy flat root cache.
    with scoped_llm_cache("project:alpha"):
        assert client._load("embedding", key) is None
        client._store("embedding", legacy_record)
        assert client._load("embedding", key) is not None

    # Tenant B MUST NOT see Tenant A's scoped cache.
    with scoped_llm_cache("project:beta"):
        assert client._load("embedding", key) is None

    assert ACTIVE_LLM_CACHE_SCOPE.get() is None
    gc_report = gc_llm_cache(tmp_path, max_mb=0, ttl_days=0)
    assert gc_report["deleted_files"] >= 2


def test_service_binds_scoped_llm_cache_across_entrypoints() -> None:
    seen_scopes: list[str | None] = []

    class _FakeRetriever:
        config = None

        def query(self, *_args: Any, **_kwargs: Any) -> Any:
            seen_scopes.append(get_active_cache_scope())
            return SimpleNamespace(
                query="q",
                abstained=True,
                abstention_reason="empty",
                route=SimpleNamespace(
                    mode="B",
                    triggered_mode_a=False,
                    trigger_reasons=(),
                    has_mechanism_intent=False,
                    routing_enabled=True,
                ),
                gated_structured_facts=None,
                mechanism_context=[],
                evidence_items=[],
                warnings=[],
                bilingual_en_query=None,
                mechanism_query=None,
                experiment_id="E4b",
                items=[],
                crag_attempts=1,
                crag_high_confidence=False,
                crag_retried=False,
                supplementary_context=[],
                mode_a_supplementary_context=[],
            )

        def search_literature(self, *_args: Any, **_kwargs: Any) -> Any:
            seen_scopes.append(get_active_cache_scope())
            return SimpleNamespace(abstained=True, abstention_reason="empty", items=[])

    svc = PolymerKBService(retriever=_FakeRetriever(), enable_answer_verification=False)
    svc.routed_query(RoutedQueryRequest(query="q", caller_scope_filter="project:alpha"))
    svc.search_literature_evidence(
        LiteratureSearchRequest(query="q", caller_scope_filter="project:beta")
    )
    svc.answer_query(
        AnswerRequest(query="q", caller_scope_filter="project:gamma", verify_answer=False)
    )
    assert seen_scopes == ["project:alpha", "project:beta", "project:gamma"]

    advisor_scopes: list[str | None] = []
    with (
        patch.object(svc, "get_project_snapshot", return_value=SimpleNamespace(project_code="p1")),
        patch("polymer_kb.experiments.advisor.advise_next_experiment") as mock_advise,
    ):

        def _capture_advise(_snap: Any, _q: str, *, literature_search_fn: Any, **_kw: Any) -> str:
            advisor_scopes.append(get_active_cache_scope())
            if literature_search_fn is not None:
                literature_search_fn("flame retardant")
            return "ok"

        mock_advise.side_effect = _capture_advise
        svc.advise_next_experiment(
            "p1",
            ExperimentAdviseRequest(query="next", caller_scope_filter="project:p1"),
        )
    assert advisor_scopes == ["project:p1"]
    assert seen_scopes[-1] == "public"


def test_dashscope_pooled_cooperative_cancel_stream_and_post(tmp_path: Path) -> None:
    started = threading.Event()
    release = threading.Event()

    class _SlowByteStream(httpx.SyncByteStream):
        def __iter__(self):
            started.set()
            yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
            release.wait(timeout=2.0)

        def close(self) -> None:
            return None

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_SlowByteStream(),
        )

    with DashScopeClient(
        tmp_path,
        api_key="sk-test",
        transport=httpx.MockTransport(handler),
    ) as client:
        shared_client = client._client
        cancel = threading.Event()
        timer = threading.Timer(0.1, cancel.set)
        timer.start()
        try:
            t0 = time.monotonic()
            with pytest.raises(DashScopeCancelledError):
                client._post_cancellable(
                    "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings",
                    {"json": {"input": ["a"]}},
                    cancel,
                )
            assert time.monotonic() - t0 < 1.0
            assert client._client is shared_client
            assert not shared_client.is_closed
        finally:
            timer.cancel()
            release.set()

        # Streaming cancel path also reuses self._client without closing it.
        release.clear()
        started.clear()
        cancel_s = threading.Event()
        timer_s = threading.Timer(0.1, cancel_s.set)
        timer_s.start()
        try:
            chunks: list[str] = []
            _retry, _resp, _done, cancelled, _emitted, _fr, _usage = (
                client._run_stream_attempt_cancellable(
                    url="https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
                    payload_bytes=b"{}",
                    headers={"content-type": "application/json"},
                    attempt=0,
                    chunks=chunks,
                    emitted_any_token=False,
                    finish_reason=None,
                    usage=None,
                    on_token=None,
                    cancel_event=cancel_s,
                )
            )
            assert cancelled is True
            assert client._client is shared_client
            assert not shared_client.is_closed
        finally:
            timer_s.cancel()
            release.set()
    # Ensure module never spawns isolated httpx.Client in cancellable paths.
    src = Path(ds_mod.__file__).read_text(encoding="utf-8")
    assert "isolated_client" not in src


# ---------------------------------------------------------------------------
# 4. MinerU SSRF protection + redirect validation + 200 MiB truncation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://cdn.mineru.net/result.zip",
        "file:///etc/passwd",
        "ftp://cdn.mineru.net/result.zip",
        "gopher://127.0.0.1:6379/_INFO",
        "https://user:pass@cdn.mineru.net/result.zip",
        "https://evil-mineru.net/result.zip",
        "https://evil.example/result.zip",
        "https://127.0.0.1/result.zip",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::ffff:127.0.0.1]/result.zip",
        "https://[::ffff:169.254.169.254]/result.zip",
        "https://cdn.mineru.net/\nresult.zip",
    ],
)
def test_mineru_ssrf_blocks_disallowed_urls(tmp_path: Path, bad_url: str) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("disallowed URL must not issue HTTP")

    with (
        MinerUClient(
            tmp_path,
            api_key="mk",
            transport=httpx.MockTransport(handler),
            dns_resolver=_public_dns,
        ) as client,
        pytest.raises(MinerUExtractionError),
    ):
        client._download_zip(bad_url)


def test_mineru_ssrf_blocks_private_dns_and_ipv6_mapped(tmp_path: Path) -> None:
    for ip_str in ("10.0.0.5", "192.168.1.10", "172.16.0.1", "127.0.0.1", "169.254.169.254", "::ffff:127.0.0.1"):
        family = socket.AF_INET6 if ":" in ip_str else socket.AF_INET

        def _dns(_host: str, port: int, *, _ip: str = ip_str, _fam: int = family) -> list[tuple[Any, ...]]:
            return [(_fam, socket.SOCK_STREAM, 6, "", (_ip, port))]

        with (
            MinerUClient(
                tmp_path,
                api_key="mk",
                transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=_sample_zip())),
                dns_resolver=_dns,
            ) as client,
            pytest.raises(MinerUExtractionError, match="disallowed IP"),
        ):
            client._download_zip("https://cdn.mineru.net/result.zip")


def test_mineru_redirect_hop_validation_and_hop_limit(tmp_path: Path) -> None:
    seen_headers: list[dict[str, str]] = []

    def bad_redirect_handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(302, headers={"Location": "https://evil.example/payload.zip"})

    with (
        MinerUClient(
            tmp_path / "r1",
            api_key="mk",
            transport=httpx.MockTransport(bad_redirect_handler),
            dns_resolver=_public_dns,
        ) as client,
        pytest.raises(MinerUExtractionError, match="not allowed"),
    ):
        client._download_zip("https://cdn.mineru.net/result.zip")
    assert "authorization" not in seen_headers[0]

    def loop_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://cdn.mineru.net/next.zip"})

    with (
        MinerUClient(
            tmp_path / "r2",
            api_key="mk",
            transport=httpx.MockTransport(loop_handler),
            dns_resolver=_public_dns,
        ) as client,
        pytest.raises(MinerUExtractionError, match="maximum redirects"),
    ):
        client._download_zip("https://cdn.mineru.net/start.zip")

    archive = _sample_zip()

    def good_redirect_handler(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in {k.lower() for k in request.headers}
        if request.url.host == "cdn.mineru.net":
            return httpx.Response(302, headers={"Location": "https://bucket.oss-cn-beijing.aliyuncs.com/out.zip"})
        return httpx.Response(200, content=archive)

    with MinerUClient(
        tmp_path / "r3",
        api_key="mk",
        transport=httpx.MockTransport(good_redirect_handler),
        dns_resolver=_public_dns,
    ) as client:
        blob = client._download_zip("https://cdn.mineru.net/start.zip")
    assert blob == archive


def test_mineru_download_size_limit_header_and_streaming(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert MAX_ZIP_DOWNLOAD_BYTES == 200 * 1024 * 1024

    def big_header_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Length": str(MAX_ZIP_DOWNLOAD_BYTES + 1)},
            content=b"PK\x03\x04",
        )

    with (
        MinerUClient(
            tmp_path / "s1",
            api_key="mk",
            transport=httpx.MockTransport(big_header_handler),
            dns_resolver=_public_dns,
        ) as client,
        pytest.raises(MinerUExtractionError, match="200 MiB"),
    ):
        client._download_zip("https://cdn.mineru.net/huge.zip")

    chunks_yielded = 0

    class _EndlessStream(httpx.SyncByteStream):
        def __iter__(self):
            nonlocal chunks_yielded
            for _ in range(10):
                chunks_yielded += 1
                yield b"PK" + b"x" * 100

        def close(self) -> None:
            return None

    monkeypatch.setattr(mineru_mod, "MAX_ZIP_DOWNLOAD_BYTES", 250)
    with (
        MinerUClient(
            tmp_path / "s2",
            api_key="mk",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, stream=_EndlessStream())),
            dns_resolver=_public_dns,
        ) as client,
        pytest.raises(MinerUExtractionError, match="200 MiB"),
    ):
        client._download_zip("https://cdn.mineru.net/stream.zip")
    assert chunks_yielded < 10


# ---------------------------------------------------------------------------
# 5. runtime.py secret redaction
# ---------------------------------------------------------------------------


def test_runtime_redacts_redis_and_new_secret_fields() -> None:
    settings = SimpleNamespace(
        pg_password="pg-secret-password",
        dashscope_api_key="sk-dash-secret",
        mineru_api_key="mk-mineru-secret",
        verifier_api_key="vk-verifier-secret",
        gateway_oidc_hs256_secret="oidc-hs256-super-secret",
        minio_secret_key="minio-top-secret-key",
        gateway_probe_token="probe-token-999",
        gateway_metrics_token="metrics-token-888",
        gateway_redis_url="redis://:r3d1s%21pass@redis:6379/0",
        gateway_api_keys_json="",
        gateway_api_keys_file=None,
    )
    secrets = set(collect_configured_secrets(settings))
    assert "oidc-hs256-super-secret" in secrets
    assert "minio-top-secret-key" in secrets
    assert "probe-token-999" in secrets
    assert "metrics-token-888" in secrets
    assert "r3d1s!pass" in secrets
    assert "r3d1s%21pass" in secrets
    assert "redis" not in secrets

    msg = (
        "connect redis://:secret123@redis:6379/0 and rediss://:s3cr3t@cache.internal/0 "
        "and http://example.com:8080/path and redis://redis:6379/0 "
        "tokens=oidc-hs256-super-secret minio-top-secret-key probe-token-999 metrics-token-888"
    )
    redacted = redact_secrets(msg, settings=settings)
    assert "secret123" not in redacted
    assert "s3cr3t" not in redacted
    assert "redis://[REDACTED]@redis:6379/0" in redacted
    assert "rediss://[REDACTED]@cache.internal/0" in redacted
    assert "http://example.com:8080/path" in redacted
    assert "redis://redis:6379/0" in redacted
    for secret in ("oidc-hs256-super-secret", "minio-top-secret-key", "probe-token-999", "metrics-token-888"):
        assert secret not in redacted


# ---------------------------------------------------------------------------
# 6. Wave 14-C DEV-FIX regressions (B1, B2, M1, M2, M4, m2, m4)
# ---------------------------------------------------------------------------


def test_b1_threadpool_and_bilingual_thread_propagate_cache_scope() -> None:
    from polymer_kb.domain.bilingual import _call_with_timeout
    from polymer_kb.query import retriever as retriever_mod

    with scoped_llm_cache("project:alpha"):
        modec_scope = retriever_mod._submit_with_context(
            retriever_mod._MODE_C_SPECULATIVE_POOL,
            get_active_cache_scope,
        ).result(timeout=2.0)
        bilingual_pool_scope = retriever_mod._submit_with_context(
            retriever_mod._BILINGUAL_POOL,
            get_active_cache_scope,
        ).result(timeout=2.0)
        planner_scope = _call_with_timeout(get_active_cache_scope, timeout_s=2.0)

    assert modec_scope == "project:alpha"
    assert bilingual_pool_scope == "project:alpha"
    assert planner_scope == "project:alpha"
    assert get_active_cache_scope() is None


def test_b2_wave6d_advise_stream_isolates_cache_scopes() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from polymer_kb.api.auth import AuthPolicy
    from polymer_kb.api.wave6d import create_wave6d_router

    seen: dict[str, str | None] = {}

    class _FakeService:
        _experiment_advisor_fn = None

        def get_project_snapshot(self, project_code: str, *, caller_scope_filter: str) -> Any:
            return SimpleNamespace(
                project_code=project_code,
                scope_tag=caller_scope_filter,
                model_dump=lambda mode="json": {"project_code": project_code},
            )

        def search_literature_evidence(self, req: Any) -> Any:
            seen["lit"] = get_active_cache_scope()
            return SimpleNamespace(results=[])

    def _fake_advise(
        snap: Any,
        _q: str,
        *,
        literature_search_fn: Any = None,
        on_token: Any = None,
        **_kw: Any,
    ) -> dict[str, Any]:
        seen["advisor"] = get_active_cache_scope()
        if literature_search_fn is not None:
            literature_search_fn("flammability")
        if on_token is not None:
            on_token("done")
        return SimpleNamespace(
            proposal_text="done",
            blocked_by_guardrail=False,
            self_repair_attempted=False,
            model_dump=lambda mode="json": {"proposal_text": "done"},
        )

    app = FastAPI()
    app.include_router(
        create_wave6d_router(
            _FakeService(),
            policy_provider=lambda: AuthPolicy(mode="none"),
            require_authenticated=lambda: None,
            enforce_scope=lambda scope: scope,
        )
    )
    with patch("polymer_kb.api.wave6d.run_experiment_advisor", side_effect=_fake_advise):
        client = TestClient(app)
        resp = client.post(
            "/api/v1/projects/p1/advise/stream",
            json={
                "query": "next step",
                "caller_scope_filter": "project:p1",
                "include_literature": True,
            },
        )
    assert resp.status_code == 200
    assert seen["advisor"] == "project:p1"
    assert seen["lit"] == "public"


def test_m1_sync_grade_store_writes_target_scope_for_unscoped_alias() -> None:
    store = GradeStore()
    grade = store.register_grade(canonical_grade="Zytel 99G30", polymer_family="PA66")
    store.register_alias("Zytel-New", grade.grade_id)  # scope_tag=None
    conn = _RecordingConn(has_alias_scope=True)
    sync_grade_store_to_db(conn, store, scope_tag="project:alpha")
    ins_sql, ins_params = next(
        (sql, p) for sql, p in conn.queries if "INSERT INTO entity_aliases" in sql
    )
    assert "scope_tag" in ins_sql
    assert ins_params["scope_tag"] == "project:alpha"


def test_m2_upsert_where_scope_guard_and_zero_rowcount_rejected() -> None:
    class _ZeroRowCursor(_FakeCursor):
        rowcount = 0

    class _ZeroRowConn(_RecordingConn):
        def execute(self, sql: str, params: Any = None) -> _FakeCursor:
            self.queries.append((sql, params))
            if "INSERT INTO raw_documents" in sql or "INSERT INTO research_projects" in sql:
                return _ZeroRowCursor([])
            return _FakeCursor(self._rows_for(sql))

    conn_pipe = _ZeroRowConn(has_alias_scope=True)
    with pytest.raises(IngestCrossTenantOverwriteError):
        _upsert_document(
            conn_pipe,
            doc_id="doc_race",
            sha256="d" * 64,
            revision_group_key="grp",
            doc_revision="v1",
            doc_type="TDS",
            polymer_family="PA66",
            manufacturer=None,
            scope_tag="project:beta",
            parser_fingerprint="fp:1",
            source_url=None,
            file_name="x.pdf",
            parse_status="pending",
        )
    pipe_sql = next(sql for sql, _ in conn_pipe.queries if "INSERT INTO raw_documents" in sql)
    assert "WHERE raw_documents.scope_tag = EXCLUDED.scope_tag" in pipe_sql

    wb = ExperimentWorkbook(
        project=ProjectSpecInput(project_code="proj_race", title="R", polymer_family="PA66"),
        runs=[ExperimentRunInput(run_code="R1")],
    )
    report = ValidationReport(valid=True, errors=[], warnings=[])
    conn_imp = _ZeroRowConn(has_alias_scope=True)
    with pytest.raises(ImportCrossTenantOverwriteError):
        _execute_import(
            conn_imp,
            wb,
            project_code="proj_race",
            project_id="proj_r",
            scope_tag="project:proj_race",
            source_name="r.xlsx",
            enqueue_outbox=False,
            validation=report,
        )
    imp_sql = next(sql for sql, _ in conn_imp.queries if "INSERT INTO research_projects" in sql)
    assert "WHERE research_projects.scope_tag = EXCLUDED.scope_tag" in imp_sql


def test_m4_cancel_wakes_blocked_loopback_tcp_socket_and_reuses_pool(tmp_path: Path) -> None:
    import socket

    hang_next = threading.Event()
    hang_next.set()
    release_server = threading.Event()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(8)
    stop_srv = threading.Event()

    def _serve() -> None:
        srv.settimeout(0.2)
        while not stop_srv.is_set():
            try:
                conn, _addr = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break

            def _handle(c: socket.socket) -> None:
                try:
                    raw = b""
                    c.settimeout(0.5)
                    with contextlib_suppress(OSError):
                        while b"\r\n\r\n" not in raw:
                            chunk = c.recv(4096)
                            if not chunk:
                                break
                            raw += chunk
                        hdr_part, rest = raw.split(b"\r\n\r\n", 1) if b"\r\n\r\n" in raw else (raw, b"")
                        cl = 0
                        for line in hdr_part.split(b"\r\n"):
                            if line.lower().startswith(b"content-length:"):
                                with contextlib_suppress(ValueError):
                                    cl = int(line.split(b":", 1)[1].strip())
                        while len(rest) < cl:
                            chunk = c.recv(4096)
                            if not chunk:
                                break
                            rest += chunk
                    if hang_next.is_set():
                        c.sendall(
                            b"HTTP/1.1 200 OK\r\n"
                            b"Content-Type: text/event-stream\r\n"
                            b"Transfer-Encoding: chunked\r\n\r\n"
                        )
                        release_server.wait(timeout=5.0)
                    else:
                        body = b'{"ok":true}'
                        c.sendall(
                            b"HTTP/1.1 200 OK\r\n"
                            b"Content-Type: application/json\r\n"
                            b"Content-Length: "
                            + str(len(body)).encode("ascii")
                            + b"\r\nConnection: close\r\n\r\n"
                            + body
                        )
                except OSError:
                    pass
                finally:
                    with contextlib_suppress(OSError):
                        c.close()

            threading.Thread(target=_handle, args=(conn,), daemon=True).start()

    from contextlib import suppress as contextlib_suppress

    server_thread = threading.Thread(target=_serve, daemon=True)
    server_thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        with DashScopeClient(
            tmp_path,
            api_key="sk-test",
            base_url=base_url,
            trust_env=False,
            timeout=10.0,
        ) as client:
            shared = client._client
            cancel_post = threading.Event()
            timer = threading.Timer(0.12, cancel_post.set)
            timer.start()
            t0 = time.monotonic()
            try:
                with pytest.raises(DashScopeCancelledError):
                    client._post_cancellable(
                        f"{base_url}/hang",
                        {"json": {"x": 1}},
                        cancel_post,
                    )
                elapsed = time.monotonic() - t0
                assert elapsed < 0.5
            finally:
                timer.cancel()

            cancel_stream = threading.Event()
            timer2 = threading.Timer(0.12, cancel_stream.set)
            timer2.start()
            t1 = time.monotonic()
            try:
                _retry, _resp, _done, cancelled, _em, _fr, _u = (
                    client._run_stream_attempt_cancellable(
                        url=f"{base_url}/stream",
                        payload_bytes=b"{}",
                        headers={"content-type": "application/json"},
                        attempt=0,
                        chunks=[],
                        emitted_any_token=False,
                        finish_reason=None,
                        usage=None,
                        on_token=None,
                        cancel_event=cancel_stream,
                    )
                )
                assert cancelled is True
                assert time.monotonic() - t1 < 0.5
            finally:
                timer2.cancel()

            # Subsequent request succeeds cleanly on the same pooled client.
            hang_next.clear()
            release_server.set()
            ok_resp = client._post_cancellable(
                f"{base_url}/ok",
                {"json": {"x": 2}},
                threading.Event(),
            )
            assert ok_resp.status_code == 200
            assert ok_resp.json() == {"ok": True}
            assert client._client is shared
            assert not shared.is_closed
    finally:
        release_server.set()
        stop_srv.set()
        srv.close()
        server_thread.join(timeout=1.0)


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://cdn.mineru.net\\@evil.example/a.zip",
        "https://[64:ff9b::7f00:1]/a.zip",
        "https://[2002:7f00:0001::1]/a.zip",
        "https://[2001:0000:4136:e378:8000:63bf:3fff:fdd2]/a.zip",
        "https://[::127.0.0.1]/a.zip",
    ],
)
def test_m2_mineru_ssrf_backslash_and_ipv6_transition_prefixes(tmp_path: Path, bad_url: str) -> None:
    with (
        MinerUClient(
            tmp_path,
            api_key="mk",
            transport=httpx.MockTransport(lambda _r: pytest.fail("must not connect")),
            dns_resolver=_public_dns,
        ) as client,
        pytest.raises(MinerUExtractionError),
    ):
        client._download_zip(bad_url)


def test_m2_mineru_rejects_oversized_single_chunk_before_extend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _SingleHugeChunk(httpx.SyncByteStream):
        def __iter__(self):
            yield b"PK" + b"a" * 500

        def close(self) -> None:
            return None

    monkeypatch.setattr(mineru_mod, "MAX_ZIP_DOWNLOAD_BYTES", 200)
    with (
        MinerUClient(
            tmp_path,
            api_key="mk",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, stream=_SingleHugeChunk())),
            dns_resolver=_public_dns,
        ) as client,
        pytest.raises(MinerUExtractionError, match="200 MiB"),
    ):
        client._download_zip("https://cdn.mineru.net/huge-chunk.zip")


def test_m4_metadata_probes_restore_idle_without_savepoint() -> None:
    from polymer_kb.db.trgm_search import _has_table_experiment_runs
    from polymer_kb.query.grade_resolver import _has_experiment_runs_table

    conn1 = _RecordingConn(has_alias_scope=True, tx_status="IDLE", autocommit=False)
    assert _has_experiment_runs_table(conn1) is False
    assert conn1.rollbacks == 1
    assert not any("SAVEPOINT" in sql for sql, _ in conn1.queries)

    conn2 = _RecordingConn(has_alias_scope=True, tx_status="IDLE", autocommit=False)
    assert _has_table_experiment_runs(conn2) is False
    assert conn2.rollbacks == 1
    assert not any("SAVEPOINT" in sql for sql, _ in conn2.queries)

    conn3 = _RecordingConn(has_alias_scope=True, tx_status="INTRANS", autocommit=False)
    assert _has_experiment_runs_table(conn3) is False
    assert conn3.rollbacks == 0
    assert any("SAVEPOINT" in sql for sql, _ in conn3.queries)
