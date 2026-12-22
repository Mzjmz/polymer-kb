"""Wave 7A Track 3 offline tests for UI, service thread-safety, HTTP hardening & CLI."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any, Self

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

import polymer_kb.cli as cli_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.schemas import (
    ExperimentAdviseRequest,
    LiteratureSearchRequest,
    RoutedQueryRequest,
)
from polymer_kb.api.service import PolymerKBService
from polymer_kb.api.ui import render_web_ui_html
from polymer_kb.experiments.models import (
    ExperimentAdviseResult,
    ExternalLiteratureRef,
    ProjectAnalysisSnapshot,
)
from polymer_kb.query.retriever import EvidenceItem, LiteratureSearchResult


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
        page = client.get("/")
        health = client.get("/healthz")
        too_long = "a" * 4001
        r_lit = client.post("/api/v1/search/literature", json={"query": too_long})
        r_q = client.post("/api/v1/query", json={"query": too_long})
        r_ans = client.post("/api/v1/answer", json={"query": too_long})
        r_adv = client.post(
            "/api/v1/projects/pa66_demo/advise",
            json={"query": too_long, "caller_scope_filter": "project:pa66_demo"},
        )

    assert page.status_code == 200
    assert 'id="verifyAnswer" type="checkbox" data-default-verify="false"' in page.text
    assert 'id="verifyAnswer" type="checkbox" checked' not in page.text

    for resp in (page, health, r_lit):
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("referrer-policy") == "same-origin"

    assert health.status_code == 200
    assert health.json() == {"status": "ok", "service": "polymer-kb"}

    for resp in (r_lit, r_q, r_ans, r_adv):
        assert resp.status_code == 422

    # Direct schema sanity checks.
    assert LiteratureSearchRequest(query="x").query == "x"
    assert RoutedQueryRequest(query="x").query == "x"
    assert ExperimentAdviseRequest(query="x").query == "x"

    # Default True still renders checked.
    svc_default = PolymerKBService(enable_answer_verification=True)
    with TestClient(create_app(svc_default)) as client:
        default_page = client.get("/")
    assert 'id="verifyAnswer" type="checkbox" checked' in default_page.text
    assert 'data-default-verify="true"' in default_page.text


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


def test_property_card_external_ref_and_evidence_source_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card_id = "card_grd1_doc_1"

    class _CardLitRetriever:
        database_url = "postgresql://u:p@127.0.0.1:5432/custom_retriever_db"

        def search_literature(self, *_args: Any, **_kwargs: Any) -> LiteratureSearchResult:
            return LiteratureSearchResult(
                abstained=False,
                abstention_reason=None,
                items=[
                    EvidenceItem(
                        chunk_id=card_id,
                        chunk_kind="property_card",
                        block_type="property_card",
                        evidence_role="verified_property_card",
                        can_promote_numbers_as_verified_fact=True,
                        doc_id="doc_1",
                        block_id="",
                        doc_type="TDS",
                        polymer_family="PA66",
                        canonical_grade="Zytel 70G33L",
                        page_no=3,
                        bbox_json="[]",
                        trust_level="expert_verified",
                        scope_tag="public",
                        header_context="",
                        body_text="Tensile strength 196 MPa",
                        footnote_text="",
                        searchable_text="Tensile strength 196 MPa",
                        retrieval_score=0.9,
                        rerank_score=0.9,
                        channels=("bm25",),
                    )
                ],
            )

    seen_refs: list[ExternalLiteratureRef] = []
    seen_db_urls: list[str | None] = []

    analytics_mod = types.ModuleType("polymer_kb.experiments.analytics")
    analytics_mod.load_project_snapshot = lambda *_a, **_k: ProjectAnalysisSnapshot(  # type: ignore[attr-defined]
        project_id="prj_1",
        project_code="pa66_demo",
        scope_tag="project:pa66_demo",
        title="Demo",
        polymer_family="PA66",
        status="active",
    )

    advisor_mod = types.ModuleType("polymer_kb.experiments.advisor")

    def fake_advise(
        snapshot: ProjectAnalysisSnapshot,
        query: str,
        *,
        literature_search_fn: Any = None,
        synthesize_fn: Any = None,
    ) -> ExperimentAdviseResult:
        refs = literature_search_fn(query) if literature_search_fn else []
        seen_refs.extend(refs)
        return ExperimentAdviseResult(
            project_code=snapshot.project_code,
            query=query,
            proposal_text="ok",
            snapshot=snapshot,
            literature_refs=refs,
        )

    advisor_mod.advise_next_experiment = fake_advise  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "polymer_kb.experiments.analytics", analytics_mod)
    monkeypatch.setitem(sys.modules, "polymer_kb.experiments.advisor", advisor_mod)

    class _UrlSpyCtx:
        def __enter__(self) -> _CardLookupConn:
            return _CardLookupConn()

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_connect(database_url: str | None = None) -> _UrlSpyCtx:
        seen_db_urls.append(database_url)
        return _UrlSpyCtx()

    monkeypatch.setattr("polymer_kb.api.service.connect", fake_connect)

    # Verify _lookup_doc_file_names uses retriever.database_url when service._database_url is None.
    svc_lit = PolymerKBService(
        retriever=_CardLitRetriever(),  # type: ignore[arg-type]
        experiment_advisor_fn=lambda _s, _u: "ok",
    )
    svc_lit._lookup_doc_file_names(["doc_1"], caller_scope_filter="public")
    assert seen_db_urls == ["postgresql://u:p@127.0.0.1:5432/custom_retriever_db"]

    # Verify ExternalLiteratureRef falls back to item.chunk_id when item.block_id == "".
    svc_adv = PolymerKBService(
        conn=_CardLookupConn(),
        retriever=_CardLitRetriever(),  # type: ignore[arg-type]
        experiment_advisor_fn=lambda _s, _u: "ok",
    )
    res = svc_adv.advise_next_experiment(
        "pa66_demo",
        ExperimentAdviseRequest(
            query="improve tensile",
            caller_scope_filter="project:pa66_demo",
            include_literature=True,
        ),
    )
    assert res is not None
    assert len(seen_refs) == 1
    assert seen_refs[0].block_id == card_id

    # Verify get_evidence_source("card_...") resolves backing parsed_blocks row.
    ev = svc_adv.get_evidence_source(card_id, caller_scope_filter="public")
    assert ev.found is True
    assert ev.block_id == card_id
    assert ev.doc_id == "doc_1"
    assert ev.content_text == "Tensile strength 196 MPa"
    assert ev.property_audit is not None
    assert ev.property_audit["card_chunk_id"] == card_id
    assert ev.property_audit["backing_block_id"] == "blk_real_1"

    # Foreign scope must still return not_found_or_out_of_scope.
    ev_foreign = svc_adv.get_evidence_source(card_id, caller_scope_filter="internal")
    assert ev_foreign.found is False
    assert ev_foreign.reason == "not_found_or_out_of_scope"


def test_ui_security_invariants_markdown_mode_d_and_node_check(tmp_path: Path) -> None:
    page = render_web_ui_html()
    assert "http://" not in page
    assert "https://" not in page
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert sink not in page
    assert '<link rel="icon" href="data:image/svg+xml,' in page

    for marker in (
        "外部文献",
        "AbortController",
        "expAbortController",
        "qaAbortController",
        "ask-cancel",
        "expAdviseCancel",
        "normalizeProjectCode",
        "expJointBanner",
        "joint_summary",
        "joint_feasible",
        "joint_best_run_code",
        "joint_must_total",
        "condition_state_mismatch",
        "expSnapshotSeq",
        "md-table",
        'createElement("ol")',
        'createElement("code")',
        'createElement("hr")',
        "处理中 ",
        'getElementById("expQueryInput").addEventListener("keydown"',
        'getElementById("expProjectCode").addEventListener("keydown"',
        'document.getElementById("expResultCard").hidden = true;',
        "loadedProjectCode",
    ):
        assert marker in page, f"missing UI marker: {marker}"

    match = re.search(r"<script>\s*(.*?)\s*</script>", page, re.DOTALL)
    assert match is not None
    script_text = match.group(1)

    node = shutil.which("node")
    if node is not None:
        js_path = tmp_path / "ui_wave7a.js"
        js_path.write_text(script_text, encoding="utf-8")
        proc = subprocess.run(
            [node, "--check", str(js_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout


def test_cli_utf8_topk_bounds_and_exp_import_sync(
    tmp_path: Path,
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
    assert cli_mod.main(["exp-advise", "pa66_demo", "next", "--top-k", "21"]) == 2
    assert "between 1 and 20" in capsys.readouterr().err

    # exp-import --sync invokes _sync_outbox_for_target; without --sync prints tip.
    xlsx_path = tmp_path / "exp.xlsx"
    xlsx_path.write_bytes(b"placeholder")

    class _FakeImportResult(BaseModel):
        project_code: str = "pa66_demo"
        scope_tag: str = "project:pa66_demo"
        valid: bool = True
        runs_imported: int = 2
        properties_imported: int = 4
        outcomes_imported: int = 1
        outbox_enqueued: int = 2
        issues: list[Any] = Field(default_factory=list)

    importer_mod = types.ModuleType("polymer_kb.experiments.importer")
    importer_mod.import_experiment_file = lambda *_a, **_k: _FakeImportResult()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "polymer_kb.experiments.importer", importer_mod)

    sync_calls: list[tuple[str, str, bool]] = []

    class _FakeSummary:
        def as_dict(self) -> dict[str, Any]:
            return {"claimed_chunks": 2, "upserted_parsed_chunks": 2}

    def fake_sync(target: Any, *, direct: bool = False) -> _FakeSummary:
        sync_calls.append((target.db_name, target.collection_name, direct))
        return _FakeSummary()

    monkeypatch.setattr("polymer_kb.cli._sync_outbox_for_target", fake_sync)

    # Without --sync: prints helpful tip, does not invoke sync.
    assert cli_mod.main(["exp-import", "--profile", "stress100", str(xlsx_path)]) == 0
    out_tip = capsys.readouterr().out
    assert sync_calls == []
    assert "--sync" in out_tip

    # With --sync --direct: drains outbox via helper.
    assert (
        cli_mod.main(
            ["exp-import", "--profile", "stress100", "--sync", "--direct", str(xlsx_path)]
        )
        == 0
    )
    out_sync = capsys.readouterr().out
    assert sync_calls == [("polymer_kb_stress100", "polymer_knowledge_chunks_stress100", True)]
    assert "sync_summary:" in out_sync

    # With --sync --json: returns valid JSON including sync_summary.
    assert (
        cli_mod.main(
            ["exp-import", "--profile", "stress100", "--sync", "--json", str(xlsx_path)]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["sync_summary"]["claimed_chunks"] == 2


def test_ui_split_table_cells_preserves_citations_via_node(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    page = render_web_ui_html()
    match = re.search(
        r"(function splitTableCells\(line\)\s*\{.*?\n  \})",
        page,
        re.DOTALL,
    )
    assert match is not None
    fn_code = match.group(1)
    harness = f"""
{fn_code}
const cases = [
  ["| 方案 A | 增韧 | [外部文献|doc1|blk1|p.3] |", ["方案 A", "增韧", "[外部文献|doc1|blk1|p.3]"]],
  ["| 方案 A | 增韧 | `[外部文献|doc1|blk1|p.3]` |", ["方案 A", "增韧", "`[外部文献|doc1|blk1|p.3]`"]],
  ["| 方案 A | 强度 | [doc1|blk1|p.2] |", ["方案 A", "强度", "[doc1|blk1|p.2]"]],
  ["| 方案 A | 强度 | `[doc1|blk1|p.2]` |", ["方案 A", "强度", "`[doc1|blk1|p.2]`"]],
  ["| A | B \\\\| C | `x|y` |", ["A", "B | C", "`x|y`"]],
];
for (const [input, expected] of cases) {{
  const got = splitTableCells(input);
  if (JSON.stringify(got) !== JSON.stringify(expected)) {{
    console.error("FAIL:", input, "got:", got, "expected:", expected);
    process.exit(1);
  }}
}}
console.log("OK");
"""
    js_path = tmp_path / "test_split_cells.js"
    js_path.write_text(harness, encoding="utf-8")
    proc = subprocess.run(
        [node, str(js_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_cli_exp_import_sync_uses_create_index_store_and_fails_on_failed_chunks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    # 1) _sync_outbox_for_target must use create_index_store with collection & database_url.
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

    # 2) exp-import --sync must exit 1 when failed_chunks > 0.
    xlsx_path = tmp_path / "exp_fail.xlsx"
    xlsx_path.write_bytes(b"placeholder")

    class _FakeImportResult(BaseModel):
        project_code: str = "pa66_demo"
        scope_tag: str = "project:pa66_demo"
        valid: bool = True
        runs_imported: int = 1
        properties_imported: int = 1
        outcomes_imported: int = 0
        outbox_enqueued: int = 1
        issues: list[Any] = Field(default_factory=list)

    importer_mod = types.ModuleType("polymer_kb.experiments.importer")
    importer_mod.import_experiment_file = lambda *_a, **_k: _FakeImportResult()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "polymer_kb.experiments.importer", importer_mod)

    class _FailedSummary:
        failed_chunks = 1

        def as_dict(self) -> dict[str, Any]:
            return {"claimed_chunks": 1, "failed_chunks": 1}

    monkeypatch.setattr(
        "polymer_kb.cli._sync_outbox_for_target",
        lambda *_a, **_k: _FailedSummary(),
    )

    assert cli_mod.main(["exp-import", "--profile", "stress100", "--sync", str(xlsx_path)]) == 1
    assert "failed_chunks" in capsys.readouterr().out
    assert (
        cli_mod.main(
            ["exp-import", "--profile", "stress100", "--sync", "--json", str(xlsx_path)]
        )
        == 1
    )
    assert json.loads(capsys.readouterr().out)["sync_summary"]["failed_chunks"] == 1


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
