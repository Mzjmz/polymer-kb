"""Wave 7A Track 3 offline tests for UI, service thread-safety, HTTP hardening & CLI."""

from __future__ import annotations

import sys
import threading
import time
from typing import Any, Self

import pytest
from fastapi.testclient import TestClient

import polymer_kb.cli as cli_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.schemas import (
    LiteratureSearchRequest,
    RoutedQueryRequest,
)
from polymer_kb.api.service import PolymerKBService


def test_service_require_retriever_is_thread_safe() -> None:
    calls = 0
    calls_lock = threading.Lock()
    sentinel = object()

    def slow_factory() -> Any:
        nonlocal calls
        time.sleep(0.05)
        with calls_lock:
            calls += 1
        return sentinel

    service = PolymerKBService(retriever_factory=slow_factory)
    barrier = threading.Barrier(8)
    results: list[Any] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            results.append(service._require_retriever())
        except BaseException as exc:  # noqa: BLE001 - captured for thread assertion
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert not errors
    assert calls == 1
    assert len(results) == 8
    assert all(item is sentinel for item in results)


def test_default_verify_answer_security_headers_and_query_max_length() -> None:
    svc_fast = PolymerKBService(enable_answer_verification=False)
    assert svc_fast.default_verify_answer is False
    with TestClient(create_app(svc_fast)) as client:
        me = client.get("/api/v1/auth/me")
        health = client.get("/healthz")
        too_long = "a" * 4001
        r_lit = client.post("/api/v1/search/literature", json={"query": too_long})
        r_q = client.post("/api/v1/query", json={"query": too_long})
        r_ans = client.post("/api/v1/answer", json={"query": too_long})

    assert me.status_code == 200
    for resp in (me, health, r_lit):
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("referrer-policy") == "same-origin"

    assert health.status_code == 200
    assert health.json() == {"status": "ok", "service": "polymer-kb"}

    for resp in (r_lit, r_q, r_ans):
        assert resp.status_code == 422

    # Direct schema sanity checks.
    assert LiteratureSearchRequest(query="x").query == "x"
    assert RoutedQueryRequest(query="x").query == "x"

    # Default True remains set on service.
    svc_default = PolymerKBService(enable_answer_verification=True)
    assert svc_default.default_verify_answer is True


class _CardLookupCursor:
    def __init__(self, conn: _CardLookupConn) -> None:
        self.conn = conn
        self._last_rows: list[dict[str, Any]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any]) -> None:
        self.conn.calls.append((sql, dict(params)))
        if "FROM parsed_blocks pb" in sql:
            bid = params.get("block_id")
            if bid == "blk_real_1" and params.get("scope") == "public":
                self._last_rows = [
                    {
                        "block_id": "blk_real_1",
                        "doc_id": "doc_1",
                        "is_active_parse": True,
                        "page_no": 3,
                        "page_span": [3],
                        "block_type": "table",
                        "section_path": "Properties",
                        "bbox": [],
                        "content_text": "Tensile strength 196 MPa",
                        "content_html": None,
                        "content_latex": None,
                        "table_grid_json": None,
                        "linked_footnote_ids": [],
                        "linked_footnote_text": None,
                        "is_cross_page_merged": False,
                        "merge_audit_json": None,
                        "doc_revision": "r1",
                        "is_latest_revision": True,
                        "doc_type": "TDS",
                        "polymer_family": "PA66",
                        "manufacturer": "DuPont",
                        "scope_tag": "public",
                        "file_name": "zytel_70g33l.pdf",
                        "source_url": None,
                        "parser_fingerprint": "fp",
                        "parse_status": "ready_for_index",
                    }
                ]
            else:
                self._last_rows = []
        elif "FROM material_properties mp" in sql:
            if (
                params.get("card_id") == "card_grd1_doc_1"
                and params.get("scope") == "public"
            ):
                self._last_rows = [{"block_id": "blk_real_1"}]
            else:
                self._last_rows = []
        else:
            self._last_rows = []

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._last_rows)


