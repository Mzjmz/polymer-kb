"""Tests for Stage A Slice A1: O(1) ``corpus_generations`` schema & service fast path."""

from __future__ import annotations

import re
import threading
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any, Self

import psycopg
import pytest
from psycopg.rows import dict_row

from polymer_kb.api import service as svc_mod
from polymer_kb.api.service import (
    _CORPUS_GEN_FAST_SQL,
    _CORPUS_GEN_PROBE_SQL,
    _CORPUS_GEN_SQL,
    PolymerKBService,
    reset_corpus_generation_cache,
)
from polymer_kb.config import get_settings

REPO_ROOT = Path(__file__).resolve().parents[1]
SQL_011_PATH = REPO_ROOT / "sql" / "011_corpus_generations.sql"
EXPECTED_TABLES = (
    "raw_documents",
    "parsed_blocks",
    "material_properties",
    "entity_aliases",
    "material_grades",
    "entity_relations",
)
EXPECTED_EVENTS = ("INSERT", "UPDATE", "DELETE", "TRUNCATE")


@pytest.fixture(autouse=True)
def _clean_cg_cache() -> Any:
    reset_corpus_generation_cache()
    yield
    reset_corpus_generation_cache()


# ---------------------------------------------------------------------------
# 1. Static SQL contract tests for sql/011_corpus_generations.sql
# ---------------------------------------------------------------------------


