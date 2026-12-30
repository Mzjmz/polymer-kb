"""Stage 3 (M2-B) Pure Headless RAG v2.0 hard contract guard tests.

Locks the stripped pure-RAG boundary:
- zero experiments/, wave6d.py, lifecycle.py, workflows.py, portal_extras.py modules
- zero src/ references to polymer_kb.experiments, experiment_runs, research_projects, answer_feedback
- public /openapi.json version == "2.0.0" with exact 12 pure-RAG paths
- exact 27 explicit APIRoute entries plus /mcp mounted with exact 4 read-only tools
- legacy /api/v1/projects* and /api/v1/feedback return 404
- core RAG/review/upload/page-image/delete routes remain registered
- sql/012_archive_legacy_studio_tables.sql exists with idempotent DROP ... IF EXISTS
- PROJECT_REPORT under project:* maps to lab_internal_project; LAB_EXPERIMENT upload rejected
"""

from __future__ import annotations

import ast
import asyncio
import re
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Self
from unittest.mock import patch

import pytest
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient

from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy
from polymer_kb.api.document_upload import DocumentUploadDocType
from polymer_kb.api.service import PolymerKBService
from polymer_kb.contracts.authority import derive_authority_tier
from polymer_kb.db import migrate as migrate_mod

ROOT = Path(__file__).resolve().parents[1]

_EXPECTED_PUBLIC_V2_PATHS = frozenset(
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
        "/api/v1/catalog/overview",
        "/api/v1/catalog/documents",
        "/api/v1/catalog/grades",
    }
)

_REMOVED_API_MODULES = (
    "src/polymer_kb/experiments",
    "src/polymer_kb/api/wave6d.py",
    "src/polymer_kb/api/lifecycle.py",
    "src/polymer_kb/api/workflows.py",
    "src/polymer_kb/api/portal_extras.py",
)

_FORBIDDEN_SRC_REFERENCES = (
    "polymer_kb.experiments",
    "experiment_runs",
    "research_projects",
    "answer_feedback",
)

_LEGACY_TABLES_TO_DROP = (
    "answer_feedback",
    "experiment_outcomes",
    "process_parameters",
    "formulation_components",
    "experiment_runs",
    "research_projects",
)


def test_removed_legacy_modules_absent() -> None:
    for rel in _REMOVED_API_MODULES:
        assert not (ROOT / rel).exists(), f"M2-B violation: {rel} must not exist"