class _CardLookupConn:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def cursor(self, row_factory: Any = None) -> _CardLookupCursor:
        return _CardLookupCursor(self)


def test_property_card_evidence_source_resolves_backing_block() -> None:
    card_id = "card_grd1_doc_1"

    svc = PolymerKBService(conn=_CardLookupConn())

    # Verify get_evidence_source("card_...") resolves backing parsed_blocks row.
    ev = svc.get_evidence_source(card_id, caller_scope_filter="public")
    assert ev.found is True
    assert ev.block_id == card_id
    assert ev.doc_id == "doc_1"
    assert ev.content_text == "Tensile strength 196 MPa"
    assert ev.property_audit is not None
    assert ev.property_audit["card_chunk_id"] == card_id
    assert ev.property_audit["backing_block_id"] == "blk_real_1"

    # Foreign scope must still return not_found_or_out_of_scope.
    ev_foreign = svc.get_evidence_source(card_id, caller_scope_filter="internal")
    assert ev_foreign.found is False
    assert ev_foreign.reason == "not_found_or_out_of_scope"


def test_cli_utf8_and_topk_bounds(
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    # _configure_utf8_stdio must be safe even when streams lack reconfigure or raise.
    class _BrokenStream:
        def reconfigure(self, **_kwargs: Any) -> None:
            raise OSError("not supported")

    monkeypatch.setattr(sys, "stdout", _BrokenStream())
    monkeypatch.setattr(sys, "stderr", object())
    cli_mod._configure_utf8_stdio()
    monkeypatch.undo()

    # Fast-fail --top-k before constructing service.
    def forbid_build(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("build_cli_service must not be called on invalid --top-k")

    monkeypatch.setattr("polymer_kb.cli.build_cli_service", forbid_build)
    assert cli_mod.main(["ask", "--top-k", "100", "hello"]) == 2
    assert "between 1 and 50" in capsys.readouterr().err
    assert cli_mod.main(["chat", "--top-k", "51"]) == 2
    assert "between 1 and 50" in capsys.readouterr().err


def test_cli_sync_outbox_for_target_uses_create_index_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # _sync_outbox_for_target must use create_index_store with collection & database_url.
    seen_store: dict[str, Any] = {}
    closed: list[str] = []

    class _FakeClient:
        def __init__(self, *_args: Any, **kwargs: Any) -> None:
            seen_store["trust_env"] = kwargs.get("trust_env")

        def close(self) -> None:
            closed.append("client")

    class _FakeStore:
        def close(self) -> None:
            closed.append("store")

    def fake_create_index_store(
        settings: Any,
        *,
        collection_name: str | None = None,
        database_url: str | None = None,
        dense_dim: int = 1024,
    ) -> _FakeStore:
        seen_store["collection_name"] = collection_name
        seen_store["database_url"] = database_url
        return _FakeStore()

    class _FakeWorker:
        def __init__(self, database_url: str, index_store: Any, embed_fn: Any) -> None:
            seen_store["worker_db"] = database_url

        def drain(self) -> dict[str, int]:
            return {"claimed_chunks": 2, "failed_chunks": 0}

    monkeypatch.setattr("polymer_kb.cli.DashScopeClient", _FakeClient)
    monkeypatch.setattr("polymer_kb.sync.create_index_store", fake_create_index_store)
    monkeypatch.setattr("polymer_kb.sync.worker.MilvusSyncWorker", _FakeWorker)
    monkeypatch.setattr(
        "polymer_kb.sync.worker.dashscope_embedder",
        lambda _client: (lambda texts: []),
    )

    target = cli_mod.resolve_profile_target(profile="stress100")
    summary = cli_mod._sync_outbox_for_target(target, direct=True)
    assert summary["failed_chunks"] == 0
    assert seen_store["collection_name"] == "polymer_knowledge_chunks_stress100"
    assert seen_store["database_url"] == target.database_url
    assert seen_store["worker_db"] == target.database_url
    assert seen_store["trust_env"] is False
    assert closed == ["store", "client"]


def test_card_evidence_source_gates_and_honors_multiblock_prop_id() -> None:
    card_id = "card_grd1_doc_1"

    class _MultiBlockCursor:
        def __init__(self, conn: _MultiBlockConn) -> None:
            self.conn = conn
            self._rows: list[dict[str, Any]] = []

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, sql: str, params: dict[str, Any]) -> None:
            self.conn.calls.append((sql, dict(params)))
            if "FROM parsed_blocks pb" in sql:
                bid = params.get("block_id")
                if bid in {"blk_real_1", "blk_real_2"} and params.get("scope") == "public":
                    self._rows = [
                        {
                            "block_id": bid,
                            "doc_id": "doc_1",
                            "is_active_parse": True,
                            "page_no": 4 if bid == "blk_real_2" else 2,
                            "page_span": [4 if bid == "blk_real_2" else 2],
                            "block_type": "table",
                            "section_path": "Sec",
                            "bbox": [],
                            "content_text": f"text for {bid}",
                            "content_html": None,
                            "content_latex": None,
                            "table_grid_json": None,
                            "linked_footnote_ids": [],
                            "linked_footnote_text": None,
                            "is_cross_page_merged": False,
                            "merge_audit_json": None,
                            "doc_revision": "r1",
                            "is_latest_revision": True,
                            "doc_type": "TDS",
                            "polymer_family": "PA66",
                            "manufacturer": "DuPont",
                            "scope_tag": "public",
                            "file_name": "tds.pdf",
                            "source_url": None,
                            "parser_fingerprint": "fp",
                            "parse_status": "ready_for_index",
                        }
                    ]
                else:
                    self._rows = []
            elif "FROM material_properties mp" in sql and "SELECT pb.block_id" in sql:
                pid = params.get("prop_id")
                if pid == "prop_blk_2":
                    self._rows = [{"block_id": "blk_real_2"}]
                elif pid == "prop_hidden":
                    self._rows = []
                else:
                    self._rows = [{"block_id": "blk_real_1"}]
            else:
                self._rows = []

        def fetchall(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class _MultiBlockConn:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def cursor(self, row_factory: Any = None) -> _MultiBlockCursor:
            return _MultiBlockCursor(self)

    conn = _MultiBlockConn()
    svc = PolymerKBService(conn=conn)

    # Multi-block card with explicit prop_id resolves to blk_real_2.
    ev2 = svc.get_evidence_source(card_id, prop_id="prop_blk_2", caller_scope_filter="public")
    assert ev2.found is True
    assert ev2.block_id == card_id
    assert ev2.content_text == "text for blk_real_2"
    assert ev2.property_audit is not None
    assert ev2.property_audit["backing_block_id"] == "blk_real_2"

    card_queries = [
        (sql, params)
        for sql, params in conn.calls
        if "FROM material_properties mp" in sql and "SELECT pb.block_id" in sql
    ]
    assert len(card_queries) == 1
    card_sql, card_params = card_queries[0]
    assert "mp.review_status IN ('auto_approved', 'approved')" in card_sql
    assert "mp.is_latest_revision = TRUE" in card_sql
    assert "mp.conflict_group_id IS NULL" in card_sql
    assert "mp.value_role IN ('typical', 'nominal')" in card_sql
    assert "pb.is_active_parse = TRUE" in card_sql
    assert "mp.prop_id = %(prop_id)s" in card_sql
    assert card_params["prop_id"] == "prop_blk_2"

    # Un-gated prop_id on a card does NOT fall back to an unrelated block.
    ev_hidden = svc.get_evidence_source(
        card_id, prop_id="prop_hidden", caller_scope_filter="public"
    )
    assert ev_hidden.found is False
    assert ev_hidden.reason == "not_found_or_out_of_scope"