def test_sql_011_static_contracts() -> None:
    sql_text = SQL_011_PATH.read_text(encoding="utf-8")
    first_line = sql_text.splitlines()[0].strip()
    assert first_line == (
        "-- DO NOT run against frozen v1 (polymer_kb); "
        "additive v1.0 performance schema only."
    )

    assert "CREATE TABLE IF NOT EXISTS corpus_generations" in sql_text
    assert "scope_tag VARCHAR(128) PRIMARY KEY" in sql_text
    assert "gen_seq BIGINT NOT NULL DEFAULT 1" in sql_text
    assert "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()" in sql_text

    # Idempotent backfill for 'public', '*global*', and raw_documents scopes.
    assert "'public'" in sql_text
    assert "'*global*'" in sql_text
    assert "FROM raw_documents" in sql_text
    assert "ON CONFLICT (scope_tag) DO NOTHING" in sql_text

    # Deadlock-safe ordered batch upsert.
    assert "ORDER BY scope_tag" in sql_text
    assert "ON CONFLICT (scope_tag) DO UPDATE" in sql_text
    assert "unnest(" in sql_text

    # Parse all CREATE TRIGGER blocks.
    trigger_blocks = re.findall(
        r"CREATE\s+TRIGGER\s+(\w+)\s+(.*?);",
        sql_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert len(trigger_blocks) == 24, f"Expected 24 triggers, found {len(trigger_blocks)}"

    found_pairs: set[tuple[str, str]] = set()
    for trg_name, body in trigger_blocks:
        # Each CREATE TRIGGER must be preceded by DROP TRIGGER IF EXISTS.
        assert f"DROP TRIGGER IF EXISTS {trg_name} ON " in sql_text

        # No multi-event triggers at all.
        assert not re.search(
            r"AFTER\s+(INSERT|UPDATE|DELETE|TRUNCATE)\s+OR\s+",
            body,
            flags=re.IGNORECASE,
        ), f"Illegal multi-event trigger {trg_name}: {body}"

        m = re.search(
            r"AFTER\s+(INSERT|UPDATE|DELETE|TRUNCATE)\s+ON\s+(\w+)",
            body,
            flags=re.IGNORECASE,
        )
        assert m, f"Cannot parse event/table for {trg_name}: {body}"
        event, table = m.group(1).upper(), m.group(2).lower()
        found_pairs.add((table, event))

        if event == "TRUNCATE":
            assert "REFERENCING" not in body.upper(), (
                f"TRUNCATE trigger {trg_name} must not use REFERENCING"
            )
        elif event == "INSERT":
            assert "REFERENCING NEW TABLE AS new_rows" in body
        elif event == "DELETE":
            assert "REFERENCING OLD TABLE AS old_rows" in body
        elif event == "UPDATE":
            assert "REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows" in body

    expected_pairs = {(t, e) for t in EXPECTED_TABLES for e in EXPECTED_EVENTS}
    assert found_pairs == expected_pairs


# ---------------------------------------------------------------------------
# 2. Unit tests for service.py SAVEPOINT probe, capability cache & fast path
# ---------------------------------------------------------------------------


class _FakeInfo:
    def __init__(
        self,
        *,
        host: str = "localhost",
        port: int = 5432,
        dbname: str = "test_db",
        tx_status: int = 0,
        options: str | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.dbname = dbname
        self.transaction_status = tx_status
        self._options = options

    def get_parameters(self) -> dict[str, str]:
        return {"options": self._options} if self._options else {}


class _FakeConn:
    def __init__(
        self,
        *,
        info: _FakeInfo | None = None,
        autocommit: bool = False,
        has_cg: bool = False,
        cg_rows: list[dict[str, Any]] | None = None,
        legacy_row: dict[str, Any] | None = None,
        probe_exc: Exception | None = None,
        fast_exc: Exception | None = None,
    ) -> None:
        self.info = info
        self.autocommit = autocommit
        self.has_cg = has_cg
        self.cg_rows = cg_rows if cg_rows is not None else []
        self.legacy_row = legacy_row or {
            "rd_cnt": 2,
            "rd_ts": "100",
            "mp_cnt": 3,
            "mp_ts": "200",
            "pb_cnt": 4,
            "pb_ts": "300",
            "pb_fp": "999",
            "er_cnt": 5,
            "ea_cnt": 6,
            "mg_cnt": 7,
        }
        self.probe_exc = probe_exc
        self.fast_exc = fast_exc
        self.sql_log: list[str] = []
        self.rollbacks = 0

    def rollback(self) -> None:
        self.rollbacks += 1

    def cursor(self, **_kw: Any) -> Any:
        conn = self

        class _Cur:
            def __init__(self) -> None:
                self._one: Any = None
                self._all: list[Any] = []

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_a: object) -> None:
                return None

            def execute(self, sql: str, params: Any = None) -> _Cur:
                conn.sql_log.append(" ".join(sql.split()))
                if sql.startswith(("SAVEPOINT ", "RELEASE SAVEPOINT ", "ROLLBACK TO SAVEPOINT ")):
                    return self
                if "to_regclass('corpus_generations')" in sql:
                    if conn.probe_exc is not None:
                        raise conn.probe_exc
                    self._one = {"reg": "corpus_generations" if conn.has_cg else None}
                    self._all = [self._one]
                    return self
                if "FROM corpus_generations" in sql:
                    if conn.fast_exc is not None:
                        raise conn.fast_exc
                    scope = params["scope"] if isinstance(params, dict) else "public"
                    self._all = [
                        r for r in conn.cg_rows if r["scope_tag"] in {scope, "*global*"}
                    ]
                    self._one = self._all[0] if self._all else None
                    return self
                if "BIT_XOR" in sql:
                    self._one = conn.legacy_row
                    self._all = [conn.legacy_row]
                    return self
                raise AssertionError(f"Unexpected SQL: {sql}")

            def fetchone(self) -> Any:
                return self._one

            def fetchall(self) -> list[Any]:
                return list(self._all)

        return _Cur()


def test_service_preserves_legacy_corpus_gen_sql_and_fallback() -> None:
    assert "pb.content_hash" in _CORPUS_GEN_SQL
    assert "BIT_XOR" in _CORPUS_GEN_SQL
    assert "to_regclass('corpus_generations')" in _CORPUS_GEN_PROBE_SQL
    assert "public.corpus_generations" not in _CORPUS_GEN_PROBE_SQL
    assert "ORDER BY scope_tag" in _CORPUS_GEN_FAST_SQL

    # Frozen v1 (IDLE conn, table missing): rolls back after probe, caches False, uses legacy SQL.
    conn = _FakeConn(
        info=_FakeInfo(dbname="polymer_kb_v1_fake", tx_status=0),
        has_cg=False,
    )
    svc = PolymerKBService(conn=conn)
    tok1 = svc._corpus_generation_token("public")
    assert tok1 == "2:100:3:200:6:7:4:300:999:5"
    assert conn.rollbacks == 1
    assert any("to_regclass" in s for s in conn.sql_log)
    assert any("BIT_XOR" in s for s in conn.sql_log)
    assert not any("SAVEPOINT" in s for s in conn.sql_log)

    # Second call reuses negative capability cache (no second probe, no extra rollback).
    conn.sql_log.clear()
    tok2 = svc._corpus_generation_token("public")
    assert tok2 == tok1
    assert conn.rollbacks == 1
    assert not any("to_regclass" in s for s in conn.sql_log)
    assert any("BIT_XOR" in s for s in conn.sql_log)


def test_service_savepoint_probe_on_intrans_and_error_recovery() -> None:
    # Success on INTRANS: SAVEPOINT -> probe -> RELEASE SAVEPOINT, never calls conn.rollback().
    ok_conn = _FakeConn(
        info=_FakeInfo(dbname="v10_intrans", tx_status=2),
        has_cg=True,
        cg_rows=[
            {"scope_tag": "*global*", "gen_seq": 12},
            {"scope_tag": "project:a", "gen_seq": 5},
        ],
    )
    svc = PolymerKBService(conn=ok_conn)
    tok = svc._corpus_generation_token("project:a")
    assert tok == "cg:v1:5:12"
    assert ok_conn.rollbacks == 0
    assert any(s.startswith("SAVEPOINT ") for s in ok_conn.sql_log)
    assert any(s.startswith("RELEASE SAVEPOINT ") for s in ok_conn.sql_log)

    # Missing scope defaults scope_seq to 0 while keeping global_seq.
    assert svc._corpus_generation_token("project:new") == "cg:v1:0:12"
    # '*global*' scope returns same sequence for both slots.
    assert svc._corpus_generation_token("*global*") == "cg:v1:12:12"

    # Transient failure on INTRANS: ROLLBACK TO SAVEPOINT + RELEASE, NOT cached!
    flaky_conn = _FakeConn(
        info=_FakeInfo(dbname="v10_flaky", tx_status=2),
        has_cg=True,
        cg_rows=[{"scope_tag": "*global*", "gen_seq": 3}],
        probe_exc=RuntimeError("transient probe failure"),
    )
    flaky_svc = PolymerKBService(conn=flaky_conn)
    tok_fb = flaky_svc._corpus_generation_token("public")
    assert tok_fb == "2:100:3:200:6:7:4:300:999:5"
    assert flaky_conn.rollbacks == 0
    assert any(s.startswith("ROLLBACK TO SAVEPOINT ") for s in flaky_conn.sql_log)
    assert any(s.startswith("RELEASE SAVEPOINT ") for s in flaky_conn.sql_log)

    # Recovery after transient error probes again and promotes to fast path.
    flaky_conn.probe_exc = None
    flaky_conn.sql_log.clear()
    assert flaky_svc._corpus_generation_token("public") == "cg:v1:0:3"
    assert any("to_regclass" in s for s in flaky_conn.sql_log)


def test_service_per_dsn_schema_capability_isolation() -> None:
    conn_v10 = _FakeConn(
        info=_FakeInfo(dbname="db_same", tx_status=0, options="-c search_path=public"),
        has_cg=True,
        cg_rows=[
            {"scope_tag": "*global*", "gen_seq": 7},
            {"scope_tag": "public", "gen_seq": 9},
        ],
    )
    conn_alt_schema = _FakeConn(
        info=_FakeInfo(dbname="db_same", tx_status=0, options="-c search_path=legacy_schema"),
        has_cg=False,
    )
    conn_other_db = _FakeConn(
        info=_FakeInfo(dbname="db_frozen_v1", tx_status=0),
        has_cg=False,
    )

    assert PolymerKBService(conn=conn_v10)._corpus_generation_token("public") == "cg:v1:9:7"
    assert (
        PolymerKBService(conn=conn_alt_schema)._corpus_generation_token("public")
        == "2:100:3:200:6:7:4:300:999:5"
    )
    assert (
        PolymerKBService(conn=conn_other_db)._corpus_generation_token("public")
        == "2:100:3:200:6:7:4:300:999:5"
    )
    # Verify capability cache holds three distinct (dsn_key, schema) entries.
    assert len(svc_mod._CORPUS_GEN_CAP_CACHE) == 3


def test_service_fast_path_undefined_table_invalidates_and_falls_back() -> None:
    conn = _FakeConn(
        info=_FakeInfo(dbname="db_dropped", tx_status=0),
        has_cg=True,
        cg_rows=[{"scope_tag": "*global*", "gen_seq": 1}],
    )
    svc = PolymerKBService(conn=conn)
    assert svc._corpus_generation_token("public") == "cg:v1:0:1"

    # Simulate table dropped after positive probe.
    conn.fast_exc = psycopg.errors.UndefinedTable("corpus_generations dropped")
    conn.has_cg = False
    tok = svc._corpus_generation_token("public")
    assert tok == "2:100:3:200:6:7:4:300:999:5"
    assert conn.rollbacks >= 1
    assert ("pg:localhost:5432:db_dropped", "public") not in svc_mod._CORPUS_GEN_CAP_CACHE


def test_service_fast_path_intrans_42p01_preserves_outer_tx() -> None:
    """[M2]/[m7] INTRANS + 42P01 uses SAVEPOINT rollback without aborting outer tx."""

    conn = _FakeConn(
        info=_FakeInfo(dbname="db_dropped_intrans", tx_status=2),
        has_cg=True,
        cg_rows=[{"scope_tag": "*global*", "gen_seq": 3}],
    )
    svc = PolymerKBService(conn=conn)
    assert svc._corpus_generation_token("public") == "cg:v1:0:3"

    # Table disappears while caller already holds an active INTRANS transaction.
    conn.sql_log.clear()
    conn.fast_exc = psycopg.errors.UndefinedTable("corpus_generations dropped")
    conn.has_cg = False
    tok = svc._corpus_generation_token("public")
    assert tok == "2:100:3:200:6:7:4:300:999:5"
    assert conn.rollbacks == 0
    assert any(s.startswith("SAVEPOINT _polymer_kb_cg_fast_sp") for s in conn.sql_log)
    assert any(s.startswith("ROLLBACK TO SAVEPOINT _polymer_kb_cg_fast_sp") for s in conn.sql_log)
    assert any(s.startswith("RELEASE SAVEPOINT _polymer_kb_cg_fast_sp") for s in conn.sql_log)
    assert any("BIT_XOR" in s for s in conn.sql_log)
    assert ("pg:localhost:5432:db_dropped_intrans", "public") not in svc_mod._CORPUS_GEN_CAP_CACHE


def test_service_monotonic_egress_scope_in_mode_d_and_literature() -> None:
    """[B1] Private Mode D literature search must never downgrade egress scope to 'public'."""

    from polymer_kb.api.schemas import ExperimentAdviseRequest
    from polymer_kb.contracts.egress import ACTIVE_EGRESS_SCOPE, egress_scope_context
    from polymer_kb.experiments.models import ProjectAnalysisSnapshot, RunSummary

    seen_scopes: list[str | None] = []
    seen_caller_filters: list[str] = []

    class _SpyRetriever:
        def search_literature(
            self,
            _query: str,
            *,
            caller_scope_filter: str,
            **_kwargs: Any,
        ) -> Any:
            seen_scopes.append(ACTIVE_EGRESS_SCOPE.get())
            seen_caller_filters.append(caller_scope_filter)

            class _Res:
                def __init__(self) -> None:
                    self.items: list[Any] = []
                    self.abstained = True
                    self.abstention_reason = "no_hits"

            return _Res()

    svc = PolymerKBService(
        retriever=_SpyRetriever(),  # type: ignore[arg-type]
        experiment_advisor_fn=lambda _sys, _usr: "{}",
    )
    snap = ProjectAnalysisSnapshot(
        project_id="proj-secret-01",
        project_code="secret_01",
        scope_tag="project:secret_01",
        title="Confidential Epoxy Formulation",
        polymer_family="EPOXY",
        status="active",
        run_count=1,
        runs=[
            RunSummary(
                run_id="run-1",
                run_code="R1",
                overall_status="completed",
            )
        ],
    )
    svc.get_project_snapshot = lambda *_a, **_k: snap  # type: ignore[method-assign]
    svc._lookup_doc_file_names = lambda *_a, **_k: {}  # type: ignore[method-assign]

    req = ExperimentAdviseRequest(
        query="提高耐热温度",
        caller_scope_filter="project:secret_01",
        include_literature=True,
    )
    svc.advise_next_experiment("secret_01", req)
    assert seen_caller_filters
    assert all(f == "public" for f in seen_caller_filters)
    assert all(s == "project:secret_01" for s in seen_scopes)

    # Also verify _monotonic_egress_scope itself never downgrades non-public -> public.
    with egress_scope_context("project:alpha"), svc_mod._monotonic_egress_scope("public"):
        assert ACTIVE_EGRESS_SCOPE.get() == "project:alpha"
    with egress_scope_context("public"), svc_mod._monotonic_egress_scope("project:beta"):
        assert ACTIVE_EGRESS_SCOPE.get() == "project:beta"


def test_service_corpus_gen_thread_safety_smoke() -> None:
    conn = _FakeConn(
        info=_FakeInfo(dbname="db_mt", tx_status=0),
        has_cg=True,
        cg_rows=[
            {"scope_tag": "*global*", "gen_seq": 2},
            {"scope_tag": "public", "gen_seq": 4},
        ],
    )
    errors: list[Exception] = []
    results: list[str | None] = []
    lock = threading.Lock()

    def _worker() -> None:
        try:
            tok = PolymerKBService(conn=conn)._corpus_generation_token("public")
            with lock:
                results.append(tok)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert results == ["cg:v1:4:2"] * 8


# ---------------------------------------------------------------------------
# 3. Live PG16 trigger verification in a rolled-back temp schema inside 'postgres'
#    NEVER touches polymer_kb, polymer_kb_stress100, or polymer_kb_commercial_v2.
# ---------------------------------------------------------------------------


def _postgres_maintenance_url() -> str | None:
    try:
        db_url = get_settings().database_url
    except Exception:  # noqa: BLE001
        return None
    if not db_url:
        return None
    # Rewrite database name to 'postgres' so frozen/active KB databases are untouched.
    return re.sub(r"/[^/?]+(\?|$)", r"/postgres\1", db_url)


def _fetch_gen(conn: psycopg.Connection[Any], scope: str) -> int:
    row = conn.execute(
        "SELECT gen_seq FROM corpus_generations WHERE scope_tag = %s",
        (scope,),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def test_sql_011_live_pg16_triggers_and_edge_cases() -> None:
    pg_url = _postgres_maintenance_url()
    if not pg_url:
        pytest.skip("DATABASE_URL not configured")
    try:
        conn = psycopg.connect(pg_url, connect_timeout=3, autocommit=False)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL unavailable: {exc}")

    schema_name = f"_tmp_v1a1_{uuid.uuid4().hex[:12]}"
    sql_011 = SQL_011_PATH.read_text(encoding="utf-8")

    try:
        # Double-check we are strictly on 'postgres' DB, never a KB DB.
        dbname = conn.execute("SELECT current_database()").fetchone()[0]
        assert dbname == "postgres"

        conn.execute(f"CREATE SCHEMA {schema_name}")
        conn.execute(f"SET LOCAL search_path TO {schema_name}")

        # Minimal mirror of the 6 tracked tables (matching sql/001 + sql/003 + sql/009).
        conn.execute(
            """
            CREATE TABLE raw_documents (
                doc_id VARCHAR(64) PRIMARY KEY,
                scope_tag VARCHAR(64) NOT NULL DEFAULT 'public',
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE parsed_blocks (
                block_id VARCHAR(110) PRIMARY KEY,
                doc_id VARCHAR(64) NOT NULL REFERENCES raw_documents(doc_id) ON DELETE CASCADE,
                content_hash CHAR(64) NOT NULL
            );
            CREATE TABLE material_grades (
                grade_id VARCHAR(64) PRIMARY KEY,
                canonical_grade VARCHAR(128) NOT NULL UNIQUE
            );
            CREATE TABLE entity_aliases (
                alias_id BIGSERIAL PRIMARY KEY,
                grade_id VARCHAR(64) NOT NULL REFERENCES material_grades(grade_id) ON DELETE CASCADE,
                alias_text VARCHAR(160) NOT NULL,
                scope_tag VARCHAR(128) DEFAULT 'public'
            );
            CREATE TABLE entity_relations (
                relation_id BIGSERIAL PRIMARY KEY,
                source_grade_id VARCHAR(64) NOT NULL REFERENCES material_grades(grade_id) ON DELETE CASCADE,
                target_grade_id VARCHAR(64) NOT NULL REFERENCES material_grades(grade_id) ON DELETE CASCADE
            );
            CREATE TABLE material_properties (
                prop_id VARCHAR(64) PRIMARY KEY,
                doc_id VARCHAR(64) NOT NULL REFERENCES raw_documents(doc_id) ON DELETE CASCADE,
                block_id VARCHAR(110) NOT NULL REFERENCES parsed_blocks(block_id) ON DELETE CASCADE,
                grade_id VARCHAR(64) NOT NULL REFERENCES material_grades(grade_id) ON DELETE RESTRICT,
                raw_value_str VARCHAR(255)
            );
            """
        )

        # Pre-seed a doc before sql/011 to verify idempotent backfill.
        conn.execute(
            "INSERT INTO raw_documents (doc_id, scope_tag) VALUES ('d_seed', 'project:seed')"
        )

        # Execute sql/011 TWICE to prove 100% idempotency on PG16.
        conn.execute(sql_011)
        conn.execute(sql_011)

        assert _fetch_gen(conn, "public") == 1
        assert _fetch_gen(conn, "*global*") == 1
        assert _fetch_gen(conn, "project:seed") == 1

        # Verify all 24 triggers exist in this schema.
        trg_count = conn.execute(
            """
            SELECT COUNT(*)
            FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s
              AND NOT t.tgisinternal
              AND t.tgname LIKE 'trg_cg_%%'
            """,
            (schema_name,),
        ).fetchone()[0]
        assert trg_count == 24

        # Fast-path SQL works directly on PG16.
        fast_rows = (
            conn.cursor(row_factory=dict_row)
            .execute(_CORPUS_GEN_FAST_SQL, {"scope": "project:seed"})
            .fetchall()
        )
        assert [r["scope_tag"] for r in fast_rows] == ["*global*", "project:seed"]

        # 1. raw_documents: INSERT / UPDATE (scope move) / DELETE / 0-row no-op.
        conn.execute(
            "INSERT INTO raw_documents (doc_id, scope_tag) VALUES ('d1', 'project:a')"
        )
        assert _fetch_gen(conn, "project:a") == 1
        assert _fetch_gen(conn, "project:seed") == 1  # untouched
        assert _fetch_gen(conn, "*global*") == 1  # untouched

        conn.execute("UPDATE raw_documents SET scope_tag = 'project:b' WHERE doc_id = 'd1'")
        assert _fetch_gen(conn, "project:a") == 2
        assert _fetch_gen(conn, "project:b") == 1

        # 0-row UPDATE must not bump anything.
        conn.execute("UPDATE raw_documents SET scope_tag = 'project:c' WHERE doc_id = 'nope'")
        assert _fetch_gen(conn, "project:c") == 0
        assert _fetch_gen(conn, "*global*") == 1

        # 2. material_grades: INSERT / UPDATE / DELETE bump '*global*'.
        g0 = _fetch_gen(conn, "*global*")
        conn.execute(
            "INSERT INTO material_grades (grade_id, canonical_grade) VALUES ('g1', 'PA66-G1'), ('g2', 'PA66-G2')"
        )
        assert _fetch_gen(conn, "*global*") == g0 + 1
        conn.execute("UPDATE material_grades SET canonical_grade = 'PA66-G1B' WHERE grade_id = 'g1'")
        assert _fetch_gen(conn, "*global*") == g0 + 2

        # 3. entity_relations: INSERT / UPDATE / DELETE bump '*global*'.
        conn.execute(
            "INSERT INTO entity_relations (source_grade_id, target_grade_id) VALUES ('g1', 'g2')"
        )
        assert _fetch_gen(conn, "*global*") == g0 + 3
        conn.execute("DELETE FROM entity_relations WHERE source_grade_id = 'g1'")
        assert _fetch_gen(conn, "*global*") == g0 + 4

        # 4. parsed_blocks & material_properties: scoped bump via raw_documents JOIN.
        pb_b0 = _fetch_gen(conn, "project:b")
        g_before_pb = _fetch_gen(conn, "*global*")
        conn.execute(
            "INSERT INTO parsed_blocks (block_id, doc_id, content_hash) VALUES ('b1', 'd1', repeat('a', 64))"
        )
        assert _fetch_gen(conn, "project:b") == pb_b0 + 1
        assert _fetch_gen(conn, "*global*") == g_before_pb  # stays scoped!

        conn.execute("UPDATE parsed_blocks SET content_hash = repeat('b', 64) WHERE block_id = 'b1'")
        assert _fetch_gen(conn, "project:b") == pb_b0 + 2

        conn.execute(
            "INSERT INTO material_properties (prop_id, doc_id, block_id, grade_id, raw_value_str) "
            "VALUES ('p1', 'd1', 'b1', 'g1', '80')"
        )
        assert _fetch_gen(conn, "project:b") == pb_b0 + 3
        conn.execute("UPDATE material_properties SET raw_value_str = '85' WHERE prop_id = 'p1'")
        assert _fetch_gen(conn, "project:b") == pb_b0 + 4

        # 5. entity_aliases WITH scope_tag column.
        pub0 = _fetch_gen(conn, "public")
        g_ea0 = _fetch_gen(conn, "*global*")
        # Tenant-only alias bumps ONLY project:a.
        pa_ea0 = _fetch_gen(conn, "project:a")
        conn.execute(
            "INSERT INTO entity_aliases (grade_id, alias_text, scope_tag) VALUES ('g1', 'alias_a', 'project:a')"
        )
        assert _fetch_gen(conn, "project:a") == pa_ea0 + 1
        assert _fetch_gen(conn, "public") == pub0
        assert _fetch_gen(conn, "*global*") == g_ea0

        # Public alias bumps BOTH 'public' and '*global*'.
        conn.execute(
            "INSERT INTO entity_aliases (grade_id, alias_text, scope_tag) VALUES ('g1', 'alias_pub', 'public')"
        )
        assert _fetch_gen(conn, "public") == pub0 + 1
        assert _fetch_gen(conn, "*global*") == g_ea0 + 1

        # NULL scope_tag alias bumps BOTH 'public' and '*global*'.
        conn.execute(
            "INSERT INTO entity_aliases (grade_id, alias_text, scope_tag) VALUES ('g1', 'alias_null', NULL)"
        )
        assert _fetch_gen(conn, "public") == pub0 + 2
        assert _fetch_gen(conn, "*global*") == g_ea0 + 2

        # 6. ON DELETE CASCADE on raw_documents must bump BOTH doc scope and '*global*'.
        pb_before_casc = _fetch_gen(conn, "project:b")
        g_before_casc = _fetch_gen(conn, "*global*")
        conn.execute("DELETE FROM raw_documents WHERE doc_id = 'd1'")
        assert _fetch_gen(conn, "project:b") == pb_before_casc + 1
        assert _fetch_gen(conn, "*global*") > g_before_casc

        # 7. entity_aliases WITHOUT scope_tag column (pre-009 compatibility).
        conn.execute("ALTER TABLE entity_aliases DROP COLUMN scope_tag")
        pub_pre = _fetch_gen(conn, "public")
        g_pre = _fetch_gen(conn, "*global*")
        conn.execute("INSERT INTO entity_aliases (grade_id, alias_text) VALUES ('g2', 'legacy_a')")
        assert _fetch_gen(conn, "public") == pub_pre + 1
        assert _fetch_gen(conn, "*global*") == g_pre + 1

        # 8. TRUNCATE triggers bump '*global*' (CASCADE fires each truncated table's trigger).
        g_tr = _fetch_gen(conn, "*global*")
        conn.execute("TRUNCATE TABLE material_properties")
        assert _fetch_gen(conn, "*global*") == g_tr + 1

        g_tr = _fetch_gen(conn, "*global*")
        conn.execute("TRUNCATE TABLE parsed_blocks CASCADE")
        assert _fetch_gen(conn, "*global*") == g_tr + 2  # parsed_blocks + material_properties

        g_tr = _fetch_gen(conn, "*global*")
        conn.execute("TRUNCATE TABLE entity_relations")
        assert _fetch_gen(conn, "*global*") == g_tr + 1

        g_tr = _fetch_gen(conn, "*global*")
        conn.execute("TRUNCATE TABLE entity_aliases")
        assert _fetch_gen(conn, "*global*") == g_tr + 1

        g_tr = _fetch_gen(conn, "*global*")
        conn.execute("TRUNCATE TABLE material_grades CASCADE")
        assert (
            _fetch_gen(conn, "*global*") == g_tr + 4
        )  # grades + aliases + relations + properties

        g_tr = _fetch_gen(conn, "*global*")
        conn.execute("TRUNCATE TABLE raw_documents CASCADE")
        assert (
            _fetch_gen(conn, "*global*") == g_tr + 3
        )  # raw_documents + parsed_blocks + properties
    finally:
        with suppress(Exception):
            conn.rollback()
        conn.close()