def test_src_has_zero_legacy_experiment_or_feedback_references() -> None:
    src_root = ROOT / "src"
    py_files = sorted(src_root.rglob("*.py"))
    assert py_files

    offenders: list[str] = []
    for path in py_files:
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "polymer_kb.experiments" or alias.name.startswith(
                        "polymer_kb.experiments."
                    ):
                        offenders.append(f"{path.relative_to(ROOT)} imports {alias.name!r}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "polymer_kb.experiments" or mod.startswith("polymer_kb.experiments."):
                    offenders.append(f"{path.relative_to(ROOT)} imports from {mod!r}")
                elif mod == "polymer_kb" and any(a.name == "experiments" for a in node.names):
                    offenders.append(f"{path.relative_to(ROOT)} imports experiments from polymer_kb")
        for token in _FORBIDDEN_SRC_REFERENCES:
            if token in text:
                offenders.append(f"{path.relative_to(ROOT)} contains {token!r}")

    assert offenders == [], f"Unexpected legacy references in src/: {offenders}"


def test_public_openapi_v2_12_paths_and_exact_27_explicit_routes() -> None:
    app = create_app(
        PolymerKBService(),
        auth_policy=AuthPolicy(mode="none"),
        enable_openai_compat=True,
        enable_mcp_http=True,
    )
    explicit_routes = [
        (sorted(ctx.route.methods - {"HEAD", "OPTIONS"}), ctx.route.path)
        for ctx in iter_route_contexts(app.routes)
        if isinstance(ctx.route, APIRoute)
    ]
    assert len(explicit_routes) == 27, (
        f"Expected exact 27 explicit APIRoute entries, got {len(explicit_routes)}: {explicit_routes}"
    )

    route_set = {(tuple(methods), path) for methods, path in explicit_routes}
    assert (("GET",), "/api/v1/evidence/{block_id}/page-image") in route_set
    assert (("POST",), "/api/v1/documents/upload") in route_set
    assert (("GET",), "/api/v1/review/queue") in route_set
    assert (("DELETE",), "/api/v1/documents/{doc_id}") in route_set

    with TestClient(app) as client:
        openapi = client.get("/openapi.json")
        assert openapi.status_code == 200
        spec = openapi.json()
        assert spec["info"]["version"] == "2.0.0"
        pub_paths = set(spec["paths"])
        assert len(pub_paths) == 12
        assert pub_paths == _EXPECTED_PUBLIC_V2_PATHS

        for method, path in (
            ("GET", "/api/v1/projects"),
            ("POST", "/api/v1/projects/import"),
            ("GET", "/api/v1/feedback"),
            ("POST", "/api/v1/feedback"),
        ):
            resp = client.request(method, path)
            assert resp.status_code == 404, f"{method} {path} returned {resp.status_code}"


def test_mcp_keeps_four_readonly_tools() -> None:
    pytest.importorskip("fastmcp")
    from polymer_kb.mcp.server import create_mcp_server

    tools = asyncio.run(create_mcp_server().list_tools())
    assert len(tools) == 4
    assert sorted(t.name for t in tools) == [
        "get_evidence_source",
        "query_structured_properties",
        "resolve_material_entity",
        "search_literature_evidence",
    ]


def test_authority_and_upload_doc_type_contracts() -> None:
    assert (
        derive_authority_tier("PROJECT_REPORT", "model_extracted", "project:pa66")
        == "lab_internal_project"
    )
    assert derive_authority_tier("PROJECT_REPORT", "model_extracted", "public") == "unverified_other"
    assert (
        derive_authority_tier("LAB_EXPERIMENT", "model_extracted", "project:pa66")
        == "lab_internal_project"
    )
    allowed = set(DocumentUploadDocType.__args__)
    assert allowed == {"TDS", "PAPER", "PATENT", "PROJECT_REPORT"}
    assert "LAB_EXPERIMENT" not in allowed


def test_sql_012_archive_migration_exists_and_is_idempotent() -> None:
    sql_012 = ROOT / "sql" / "012_archive_legacy_studio_tables.sql"
    assert sql_012.is_file(), "sql/012_archive_legacy_studio_tables.sql must exist"
    text = sql_012.read_text(encoding="utf-8")

    # Every DROP statement must be idempotent (IF EXISTS).
    drop_stmts = re.findall(
        r"\bDROP\s+(?:INDEX|TABLE|TRIGGER|VIEW|FUNCTION)\b[^;]*;", text, re.IGNORECASE
    )
    assert drop_stmts, "Expected DROP statements in sql/012_archive_legacy_studio_tables.sql"
    for stmt in drop_stmts:
        assert re.search(r"\bIF\s+EXISTS\b", stmt, re.IGNORECASE), (
            f"Non-idempotent DROP statement: {stmt!r}"
        )

    for tbl in _LEGACY_TABLES_TO_DROP:
        assert re.search(rf"DROP\s+TABLE\s+IF\s+EXISTS\s+{tbl}\b", text, re.IGNORECASE), (
            f"Missing idempotent DROP TABLE for {tbl!r}"
        )


def test_sql_012_is_opt_in_only_and_guards_frozen_v1_db() -> None:
    sql_012_name = "012_archive_legacy_studio_tables.sql"
    assert sql_012_name in migrate_mod.OPT_IN_MIGRATIONS

    default_scripts = [p.name for p in migrate_mod.discover_migrations()]
    opt_in_scripts = [p.name for p in migrate_mod.discover_migrations(include_opt_in=True)]
    assert sql_012_name not in default_scripts
    assert sql_012_name in opt_in_scripts

    class _FakeCur:
        def __init__(self, row: Any = None) -> None:
            self._row = row

        def fetchone(self) -> Any:
            return self._row

    class _FakeMigrateConn:
        def __init__(self) -> None:
            self.executed: list[tuple[str, Any]] = []

        def cursor(self) -> Any:
            class _Ctx:
                def __enter__(self_inner) -> Self:
                    return self_inner

                def __exit__(self_inner, *_exc: object) -> None:
                    return None

                def execute(self_inner, _sql: str) -> None:
                    return None

                def fetchone(self_inner) -> tuple[str]:
                    return ("polymer_kb_v2",)

            return _Ctx()

        def execute(self, sql: str, params: Any = None) -> _FakeCur:
            self.executed.append((sql, params))
            return _FakeCur(None)

    conn_default = _FakeMigrateConn()
    with patch.object(migrate_mod, "connect", return_value=nullcontext(conn_default)):
        applied_default = migrate_mod.apply_migrations(
            "postgresql://u:p@127.0.0.1:5432/polymer_kb_v2"
        )
    assert sql_012_name not in applied_default
    assert not any(
        isinstance(p, tuple) and p and p[0] == sql_012_name for _, p in conn_default.executed
    )

    conn_opt_in = _FakeMigrateConn()
    with patch.object(migrate_mod, "connect", return_value=nullcontext(conn_opt_in)):
        applied_opt_in = migrate_mod.apply_migrations(
            "postgresql://u:p@127.0.0.1:5432/polymer_kb_v2",
            apply_archive_012=True,
        )
    assert sql_012_name in applied_opt_in

    # SQL-level guard must appear before the first DROP statement and block frozen 'polymer_kb'.
    sql_012_text = (ROOT / "sql" / sql_012_name).read_text(encoding="utf-8")
    first_drop = re.search(r"\bDROP\s+(?:INDEX|TABLE|TRIGGER|VIEW|FUNCTION)\b", sql_012_text, re.IGNORECASE)
    assert first_drop is not None
    preamble = sql_012_text[: first_drop.start()]
    assert re.search(r"current_database\(\)", preamble, re.IGNORECASE) is not None
    assert re.search(r"\bRAISE\s+EXCEPTION\b", preamble, re.IGNORECASE) is not None
    assert "'polymer_kb'" in preamble.lower()
